"""Cookie Secure derivation: explicit S4_COOKIE_SECURE wins, otherwise S4_PUBLIC_ORIGIN decides."""

import pytest

from openkb_s4.config import Settings

COOKIE_ENV = ("S4_COOKIE_SECURE", "S4_PUBLIC_ORIGIN")


@pytest.mark.parametrize(
    ("env", "expected", "source"),
    [
        ({}, False, "default-insecure"),
        ({"S4_PUBLIC_ORIGIN": "https://s4.example.internal"}, True, "S4_PUBLIC_ORIGIN"),
        ({"S4_PUBLIC_ORIGIN": "http://localhost:8084"}, False, "S4_PUBLIC_ORIGIN"),
        (
            {"S4_PUBLIC_ORIGIN": "https://s4.example.internal", "S4_COOKIE_SECURE": "false"},
            False,
            "S4_COOKIE_SECURE",
        ),
        ({"S4_COOKIE_SECURE": "true"}, True, "S4_COOKIE_SECURE"),
        ({"S4_PUBLIC_ORIGIN": "HTTPS://s4.example.internal"}, True, "S4_PUBLIC_ORIGIN"),
    ],
)
def test_cookie_secure_derivation(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: bool, source: str
) -> None:
    for name in COOKIE_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    settings = Settings(_env_file=None)
    assert settings.cookie_secure_enabled is expected
    assert settings.cookie_secure_source == source
