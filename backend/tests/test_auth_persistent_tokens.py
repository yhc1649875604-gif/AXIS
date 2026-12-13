from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException

from app.auth.services import access_tokens
from app.core.config import settings
from app.core.security import create_access_token


class FakeSession:
    def __init__(self):
        self.expunged = None
        self.rolled_back = False

    def expunge(self, user):
        self.expunged = user

    async def rollback(self):
        self.rolled_back = True


def test_new_access_tokens_have_no_expiration_claim():
    token = create_access_token(123)
    payload = jwt.decode(
        token,
        settings.jwt_secret_key.get_secret_value(),
        algorithms=["HS256"],
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        options={"verify_exp": False},
    )
    assert payload["sub"] == "123"
    assert "iat" in payload
    assert "exp" not in payload


@pytest.mark.asyncio
async def test_no_expiration_access_token_authenticates(monkeypatch):
    user = SimpleNamespace(id=123, is_active=True)
    async def get_user(_db, user_id):
        assert user_id == 123
        return user

    monkeypatch.setattr(access_tokens, "get_user_by_id", get_user)
    db = FakeSession()
    authenticated = await access_tokens.authenticate_access_token(
        create_access_token(123), db
    )
    assert authenticated is user
    assert db.expunged is user
    assert db.rolled_back


@pytest.mark.asyncio
async def test_expired_legacy_token_still_expires(monkeypatch):
    token = jwt.encode(
        {
            "sub": "123",
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "iat": datetime.now(timezone.utc) - timedelta(hours=3),
            "exp": datetime.now(timezone.utc) - timedelta(hours=1),
        },
        settings.jwt_secret_key.get_secret_value(),
        algorithm="HS256",
    )

    async def unexpected_lookup(*_args):
        raise AssertionError("An expired legacy token must be rejected before DB lookup")

    monkeypatch.setattr(access_tokens, "get_user_by_id", unexpected_lookup)
    with pytest.raises(HTTPException) as error:
        await access_tokens.authenticate_access_token(token, FakeSession())
    assert error.value.status_code == 401
