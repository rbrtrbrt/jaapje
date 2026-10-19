import pytest


@pytest.fixture(autouse=True)
def isolated_memory_root(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory):
    """CLI-level tests (including subprocesses inheriting the environment) must
    never initialize the application's real memory/ directory."""
    monkeypatch.setenv("JAAPJE_MEMORY_ROOT", str(tmp_path_factory.mktemp("memory-root")))
