from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_origins_parsed_from_comma_separated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_ORIGINS", "http://a.test, https://b.test/ ,")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.allowed_origins == ["http://a.test", "https://b.test"]


def test_wildcard_origin_rejected_in_production() -> None:
    with pytest.raises(ValidationError):
        Settings(  # type: ignore[call-arg]
            _env_file=None, environment="production", allowed_origins=["*"]
        )


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # Hosted Postgres (Railway, Render, Heroku-style) hands out plain URLs.
        ("postgresql://u:p@db:5432/ada", "postgresql+psycopg://u:p@db:5432/ada"),
        ("postgres://u:p@db:5432/ada", "postgresql+psycopg://u:p@db:5432/ada"),
        ("postgresql+psycopg://u:p@db:5432/ada", "postgresql+psycopg://u:p@db:5432/ada"),
        (
            "postgresql://u:p@db/ada?sslmode=require",
            "postgresql+psycopg://u:p@db/ada?sslmode=require",
        ),
    ],
)
def test_plain_postgres_urls_use_the_psycopg_driver(given: str, expected: str) -> None:
    assert Settings(_env_file=None, database_url=given).database_url == expected  # type: ignore[call-arg]
