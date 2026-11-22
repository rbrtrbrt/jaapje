import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jaapje.usb_watchdog import (
    CaptureHealthError,
    find_alsa_capture_device,
    find_usb_authorized_path,
    probe_capture_health,
    read_last_reset,
    reset_usb_device,
    should_reset,
    write_last_reset,
)


class FakeRunner:
    def __init__(
        self,
        *,
        returncode: int = 0,
        stderr: bytes = b"",
        raise_timeout: bool = False,
        raise_missing: bool = False,
    ) -> None:
        self.returncode = returncode
        self.stderr = stderr
        self.raise_timeout = raise_timeout
        self.raise_missing = raise_missing
        self.calls: list[tuple[tuple[str, ...], float]] = []

    def __call__(
        self, argv: list[str] | tuple[str, ...], *, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((tuple(argv), timeout))
        if self.raise_timeout:
            raise subprocess.TimeoutExpired(cmd=tuple(argv), timeout=timeout)
        if self.raise_missing:
            raise FileNotFoundError("arecord")
        return subprocess.CompletedProcess(
            args=list(argv), returncode=self.returncode, stdout=b"", stderr=self.stderr
        )


class TestProbeCaptureHealth:
    def test_healthy_when_arecord_exits_zero(self) -> None:
        runner = FakeRunner(returncode=0)
        result = probe_capture_health("hw:1,0", runner=runner)
        assert result.healthy
        assert result.detail == "ok"
        assert runner.calls[0][0][:3] == ("arecord", "-D", "hw:1,0")

    def test_unhealthy_on_nonzero_exit_reports_stderr(self) -> None:
        runner = FakeRunner(returncode=1, stderr=b"read error: Input/output error")
        result = probe_capture_health("hw:1,0", runner=runner)
        assert not result.healthy
        assert "Input/output error" in result.detail
        assert "exit 1" in result.detail

    def test_unhealthy_on_timeout(self) -> None:
        runner = FakeRunner(raise_timeout=True)
        result = probe_capture_health("hw:1,0", timeout_seconds=3.0, runner=runner)
        assert not result.healthy
        assert "3.0" in result.detail

    def test_missing_arecord_raises_capture_health_error(self) -> None:
        runner = FakeRunner(raise_missing=True)
        with pytest.raises(CaptureHealthError):
            probe_capture_health("hw:1,0", runner=runner)

    def test_probe_duration_and_timeout_are_passed_through(self) -> None:
        runner = FakeRunner(returncode=0)
        probe_capture_health("hw:1,0", duration_seconds=0.25, timeout_seconds=2.5, runner=runner)
        argv, timeout = runner.calls[0]
        assert "-s" in argv
        assert argv[argv.index("-s") + 1] == "4000"  # 0.25s * 16000Hz
        assert timeout == 2.5

    @pytest.mark.parametrize("capture_stalls", [False, True])
    def test_probe_requires_running_silent_clock_and_releases_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture_stalls: bool,
    ) -> None:
        from jaapje import usb_watchdog

        status = tmp_path / "card1/pcm0p/sub0/status"
        status.parent.mkdir(parents=True)
        status.write_text("closed\n")
        monkeypatch.setattr(usb_watchdog, "_ALSA_ROOT", tmp_path, raising=False)
        clocks = []

        class Clock:
            def __init__(self, *_args, **_kwargs):
                self.running = True
                self.checks = 0
                clocks.append(self)

            def poll(self):
                self.checks += 1
                if self.checks == 2:
                    status.write_text("state: RUNNING\n")
                return None

            def terminate(self):
                self.running = False

            def kill(self):
                self.running = False

            def communicate(self, *, timeout):
                return b"", b""

        def capture(argv, *, timeout, **_kwargs):
            if not clocks or not clocks[0].running or "RUNNING" not in status.read_text():
                return subprocess.CompletedProcess(argv, 1, b"", b"Input/output error")
            if capture_stalls:
                raise subprocess.TimeoutExpired(argv, timeout)
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        monkeypatch.setattr(subprocess, "Popen", Clock)
        monkeypatch.setattr(subprocess, "run", capture)
        result = probe_capture_health("hw:1,0")
        assert result.healthy is not capture_stalls
        assert clocks and all(not clock.running for clock in clocks)


class TestFindUsbAuthorizedPath:
    def make_device(self, root: Path, name: str, *, vendor: str, product: str) -> Path:
        device = root / name
        device.mkdir()
        (device / "idVendor").write_text(f"{vendor}\n")
        (device / "idProduct").write_text(f"{product}\n")
        (device / "authorized").write_text("1\n")
        return device

    def test_finds_device_matching_vendor_and_product(self, tmp_path: Path) -> None:
        self.make_device(tmp_path, "1-1", vendor="0000", product="0000")
        target = self.make_device(tmp_path, "1-1.1.2", vendor="2886", product="001a")

        found = find_usb_authorized_path(tmp_path, vendor_id="2886", product_id="001a")

        assert found == target / "authorized"

    def test_skips_interface_entries(self, tmp_path: Path) -> None:
        target = self.make_device(tmp_path, "1-1.1.2", vendor="2886", product="001a")
        # Interface subdirectories are also present at the top level, named
        # "<device>:<config>.<interface>" — they have no idVendor of their own
        # in this fake tree, but a real one could coincidentally look device-
        # shaped; the ":" in the name is what real sysfs uses to mark them.
        interface = tmp_path / "1-1.1.2:1.5"
        interface.mkdir()

        found = find_usb_authorized_path(tmp_path, vendor_id="2886", product_id="001a")

        assert found == target / "authorized"

    def test_returns_none_when_not_found(self, tmp_path: Path) -> None:
        self.make_device(tmp_path, "1-1", vendor="0000", product="0000")

        assert find_usb_authorized_path(tmp_path, vendor_id="2886", product_id="001a") is None

    def test_returns_none_when_devices_root_missing(self, tmp_path: Path) -> None:
        assert find_usb_authorized_path(tmp_path / "does-not-exist") is None


class TestFindAlsaCaptureDevice:
    CARDS_CONTENT = (
        " 0 [Headphones     ]: bcm2835_headpho - bcm2835 Headphones\n"
        "                      bcm2835 Headphones\n"
        " 1 [Array          ]: USB-Audio - reSpeaker XVF3800 4-Mic Array\n"
        "                      Seeed Studio reSpeaker XVF3800 4-Mic Array at "
        "usb-0000:01:00.0-1.1.2, high spee\n"
        " 2 [vc4hdmi0       ]: vc4-hdmi - vc4-hdmi-0\n"
        "                      vc4-hdmi-0\n"
    )

    def test_resolves_card_index_by_name_fragment(self, tmp_path: Path) -> None:
        cards_file = tmp_path / "cards"
        cards_file.write_text(self.CARDS_CONTENT)

        assert find_alsa_capture_device(cards_file, name_fragment="XVF3800") == "hw:1,0"

    def test_returns_none_when_fragment_not_present(self, tmp_path: Path) -> None:
        cards_file = tmp_path / "cards"
        cards_file.write_text(self.CARDS_CONTENT)

        assert find_alsa_capture_device(cards_file, name_fragment="Nonexistent") is None

    def test_returns_none_when_cards_file_missing(self, tmp_path: Path) -> None:
        assert find_alsa_capture_device(tmp_path / "does-not-exist") is None


class TestResetUsbDevice:
    def test_toggles_authorized_off_then_on_with_a_settle_sleep(self, tmp_path: Path) -> None:
        authorized = tmp_path / "authorized"
        authorized.write_text("1\n")
        sleeps: list[float] = []
        value_during_sleep: list[str] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            value_during_sleep.append(authorized.read_text().strip())

        reset_usb_device(authorized, settle_seconds=5.0, sleep=sleep)

        assert sleeps == [5.0]
        assert value_during_sleep == ["0"]  # off before the settle sleep
        assert authorized.read_text().strip() == "1"  # on afterward


class TestLastResetState:
    def test_read_returns_none_when_never_recorded(self, tmp_path: Path) -> None:
        assert read_last_reset(tmp_path / "last-reset") is None

    def test_write_then_read_round_trips(self, tmp_path: Path) -> None:
        state_path = tmp_path / "nested" / "last-reset"
        when = datetime(2026, 8, 14, 3, 0, tzinfo=UTC)

        write_last_reset(state_path, when=when)

        assert read_last_reset(state_path) == when

    def test_read_returns_none_for_unparseable_content(self, tmp_path: Path) -> None:
        state_path = tmp_path / "last-reset"
        state_path.write_text("not a timestamp")

        assert read_last_reset(state_path) is None


class TestShouldReset:
    NOW = datetime(2026, 8, 14, 12, 0, tzinfo=UTC)

    def test_unhealthy_always_resets(self) -> None:
        due, reason = should_reset(healthy=False, last_reset=self.NOW, now=self.NOW)
        assert due
        assert "unhealthy" in reason

    def test_healthy_with_no_recorded_reset_does_not_force_one(self) -> None:
        due, reason = should_reset(healthy=True, last_reset=None, now=self.NOW)
        assert not due
        assert "no prior reset" in reason

    def test_healthy_and_recently_reset_is_not_due(self) -> None:
        due, _ = should_reset(
            healthy=True,
            last_reset=self.NOW - timedelta(days=1),
            now=self.NOW,
            max_age=timedelta(days=4),
        )
        assert not due

    def test_healthy_but_stale_reset_is_due(self) -> None:
        due, reason = should_reset(
            healthy=True,
            last_reset=self.NOW - timedelta(days=5),
            now=self.NOW,
            max_age=timedelta(days=4),
        )
        assert due
        assert "due" in reason

    def test_exactly_max_age_counts_as_due(self) -> None:
        due, _ = should_reset(
            healthy=True,
            last_reset=self.NOW - timedelta(days=4),
            now=self.NOW,
            max_age=timedelta(days=4),
        )
        assert due
