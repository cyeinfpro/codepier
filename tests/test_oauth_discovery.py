"""OAuth discovery scope selection stays compatible with strict grant modes."""
import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

import pytest

from shared.role_contracts import ROLE_SCOPE
from tests.test_audit_api import api as api


LEGACY_SCOPES = ["read", "write", "execute", "computer"]


def register(client, supported=None):
    registration = client.post("/oauth/register", json={
        "redirect_uris": ["http://localhost:12345/callback"],
        **({"scope": " ".join(supported)} if supported is not None else {}),
    })
    assert registration.status_code == 201, registration.text
    return registration.json()


def authorize(client, scopes, registration=None):
    if registration is None:
        registration = register(client)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 64).digest()).rstrip(b"=").decode()
    return client.get("/oauth/authorize", params={
        "response_type": "code",
        "client_id": registration["client_id"],
        "redirect_uri": "http://localhost:12345/callback",
        **({"scope": " ".join(scopes)} if scopes is not None else {}),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": "http://testserver/mcp",
    }, follow_redirects=False)


@pytest.mark.parametrize("path", [
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
])
def test_default_discovery_all_advertised_scopes_form_valid_fixed_request(api, path):
    app, client, _ = api
    metadata = client.get(path)
    assert metadata.status_code == 200
    assert metadata.json()["scopes_supported"] == LEGACY_SCOPES
    response = authorize(client, metadata.json()["scopes_supported"])
    assert response.status_code == 303, response.text
    request_id = parse_qs(urlsplit(response.headers["location"]).query)["authorize"][0]
    row = app.state.store.one("SELECT scopes FROM oauth_requests WHERE id=?", (request_id,))
    assert set(json.loads(row["scopes"])) == set(LEGACY_SCOPES)
    assert app.state.store.one("SELECT count(*) AS n FROM oauth_codes")["n"] == 0


@pytest.mark.parametrize("path", [
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
])
def test_role_discovery_all_advertised_scopes_form_valid_role_request(api, path):
    app, client, _ = api
    metadata = client.get(path, params={"authorization": "role"}).json()
    assert metadata["scopes_supported"] == [ROLE_SCOPE]
    assert metadata["resource"] == "http://testserver/mcp"
    assert metadata["authorization_servers"] == ["http://testserver"]
    response = authorize(client, metadata["scopes_supported"])
    assert response.status_code == 303, response.text
    request_id = parse_qs(urlsplit(response.headers["location"]).query)["authorize"][0]
    row = app.state.store.one("SELECT scopes FROM oauth_requests WHERE id=?", (request_id,))
    assert json.loads(row["scopes"]) == [ROLE_SCOPE]
    assert app.state.store.one("SELECT count(*) AS n FROM oauth_codes")["n"] == 0


@pytest.mark.parametrize("mode", ["fixed", "role"])
def test_entry_challenge_links_metadata_for_exact_authorization_mode(api, mode):
    _, client, _ = api
    response = client.post("/mcp", params={"authorization": mode}, json={})
    assert response.status_code == 401
    challenge = response.headers["WWW-Authenticate"]
    metadata_url = re.search(r'resource_metadata="([^"]+)"', challenge).group(1)
    scopes = re.search(r'scope="([^"]+)"', challenge).group(1).split()
    metadata = client.get(metadata_url).json()
    expected = [ROLE_SCOPE] if mode == "role" else LEGACY_SCOPES
    assert metadata["scopes_supported"] == expected
    assert set(scopes) == set(expected)
    # Emulate a client whose fallback requests every advertised scope.
    assert authorize(client, metadata["scopes_supported"]).status_code == 303


@pytest.mark.parametrize("endpoint", ["/mcp", "/mcp?authorization=role"])
def test_fixed_step_up_metadata_follows_authenticated_mode_not_entry_query(api, endpoint):
    from tests.test_access_profiles import call

    app, client, credential = api
    response = call(client, credential, "shell_exec", {
        "project": "project", "command": "never run",
        "idempotency_key": "oauth-discovery-no-execution",
    }, endpoint=endpoint)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"]
    assert result["structuredContent"]["error"]["code"] == "INSUFFICIENT_SCOPE"
    challenge = result["_meta"]["mcp/www_authenticate"][0]
    metadata_url = re.search(r'resource_metadata="([^"]+)"', challenge).group(1)
    scopes = re.search(r'scope="([^"]+)"', challenge).group(1).split()
    assert set(scopes) == {"read", "execute"}
    assert "authorization=role" not in metadata_url
    metadata = client.get(metadata_url).json()
    assert metadata["scopes_supported"] == LEGACY_SCOPES
    assert authorize(client, metadata["scopes_supported"]).status_code == 303
    assert app.state.store.one("SELECT count(*) AS n FROM operations")["n"] == 0


@pytest.mark.parametrize("scopes", [
    [*LEGACY_SCOPES, ROLE_SCOPE],
    ["read", ROLE_SCOPE],
    ["write"],
    ["read", "unknown"],
    [],
])
def test_invalid_scope_remains_rejected_without_creating_authority(api, scopes):
    app, client, _ = api
    before = {table: app.state.store.one(f"SELECT count(*) AS n FROM {table}")["n"]
              for table in ("oauth_requests", "oauth_codes", "grants", "tokens")}
    response = authorize(client, scopes)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_SCOPE"
    assert {table: app.state.store.one(f"SELECT count(*) AS n FROM {table}")["n"]
            for table in before} == before


def test_invalid_scope_error_is_readable_utf8_for_browser_navigation(api):
    _, client, _ = api
    response = authorize(client, ["read", ROLE_SCOPE])
    assert response.headers["content-type"] == "application/json; charset=utf-8"
    expected = "使用传统 read/write/execute/computer，或单独申请 codepier.role_access；两种模式不能混用"
    assert json.loads(response.content.decode("utf-8"))["error"]["message"] == expected
    assert "\ufffd" not in response.text


def test_unknown_discovery_mode_fails_closed(api):
    _, client, _ = api
    response = client.get("/.well-known/oauth-protected-resource/mcp?authorization=invalid")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


def test_omitted_scope_offers_choices_but_grants_only_confirmed_read(api):
    app, client, _ = api
    response = authorize(client, None)
    assert response.status_code == 303, response.text
    request_id = parse_qs(urlsplit(response.headers["location"]).query)["authorize"][0]
    details = client.get(f"/api/oauth/requests/{request_id}").json()
    assert set(details["scopes"]) == set(LEGACY_SCOPES)
    assert app.state.store.one("SELECT count(*) AS n FROM oauth_codes")["n"] == 0
    decision = client.post(f"/api/oauth/requests/{request_id}/decide", json={
        "allow": True, "scopes": ["read"], "projects": ["project"],
    })
    assert decision.status_code == 200, decision.text
    grant = app.state.store.one("SELECT scopes FROM grants WHERE client_id=?", (details["client_id"],))
    assert json.loads(grant["scopes"]) == ["read"]


def test_explicit_read_request_does_not_grant_unconfirmed_permissions(api):
    app, client, _ = api
    response = authorize(client, ["read"])
    request_id = parse_qs(urlsplit(response.headers["location"]).query)["authorize"][0]
    details = client.get(f"/api/oauth/requests/{request_id}").json()
    assert details["scopes"] == ["read"]
    assert set(details["selectable_scopes"]) == set(LEGACY_SCOPES)
    rejected = client.post(f"/api/oauth/requests/{request_id}/decide", json={
        "allow": True, "scopes": ["read", "execute"], "projects": ["project"],
    })
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "EXTRA_SCOPE_CONFIRMATION_REQUIRED"
    assert app.state.store.one("SELECT count(*) AS n FROM grants WHERE client_id=?", (details["client_id"],))["n"] == 0
    assert app.state.store.one("SELECT count(*) AS n FROM oauth_codes")["n"] == 0
    # A rejected expansion neither consumes nor silently widens the original request.
    approved = client.post(f"/api/oauth/requests/{request_id}/decide", json={
        "allow": True, "scopes": ["read"], "projects": ["project"],
    })
    assert approved.status_code == 200


def test_omitted_scope_deny_is_one_use_and_creates_no_authority(api):
    app, client, _ = api
    response = authorize(client, None)
    request_id = parse_qs(urlsplit(response.headers["location"]).query)["authorize"][0]
    details = client.get(f"/api/oauth/requests/{request_id}").json()
    denied = client.post(f"/api/oauth/requests/{request_id}/decide", json={"allow": False})
    assert denied.status_code == 200
    replay = client.post(f"/api/oauth/requests/{request_id}/decide", json={
        "allow": True, "scopes": LEGACY_SCOPES, "projects": ["project"],
    })
    assert replay.status_code == 410
    assert app.state.store.one("SELECT count(*) AS n FROM grants WHERE client_id=?", (details["client_id"],))["n"] == 0
    assert app.state.store.one("SELECT count(*) AS n FROM oauth_codes")["n"] == 0



def consent_request(client, scopes, registration):
    response = authorize(client, scopes, registration)
    assert response.status_code == 303, response.text
    request_id = parse_qs(urlsplit(response.headers["location"]).query)["authorize"][0]
    return f"/api/oauth/requests/{request_id}"


def code_form(decision, registration):
    assert decision.status_code == 200, decision.text
    code = parse_qs(urlsplit(decision.json()["redirect"]).query)["code"][0]
    return {
        "grant_type": "authorization_code", "code": code,
        "client_id": registration["client_id"], "redirect_uri": "http://localhost:12345/callback",
        "code_verifier": "v" * 64,
    }


@pytest.mark.parametrize("registered", [None, ["read"], LEGACY_SCOPES], ids=[
    "no-scope-metadata", "read-only-metadata", "full-metadata",
])
def test_resource_owner_grants_explicit_choices_independent_of_client_scope_metadata(api, registered):
    from tests.test_access_profiles import call

    app, client, _ = api
    registration = register(client, registered)
    if registered is None:
        assert "scope" not in registration
    else:
        assert set(registration["scope"].split()) == set(registered)

    existing_endpoint = consent_request(client, ["read"], registration)
    old_decision = client.post(existing_endpoint + "/decide", json={
        "allow": True, "scopes": ["read"], "projects": ["project"],
    })
    old_tokens = client.post("/oauth/token", data=code_form(old_decision, registration))
    assert old_tokens.status_code == 200 and old_tokens.json()["scope"] == "read"

    endpoint = consent_request(client, ["read"], registration)
    choice = {"allow": True, "scopes": ["read", "write", "execute"], "projects": ["project"]}
    counts = {
        table: app.state.store.one(f"SELECT count(*) AS n FROM {table}")["n"]
        for table in ("grants", "oauth_codes", "tokens")
    }
    unreviewed = client.post(endpoint + "/decide", json={
        **choice, "confirmed_extra_scopes": ["write", "execute"],
    })
    assert unreviewed.status_code == 409
    assert unreviewed.json()["error"]["code"] == "CONSENT_REVIEW_REQUIRED"
    reviewed = client.get(endpoint).json()
    assert reviewed["scopes"] == ["read"]
    assert set(reviewed["selectable_scopes"]) == set(LEGACY_SCOPES)
    for mismatch in (None, ["write"], ["write", "execute", "computer"]):
        response = client.post(endpoint + "/decide", json={
            **choice, "confirmed_extra_scopes": mismatch,
        })
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "EXTRA_SCOPE_CONFIRMATION_REQUIRED"
    assert {
        table: app.state.store.one(f"SELECT count(*) AS n FROM {table}")["n"]
        for table in counts
    } == counts

    decision = client.post(endpoint + "/decide", json={
        **choice, "confirmed_extra_scopes": ["write", "execute"],
    })
    form = code_form(decision, registration)
    assert client.post("/oauth/token", data={**form, "scope": "read write"}).json()["error"] == "invalid_scope"
    new_tokens = client.post("/oauth/token", data=form)
    assert new_tokens.status_code == 200, new_tokens.text
    assert set(new_tokens.json()["scope"].split()) == set(choice["scopes"])
    assert client.post("/oauth/token", data=form).json()["error"] == "invalid_grant"
    for tokens, expected in [(old_tokens, {"read"}), (new_tokens, set(choice["scopes"]))]:
        result = call(client, tokens.json()["access_token"], "get_access_context", {}).json()["result"]
        actual = result["structuredContent"]
        assert set(actual["scopes"]) == expected
        assert [project["id"] for project in actual["projects"]] == ["project"]


def test_narrow_registration_still_limits_the_client_request(api):
    _, client, _ = api
    registration = register(client, ["read", "write"])
    response = authorize(client, ["read", "execute"], registration)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_SCOPE"


def test_owner_cannot_go_beyond_selected_profile_or_project(api):
    _, client, _ = api
    registration = register(client)
    endpoint = consent_request(client, ["read"], registration)
    assert set(client.get(endpoint).json()["selectable_scopes"]) == set(LEGACY_SCOPES)

    from tests.test_access_profiles import create

    profile = create(client, label="read only")
    choice = {"allow": True, "scopes": ["read", "write"], "projects": ["project"],
              "confirmed_extra_scopes": ["write"]}
    above_profile = client.post(endpoint + "/decide", json={
        **choice, "profile_id": profile["id"], "profile_version": profile["version"],
    })
    assert above_profile.status_code == 403
    assert above_profile.json()["error"]["code"] == "PROFILE_SCOPE_EXCEEDED"
    missing_project = client.post(endpoint + "/decide", json={**choice, "projects": ["unknown"]})
    assert missing_project.status_code == 400
    assert missing_project.json()["error"]["code"] == "INVALID_PROJECT"
    assert client.post(endpoint + "/decide", json=choice).status_code == 200


@pytest.mark.parametrize("level", ["admin", "member"])
def test_other_space_members_cannot_add_scopes_after_owner_review(api, level):
    app, client, _ = api
    registration = register(client, LEGACY_SCOPES)
    endpoint = consent_request(client, ["read"], registration)
    assert set(client.get(endpoint).json()["selectable_scopes"]) == set(LEGACY_SCOPES)
    app.state.store.execute(
        "UPDATE memberships SET level=? WHERE user_id='owner' AND space_id='legacy'", (level,),
    )
    response = client.post(endpoint + "/decide", json={
        "allow": True, "scopes": ["read", "write"], "projects": ["project"],
        "confirmed_extra_scopes": ["write"],
    })
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_SCOPE"
    assert client.get(endpoint).json()["selectable_scopes"] == ["read"]


def test_role_only_request_cannot_be_approved_as_fixed_scope(api):
    _, client, _ = api
    registration = register(client)
    endpoint = consent_request(client, [ROLE_SCOPE], registration)
    assert client.get(endpoint).json()["selectable_scopes"] == [ROLE_SCOPE]
    response = client.post(endpoint + "/decide", json={
        "allow": True, "scopes": ["read", "write"], "projects": ["project"],
        "confirmed_extra_scopes": ["read", "write"],
    })
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_SCOPE"


def test_unregistered_scope_support_uses_real_act_step_up_and_leaves_old_token_read_only(api):
    from tests.test_audit_api import rpc

    app, client, _ = api
    registration = register(client)
    initial = consent_request(client, ["read"], registration)
    details = client.get(initial).json()
    assert details["scopes"] == ["read"]
    assert set(details["selectable_scopes"]) == set(LEGACY_SCOPES)
    initial_decision = client.post(initial + "/decide", json={
        "allow": True, "scopes": ["read"], "projects": ["project"],
    })
    old = client.post("/oauth/token", data=code_form(initial_decision, registration)).json()
    assert old["scope"] == "read"
    requested_edit = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "act", "arguments": {
                "action": "edit", "project": "fixture", "path": "consent-test.txt",
                "content": "isolated fixture", "expected_sha256": "new",
                "idempotency_key": "test-act-oauth-stepup",
            }
        },
    }
    before = rpc(client, old["access_token"], requested_edit).json()["result"]
    assert before["isError"]
    assert json.loads(before["content"][0]["text"])["error"]["code"] == "INSUFFICIENT_SCOPE"
    challenge = before["_meta"]["mcp/www_authenticate"][0]
    required = re.search(r'scope="([^"]+)"', challenge).group(1).split()
    assert set(required) == {"read", "write"}

    step_up = consent_request(client, required, registration)
    details = client.get(step_up).json()
    assert set(details["scopes"]) == set(required)
    assert set(details["selectable_scopes"]) == set(LEGACY_SCOPES)
    approved = client.post(step_up + "/decide", json={
        "allow": True, "scopes": ["read", "write"], "projects": ["project"],
    })
    upgraded = client.post("/oauth/token", data=code_form(approved, registration)).json()
    assert upgraded["scope"] == "read write"
    assert upgraded["access_token"] != old["access_token"]
    again = rpc(client, old["access_token"], requested_edit).json()["result"]
    assert json.loads(again["content"][0]["text"])["error"]["code"] == "INSUFFICIENT_SCOPE"
    viewed = rpc(client, upgraded["access_token"], {
        "jsonrpc": "2.0", "id": 1, "method": "tools/list",
    }).json()["result"]
    act = next(tool for tool in viewed["tools"] if tool["name"] == "act")
    assert {"type": "oauth2", "scopes": ["read", "write"]} in act["securitySchemes"]
    assert all("execute" not in scheme["scopes"] for scheme in act["securitySchemes"])
    assert app.state.store.one("SELECT count(*) AS n FROM operations")["n"] == 0
