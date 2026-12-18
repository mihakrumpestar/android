"""Test isolation and opt-in fixtures for simulated UI walks."""

import pytest


@pytest.fixture(autouse=True)
def isolate_private_tree(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("ANDROID_SECRETS_DIR", str(tmp_path_factory.getbasetemp() / "no-secrets"))


@pytest.fixture
def ui_clock(monkeypatch):
    """Share one clock across fake-device steps and pulls without changing stdlib time."""
    from support import FakeClock

    from uiu import runner, transfer

    clock = FakeClock()
    monkeypatch.setattr(runner, "time", clock)
    monkeypatch.setattr(transfer, "time", clock)
    return clock
