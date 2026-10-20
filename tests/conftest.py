import pytest


@pytest.fixture(autouse=True)
def isolated_memory_root(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory):
    """CLI-level tests (including subprocesses inheriting the environment) must
    never initialize the application's real memory/ directory."""
    root = tmp_path_factory.mktemp("memory-root")
    monkeypatch.setenv("JAAPJE_MEMORY_ROOT", str(root))
    monkeypatch.setenv("JAAPJE_MEMORY_STATE_DIR", str(root / ".state"))


@pytest.fixture(autouse=True)
def loopback_admin_panel(monkeypatch: pytest.MonkeyPatch):
    """CLI-level runtimes serve the admin panel on an ephemeral loopback port,
    never on the machine's real Tailscale interface or a fixed port."""
    monkeypatch.setenv("JAAPJE_ADMIN_INTERFACE", "lo")
    monkeypatch.setenv("JAAPJE_ADMIN_PORT", "0")
