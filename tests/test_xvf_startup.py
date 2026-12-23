import hashlib
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from jaapje import xvf_startup
from jaapje.usb_watchdog import ProbeResult
from jaapje.xvf import CommandResult, XVFHostAdapter, parse_values


class Microphone:
    def __init__(self) -> None:
        fixture = json.loads(Path("tests/fixtures/xvf_host/success.json").read_text())
        self.values = {
            name: tuple(str(value) for value in parse_values(name, entry["stdout"]))
            for name, entry in fixture["commands"].items()
        }
        self.values["PP_AGCGAIN"] = ("3.25",)
        self.writes: list[tuple[str, ...]] = []
        self.original = self.values.copy()
        self.fail_read: str | None = None
        self.fail_write: str | None = None
        self.ignore_write: str | None = None
        self.timeout_write: str | None = None

    def run(self, argv: Sequence[str], *, cwd: Path, timeout: float) -> CommandResult:
        command, *values = argv[1:]
        if values:
            self.writes.append((command, *values))
            if command == self.timeout_write:
                raise subprocess.TimeoutExpired(list(argv), timeout)
            if command == self.fail_write:
                return CommandResult("", "control transfer failed", 1)
            if command == self.ignore_write:
                return CommandResult("", "", 0)
            if command == "REBOOT":
                for name in (
                    "I2S_DAC_DSP_ENABLE", "SHF_BYPASS", "PP_ECHOONOFF",
                    "AEC_ASROUTONOFF", "AUDIO_MGR_OP_R", "PP_AGCGAIN",
                ):
                    self.values[name] = tuple("0" for _ in self.values[name])
            else:
                self.values[command] = tuple(values)
            return CommandResult("", "", 0)
        if command == self.fail_read:
            return CommandResult("", "could not read tuning", 1)
        result = " ".join(self.values[command])
        if command == "AUDIO_MGR_OP_R":
            result = f"MUX_AEC_RESIDUALS[{self.values[command][0]}] {self.values[command][1]}"
        return CommandResult(f"{command} {result}\n", "", 0)


@pytest.fixture
def hardware(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    microphone = Microphone()
    executable = tmp_path / "xvf_host"
    executable.write_bytes(b"qualified host fixture")
    executable.chmod(0o700)
    adapter = XVFHostAdapter(
        executable,
        runner=microphone.run,
        expected_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
        sleep=lambda _: None,
    )
    tuning = tmp_path / "tuning.txt"
    tuning.write_text("# Qualified setting names; preserve the live values.\nPP_AGCGAIN 10.0\n")
    devices = iter(("hw:1,0", "hw:5,0"))
    monkeypatch.setattr(xvf_startup, "find_alsa_capture_device", lambda: next(devices))
    return microphone, adapter, tuning


def test_failed_capture_recovers_once_preserving_live_tuning_and_new_card(
    hardware, monkeypatch: pytest.MonkeyPatch,
) -> None:
    microphone, adapter, tuning = hardware
    captures = []

    def capture(device: str, **_kwargs) -> ProbeResult:
        captures.append(device)
        if len(captures) == 1:
            return ProbeResult(False, "Input/output error")
        return ProbeResult(microphone.values == microphone.original, "tuning must be restored")

    monkeypatch.setattr(xvf_startup, "probe_capture_health", capture)
    recovered = xvf_startup.prepare_microphone(
        adapter, tuning, runner=microphone.run, sleep=lambda _: None,
    )

    assert recovered
    assert captures == ["hw:1,0", "hw:5,0"]
    assert microphone.values["PP_AGCGAIN"] == ("3.25",)
    assert microphone.writes.count(("REBOOT", "1")) == 1
    assert not any(
        write[0] in {"SAVE_CONFIGURATION", "CLEAR_CONFIGURATION"}
        for write in microphone.writes
    )


def test_healthy_microphone_never_reboots_or_rewrites_tuning(
    hardware, monkeypatch: pytest.MonkeyPatch,
) -> None:
    microphone, adapter, tuning = hardware
    monkeypatch.setattr(
        xvf_startup, "probe_capture_health", lambda *_args, **_kwargs: ProbeResult(True, "ok"),
    )
    recovered = xvf_startup.prepare_microphone(
        adapter, tuning, runner=microphone.run, sleep=lambda _: None,
    )
    assert not recovered
    assert microphone.writes == []
    assert microphone.values == microphone.original


def test_unreadable_tuning_blocks_recovery_before_any_write(
    hardware, monkeypatch: pytest.MonkeyPatch,
) -> None:
    microphone, adapter, tuning = hardware
    microphone.fail_read = "PP_AGCGAIN"
    monkeypatch.setattr(
        xvf_startup, "probe_capture_health", lambda *_args, **_kwargs: ProbeResult(False, "I/O error"),
    )
    with pytest.raises(xvf_startup.XVFStartupError, match="could not read tuning"):
        xvf_startup.prepare_microphone(
            adapter, tuning, runner=microphone.run, sleep=lambda _: None,
        )
    assert microphone.writes == []


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("fail_write", "control transfer failed"),
        ("ignore_write", "read-back mismatch"),
        ("timeout_write", "timed out"),
    ],
)
def test_failed_restoration_never_reports_readiness(
    hardware, monkeypatch: pytest.MonkeyPatch, failure: str, message: str,
) -> None:
    microphone, adapter, tuning = hardware
    setattr(microphone, failure, "PP_AGCGAIN")
    captures = []

    def capture(device: str, **_kwargs) -> ProbeResult:
        captures.append(device)
        return ProbeResult(False, "I/O error")

    monkeypatch.setattr(xvf_startup, "probe_capture_health", capture)
    with pytest.raises(xvf_startup.XVFStartupError, match=message):
        xvf_startup.prepare_microphone(
            adapter, tuning, runner=microphone.run, sleep=lambda _: None,
        )
    assert captures == ["hw:1,0"]
    assert microphone.writes.count(("REBOOT", "1")) == 1


def test_persistent_capture_failure_stops_after_one_dsp_reboot(
    hardware, monkeypatch: pytest.MonkeyPatch,
) -> None:
    microphone, adapter, tuning = hardware
    monkeypatch.setattr(
        xvf_startup, "probe_capture_health", lambda *_args, **_kwargs: ProbeResult(False, "I/O error"),
    )
    with pytest.raises(xvf_startup.XVFStartupError, match="still failed after DSP recovery"):
        xvf_startup.prepare_microphone(
            adapter, tuning, runner=microphone.run, sleep=lambda _: None,
        )
    assert microphone.writes.count(("REBOOT", "1")) == 1
    assert microphone.values == microphone.original


def test_usb_profile_changes_in_tuning_file_are_rejected_before_reboot(
    hardware, monkeypatch: pytest.MonkeyPatch,
) -> None:
    microphone, adapter, tuning = hardware
    tuning.write_text("USB_BIT_DEPTH 16 16\\n")
    monkeypatch.setattr(
        xvf_startup, "probe_capture_health", lambda *_args, **_kwargs: ProbeResult(False, "I/O error"),
    )
    with pytest.raises(xvf_startup.XVFStartupError, match="Unsafe"):
        xvf_startup.prepare_microphone(
            adapter, tuning, runner=microphone.run, sleep=lambda _: None,
        )
    assert microphone.writes == []


def test_missing_microphone_times_out_without_resetting_anything(
    hardware, monkeypatch: pytest.MonkeyPatch,
) -> None:
    microphone, adapter, tuning = hardware
    clock = iter((100.0, 111.0))
    monkeypatch.setattr(xvf_startup, "find_alsa_capture_device", lambda: None)
    monkeypatch.setattr(xvf_startup.time, "monotonic", lambda: next(clock))
    with pytest.raises(xvf_startup.XVFStartupError, match="within 10 seconds"):
        xvf_startup.prepare_microphone(
            adapter, tuning, runner=microphone.run, sleep=lambda _: None,
        )
    assert microphone.writes == []


def test_invalid_static_settings_are_not_silently_repaired(
    hardware, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jaapje.xvf import XVFPreflightError

    microphone, adapter, tuning = hardware
    microphone.values["SHF_BYPASS"] = ("1",)
    monkeypatch.setattr(
        xvf_startup, "probe_capture_health", lambda *_args, **_kwargs: ProbeResult(False, "I/O error"),
    )
    with pytest.raises(XVFPreflightError, match="setting=SHF_BYPASS"):
        xvf_startup.prepare_microphone(
            adapter, tuning, runner=microphone.run, sleep=lambda _: None,
        )
    assert microphone.writes == []
