"""Session adoption: the service configuration surface.

The helpers must import without the database, the scheduler or Flask, and the
mode rules must match the fail-closed design: anything other than an explicit
``mint`` blocks the manual Zerodha login.
"""

import sys

from broker.zerodha.session_adoption import SessionMode

MODE_ENV = "SESSION_ADOPT_MODE"


def _service():
    import services.session_adoption_service as svc

    return svc


def test_service_module_imports_without_heavy_dependencies():
    """The configuration helpers must be importable anywhere (brlogin calls
    them per request): the module's TOP-LEVEL imports stay light, and the
    heavy ones live inside functions. Checked statically — the repo's test
    conftest imports the whole app into sys.modules for every test, so a
    sys.modules assertion here would measure pytest, not this module."""
    from pathlib import Path

    source = Path("services/session_adoption_service.py").read_text()
    for line in source.splitlines():
        stripped = line.strip()
        if not stripped.startswith(("import ", "from ")) or line[0].isspace():
            continue  # not a top-level import statement
        for heavy in ("database", "utils.httpx_client", "apscheduler", "flask"):
            assert not stripped.startswith((f"import {heavy}", f"from {heavy}")), stripped


def test_config_helpers_work_without_an_app_context(monkeypatch):
    svc = _service()
    monkeypatch.delenv(MODE_ENV, raising=False)
    assert svc.resolve_mode() == ""
    assert svc.adoption_enabled_for("zerodha") is False
    assert svc.mint_blocked_message() is None
    assert svc.adoption_status()["enabled"] is False


def test_default_mode_is_mint(monkeypatch):
    svc = _service()
    monkeypatch.delenv(MODE_ENV, raising=False)
    assert svc.resolve_mode() == ""
    assert svc.adoption_enabled_for("zerodha") is False
    assert svc.mint_blocked_message() is None


def test_adopt_mode_blocks_the_manual_login(monkeypatch):
    svc = _service()
    monkeypatch.setenv(MODE_ENV, "adopt")
    assert svc.adoption_enabled_for("zerodha") is True
    message = svc.mint_blocked_message()
    assert message and "TradingEngine" in message


def test_a_typo_in_the_mode_blocks_the_login_too(monkeypatch):
    svc = _service()
    monkeypatch.setenv(MODE_ENV, "adppt")
    assert svc.adoption_enabled_for("zerodha") is True


def test_other_brokers_are_never_adopt_governed(monkeypatch):
    svc = _service()
    monkeypatch.setenv(MODE_ENV, "adopt")
    assert svc.adoption_enabled_for("dhan") is False


def test_mode_resolution_stays_in_step_with_the_core(monkeypatch):
    svc = _service()
    monkeypatch.setenv(MODE_ENV, "adopt-outgoing")
    assert svc.adoption_enabled_for("zerodha") is True
    monkeypatch.setenv(MODE_ENV, "mint")
    assert svc.adoption_enabled_for("zerodha") is False
    # SessionMode remains the single source of truth for what is valid.
    assert SessionMode.MINT.value == "mint"
