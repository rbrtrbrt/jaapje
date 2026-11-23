import json

import pytest

from jaapje.capture import CapturedAudio
from jaapje.domain import AudioChunk, PCMFormat
from jaapje.health import FAULT_RECOVERY_SECONDS, RuntimeHealth


def captured(*, at_ns=0, dropped=0):
    return CapturedAudio(
        chunk=AudioChunk(
            data=b"\x34\x12",
            format=PCMFormat(sample_rate=16000, channels=1, sample_width=2),
            captured_at_ns=at_ns,
            sequence=0,
            dropped_before=dropped,
        ),
        playback_active=False,
    )


def test_connection_transitions_do_not_count_as_faults():
    health = RuntimeHealth()
    for state in (
        "startup",
        "local_listening",
        "connecting",
        "connected",
        "listening",
        "local_listening",
        "connecting",
        "connected",
        "listening",
        "local_listening",
        "stopping",
        "stopped",
    ):
        health.connection(state)
        snapshot = health.snapshot()
        assert snapshot["connection"] == state
        assert snapshot["state"] == "healthy"
        assert snapshot["faults"] == []
        assert snapshot["counters"] == {}
    assert health.snapshot(final=True)["final"] is True
    for invalid in ("reconnecting", "raw server error"):
        with pytest.raises(ValueError, match="connection state"):
            health.connection(invalid)


def test_fault_recovery_keeps_lifetime_counters_across_sessions():
    now = [0]
    health = RuntimeHealth(clock_ns=lambda: now[0])
    health.increment("sessions")
    health.connection("listening")
    health.increment("console_dropped", 3)
    health.fault("console_failure")
    health.connection("local_listening")
    health.connection("connecting")
    health.connection("connected")
    health.increment("sessions")
    health.connection("listening")
    assert health.snapshot()["state"] == "degraded"
    now[0] = int(FAULT_RECOVERY_SECONDS * 1_000_000_000)
    snapshot = health.snapshot(final=True)
    assert snapshot["state"] == "healthy"
    assert snapshot["counters"] == {"sessions": 2, "console_dropped": 3, "faults": 1}
    assert snapshot["faults"] == []


def test_capture_tracks_delivery_age_and_gaps_without_exposing_audio():
    health = RuntimeHealth(clock_ns=lambda: 200_000_000)
    health.capture(captured(dropped=2))
    snapshot = health.snapshot()
    assert snapshot["capture_delivery_age_ms"] == 200.0
    assert snapshot["capture_max_age_ms"] == 200.0
    assert snapshot["counters"] == {
        "capture_delivered": 1,
        "capture_delivery_gaps": 2,
        "faults": 1,
    }
    assert snapshot["faults"] == ["stale_capture"]
    health.capture(captured(at_ns=190_000_000))
    assert health.snapshot()["capture_delivery_age_ms"] == 10.0
    assert health.snapshot()["capture_max_age_ms"] == 200.0
    assert "data" not in json.dumps(snapshot)


def test_authorized_retention_keeps_raw_measurements_without_stale_fault():
    health = RuntimeHealth(clock_ns=lambda: 200_000_000)
    health.capture(captured(dropped=2), authorized_retention=True)
    snapshot = health.snapshot()
    assert snapshot["state"] == "healthy"
    assert snapshot["faults"] == []
    assert snapshot["capture_delivery_age_ms"] == 200.0
    assert snapshot["capture_max_age_ms"] == 200.0
    assert snapshot["counters"] == {
        "capture_delivered": 1,
        "capture_delivery_gaps": 2,
        "capture_retained": 1,
    }

    # The same age is still a fault for ordinary input, even after retention.
    health.capture(captured())
    snapshot = health.snapshot()
    assert snapshot["state"] == "degraded"
    assert snapshot["faults"] == ["stale_capture"]
    assert snapshot["counters"]["capture_retained"] == 1
    assert snapshot["counters"]["capture_delivered"] == 2
    assert snapshot["counters"]["faults"] == 1


def test_fresh_capture_and_future_clock_do_not_create_faults():
    health = RuntimeHealth(clock_ns=lambda: 10)
    health.capture(captured(at_ns=20))
    assert health.snapshot()["capture_delivery_age_ms"] == 0.0
    assert health.snapshot()["faults"] == []


def test_faults_and_counters_reject_diagnostic_text_and_snapshots_are_detached():
    health = RuntimeHealth()
    secret = "request failed: api_key=secret; transcript=private"
    health.fault(secret)
    health.increment(secret)
    snapshot = health.snapshot()
    encoded = json.dumps(snapshot)
    assert "secret" not in encoded
    assert "private" not in encoded
    assert snapshot["faults"] == ["runtime_failure"]
    assert snapshot["counters"] == {"faults": 1, "runtime_failure": 1}
    snapshot["counters"]["faults"] = 100
    snapshot["faults"].clear()
    assert health.snapshot()["counters"]["faults"] == 1
    assert health.snapshot()["faults"] == ["runtime_failure"]
    with pytest.raises(ValueError, match="nonnegative"):
        health.increment("faults", -1)


@pytest.mark.parametrize("name", ["transcript_failure", "console_failure", "cleanup_failure"])
def test_component_failures_are_structured_categories(name):
    health = RuntimeHealth()
    health.increment(f"{name}s")
    health.fault(name)
    assert health.snapshot()["faults"] == [name]
    assert health.snapshot()["counters"][f"{name}s"] == 1


def test_convergence_failure_remains_degraded_after_transient_fault_recovery():
    now = [0]
    health = RuntimeHealth(clock_ns=lambda: now[0])
    health.aec_convergence("monitoring", emitted_seconds=0.0)
    assert health.snapshot()["state"] == "healthy"
    health.aec_convergence("converged", emitted_seconds=5.04)
    assert health.snapshot()["aec_convergence"] == {
        "state": "converged",
        "emitted_seconds": 5.04,
    }
    health.aec_convergence("failed", emitted_seconds=15.0)
    health.fault("aec_convergence_failure")
    now[0] = int(FAULT_RECOVERY_SECONDS * 1_000_000_000)
    snapshot = health.snapshot(final=True)
    assert snapshot["faults"] == []
    assert snapshot["state"] == "degraded"
    assert snapshot["aec_convergence"] == {"state": "failed", "emitted_seconds": 15.0}
