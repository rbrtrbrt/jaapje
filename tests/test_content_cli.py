import os
import subprocess
import sys


def test_relative_content_root_is_rejected_before_hardware_startup(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "jaapje", "--data-dir", "relative-state",
         "--storage-mount", str(tmp_path), "--music-root", str(tmp_path / "music")],
        text=True, capture_output=True, timeout=20, env={**os.environ, "JAAPJE_DEBUG": ""},
    )
    assert result.returncode == 2
    assert "must be absolute" in result.stderr


def test_external_tts_permission_rejects_unknown_value_before_hardware_startup(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "jaapje", "--data-dir", str(tmp_path / "state"),
         "--storage-mount", str(tmp_path), "--music-root", str(tmp_path / "music"),
         "--tts-authorized", "perhaps"],
        text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 2
    assert "invalid choice" in result.stderr
