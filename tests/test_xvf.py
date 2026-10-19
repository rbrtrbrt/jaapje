import asyncio
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import pytest

from jaapje.domain import PCMFormat
from jaapje.xvf import (
    PINNED_XVF_HOST_REVISION,
    PINNED_XVF_HOST_SHA256,
    AECConvergenceMonitor,
    CommandResult,
    XVFHostAdapter,
    XVFPreflightError,
    parse_values,
)

FIXTURE_PATH = Path("tests/fixtures/xvf_host/success.json")


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FixtureRunner:
    def __init__(self, commands: dict[str, dict[str, object]]) -> None:
        self.commands = commands
        self.calls: list[tuple[tuple[str, ...], Path, float]] = []
        self.raise_for: dict[str, BaseException] = {}

    def __call__(
        self, argv: tuple[str, ...] | list[str], *, cwd: Path, timeout: float
    ) -> CommandResult:
        frozen = tuple(argv)
        self.calls.append((frozen, cwd, timeout))
        command = frozen[1]
        if command in self.raise_for:
            raise self.raise_for[command]
        result = self.commands[command]
        return CommandResult(
            stdout=str(result["stdout"]),
            stderr=str(result["stderr"]),
            returncode=int(result["exit_status"]),
        )


class AdapterHarness:
    def __init__(self) -> None:
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        self.commands: dict[str, dict[str, object]] = fixture["commands"]
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "xvf_host"
        self.path.write_bytes(b"qualified fake host tool")
        self.path.chmod(0o700)
        self.digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.clock = FakeClock()
        self.runner = FixtureRunner(self.commands)

    def close(self) -> None:
        self.temporary.cleanup()

    def adapter(self) -> XVFHostAdapter:
        return XVFHostAdapter(
            self.path,
            runner=self.runner,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            expected_sha256=self.digest,
        )


class TestCapturedFixture:
    def setup_method(self) -> None:
        self.harness = AdapterHarness()

    def teardown_method(self) -> None:
        self.harness.close()

    def test_real_success_fixture_validates_all_required_and_diagnostic_reads(self) -> None:
        adapter = self.harness.adapter()
        report = adapter.validate_static()

        assert report.firmware == (2, 0, 9)
        assert {item.command: item.values for item in report.settings} == {
            "I2S_DAC_DSP_ENABLE": (0,),
            "SHF_BYPASS": (0,),
            "PP_ECHOONOFF": (1,),
            "AEC_ASROUTONOFF": (1,),
            "AUDIO_MGR_OP_R": (7, 3),
        }
        assert {item.command: item.values for item in report.diagnostics} == {
            "AUDIO_MGR_SYS_DELAY": (12,),
            "PP_DTSENSITIVE": (0,),
            "AUDIO_MGR_MIC_GAIN": (90,),
            "AUDIO_MGR_REF_GAIN": (8,),
            "USB_BIT_DEPTH": (16, 16),
        }
        issued = [call[0][1] for call in self.harness.runner.calls]
        assert "SAVE_CONFIGURATION" not in issued
        assert not any(len(call[0]) != 2 for call in self.harness.runner.calls)
        assert not adapter.read_convergence()

    def test_parser_accepts_captured_symbolic_and_valid_spacing_variations(self) -> None:
        captured = self.harness.commands["AUDIO_MGR_OP_R"]["stdout"]
        assert parse_values("AUDIO_MGR_OP_R", str(captured)) == (7, 3)
        assert parse_values(
            "AUDIO_MGR_OP_R",
            "banner text\r\n  AUDIO_MGR_OP_R   7\t3  \r\n",
        ) == (7, 3)
        assert parse_values("VERSION", "\nVERSION\t2  0  9\n") == (2, 0, 9)

    def test_runner_serializes_every_read_with_at_least_200ms_between_starts(self) -> None:
        self.harness.adapter().validate_static()

        assert len(self.harness.runner.calls) == 11
        assert len(self.harness.clock.sleeps) == 10
        assert all(delay >= 0.2 for delay in self.harness.clock.sleeps)

    def assert_failure_fields(self, error: BaseException, setting: str) -> None:
        message = str(error)
        for required in (
            f"setting={setting}",
            "actual=",
            "expected=",
            f"executable={self.harness.path.resolve()}",
            "remediation=",
            "no configuration write was attempted",
        ):
            assert required in message

    def test_each_critical_mismatch_fails_closed_with_exact_remediation(self) -> None:
        mismatches = {
            "I2S_DAC_DSP_ENABLE": "1",
            "SHF_BYPASS": "1",
            "PP_ECHOONOFF": "0",
            "AEC_ASROUTONOFF": "0",
            "AUDIO_MGR_OP_R": "6 2",
        }
        for command, actual in mismatches.items():
            harness = AdapterHarness()
            try:
                harness.commands[command] = {
                    "stdout": f"{command} {actual}\n",
                    "stderr": "",
                    "exit_status": 0,
                }
                with pytest.raises(XVFPreflightError) as raised:
                    harness.adapter().validate_static()
                message = str(raised.value)
                assert f"setting={command}" in message
                assert f"actual={actual}" in message
                assert "expected=" in message
                assert str(harness.path.resolve()) in message
                assert f"./xvf_host {command}" in message
                assert "no configuration write was attempted" in message
            finally:
                harness.close()

    def test_malformed_nonzero_timeout_permission_and_unsupported_firmware_fail(self) -> None:
        cases = ("malformed", "nonzero", "timeout", "permission", "firmware")
        for case in cases:
            harness = AdapterHarness()
            try:
                if case == "malformed":
                    harness.commands["VERSION"] = {
                        "stdout": "VERSION two zero nine\n",
                        "stderr": "",
                        "exit_status": 0,
                    }
                elif case == "nonzero":
                    harness.commands["VERSION"] = {
                        "stdout": "",
                        "stderr": "USB unavailable",
                        "exit_status": 8,
                    }
                elif case == "timeout":
                    harness.runner.raise_for["VERSION"] = subprocess.TimeoutExpired(
                        (str(harness.path), "VERSION"), 5
                    )
                elif case == "permission":
                    harness.runner.raise_for["VERSION"] = PermissionError(
                        "control interface denied"
                    )
                else:
                    harness.commands["VERSION"] = {
                        "stdout": "VERSION 2 0 10\n",
                        "stderr": "",
                        "exit_status": 0,
                    }
                with pytest.raises(XVFPreflightError) as raised:
                    harness.adapter().validate_static()
                assert "setting=VERSION" in str(raised.value)
                assert "actual=" in str(raised.value)
                assert "expected=" in str(raised.value)
                assert "remediation=" in str(raised.value)
            finally:
                harness.close()


class TestToolResolutionFailure:
    def test_missing_nonexecutable_and_wrong_checksum_fail_before_a_command(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for case in ("missing", "nonexecutable", "checksum"):
                path = root / case
                if case != "missing":
                    path.write_bytes(b"wrong tool")
                    path.chmod(0o600 if case == "nonexecutable" else 0o700)
                runner = FixtureRunner({})
                adapter = XVFHostAdapter(path, runner=runner)
                with pytest.raises(XVFPreflightError) as raised:
                    adapter.validate_static()
                message = str(raised.value)
                assert "setting=xvf_host" in message
                assert "actual=" in message
                assert "expected=" in message
                assert str(path.resolve()) in message
                assert "remediation=" in message
                assert runner.calls == []

    def test_pin_matches_real_captured_checkout_metadata(self) -> None:
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        assert fixture["revision"] == PINNED_XVF_HOST_REVISION
        assert fixture["rpi_64bit_sha256"] == PINNED_XVF_HOST_SHA256


class FakeConvergenceAdapter:
    def __init__(self, results: list[bool]) -> None:
        self.results = results
        self.calls = 0
        self.executable = Path("/qualified/xvf_host")

    def read_convergence(self) -> bool:
        self.calls += 1
        if self.results:
            return self.results.pop(0)
        return False

    async def read_async(self) -> bool:
        return self.read_convergence()

    def remediation_command(self, command: str, values: tuple[int, ...]) -> str:
        del values
        return f"/qualified/xvf_host {command}"


# unittest.IsolatedAsyncioTestCase for its async runner only — no pytest-asyncio
# plugin is installed; assertions below are still plain pytest-style.
class ConvergenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_never_queries_before_five_cumulative_emitted_seconds(self) -> None:
        adapter = FakeConvergenceAdapter([True])
        monitor = AECConvergenceMonitor(
            adapter,
            poll_interval_seconds=0.001,
            read_convergence=adapter.read_async,
        )
        format = PCMFormat(16_000, 2, 2)
        monitor.observe(format.sample_rate * format.frame_bytes * 5 - 4, format)
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.01)
        assert adapter.calls == 0

        monitor.observe(4, format)
        emitted = await asyncio.wait_for(task, timeout=1)
        assert adapter.calls == 1
        assert emitted >= 5.0

    async def test_succeeds_during_grace_window_and_fails_at_fifteen_seconds(self) -> None:
        format = PCMFormat(16_000, 2, 2)
        adapter = FakeConvergenceAdapter([False, True])
        monitor = AECConvergenceMonitor(
            adapter,
            poll_interval_seconds=0.001,
            read_convergence=adapter.read_async,
        )
        monitor.observe(format.sample_rate * format.frame_bytes * 6, format)
        emitted = await asyncio.wait_for(monitor.run(), timeout=1)
        assert adapter.calls == 2
        assert emitted == 6.0

        failing_adapter = FakeConvergenceAdapter([])
        failing = AECConvergenceMonitor(
            failing_adapter,
            poll_interval_seconds=0.001,
            read_convergence=failing_adapter.read_async,
        )
        callback_bytes = format.sample_rate * format.frame_bytes * 40 // 1_000
        for _ in range(15_000 // 40):
            failing.observe(callback_bytes, format)
        with pytest.raises(
            XVFPreflightError,
            match="AEC_AECCONVERGED.*actual=0.*expected=1 by 15.*no configuration write",
        ):
            await asyncio.wait_for(failing.run(), timeout=1)
        assert failing_adapter.calls == 11
