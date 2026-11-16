import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("configured", ["directory", "mount"])
def test_recording_configuration_requires_both_root_and_mount_before_hardware(
    tmp_path, configured
):
    flag = (
        "--conversation-recording-dir"
        if configured == "directory" else "--conversation-recording-mount"
    )
    result = subprocess.run(
        [sys.executable, "-m", "jaapje", flag, str(tmp_path / "recordings")],
        text=True, capture_output=True, timeout=20,
        env={**os.environ, "JAAPJE_CONVERSATION_RECORDING_DIR": "",
             "JAAPJE_CONVERSATION_RECORDING_MOUNT": ""},
    )
    assert result.returncode == 2
    assert "--conversation-recording-dir and --conversation-recording-mount go together" in result.stderr
    assert "[Jaapje]" not in result.stderr


def test_recording_configuration_refuses_a_root_outside_the_ssd_mount_before_hardware(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "jaapje", "--conversation-recording-dir", str(tmp_path / "outside"),
         "--conversation-recording-mount", str(tmp_path / "ssd")],
        text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 2
    assert "recording directory must be inside its mount point" in result.stderr
    assert "[Jaapje]" not in result.stderr
