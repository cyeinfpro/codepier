"""Gateway routing and receipts. External calls never enter Agent's dispatch queue."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
import uuid

from hub.db_worker import run_db_read
from hub.gateway.validation import Validator

from hub.gateway import catalog, policy
from hub.gateway.remote import RemotePool
from shared.config import env_bool
from shared.util import DevError, valid_json_value


RECEIPT_RETENTION = 7 * 86400
MAX_GRANT_RECEIPTS = 1000
MAX_USER_RECEIPTS = 2000
MAX_SPACE_RECEIPTS = 10000
MAX_RECEIPTS = 100000
CLEANUP_BATCH = 100


def result_value(raw, tool):
    if (
        not isinstance(raw, dict)
        or not valid_json_value(raw)
        or raw.get("resultType", "complete") != "complete"
    ):
        raise DevError(
            "GATEWAY_UNSUPPORTED_RESULT", "后端未返回完整工具结果；未自动回应批准或输入请求", 502
        )
    content = raw.get("content")
    if (
        not isinstance(content, list)
        or len(content) > 128
        or type(raw.get("isError", False)) is not bool
    ):
        raise DevError("GATEWAY_RESULT_INVALID", "后端工具结果结构无效", 502)
    safe = []
    for item in content:
        if not isinstance(item, dict):
            raise DevError("GATEWAY_RESULT_INVALID", "后端内容块无效", 502)
        if item.get("type") == "text" and isinstance(item.get("text"), str):
            safe.append({"type": "text", "text": item["text"]})
        elif item.get("type") in ("image", "audio"):
            mime = item.get("mimeType")
            data = item.get("data")
            allowed = (
                ("image/png", "image/jpeg", "image/webp")
                if item["type"] == "image"
                else ("audio/wav", "audio/mpeg", "audio/mp3", "audio/ogg")
            )
            try:
                if mime not in allowed or not isinstance(data, str) or len(data) > 1048576:
                    raise ValueError()
                base64.b64decode(data, validate=True)
            except (ValueError, TypeError) as exc:
                raise DevError("GATEWAY_RESULT_INVALID", "后端媒体格式或大小不受支持", 502) from exc
            safe.append({"type": item["type"], "mimeType": mime, "data": data})
        else:
            # Resource URIs/Apps need authenticated namespaced routing, which is
            # deliberately not advertised by this tools-only backend adapter.
            raise DevError(
                "GATEWAY_UNSUPPORTED_CONTENT",
                "后端返回需要资源代理的内容；此版本未启用该能力，未重发操作",
                502,
            )
    result = {"content": safe, "isError": raw.get("isError", False)}
    if "structuredContent" in raw:
        if not isinstance(raw["structuredContent"], dict):
            raise DevError("GATEWAY_RESULT_INVALID", "后端 structuredContent 必须是 object", 502)
        result["structuredContent"] = raw["structuredContent"]
    if len(catalog.encoded(result).encode()) > 1048576:
        raise DevError("GATEWAY_RESULT_LIMIT", "工具结果超过存储限制；操作可能已执行", 502)
    # Backend _meta, identity annotations, auth challenges and cache promises are
    # not part of the trusted Hub envelope and are never blindly forwarded.
    return result


class Gateway:
    def __init__(self, store, *, enabled=None, pool=None):
        self.store = store
        self.enabled = env_bool("CODEPIER_MCP_GATEWAY", True) if enabled is None else enabled
        self.pool = pool or RemotePool()
        self.inflight = 0
        self.discovery_inflight = 0
        self.validator = Validator()
        # Keep idempotency/cursor identities stable across offline key rotation.
        with store.transaction():
            saved = store.one("SELECT secret FROM gateway_secrets WHERE id='routing'")
            if not saved:
                original = hmac.new(
                    (store.state_directory / "master.key").read_bytes(),
                    b"codepier-gateway-v1",
                    hashlib.sha256,
                ).digest()
                store.db.execute(
                    "INSERT INTO gateway_secrets(id,secret) VALUES('routing',?)",
                    (store.encrypt(original.hex()),),
                )
                self.secret = original
            else:
                self.secret = bytes.fromhex(store.decrypt(saved["secret"]))
        store.execute(
            "UPDATE gateway_calls SET state='unknown',error_code='GATEWAY_HUB_RESTARTED',updated=? WHERE state='running'",
            (time.time(),),
        )

    def require_enabled(self):
        if not self.enabled:
            raise DevError("GATEWAY_DISABLED", "实例尚未启用 CODEPIER_MCP_GATEWAY", 403)

    async def close(self):
        try:
            await self.pool.close()
        finally:
            await self.validator.close()

    def tools(self, principal):
        if not self.enabled:
            return []
        result = [
            catalog.definition(binding["alias"], tool)
            for binding, tool in policy.visible_tools(self.store, principal)
        ]
        try:
            policy.grant_context(self.store, principal)
        except DevError:
            return result
        return result + [catalog.status_definition()]

    def list_tools(self, principal, native, cursor=None):
        return catalog.page(
            native + self.tools(principal),
            cursor,
            [principal.space_id, principal.user_id, principal.grant_id, principal.profile_id],
            self.secret,
        )

    def context(self, principal):
        groups = {}
        if self.enabled:
            for binding, tool in policy.visible_tools(self.store, principal):
                item = groups.setdefault(
                    binding["id"],
                    {"binding_id": binding["id"], "alias": binding["alias"], "tools": []},
                )
                item["tools"].append(catalog.public_name(binding["alias"], tool["name"]))
        return {
            "enabled": self.enabled,
            "bindings": list(groups.values()),
            "authorization": "role + explicit gateway consent",
            "resource_isolation": "backend account and reviewed tool; no generic project sandbox",
        }

    def resolve(self, principal, name):
        self.require_enabled()
        policy.grant_context(self.store, principal)
        for binding, tool in policy.visible_tools(self.store, principal):
            if catalog.public_name(binding["alias"], tool["name"]) == name:
                return policy.require_tool(self.store, principal, binding["id"], tool["name"])
        raise DevError("GATEWAY_TOOL_NOT_FOUND", "工具不存在或不在此凭据的授权范围", 404)

    def _signature(self, plan):
        _, binding, account, connector, tool = plan
        return (
            binding["id"],
            binding["version"],
            account["id"],
            account["version"],
            account["catalog_hash"],
            connector["id"],
            connector["version"],
            catalog.fingerprint(tool),
        )

    async def discover(self, principal, account_id, reauthenticate):
        from hub.gateway.registry import managed_account

        self.require_enabled()
        if self.discovery_inflight >= 4:
            raise DevError("GATEWAY_BUSY", "工具发现容量已满", 429)
        self.discovery_inflight += 1
        session = None
        key = None

        def prepare():
            with self.store.lock:
                fresh = reauthenticate()
                if (fresh.user_id, fresh.space_id) != (principal.user_id, principal.space_id):
                    raise DevError("GATEWAY_IDENTITY_CHANGED", "身份已变化，请重新开始", 409)
                account = managed_account(self.store, fresh, account_id)
                connector = self.store.one(
                    "SELECT * FROM gateway_connectors WHERE id=? AND space_id=?",
                    (account["connector_id"], fresh.space_id),
                )
                if not connector or not connector["enabled"] or not account["enabled"]:
                    raise DevError("GATEWAY_DISABLED", "帐户或连接已暂停", 409)
                return account, connector, self.store.decrypt(account["secret"])

        def finish(account, connector, tools):
            with self.store.transaction():
                fresh = reauthenticate()
                if (fresh.user_id, fresh.space_id) != (principal.user_id, principal.space_id):
                    raise DevError("GATEWAY_IDENTITY_CHANGED", "身份已变化，请重新开始", 409)
                current = managed_account(self.store, fresh, account_id)
                latest = self.store.one(
                    "SELECT * FROM gateway_connectors WHERE id=?", (connector["id"],)
                )
                if (
                    current["version"] != account["version"]
                    or not current["enabled"]
                    or not latest
                    or latest["version"] != connector["version"]
                    or not latest["enabled"]
                ):
                    raise DevError(
                        "GATEWAY_CONFIG_CHANGED", "发现期间帐户或连接已修改；未覆盖目录", 409
                    )
                digest = catalog.fingerprint(tools)
                self.store.db.execute(
                    "UPDATE gateway_accounts SET catalog=?,catalog_hash=? WHERE id=?",
                    (catalog.encoded(tools), digest, account_id),
                )
                self.store.audit(
                    fresh.actor,
                    "gateway.discovered",
                    account_id,
                    detail={"tool_count": len(tools)},
                    commit=False,
                )
                return {"tools": tools, "catalog_hash": digest, "published": False}

        try:
            async with asyncio.timeout(45):
                account, connector, secret = await self.store.run(prepare)
                key = (
                    "discovery",
                    principal.space_id,
                    principal.user_id,
                    account["id"],
                    account["version"],
                    connector["version"],
                )
                session = await self.pool.get(key, connector, secret)
                tools = await session.tools()
                return await self.store.run(finish, account, connector, tools)
        except TimeoutError as exc:
            raise DevError("GATEWAY_TIMEOUT", "发现工具超时；未变更已发布的目录", 504) from exc
        finally:
            self.discovery_inflight -= 1
            if session:
                await self.pool.release(key)

    def _with_receipt(self, result, identifier):
        # Metadata is often hidden from models; put the receipt in a separate
        # text block without changing the backend's structured output schema.
        content = result["content"] + [
            {
                "type": "text",
                "text": "CodePier gateway call_id: "
                + identifier
                + ". Recover with gateway_call_get; never replay an uncertain operation.",
            }
        ]
        return {
            **result,
            "content": content,
            "_meta": {
                **result.get("_meta", {}),
                "codepier/callId": identifier,
                "codepier/recovery": {
                    "name": catalog.STATUS_TOOL,
                    "arguments": {"call_id": identifier},
                },
            },
        }

    def receipt(self, principal, identifier):
        self.require_enabled()
        row = self.store.one(
            "SELECT * FROM gateway_calls WHERE id=? AND space_id=? AND user_id=? AND grant_id=?",
            (identifier, principal.space_id, principal.user_id, principal.grant_id),
        )
        if not row:
            raise DevError("GATEWAY_CALL_NOT_FOUND", "找不到此凭据的调用记录", 404)
        plan = policy.require_tool(self.store, principal, row["binding_id"], row["tool"])
        if catalog.fingerprint(plan[-1]) != row["tool_hash"]:
            raise DevError("GATEWAY_CATALOG_CHANGED", "工具定义已变化；旧结果未自动跨版本公开", 409)
        value = {k: row[k] for k in ("id", "state", "error_code", "created", "updated")}
        value["result"] = json.loads(self.store.decrypt(row["result"])) if row["result"] else None
        value["replayed"] = False
        return value

    def _settle_unsuccessful_wait(self, identifier, dispatched, code):
        with self.store.transaction():
            self.store.execute(
                """UPDATE gateway_calls SET state=?,error_code=?,updated=?
                   WHERE id=? AND state='running'""",
                ("unknown" if dispatched else "rejected", code, time.time(), identifier),
            )
            row = self.store.one("SELECT state FROM gateway_calls WHERE id=?", (identifier,))
        return row["state"] if row else None

    async def _after_call_exception(self, identifier, dispatched, exc, reauthenticate):
        # Store may finish a commit just as the awaiting request cancels.
        # Only this call's committed admission, never a cached result, is ours.
        if identifier is None:
            raise exc
        if isinstance(exc, asyncio.CancelledError):
            code = "GATEWAY_REQUEST_CANCELLED"
        elif isinstance(exc, TimeoutError):
            code = "GATEWAY_TIMEOUT"
        elif isinstance(exc, DevError):
            code = exc.code
        else:
            code = "GATEWAY_BACKEND_FAILURE"
        final = await self.store.run(self._settle_unsuccessful_wait, identifier, dispatched, code)
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            raise exc
        if final in {"completed", "tool_error"}:
            # A committed result wins over a timeout at the await boundary,
            # but only after refreshing the original caller's disclosure authority.
            receipt = await run_db_read(
                self.store, lambda: self.receipt(reauthenticate(), identifier)
            )
            if receipt["result"] is not None:
                return self._with_receipt(receipt["result"], identifier)
        message = exc.message if isinstance(exc, DevError) else "调用未得到可验证的结果；未自动重发"
        raise DevError(
            code,
            message,
            502,
            call_id=identifier,
            outcome="unknown" if dispatched else "not_sent",
        ) from exc

    async def call(self, principal, name, arguments, reauthenticate, request_key=None):
        self.require_enabled()
        if name == catalog.STATUS_TOOL:

            def recover():
                catalog.validate_arguments(catalog.status_definition(), arguments)
                value = self.receipt(reauthenticate(), arguments["call_id"])
                return {
                    "content": [{"type": "text", "text": catalog.encoded(value)}],
                    "structuredContent": value,
                }

            return await self.store.run(recover)
        if request_key is not None and (
            not isinstance(request_key, str) or not 8 <= len(request_key) <= 128
        ):
            raise DevError(
                "GATEWAY_IDEMPOTENCY_INVALID", "codepier/idempotencyKey 必须是 8–128 字符"
            )
        # Capacity belongs to the event loop, never to a worker or a stale read.
        if self.inflight >= 32:
            raise DevError("GATEWAY_BUSY", "调用容量已满；未发送操作", 429)
        self.inflight += 1
        session = None
        identifier = admitted_id = None
        dispatched = False
        key = None

        def prepare():
            with self.store.lock:
                fresh = reauthenticate()
                if (fresh.space_id, fresh.user_id, fresh.grant_id) != (
                    principal.space_id,
                    principal.user_id,
                    principal.grant_id,
                ):
                    raise DevError("GATEWAY_IDENTITY_CHANGED", "请求身份已改变", 403)
                plan = self.resolve(fresh, name)
                catalog.validate_arguments(plan[-1], arguments, schema_check=False)
                return plan, self.store.decrypt(plan[2]["secret"])

        def current():
            with self.store.lock:
                fresh = reauthenticate()
                if (fresh.space_id, fresh.user_id, fresh.grant_id) != (
                    principal.space_id,
                    principal.user_id,
                    principal.grant_id,
                ):
                    raise DevError("GATEWAY_IDENTITY_CHANGED", "请求身份已改变", 403)
                latest = policy.require_tool(self.store, fresh, binding["id"], tool["name"])
                if self._signature(latest) != signature:
                    raise DevError(
                        "GATEWAY_CONFIG_CHANGED", "连接/帐户/工具在等待期间改变；请核对原结果", 409
                    )
                return fresh

        def reserve():
            # Validation and authentication in one transaction before durable admission.
            with self.store.transaction():
                current()
                if request_hash:
                    old = self.store.one(
                        "SELECT * FROM gateway_calls WHERE space_id=? AND grant_id=? AND request_key=?",
                        (principal.space_id, principal.grant_id, request_hash),
                    )
                    if old:
                        if old["fingerprint"] != fingerprint:
                            raise DevError(
                                "GATEWAY_IDEMPOTENCY_CONFLICT",
                                "同一幂等键已用于另一请求；未重发",
                                409,
                            )
                        receipt = self.receipt(principal, old["id"])
                        if receipt["result"] is not None:
                            return old["id"], self._with_receipt(receipt["result"], old["id"])
                        if old["state"] == "rejected":
                            # This receipt proves that before_send never completed.
                            # Only this explicit same-key call may retry it, with
                            # the immutable fingerprint and current authority checked.
                            self.store.db.execute(
                                "UPDATE gateway_calls SET state='running',error_code='',updated=? WHERE id=? AND state='rejected'",
                                (time.time(), old["id"]),
                            )
                            return old["id"], None
                        raise DevError(
                            "GATEWAY_ORIGINAL_CALL",
                            "原调用仍在执行或结果未知；请读取原 call_id，未重发",
                            409,
                            call_id=old["id"],
                        )
                # Unknown/running calls retain their idempotency evidence even
                # after retention. Never turn a possibly sent request into a new one.
                for scope, scope_args in (
                    ("space_id=? AND grant_id=?", (principal.space_id, principal.grant_id)),
                    ("space_id=? AND user_id=?", (principal.space_id, principal.user_id)),
                    ("space_id=?", (principal.space_id,)),
                ):
                    self.store.db.execute(
                        "DELETE FROM gateway_calls WHERE id IN ("
                        "SELECT id FROM gateway_calls WHERE "
                        + scope
                        + " AND state IN ('completed','tool_error','rejected')"
                        " AND updated<? ORDER BY updated,id LIMIT ?)",
                        (*scope_args, time.time() - RECEIPT_RETENTION, CLEANUP_BATCH),
                    )
                quotas = (
                    (
                        "space_id=? AND grant_id=?",
                        (principal.space_id, principal.grant_id),
                        MAX_GRANT_RECEIPTS,
                        "grant",
                    ),
                    (
                        "space_id=? AND user_id=?",
                        (principal.space_id, principal.user_id),
                        MAX_USER_RECEIPTS,
                        "user",
                    ),
                    ("space_id=?", (principal.space_id,), MAX_SPACE_RECEIPTS, "space"),
                    ("1=1", (), MAX_RECEIPTS, "instance"),
                )
                for where, params, limit, scope in quotas:
                    count = self.store.one(
                        "SELECT count(*) AS n FROM (SELECT 1 FROM gateway_calls WHERE "
                        + where
                        + " LIMIT ?)",
                        (*params, limit),
                    )["n"]
                    if count >= limit:
                        raise DevError(
                            "GATEWAY_BUSY",
                            "回执配额已满；请核对已有调用，未发送操作",
                            429,
                            quota_scope=scope,
                            quota_limit=limit,
                            retry_after=60,
                            retry_after_seconds=60,
                        )
                call_id = "gwc_" + uuid.uuid4().hex
                now = time.time()
                self.store.db.execute(
                    """INSERT INTO gateway_calls(id,space_id,user_id,grant_id,binding_id,tool,tool_hash,state,created,updated,request_key,fingerprint)
                    VALUES(?,?,?,?,?,?,?,'running',?,?,?,?)""",
                    (
                        call_id,
                        principal.space_id,
                        principal.user_id,
                        principal.grant_id,
                        binding["id"],
                        tool["name"],
                        catalog.fingerprint(tool),
                        now,
                        now,
                        request_hash,
                        fingerprint,
                    ),
                )
                return call_id, None

        def admit():
            nonlocal admitted_id
            call_id, cached = reserve()
            if cached is None:
                admitted_id = call_id  # reserve() has exited its transaction.
            return call_id, cached

        async def before_send():
            nonlocal dispatched
            # Called AFTER negotiation and bounded FIFO admission, before sending.
            await run_db_read(self.store, current)
            dispatched = True

        def complete(value, ciphertext):
            with self.store.transaction():
                current()
                state = "tool_error" if value.get("isError") else "completed"
                changed = self.store.db.execute(
                    """UPDATE gateway_calls SET state=?,result=?,updated=?
                       WHERE id=? AND state='running'""",
                    (state, ciphertext, time.time(), identifier),
                )
                if changed.rowcount != 1:
                    raise DevError("GATEWAY_ORIGINAL_CALL", "调用状态已变化，请按原编号核对", 409)
                return self._with_receipt(value, identifier)

        try:
            async with asyncio.timeout(45):
                plan, secret = await run_db_read(self.store, prepare)
                principal, binding, account, connector, tool = plan
                signature = self._signature(plan)
                await self.validator.validate(tool["inputSchema"], arguments)
                request_hash = (
                    hmac.new(self.secret, request_key.encode(), hashlib.sha256).hexdigest()
                    if request_key
                    else None
                )
                fingerprint = hmac.new(
                    self.secret,
                    catalog.encoded([binding["id"], tool, arguments]).encode(),
                    hashlib.sha256,
                ).hexdigest()
                identifier, cached = await self.store.run(admit)
                if cached is not None:
                    return cached
                key = (
                    "call",
                    principal.space_id,
                    principal.user_id,
                    principal.grant_id,
                    binding["id"],
                    binding["version"],
                    account["id"],
                    account["version"],
                    account["catalog_hash"],
                    connector["id"],
                    connector["version"],
                )
                session = await self.pool.get(key, connector, secret)
                raw = await session.call(tool["name"], arguments, before_send)
                value = result_value(raw, tool)
                if not value.get("isError") and "outputSchema" in tool:
                    await self.validator.validate(
                        tool["outputSchema"],
                        value.get("structuredContent"),
                        "GATEWAY_RESULT_INVALID",
                    )
                ciphertext = await asyncio.to_thread(
                    lambda: self.store.encrypt(catalog.encoded(value))
                )
                return await self.store.run(complete, value, ciphertext)
        except BaseException as exc:
            return await self._after_call_exception(admitted_id, dispatched, exc, reauthenticate)
        finally:
            self.inflight -= 1
            if session:
                await self.pool.release(key)
