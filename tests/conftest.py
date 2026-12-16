"""Shared fixtures: dummy Legrand constants, secret-log guard, sockets."""

from __future__ import annotations

import logging

import pytest
import pytest_socket

from custom_components.bticino_c100x import legrand_constants

from .helpers import DUMMY_CONSTANTS, SECRETS


@pytest.fixture(autouse=True)
def dummy_legrand(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never use the real application constants in tests."""
    for name, value in DUMMY_CONSTANTS.items():
        monkeypatch.setattr(legrand_constants, name, value)


@pytest.fixture(autouse=True)
def allow_loopback_sockets() -> None:
    pytest_socket.enable_socket()
    pytest_socket.socket_allow_hosts(["127.0.0.1", "localhost", "::1"], allow_unix_socket=True)


class _SecretGuard(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=0)
        self.leaks: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
        except Exception:  # noqa: BLE001
            text = str(record.msg)
        if record.exc_info and record.exc_info[1] is not None:
            text += " " + repr(record.exc_info[1])
        for secret in SECRETS:
            if secret in text:
                self.leaks.append(f"{record.name}: secret value logged")


@pytest.fixture(autouse=True)
def secret_log_guard():
    """I1: fail if any dummy secret reaches a log record at any level."""
    guard = _SecretGuard()
    root = logging.getLogger()
    ours = logging.getLogger("custom_components.bticino_c100x")
    old_level = ours.level
    ours.setLevel(logging.DEBUG)
    root.addHandler(guard)
    yield guard
    root.removeHandler(guard)
    ours.setLevel(old_level)
    assert not guard.leaks, guard.leaks
