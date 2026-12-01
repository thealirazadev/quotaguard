"""Shared FastAPI dependencies: database sessions and token authentication."""

import hmac
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.errors import UnauthorizedError

SettingsDep = Annotated[Settings, Depends(get_settings)]


def get_db() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def token_matches(presented: str | None, expected: str) -> bool:
    """Constant-time token check that never raises on what a client sent.

    ``hmac.compare_digest`` refuses ``str`` arguments holding non-ASCII characters with a
    TypeError, which turned any such header into an unauthenticated 500 and a logged stack
    trace. Bytes have no such limit. Starlette decodes header bytes as latin-1, so encoding
    back to latin-1 recovers exactly what was on the wire; the configured token is compared
    as UTF-8, the encoding a client would send it in.
    """
    if presented is None:
        return False
    try:
        wire = presented.encode("latin-1")
    except UnicodeEncodeError:
        # Only reachable from a direct call: no decoded header holds such a character.
        wire = presented.encode("utf-8")
    return hmac.compare_digest(wire, expected.encode("utf-8"))


def require_admin(
    settings: SettingsDep,
    x_admin_token: Annotated[str | None, Header()] = None,
) -> None:
    """Guards every /admin route and the usage report. Never logs the token."""
    if not token_matches(x_admin_token, settings.qg_admin_token):
        raise UnauthorizedError("A valid X-Admin-Token header is required.")


def require_service_token(
    settings: SettingsDep,
    x_service_token: Annotated[str | None, Header()] = None,
) -> None:
    """No-op unless QG_SERVICE_TOKEN is configured."""
    expected = settings.qg_service_token
    if not expected:
        return
    if not token_matches(x_service_token, expected):
        raise UnauthorizedError("A valid X-Service-Token header is required.")


DbDep = Annotated[Session, Depends(get_db)]
AdminAuth = Depends(require_admin)
