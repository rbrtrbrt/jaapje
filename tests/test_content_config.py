from pathlib import Path

import pytest

from jaapje.config import ConfigurationError, ContentConfig


def test_content_paths_are_explicit_absolute_paths_not_cwd_relative(tmp_path: Path):
    with pytest.raises(ConfigurationError, match="absolute"):
        ContentConfig(data_dir=Path("reading"), storage_mount=tmp_path, music_root=tmp_path / "music")


def test_private_provider_and_music_state_cannot_escape_configured_instance(tmp_path: Path):
    with pytest.raises(ConfigurationError, match="inside"):
        ContentConfig(
            data_dir=tmp_path / "production",
            storage_mount=tmp_path,
            music_root=tmp_path / "library",
            pl_data_dir=tmp_path / "testing" / "reading",
        )


def test_content_root_cannot_be_outside_its_required_ssd_mount(tmp_path: Path):
    with pytest.raises(ConfigurationError, match="inside"):
        ContentConfig(
            data_dir=tmp_path / "sd-card" / "state",
            storage_mount=tmp_path / "ssd",
            music_root=tmp_path / "ssd" / "music",
        )


def test_explicit_instance_paths_remain_independent_of_admin_music_library(tmp_path: Path):
    config = ContentConfig(
        data_dir=tmp_path / "production",
        storage_mount=tmp_path,
        music_root=tmp_path / "library",
    )
    assert config.pl_data_dir == tmp_path / "production" / "passend-lezen"
    assert config.music_state_dir == tmp_path / "production" / "music"
    assert config.music_root == tmp_path / "library"
    assert not config.tts_authorized


def test_music_library_cannot_overlap_writable_instance_state(tmp_path: Path):
    with pytest.raises(ConfigurationError, match="overlap"):
        ContentConfig(
            data_dir=tmp_path / "production",
            storage_mount=tmp_path,
            music_root=tmp_path / "production" / "library",
        )


@pytest.mark.parametrize("cap", [0, 101, float("nan"), float("inf"), True])
def test_cache_budget_rejects_invalid_percentage_before_any_storage_effect(tmp_path: Path, cap: float):
    with pytest.raises(ConfigurationError, match="cache"):
        ContentConfig(
            data_dir=tmp_path / "production",
            storage_mount=tmp_path,
            music_root=tmp_path / "library",
            cache_cap_percent=cap,
        )
    assert not (tmp_path / "production").exists()
