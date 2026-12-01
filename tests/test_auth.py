"""Token authentication and the single error envelope."""

import pytest

from app.config import get_settings
from app.deps import require_service_token, token_matches
from app.errors import UnauthorizedError
from app.main import app
from tests.conftest import ADMIN_HEADERS

PROTECTED = [
    ("get", "/admin/plans"),
    ("post", "/admin/plans"),
    ("get", "/admin/plans/pro"),
    ("patch", "/admin/plans/pro"),
    ("get", "/admin/keys"),
    ("post", "/admin/keys"),
    ("get", "/admin/keys/k_1"),
    ("patch", "/admin/keys/k_1"),
    ("post", "/admin/keys/k_1/revoke"),
]


@pytest.mark.parametrize("method,path", PROTECTED)
@pytest.mark.parametrize("headers", [{}, {"X-Admin-Token": "wrong"}])
async def test_admin_routes_require_the_admin_token(client, method, path, headers):
    response = await getattr(client, method)(path, headers=headers)

    assert response.status_code == 401
    assert response.json() == {
        "error": {
            "code": "unauthorized",
            "message": "A valid X-Admin-Token header is required.",
        }
    }


async def test_health_is_open(client, script):
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "redis": "ok"}


async def test_service_token_is_a_no_op_while_unset():
    settings = get_settings()
    assert settings.qg_service_token is None

    assert require_service_token(settings, None) is None
    assert require_service_token(settings, "anything") is None


async def test_service_token_is_enforced_once_configured():
    settings = get_settings().model_copy(update={"qg_service_token": "service-token"})

    assert require_service_token(settings, "service-token") is None
    with pytest.raises(UnauthorizedError):
        require_service_token(settings, None)
    with pytest.raises(UnauthorizedError):
        require_service_token(settings, "wrong")


async def test_the_check_route_is_wired_to_the_service_token(client):
    """The dependency is unit-tested above; this proves POST /v1/check carries it."""
    configured = get_settings().model_copy(update={"qg_service_token": "service-token"})
    app.dependency_overrides[get_settings] = lambda: configured
    body = {"api_key": "qk_nosuchkey", "resource": "search"}
    try:
        refused = await client.post("/v1/check", json=body)
        wrong = await client.post("/v1/check", json=body, headers={"X-Service-Token": "wrong"})
        accepted = await client.post(
            "/v1/check", json=body, headers={"X-Service-Token": "service-token"}
        )
    finally:
        app.dependency_overrides.pop(get_settings, None)

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "unauthorized"
    assert wrong.status_code == 401
    assert accepted.status_code == 200
    assert accepted.json()["data"]["reason"] == "unknown_key"


async def test_tokens_never_appear_in_error_bodies(client):
    response = await client.get("/admin/plans", headers={"X-Admin-Token": "leak-me"})

    assert "leak-me" not in response.text
    assert get_settings().qg_admin_token not in response.text


async def test_unknown_route_uses_the_error_envelope(client):
    response = await client.get("/nope")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_malformed_json_uses_the_error_envelope(client):
    response = await client.post(
        "/admin/plans",
        content=b"{not json",
        headers={**ADMIN_HEADERS, "Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    # A body offset must not surface as a field name.
    assert not response.json()["error"]["message"].startswith("1:")


async def test_responses_echo_a_request_id(client, script):
    generated = await client.get("/health")
    echoed = await client.get("/health", headers={"X-Request-ID": "abc123"})

    assert generated.headers["X-Request-ID"]
    assert echoed.headers["X-Request-ID"] == "abc123"


# Starlette decodes header bytes as latin-1, so these arrive as non-ASCII str values, which
# hmac.compare_digest refuses outright.
NON_ASCII_TOKENS = ["café".encode("latin-1"), b"\xff\xfe\x00junk", "töken".encode()]


@pytest.mark.parametrize("token", NON_ASCII_TOKENS)
async def test_a_non_ascii_admin_token_is_a_401_not_a_500(client, token):
    for path in ("/admin/plans", "/v1/usage/k_1"):
        response = await client.get(path, headers=[(b"x-admin-token", token)])

        assert response.status_code == 401, path
        assert response.json()["error"]["code"] == "unauthorized"


@pytest.mark.parametrize("token", NON_ASCII_TOKENS)
async def test_a_non_ascii_service_token_is_a_401_not_a_500(client, token):
    configured = get_settings().model_copy(update={"qg_service_token": "service-token"})
    app.dependency_overrides[get_settings] = lambda: configured
    body = {"api_key": "qk_nosuchkey", "resource": "search"}
    try:
        response = await client.post("/v1/check", json=body, headers=[(b"x-service-token", token)])
    finally:
        app.dependency_overrides.pop(get_settings, None)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


async def test_a_non_ascii_configured_token_matches_its_utf8_bytes(client):
    configured = get_settings().model_copy(update={"qg_admin_token": "sésame-ключ"})
    app.dependency_overrides[get_settings] = lambda: configured
    try:
        right = await client.get(
            "/admin/plans", headers=[(b"x-admin-token", configured.qg_admin_token.encode())]
        )
        wrong = await client.get("/admin/plans", headers=[(b"x-admin-token", b"sesame")])
    finally:
        app.dependency_overrides.pop(get_settings, None)

    assert right.status_code == 200
    assert wrong.status_code == 401


def test_token_matches_accepts_only_the_exact_token():
    assert token_matches("service-token", "service-token")
    assert not token_matches(None, "service-token")
    assert not token_matches("", "service-token")
    assert not token_matches("service-token ", "service-token")
    assert not token_matches("☃", "service-token")
