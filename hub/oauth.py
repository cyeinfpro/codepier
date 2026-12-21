"""Space-bound multi-user OAuth authorization code + S256 PKCE, DCR and grant-bound credentials.

Public clients only (token_endpoint_auth_method=none). Explicit per-authorization
consent; resource bound grants; no token forwarding; no wildcard redirect URLs.
"""

from __future__ import annotations
from hub.db_worker import database_endpoint
from shared.config import env_csv
import base64
import hashlib
import hmac
import json
import logging
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse
from hub.auth import Auth
from hub.access_profiles import validate_profile_consent
from hub.access import project_selection
from shared.mcp_protocol import DEFAULT_OAUTH_REDIRECT_HOSTS
from hub.runtime import Runtime
from shared.crypto import digest, token
from shared.util import DevError, valid_json_value
from shared.role_contracts import ROLE_SCOPE
from hub.roles import validate_role_consent, public_role
from hub import iam, grant_expiry, oauth_lifetime


# Discovery must never combine mutually exclusive fixed and role modes. MCP
# clients may request every scope advertised by protected-resource metadata.
LEGACY_OAUTH_SCOPES = ["read", "write", "execute", "computer"]
FIXED_SCOPES = frozenset(LEGACY_OAUTH_SCOPES)


LOGGER = logging.getLogger("uvicorn.error")

DCR_CLIENT_LIMIT = 4096


def registration_scopes(declared):
    registered = None
    if declared not in (None, ""):
        if not isinstance(declared, str) or len(declared) > 512:
            raise DevError("INVALID_CLIENT_METADATA", "scope 必须是空格分隔的权限名")
        registered = set(declared.split())
        fixed = registered & FIXED_SCOPES
        if (
            not registered
            or not registered <= FIXED_SCOPES | {ROLE_SCOPE}
            or fixed
            and "read" not in fixed
        ):
            raise DevError("INVALID_CLIENT_METADATA", "客户端登记的 OAuth 范围不受支持")
    return registered


def requested_scopes(raw, declared):
    registered = set(json.loads(declared)) if declared is not None else None
    defaults = registered & FIXED_SCOPES or {ROLE_SCOPE} if registered is not None else FIXED_SCOPES
    # Omission offers the configured default; it never grants it. Keep the
    # exact request independently of which permissions the owner picks.
    scopes = set((raw if raw is not None else " ".join(sorted(defaults))).split())
    if scopes != {ROLE_SCOPE} and (not scopes <= FIXED_SCOPES or "read" not in scopes):
        raise DevError(
            "INVALID_SCOPE",
            "使用传统 read/write/execute/computer，或单独申请 codepier.role_access；两种模式不能混用",
        )
    if registered is not None and not scopes <= registered:
        raise DevError("INVALID_SCOPE", "客户端未登记此 OAuth 范围，请使用支持所需权限的连接")
    return scopes


class OAuth:
    def __init__(self, auth: Auth, runtime: Runtime, public_url):
        self.auth, self.runtime, self.store = auth, runtime, auth.store
        self.public_url = public_url
        self.auth.resource = self.resource
        self.store.oauth_resource = self.resource
        # Older databases did not persist the audience. Bind existing OAuth
        # grants once, before a later public URL change can retarget them.
        self.store.execute(
            "UPDATE grants SET resource=? WHERE client_id IS NOT NULL AND resource IS NULL",
            (self.resource(),),
        )
        oauth_lifetime.migrate_existing(self.store)
        self.redirect_hosts = {
            host.lower() for host in env_csv("OAUTH_REDIRECT_HOSTS", DEFAULT_OAUTH_REDIRECT_HOSTS)
        }
        self.router = APIRouter()
        self.routes()

    def resource(self):
        return self.public_url() + "/mcp"

    def throttle(self, request: Request):
        ip = "oauth:" + (request.client.host if request.client else "unknown")
        now = time.time()
        self.store.execute("DELETE FROM login_attempts WHERE at<?", (now - 900,))
        count = self.store.one(
            "SELECT count(*) AS n FROM login_attempts WHERE ip=? AND at>?", (ip, now - 60)
        )["n"]
        if count >= 30:
            raise DevError("OAUTH_THROTTLED", "授权请求过多，请稍后重试", 429)
        self.store.execute("INSERT INTO login_attempts VALUES (?,?)", (ip, now))
        with self.store.lock, self.store.db:
            self.store.db.execute("DELETE FROM oauth_requests WHERE expires<=? OR used=1", (now,))
            self.store.db.execute("DELETE FROM oauth_codes WHERE expires<=?", (now,))
            self.store.db.execute("DELETE FROM tokens WHERE expires<=?", (now,))

    def validate_redirect(self, value: str):
        try:
            if (
                not isinstance(value, str)
                or not valid_json_value(value)
                or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value)
                or "#" in value
            ):
                raise ValueError()
            u = urlsplit(value)
            if (
                not u.hostname
                or u.hostname not in self.redirect_hosts
                or u.username is not None
                or u.password is not None
                or u.fragment
            ):
                raise ValueError()
            if u.scheme != "https" and not (
                u.scheme == "http" and u.hostname in {"127.0.0.1", "localhost", "::1"}
            ):
                raise ValueError()
            if u.port is not None and not 1 <= u.port <= 65535:
                raise ValueError()
        except (ValueError, TypeError) as exc:
            raise DevError(
                "INVALID_REDIRECT",
                "回调必须是允许主机上的完整 HTTPS 地址（本机回调可用 HTTP），不可使用通配符；管理员请检查 OAUTH_REDIRECT_HOSTS（Claude、Grok、Antigravity 与 Gemini 使用各自的完整 OAuth 回调主机），修改后重启 Hub",
            ) from exc
        return value

    def auth_request(self, params, *, validate_only=False):
        client_id = params.get("client_id", "")
        client = self.store.one(
            "SELECT c.*,s.scopes AS registered_scopes FROM oauth_clients c "
            "LEFT JOIN oauth_client_scopes s ON s.client_id=c.id WHERE c.id=?",
            (client_id,),
        )
        if not client:
            raise DevError("INVALID_CLIENT", "未知 OAuth 客户端")
        redirect = params.get("redirect_uri", "")
        # Diagnose broken/copied URLs without repairing them or reflecting
        # untrusted authorization parameters. Exact matching stays mandatory.
        if not redirect:
            raise DevError(
                "INVALID_REDIRECT",
                "授权链接缺少回调地址；请关闭此错误页，从发起授权的客户端重新连接，不要复用或手工修改旧链接",
            )
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in redirect):
            raise DevError(
                "INVALID_REDIRECT",
                "授权链接的回调地址含空格、控制字符或反斜杠；请关闭此错误页，从发起授权的客户端重新连接，不要复用或手工修改旧链接",
            )
        if redirect not in json.loads(client["redirects"]):
            raise DevError(
                "INVALID_REDIRECT",
                "回调地址与客户端登记地址不一致；请从发起授权的客户端重新连接。若仍失败，请核对客户端登记的完整回调地址（含路径、查询参数和末尾斜线），不要放宽回调校验",
            )
        self.validate_redirect(redirect)
        if params.get("response_type") != "code":
            raise DevError("UNSUPPORTED_RESPONSE_TYPE", "仅支持授权码流程")
        challenge = params.get("code_challenge", "")
        if params.get("code_challenge_method") != "S256" or not re.fullmatch(
            r"[A-Za-z0-9_-]{43}", challenge
        ):
            raise DevError("INVALID_PKCE", "必须使用 S256 PKCE")
        resource = params.get("resource", self.resource())
        if resource != self.resource():
            raise DevError("INVALID_TARGET", "资源标识不匹配")
        scopes = requested_scopes(params.get("scope"), client["registered_scopes"])
        state = params.get("state", "")
        if len(state) > 2048:
            raise DevError("INVALID_STATE", "state 过长")
        if validate_only:
            return None
        id = token(24)
        self.store.execute(
            "INSERT INTO oauth_requests(id,client_id,redirect_uri,challenge,state,scopes,resource,expires,used) VALUES (?,?,?,?,?,?,?,?,0)",
            (
                id,
                client_id,
                redirect,
                challenge,
                state,
                json.dumps(sorted(scopes)),
                resource,
                time.time() + 600,
            ),
        )
        return id

    def recover_authorization_link(self, params):
        """Restart one observed damaged link on-origin, never authorize it.

        This is deliberately not URI normalization. The original invalid request
        creates no consent/code/grant; the second request must pass normal exact
        matching and explicit consent. Token exchange never accepts this alias.
        """
        broken = "h ttps://antigravity.google/oauth-callback"
        canonical = "https://antigravity.google/oauth-callback"
        if params.get("redirect_uri") != broken:
            return None
        supported = {
            "client_id",
            "redirect_uri",
            "response_type",
            "code_challenge",
            "code_challenge_method",
            "resource",
            "scope",
            "state",
        }
        # Unknown extensions may affect authorization semantics; do not drop
        # them or guess how to replay them. Duplicate keys are rejected upstream.
        if set(params) - supported:
            return None
        client = self.store.one(
            "SELECT redirects FROM oauth_clients WHERE id=?", (params.get("client_id", ""),)
        )
        if not client or json.loads(client["redirects"]) != [canonical]:
            return None
        corrected = {**params, "redirect_uri": canonical}
        self.auth_request(corrected, validate_only=True)
        return "/oauth/authorize?" + urlencode(corrected)

    def get_request(self, id):
        row = self.store.one(
            "SELECT r.*,c.name AS client_name,s.scopes AS registered_scopes "
            "FROM oauth_requests r JOIN oauth_clients c ON c.id=r.client_id "
            "LEFT JOIN oauth_client_scopes s ON s.client_id=c.id "
            "WHERE r.id=? AND r.used=0 AND r.expires>?",
            (id, time.time()),
        )
        if not row:
            raise DevError(
                "AUTH_REQUEST_EXPIRED",
                "授权请求已过期或已经处理，请从发起授权的客户端重新连接",
                410,
            )
        return row

    def selectable_scopes(self, row, principal):
        requested = set(json.loads(row["scopes"]))
        registered = row["registered_scopes"]
        # OAuth 2.0 (RFC 6749 §3.3) permits different scopes at the resource
        # owner's direction. Only offer this to a Space owner and only where
        # the client registered the supported scope set (RFC 7591 §2).
        if (
            requested != {ROLE_SCOPE}
            and registered is not None
            and principal.admin
            and iam.membership(self.store, principal.user_id, principal.space_id)["level"]
            == "owner"
        ):
            return requested | (set(json.loads(registered)) & FIXED_SCOPES)
        return requested

    def bound_request(self, identifier, request, principal, *, select_space=False, row=None):
        """Pin consent to the authenticated human and browser session.

        A Space selection can change only while rendering a fresh consent page
        in the same login session. Approval must match that page's Space.
        Client identifiers or OAuth scopes never confer Space membership.
        """
        session = self.auth.session(request)
        if row is None:
            row = self.get_request(identifier)
        if row["bound_user_id"] is not None and (
            row["bound_user_id"] != principal.user_id
            or row["bound_session_hash"] != session["id_hash"]
        ):
            raise DevError("CONSENT_IDENTITY_CHANGED", "授权属于另一登录会话；请重新发起连接", 403)
        if row["bound_user_id"] is None or select_space:
            self.store.db.execute(
                "UPDATE oauth_requests SET bound_user_id=?,bound_session_hash=?,space_id=? WHERE id=? AND used=0",
                (principal.user_id, session["id_hash"], principal.space_id, identifier),
            )
            row.update(
                bound_user_id=principal.user_id,
                bound_session_hash=session["id_hash"],
                space_id=principal.space_id,
            )
        if row["space_id"] != principal.space_id:
            raise DevError("CONSENT_SPACE_CHANGED", "空间已改变；请重新读取授权页面", 409)
        return row

    @staticmethod
    def redirect(uri: str, params: dict):
        u = urlsplit(uri)
        extra = urlencode(params)
        return urlunsplit(
            (u.scheme, u.netloc, u.path, u.query + ("&" if u.query else "") + extra, "")
        )

    def new_tokens(self, grant_id: str):
        return oauth_lifetime.issue(self.store, grant_id)

    @staticmethod
    async def json_object(request: Request):
        try:
            body = await request.json()
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise DevError("INVALID_REQUEST", "Expected a JSON object") from exc
        if not isinstance(body, dict) or not valid_json_value(body):
            raise DevError("INVALID_REQUEST", "Expected a JSON object")
        return body

    async def form(self, request: Request):
        raw = await request.body()
        if len(raw) > 16384:
            raise DevError("BODY_TOO_LARGE", "请求过大", 413)
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            raise DevError("INVALID_REQUEST", "Token endpoint requires form encoding")
        try:
            values = parse_qs(
                raw.decode(), keep_blank_values=True, max_num_fields=30, errors="strict"
            )
        except (UnicodeError, ValueError) as exc:
            raise DevError("INVALID_REQUEST", "无效表单") from exc
        if any(len(v) != 1 for v in values.values()):
            raise DevError("INVALID_REQUEST", "参数不能重复")
        return {k: v[0] for k, v in values.items()}

    def save_client(self, id, name, redirects, registered):
        self.store.execute(
            "INSERT INTO oauth_clients VALUES (?,?,?,?)",
            (id, name, json.dumps(redirects), time.time()),
        )
        if registered is not None:
            self.store.execute(
                "INSERT INTO oauth_client_scopes VALUES (?,?)",
                (id, json.dumps(sorted(registered))),
            )

    def consent_scope_context(self, id, request, principal, scopes, mode, confirmed):
        """Check selected scopes under the same write lock as consent."""
        row = self.get_request(id)
        requested = set(json.loads(row["scopes"]))
        extra = set(scopes) - requested
        reviewed = row["bound_user_id"] is not None
        row = self.bound_request(id, request, principal, row=row)
        if extra:
            if mode != "fixed" or not set(scopes) <= self.selectable_scopes(row, principal):
                raise DevError(
                    "INVALID_SCOPE",
                    "当前连接不能授予所选的未申请权限，请从客户端发起补授权",
                )
            if not reviewed:
                raise DevError(
                    "CONSENT_REVIEW_REQUIRED",
                    "请先在面板打开授权页面并核对所选权限",
                    409,
                )
            if (
                not isinstance(confirmed, list)
                or any(not isinstance(s, str) for s in confirmed)
                or len(confirmed) != len(extra)
                or set(confirmed) != extra
            ):
                raise DevError("EXTRA_SCOPE_CONFIRMATION_REQUIRED", "请明确确认本次未申请的权限")
        return row, requested, extra

    def redeem_code(self, form):
        verifier = form.get("code_verifier", "")
        if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        with self.store.transaction():
            row = self.store.db.execute(
                "SELECT c.*,g.revoked,g.scopes FROM oauth_codes c "
                "JOIN grants g ON g.id=c.grant_id WHERE c.hash=?",
                (digest(form.get("code", "")),),
            ).fetchone()
            if (
                not row
                or row["revoked"]
                or row["expires"] <= time.time()
                or row["client_id"] != form.get("client_id")
                or row["redirect_uri"] != form.get("redirect_uri")
                or row["resource"] != self.resource()
                or not hmac.compare_digest(row["challenge"], challenge)
            ):
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            # Code exchange normally omits scope. If a client
            # supplies its own ceiling, do not give it a token
            # with permissions outside that ceiling.
            if "scope" in form and not set(json.loads(row["scopes"])) <= set(form["scope"].split()):
                return JSONResponse(
                    {
                        "error": "invalid_scope",
                        "error_description": "Client scope excludes part of the consented grant.",
                    },
                    status_code=400,
                )
            self.store.db.execute("DELETE FROM oauth_codes WHERE hash=?", (row["hash"],))
            return self.new_tokens(row["grant_id"])

    def routes(self):
        router = self.router

        @router.get("/.well-known/oauth-protected-resource")
        @router.get("/.well-known/oauth-protected-resource/mcp")
        @database_endpoint(self.store)
        def protected_metadata(request: Request):
            mode = request.query_params.get("authorization", "fixed")
            if mode not in {"fixed", "role"}:
                raise DevError("INVALID_REQUEST", "Unknown authorization mode")
            scopes = [ROLE_SCOPE] if mode == "role" else LEGACY_OAUTH_SCOPES
            return JSONResponse(
                {
                    "resource": self.resource(),
                    "authorization_servers": [self.public_url()],
                    "scopes_supported": scopes,
                    "bearer_methods_supported": ["header"],
                    "resource_name": "CodePier Agent",
                },
                headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"},
            )

        @router.get("/.well-known/oauth-authorization-server")
        @database_endpoint(self.store)
        def server_metadata():
            base = self.public_url()
            return JSONResponse(
                {
                    "issuer": base,
                    "authorization_endpoint": base + "/oauth/authorize",
                    "token_endpoint": base + "/oauth/token",
                    "registration_endpoint": base + "/oauth/register",
                    "revocation_endpoint": base + "/oauth/revoke",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "code_challenge_methods_supported": ["S256"],
                    # RFC 8414 permits omitting supported scopes from this list.
                    # Role clients discover their sole scope through the selected
                    # resource metadata / challenge, never a mixed default list.
                    "scopes_supported": LEGACY_OAUTH_SCOPES,
                },
                headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"},
            )

        @router.post("/oauth/register")
        async def register(request: Request):
            await self.store.run(self.throttle, request)
            body = await self.json_object(request)

            def finish():
                name = body.get("client_name", "MCP client")
                redirects = body.get("redirect_uris", [])
                if not isinstance(name, str) or not 1 <= len(name) <= 100:
                    raise DevError("INVALID_CLIENT_METADATA", "client_name 长度应为 1–100")
                if not isinstance(redirects, list) or not 1 <= len(redirects) <= 8:
                    raise DevError("INVALID_CLIENT_METADATA", "必须登记 1–8 个精确回调地址")
                for redirect in redirects:
                    if not isinstance(redirect, str) or len(redirect) > 2048:
                        raise DevError("INVALID_REDIRECT", "无效回调地址")
                    self.validate_redirect(redirect)
                if body.get("token_endpoint_auth_method", "none") != "none":
                    raise DevError(
                        "INVALID_CLIENT_METADATA",
                        "仅支持 public client + PKCE；token_endpoint_auth_method=none",
                    )
                registered = registration_scopes(body.get("scope"))
                id = token(24)
                with self.store.transaction():
                    # Expire unused registrations only. Existing grants, pending
                    # consent and authorization codes keep their client identity.
                    self.store.db.execute(
                        """DELETE FROM oauth_clients WHERE created<?
                        AND NOT EXISTS (SELECT 1 FROM grants WHERE client_id=oauth_clients.id)
                        AND NOT EXISTS (SELECT 1 FROM oauth_requests WHERE client_id=oauth_clients.id AND expires>?)
                        AND NOT EXISTS (SELECT 1 FROM oauth_codes WHERE client_id=oauth_clients.id AND expires>?)""",
                        (time.time() - 86400, time.time(), time.time()),
                    )
                    if (
                        self.store.one("SELECT count(*) AS n FROM oauth_clients")["n"]
                        >= DCR_CLIENT_LIMIT
                    ):
                        raise DevError(
                            "REGISTRATION_BUSY",
                            "Client registration capacity reached; retry later",
                            429,
                        )
                    self.save_client(id, name, redirects, registered)
                return JSONResponse(
                    {
                        "client_id": id,
                        "client_name": name,
                        "redirect_uris": redirects,
                        **(
                            {"scope": " ".join(sorted(registered))}
                            if registered is not None
                            else {}
                        ),
                        "token_endpoint_auth_method": "none",
                        "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"],
                    },
                    status_code=201,
                    headers={"Cache-Control": "no-store"},
                )

            return await self.store.run(finish)

        @router.get("/oauth/authorize")
        @database_endpoint(self.store)
        def authorize(request: Request):
            self.throttle(request)
            params = dict(request.query_params)
            if len(request.query_params.multi_items()) != len(params):
                raise DevError("INVALID_REQUEST", "授权参数不能重复")
            try:
                id = self.auth_request(params)
            except DevError as exc:
                if exc.code != "INVALID_REDIRECT":
                    raise
                recovery = self.recover_authorization_link(params)
                if recovery is None:
                    raise
                return RedirectResponse(
                    recovery,
                    status_code=303,
                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
                )
            return RedirectResponse("/?authorize=" + id, status_code=303)

        @router.get("/api/oauth/requests/{id}")
        @database_endpoint(self.store)
        def auth_details(id: str, request: Request):
            with self.store.lock, self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                principal = self.auth.panel(request)
                row = self.bound_request(id, request, principal, select_space=True)
                selectable = self.selectable_scopes(row, principal)
            return {
                "id": id,
                "space_id": principal.space_id,
                "user_id": principal.user_id,
                "username": self.auth.session(request)["username"],
                "client_name": row["client_name"],
                "client_id": row["client_id"],
                "redirect_uri": row["redirect_uri"],
                "scopes": json.loads(row["scopes"]),
                "selectable_scopes": sorted(selectable),
                "resource": row["resource"],
                "expires": row["expires"],
            }

        @router.post("/api/oauth/requests/{id}/decide")
        async def decide(id: str, request: Request):
            await self.store.run(self.auth.panel, request, True)
            body = await self.json_object(request)

            def finish():
                if type(body.get("allow")) is not bool:
                    raise DevError("INVALID_REQUEST", "allow 必须为布尔值")
                if body.get("allow") is not True:
                    with self.store.lock, self.store.db:
                        self.store.db.execute("BEGIN IMMEDIATE")
                        principal = self.auth.panel(request, True)
                        row = self.bound_request(id, request, principal)
                        used = self.store.db.execute(
                            "UPDATE oauth_requests SET used=1 WHERE id=? AND used=0 AND expires>?",
                            (id, time.time()),
                        ).rowcount
                        if not used:
                            raise DevError("AUTH_REQUEST_EXPIRED", "授权请求已处理", 410)
                    self.store.audit(principal.actor, "oauth.consent", row["client_name"], "denied")
                    return {
                        "redirect": self.redirect(
                            row["redirect_uri"], {"error": "access_denied", "state": row["state"]}
                        )
                    }
                scopes = body.get("scopes", [])
                projects = body.get("projects", [])
                mode = body.get("authorization_mode", "fixed")
                external_consent = body.get("confirm_external_mcp", False)
                if type(external_consent) is not bool:
                    raise DevError("INVALID_CONSENT", "外部 MCP 同意必须为布尔值")
                if (
                    not isinstance(scopes, list)
                    or len(scopes) > len(FIXED_SCOPES)
                    or any(not isinstance(x, str) for x in scopes)
                    or len(set(scopes)) != len(scopes)
                ):
                    raise DevError("INVALID_SCOPE", "请选择有效的 OAuth 范围")
                if mode == "role":
                    if (
                        scopes != [ROLE_SCOPE]
                        or projects
                        or body.get("all_projects", False) is not False
                    ):
                        raise DevError(
                            "INVALID_SCOPE",
                            "角色授权仅使用 codepier.role_access；项目范围由角色政策决定",
                        )
                    projects = []
                elif mode != "fixed" or "read" not in scopes or not set(scopes) <= FIXED_SCOPES:
                    raise DevError("INVALID_SCOPE", "请明确选择传统固定授权或动态角色授权")
                expires = grant_expiry.expiration(body.get("days", 30))
                profile_id = body.get("profile_id")
                gid, code = token(16), token()
                with self.store.lock, self.store.db:
                    self.store.db.execute("BEGIN IMMEDIATE")
                    # Revalidate the session, Space, owner and choices under the
                    # same write lock that consumes this one-time consent.
                    principal = self.auth.panel(request, True)
                    row, requested, extra = self.consent_scope_context(
                        id, request, principal, scopes, mode, body.get("confirmed_extra_scopes")
                    )
                    role_id = None
                    if mode == "role":
                        role = validate_role_consent(
                            self.store,
                            principal.user_id,
                            profile_id,
                            body.get("profile_version"),
                            body.get("role_version"),
                            body.get("confirm_dynamic_role"),
                            space_id=principal.space_id,
                        )
                        role_id = role["id"]
                    else:
                        projects = project_selection(
                            self.store,
                            projects,
                            body.get("all_projects", False),
                            space_id=principal.space_id,
                        )
                        validate_profile_consent(
                            self.store,
                            principal.user_id,
                            profile_id,
                            scopes,
                            projects,
                            body.get("profile_version"),
                            space_id=principal.space_id,
                        )
                        if not principal.admin:
                            if "*" in projects:
                                raise DevError(
                                    "ROLE_REQUIRED", "普通成员的持续授权请选择获授予的动态角色", 403
                                )
                            permissions = iam.project_permissions(self.store, principal)
                            for project_id in projects:
                                if not set(scopes) <= permissions.get(project_id, set()):
                                    raise DevError(
                                        "DELEGATION_DENIED", "不得委派超出当前账号的项目权限", 403
                                    )
                    if row["resource"] != self.resource():
                        raise DevError("INVALID_TARGET", "资源标识已变化，请重新发起授权")
                    used = self.store.db.execute(
                        "UPDATE oauth_requests SET used=1 WHERE id=? AND used=0 AND expires>?",
                        (id, time.time()),
                    ).rowcount
                    if not used:
                        raise DevError("AUTH_REQUEST_EXPIRED", "授权请求已处理", 410)
                    self.store.db.execute(
                        "INSERT INTO grants(id,user_id,label,client_id,scopes,projects,revoked,created,resource,profile_id,authorization_mode,role_id,space_id,owner_user_id,identity_id,user_epoch) VALUES (?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?)",
                        (
                            gid,
                            principal.user_id,
                            row["client_name"],
                            row["client_id"],
                            json.dumps(sorted(set(scopes))),
                            json.dumps(projects),
                            time.time(),
                            row["resource"],
                            profile_id,
                            mode,
                            role_id,
                            principal.space_id,
                            principal.user_id,
                            principal.identity_id,
                            principal.user_epoch,
                        ),
                    )
                    grant_expiry.save_new(self.store, gid, expires)
                    if external_consent:
                        from hub.gateway.policy import consent_grant

                        consent_grant(self.store, principal, gid, body.get("role_version"))
                    if mode == "role":
                        from hub.access_profiles import profile_audit

                        profile_audit(
                            self.store,
                            principal.actor,
                            "role.consent",
                            gid,
                            {
                                "profile_id": profile_id,
                                "role": public_role(role),
                                "mode": mode,
                                "future_policy_changes_consented": True,
                            },
                        )
                    self.store.db.execute(
                        "INSERT INTO oauth_codes VALUES (?,?,?,?,?,?,?)",
                        (
                            digest(code),
                            row["client_id"],
                            row["redirect_uri"],
                            row["challenge"],
                            row["resource"],
                            gid,
                            time.time() + 300,
                        ),
                    )
                self.store.audit(
                    principal.actor,
                    "oauth.consent",
                    row["client_name"],
                    detail={
                        "grant_id": gid,
                        "scopes": scopes,
                        "requested_scopes": sorted(requested),
                        "owner_selected_extra_scopes": sorted(extra),
                        "projects": projects,
                        "profile_id": profile_id,
                        "authorization_mode": mode,
                        "role_id": role_id,
                        "expires": expires,
                        "unlimited": expires is None,
                    },
                )
                return {
                    "redirect": self.redirect(
                        row["redirect_uri"], {"code": code, "state": row["state"]}
                    )
                }

            return await self.store.run(finish)

        @router.post("/oauth/token")
        async def exchange(request: Request):
            await self.store.run(self.throttle, request)
            flow = "unknown"
            try:
                form = await self.form(request)
                requested_flow = form.get("grant_type")
                flow = (
                    requested_flow
                    if requested_flow in {"authorization_code", "refresh_token"}
                    else "unsupported"
                )

                def exchange_form():
                    if form.get("resource", self.resource()) != self.resource():
                        return JSONResponse({"error": "invalid_target"}, status_code=400)
                    if form.get("grant_type") == "authorization_code":
                        result = self.redeem_code(form)
                        if isinstance(result, JSONResponse):
                            return result
                    elif form.get("grant_type") == "refresh_token":
                        # Durable compatibility for credentials valid at upgrade.
                        # The whole lookup/reply is serialized across DB writers.
                        with self.store.transaction():
                            row = self.store.one(
                                """SELECT t.*,g.client_id,g.revoked,g.resource,g.scopes
                                FROM oauth_refresh_migrations m
                                JOIN tokens t ON t.hash=m.token_hash AND t.grant_id=m.grant_id
                                JOIN grants g ON g.id=m.grant_id
                                WHERE m.token_hash=? AND t.kind='refresh'""",
                                (digest(form.get("refresh_token", "")),),
                            )
                            if (
                                not row
                                or row["revoked"]
                                or row["expires"] <= time.time()
                                or row["client_id"] != form.get("client_id")
                                or row["resource"] != self.resource()
                            ):
                                return JSONResponse({"error": "invalid_grant"}, status_code=400)
                            if form.get("scope") is not None and set(form["scope"].split()) != set(
                                json.loads(row["scopes"])
                            ):
                                return JSONResponse(
                                    {
                                        "error": "invalid_scope",
                                        "error_description": "Refresh cannot change the consented OAuth scope.",
                                    },
                                    status_code=400,
                                )
                            result = self.new_tokens(row["grant_id"])
                            # Persistent linking clients may replace the whole saved
                            # response. Echo the validated alias; never rotate it or
                            # extend the grant's deadline during a refresh.
                            result["refresh_token"] = form["refresh_token"]
                    else:
                        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
                    return JSONResponse(
                        result, headers={"Cache-Control": "no-store", "Pragma": "no-cache"}
                    )

                response = await self.store.run(exchange_form)
            except DevError as exc:
                response = JSONResponse(
                    {
                        "error": "invalid_grant"
                        if exc.code == "INVALID_TOKEN"
                        else "invalid_request",
                        "error_description": exc.message,
                    },
                    status_code=400 if exc.code == "INVALID_TOKEN" else exc.status,
                )

            except Exception:
                # No exception text, request body, credentials or identifiers.
                LOGGER.info("oauth.token flow=%s outcome=exchange_exception", flow)
                raise
            # Emit success only after the database worker commits the transaction.
            outcome = (
                ("legacy_refreshed" if flow == "refresh_token" else "issued")
                if response.status_code == 200
                else json.loads(response.body)["error"]
            )
            LOGGER.info(
                "oauth.token flow=%s status=%s outcome=%s", flow, response.status_code, outcome
            )
            return response

        @router.post("/oauth/revoke")
        async def revoke(request: Request):
            await self.store.run(self.throttle, request)
            form = await self.form(request)

            def finish():
                # DCR supports only public clients. The bearer token identifies its
                # OAuth grant when the client omits its optional revocation client_id.
                client_id = form.get("client_id")
                with self.store.lock, self.store.db:
                    row = self.store.db.execute(
                        """SELECT t.grant_id,g.client_id FROM tokens t
                           JOIN grants g ON g.id=t.grant_id
                           JOIN oauth_clients c ON c.id=g.client_id
                           WHERE t.hash=? AND g.revoked=0""",
                        (digest(form.get("token", "")),),
                    ).fetchone()
                    if not row or (client_id is not None and row["client_id"] != client_id):
                        return JSONResponse({})
                    self.store.db.execute(
                        "UPDATE grants SET revoked=1 WHERE id=?", (row["grant_id"],)
                    )
                self.store.audit(
                    "oauth:" + row["client_id"],
                    "oauth.revoke",
                    row["grant_id"],
                    target_kind="grant",
                )
                return JSONResponse({})

            return await self.store.run(finish)
