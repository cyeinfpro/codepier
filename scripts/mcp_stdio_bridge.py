"""Private stdio -> authenticated HTTP MCP bridge with bounded transport retries.

One input call gets one stable key across all HTTP attempts. stdout contains only
JSON-RPC; credentials are read from a private local file and never logged.
"""

from __future__ import annotations

import copy
import json
import math
import os
import random
import re
import stat
import sys
import time
import uuid
from pathlib import Path

import httpx

from shared.util import normalize_url, valid_json_value
from shared.contracts import TOOLS
from shared.mcp_protocol import PREFIX, is_modern, request_headers
from shared.unified_contracts import (
    ACTIONS as UNIFIED_ACTIONS,
    DEFAULT_WAIT_SECONDS,
    MAX_WAIT_SECONDS,
    NO_WAIT_ACTIONS,
)

MAX_LINE = 6 * 1024 * 1024
VERSIONS = {"2025-03-26", "2025-06-18", "2025-11-25"}
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
REPEATABLE_RPC = frozenset(
    {
        "initialize",
        "ping",
        "server/discover",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "resources/read",
        "prompts/list",
        "prompts/get",
        "tasks/get",
        "notifications/initialized",
    }
)
READ_ONLY_TOOLS = frozenset({"read", "fs_read", "fs_read_many", "project_knowledge_query"})
TASK_EXTENSION = "io.modelcontextprotocol/tasks"


class UnconfirmedRequest(ValueError):
    """The attempt may have committed and we cannot safely retry it."""


# Derive capabilities from the same registry as Hub validation and MCP schemas.
# Some Hub-local tools mutate progress, so local does NOT imply keyless/read-only.
IDEMPOTENT_TOOLS = {
    name for name, tool in TOOLS.items() if "idempotency_key" in tool.model.model_fields
}
# Unified ``act`` actions whose every legacy route accepts a stable key. Pure
# reads (lsp) and cancellation keep the caller's arguments unchanged.
UNIFIED_KEYED_ACTS = frozenset(
    action
    for action, views in UNIFIED_ACTIONS["act"].items()
    if not action.startswith("collab.")
    and action not in {"cancel", "lsp"}
    and all(
        legacy in TOOLS and "idempotency_key" in TOOLS[legacy].model.model_fields
        for legacy, _ in views.values()
    )
)


def token_from_file(path: Path) -> str:
    if path.is_symlink():
        raise ValueError("Token file must not be a symlink")
    # Inspect and read the same descriptor. A path replacement between stat and
    # read must not bypass permission/type checks or make us block on a FIFO.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 2048:
            raise ValueError("Token file must be a small regular file")
        if os.name != "nt" and info.st_mode & 0o077:
            raise ValueError("Token file permissions must be 0600 (chmod 600 token.txt)")
        raw = os.read(descriptor, 2049)
        if len(raw) > 2048:
            raise ValueError("Token file must be a small regular file")
        value = raw.decode("utf-8").strip()
    finally:
        os.close(descriptor)
    if re.fullmatch(r"rd_[A-Za-z0-9_-]{32,497}", value) is None:
        raise ValueError("Expected a scoped personal access token from the panel")
    return value


def reject_constant(value):
    raise ValueError("Non-finite values are not JSON")


def valid_id(value):
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def emit_error(id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    print(json.dumps({"jsonrpc": "2.0", "id": id, "error": error}, ensure_ascii=True), flush=True)


def validate_response(payload, request):
    """Reject corrupt envelopes before they can strand an RPC or poison a session."""
    if (
        not isinstance(payload, dict)
        or not valid_json_value(payload)
        or payload.get("jsonrpc") != "2.0"
        or "id" not in payload
        or type(payload["id"]) is not type(request.get("id"))
        or payload["id"] != request.get("id")
        or ("result" in payload) == ("error" in payload)
    ):
        raise ValueError("Invalid/corrupted MCP response")
    if "error" in payload:
        error = payload["error"]
        if (
            not isinstance(error, dict)
            or not isinstance(error.get("code"), int)
            or isinstance(error["code"], bool)
            or not isinstance(error.get("message"), str)
        ):
            raise ValueError("Invalid MCP error response")
        return
    result = payload["result"]
    if not isinstance(result, dict):
        raise ValueError("Invalid MCP result")
    if request.get("method") == "initialize":
        version = result.get("protocolVersion")
        if not isinstance(version, str) or version not in VERSIONS:
            raise ValueError("Invalid MCP protocol version")
    if is_modern(request) and result.get("resultType") != "complete":
        metadata = request["params"].get("_meta", {})
        caps = metadata.get(PREFIX + "clientCapabilities", {})
        extensions = caps.get("extensions", {}) if isinstance(caps, dict) else {}
        if (
            request.get("method") != "tools/call"
            or not isinstance(extensions, dict)
            or TASK_EXTENSION not in extensions
            or result.get("resultType") != "task"
            or not isinstance(result.get("taskId"), str)
            or re.fullmatch(r"[a-f0-9]{32}", result["taskId"]) is None
        ):
            raise ValueError("Invalid modern MCP result type")
    if request.get("method") == "server/discover":
        versions = result.get("supportedVersions")
        if (
            not isinstance(versions, list)
            or not all(isinstance(v, str) for v in versions)
            or not isinstance(result.get("capabilities"), dict)
        ):
            raise ValueError("Invalid MCP discovery response")
    if request.get("method") == "tools/list":
        catalog = result.get("tools")
        if not isinstance(catalog, list) or any(
            not isinstance(tool, dict) or not isinstance(tool.get("_meta", {}), dict)
            for tool in catalog
        ):
            raise ValueError("Invalid MCP tool catalog")


def prepare_request(request):
    prepared = copy.deepcopy(request)
    params = prepared.get("params", {})
    if (
        prepared.get("method") == "tools/call"
        and isinstance(params, dict)
        and isinstance(params.get("name"), str)
        and (
            params["name"] in IDEMPOTENT_TOOLS
            or params["name"] == "act"
            and isinstance(params.get("arguments"), dict)
            and params["arguments"].get("action") in UNIFIED_KEYED_ACTS
        )
    ):
        args = params.setdefault("arguments", {})
        if (
            params["name"] == "process"
            and isinstance(args, dict)
            and args.get("operation", "list") not in {"search_start", "search_cancel", "validate"}
            or params["name"] == "workspace"
            and isinstance(args, dict)
            and args.get("operation", "list") in {"list", "help"}
        ):
            return prepared
        if isinstance(args, dict) and (
            args.get("idempotency_key") is None or args.get("idempotency_key") == ""
        ):
            args["idempotency_key"] = "bridge-" + uuid.uuid4().hex
    return prepared


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def expected_wait(name, arguments, profile):
    """Mirror the Hub's wait budget so transport timeouts never undercut it."""
    if not isinstance(arguments, dict):
        return 0
    if profile == "unified" and name in {"query", "act"}:
        requested = arguments.get("wait")
        if requested is None:
            action = arguments.get("action")
            if (
                not isinstance(action, str)
                or action in NO_WAIT_ACTIONS
                or action.startswith("collab.")
            ):
                return 0
            requested = DEFAULT_WAIT_SECONDS
    else:
        requested = arguments.get("wait", arguments.get("wait_seconds", 0))
    return min(MAX_WAIT_SECONDS, max(0, requested)) if _number(requested) else 0


def recovery_hint(profile, params, arguments):
    """Name a recovery call that exists in the active catalog."""
    name = params.get("name") if isinstance(params, dict) else None
    workflow_id = arguments.get("workflow_id") if isinstance(arguments, dict) else None
    if profile == "unified":
        return 'query(action="job")', None
    workflow_call = isinstance(name, str) and name.startswith("workflows_")
    if workflow_call:
        return ("workflows_get" if workflow_id else "workflows_list"), workflow_id
    return "operations_list", None


def _may_recover_retry(request):
    method = request.get("method")
    if method in REPEATABLE_RPC:
        return True
    if method != "tools/call":
        return False
    params = request.get("params", {})
    name = params.get("name")
    arguments = params.get("arguments", {})
    metadata = params.get("_meta") or {}
    options = arguments.get("options") or {}
    key = arguments.get("idempotency_key")
    if name in READ_ONLY_TOOLS and isinstance(options, dict) and not options.get("read_snapshot"):
        return True
    if isinstance(key, str) and 8 <= len(key) <= 128:
        if name == "act":
            return arguments.get("action") in UNIFIED_KEYED_ACTS
        if name in IDEMPOTENT_TOOLS:
            return True
    # CodePier's Remote Gateway binds this explicit key, not arguments from
    # arbitrary external schemas. Never invent a recovery contract for them.
    gateway_key = metadata.get("codepier/idempotencyKey") if isinstance(metadata, dict) else None
    return (
        isinstance(name, str)
        and len(name) <= 64
        and name not in TOOLS
        and re.fullmatch(r"[a-z][a-z0-9_]{0,19}__[A-Za-z0-9_.-]+", name) is not None
        and isinstance(gateway_key, str)
        and 8 <= len(gateway_key) <= 128
    )


def _stream_payload(response, request, *, deadline, clock, on_progress):
    payload = []
    size = 0
    progress_token = request.get("params", {}).get("_meta", {}).get("progressToken")
    for line in response.iter_lines():
        if clock() >= deadline:
            raise httpx.ReadTimeout("MCP response stream exceeded the request deadline")
        if line.startswith("data:"):
            data = line[5:].removeprefix(" ")
            size += len(data.encode("utf-8"))
            if size > MAX_LINE:
                raise ValueError("MCP event exceeds the response budget")
            payload.append(data)
        elif not line and payload:
            message = json.loads("\n".join(payload), parse_constant=reject_constant)
            payload.clear()
            size = 0
            if isinstance(message, dict) and message.get("method") == "notifications/progress":
                details = message.get("params")
                if (
                    on_progress is not None
                    and progress_token is not None
                    and isinstance(details, dict)
                    and details.get("progressToken") == progress_token
                    and "id" not in message
                    and message.get("jsonrpc") == "2.0"
                    and valid_json_value(message)
                ):
                    on_progress(message)
                continue
            return message
    raise ValueError("Event stream ended without the original response")


def _response_payload(response, wire, *, deadline, clock, on_progress):
    if response.status_code in (202, 204) and "id" not in wire:
        return None
    if response.status_code in {400, 404} and "id" in wire:
        try:
            response.read()
            failure = response.json(parse_constant=reject_constant)
            validate_response(failure, wire)
            if "error" in failure:
                return failure
        except (ValueError, RecursionError):
            pass
    response.raise_for_status()
    if "id" not in wire:
        return None
    if response.headers.get("content-type", "").split(";")[0].strip() == "text/event-stream":
        payload = _stream_payload(
            response, wire, deadline=deadline, clock=clock, on_progress=on_progress
        )
    else:
        response.read()
        payload = response.json(parse_constant=reject_constant)
    validate_response(payload, wire)
    return payload


def forward(
    client,
    base,
    request,
    headers,
    *,
    retry_seconds=30,
    sleep=time.sleep,
    clock=time.monotonic,
    profile="core",
    on_progress=None,
):
    """Retry only transport failures, never a tool's SHA/permission/test error.

    request must already be prepared; generating keys inside this loop would
    duplicate writes/tests after a lost response.
    """
    if profile not in {"unified", "core", "full", "coding"}:
        raise ValueError("MCP profile must be unified, core, full or coding")
    # The HTTP default catalog is unified; preserve the bridge's core default
    # and every explicitly selected legacy profile across all request attempts.
    endpoint = base + "/mcp?profile=" + profile
    params = request.get("params", {})
    arguments = params.get("arguments", {}) if isinstance(params, dict) else {}
    wait = expected_wait(
        params.get("name") if isinstance(params, dict) else None, arguments, profile
    )
    if profile == "unified" and wait > 10:
        endpoint += "&stream=1"
    attempt_timeout = max(20, wait + 5)
    deadline = clock() + (max(retry_seconds, wait + 5) if wait > 0 else retry_seconds)
    retry_uncertain = _may_recover_retry(request)
    attempt = 0
    while True:
        attempt += 1
        response = None
        wire = copy.deepcopy(request) if is_modern(request) else request
        wire_headers = dict(headers)
        if is_modern(request):
            # Fresh transport ID per HTTP attempt; the prepared tool key stays fixed.
            if "id" in wire:
                wire["id"] = "codepier-http-" + uuid.uuid4().hex
            wire_headers.update(request_headers(wire))
        try:
            left = max(0.1, deadline - clock())
            with client.stream(
                "POST",
                endpoint,
                headers=wire_headers,
                json=wire,
                timeout=httpx.Timeout(min(attempt_timeout, left), connect=min(4, left)),
            ) as response:
                payload = _response_payload(
                    response, wire, deadline=deadline, clock=clock, on_progress=on_progress
                )
                if payload is not None:
                    payload["id"] = request["id"]
                return payload
        except (httpx.TransportError, httpx.HTTPStatusError, ValueError, RecursionError) as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if status is not None and status not in RETRY_STATUSES:
                raise
            if not retry_uncertain and not isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            ):
                raise UnconfirmedRequest("Outcome unknown; this request was not replayed") from exc
            remaining = deadline - clock()
            if remaining <= 0 or attempt >= 6:
                raise
            delay = min(4, 0.5 * (2 ** (attempt - 1))) + random.uniform(0, 0.2)
            if response is not None:
                try:
                    retry_after = float(response.headers.get("retry-after", "0"))
                    if math.isfinite(retry_after):
                        delay = max(delay, min(5, retry_after))
                except ValueError:
                    pass
            print(
                f"Hub temporarily unavailable; retry {attempt}/6 with the SAME operation key.",
                file=sys.stderr,
                flush=True,
            )
            sleep(min(delay, remaining))
            if clock() >= deadline:
                raise


LOCAL_UPLOAD_TOOL = "codepier_upload_local_file"


def local_upload_roots(raw):
    """Explicit local read authorization, independent of remote project scope."""
    if not raw:
        return []
    value = json.loads(raw)
    if (
        not isinstance(value, list)
        or len(value) > 32
        or any(
            not isinstance(item, str) or not item or not Path(item).is_absolute() for item in value
        )
    ):
        raise ValueError(
            "CODEPIER_FILE_IMPORT_ROOTS must be a bounded JSON array of absolute roots"
        )
    return [Path(item) for item in value]


def local_upload_definition():
    return {
        "name": LOCAL_UPLOAD_TOOL,
        "description": "Upload a real local file through this explicitly configured CodePier bridge. Only configured local read roots are allowed. Raw bytes stay outside model context. Uses current project write permissions; no execution, extraction, overwrite or new credentials. Query the same receipt after interruption.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "source": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Absolute local regular-file path within configured allowed roots.",
                },
                "project": {"type": "string", "minLength": 1},
                "destination": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Unused project-relative destination path.",
                },
                "workspace_id": {"type": "string", "default": "", "pattern": r"^(|[a-f0-9]{32})$"},
                "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
            },
            "required": ["source", "project", "destination", "idempotency_key"],
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    }


def add_local_upload_tool(payload, roots, request):
    if not roots or request.get("params", {}).get("cursor"):
        return payload
    result = payload.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return payload
    if any(item.get("name") == LOCAL_UPLOAD_TOOL for item in result["tools"]):
        raise ValueError("Local upload tool collides with remote catalog")
    result["tools"].append(local_upload_definition())
    return payload


def handle_local_upload(client, base, request, headers, roots, retry_seconds):
    """Client-side adapter only. Never forward a local path as a native URL."""
    args = request["params"].get("arguments", {})
    required = {"source", "project", "destination", "idempotency_key"}
    allowed = required | {"workspace_id"}
    if (
        not roots
        or not isinstance(args, dict)
        or set(args) - allowed
        or required - set(args)
        or any(not isinstance(args[key], str) or not args[key] for key in required)
        or not 8 <= len(args["idempotency_key"]) <= 128
        or not isinstance(args.get("workspace_id", ""), str)
        or not re.fullmatch(r"(|[a-f0-9]{32})", args.get("workspace_id", ""))
    ):
        error = {
            "code": "LOCAL_UPLOAD_DISABLED_OR_INVALID",
            "message": "Local upload needs explicit read roots and valid source/project/destination/idempotency fields",
            "retryable": False,
        }
        result = {
            "isError": True,
            "structuredContent": {"error": error},
            "content": [{"type": "text", "text": json.dumps(error)}],
        }
    else:
        from scripts.file_import_client import upload_local_file, FileImportError

        try:
            data = upload_local_file(
                client,
                base,
                headers,
                source=Path(args["source"]),
                project=args["project"],
                destination=args["destination"],
                idempotency_key=args["idempotency_key"],
                workspace_id=args.get("workspace_id", ""),
                allowed_roots=roots,
                retry_seconds=retry_seconds,
            )
            result = {
                "isError": False,
                "structuredContent": data,
                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            }
        except FileImportError as exc:
            error = {"code": exc.code, "message": str(exc), "retryable": exc.retryable}
            for key in ("operation_id", "upload_id"):
                if getattr(exc, key, None):
                    error[key] = getattr(exc, key)
            result = {
                "isError": True,
                "structuredContent": {"error": error},
                "content": [{"type": "text", "text": json.dumps(error)}],
            }
    if is_modern(request):
        result["resultType"] = "complete"
    return {"jsonrpc": "2.0", "id": request.get("id"), "result": result}


def _emit_message(message):
    print(json.dumps(message, ensure_ascii=True), flush=True)


def main():
    for suffix in ("HUB_URL", "TOKEN_FILE", "MCP_PROFILE", "RETRY_SECONDS"):
        new, old = "CODEPIER_" + suffix, "REMOTE_DEV_" + suffix
        if new not in os.environ and old in os.environ:
            os.environ[new] = os.environ[old]
    try:
        base = normalize_url(os.environ.get("CODEPIER_HUB_URL", "http://127.0.0.1:8765"))
        profile = os.environ.get("CODEPIER_MCP_PROFILE", "core")
        if profile not in {"unified", "core", "full", "coding"}:
            raise ValueError("CODEPIER_MCP_PROFILE must be unified, core, full or coding")
        upload_roots = local_upload_roots(os.environ.get("CODEPIER_FILE_IMPORT_ROOTS", ""))
        token_file = Path(os.environ["CODEPIER_TOKEN_FILE"]).expanduser()
        token_from_file(token_file)
        retry_seconds = float(os.environ.get("CODEPIER_RETRY_SECONDS", "30"))
        if not math.isfinite(retry_seconds):
            raise ValueError("Retry duration must be finite")
        retry_seconds = max(1, min(retry_seconds, 120))
    except (KeyError, ValueError, OSError):
        print(
            "Bridge requires CODEPIER_TOKEN_FILE with a valid private PAT; check CODEPIER_HUB_URL.",
            file=sys.stderr,
        )
        return 2
    version = "2025-11-25"
    with httpx.Client(timeout=12, trust_env=False, follow_redirects=False) as client:
        while True:
            raw = sys.stdin.buffer.readline(MAX_LINE + 1)
            if not raw:
                break
            if len(raw) > MAX_LINE:
                print("MCP input line exceeds 6 MiB; stopping without forwarding.", file=sys.stderr)
                return 2
            if not raw.strip():
                continue
            try:
                request = json.loads(raw, parse_constant=reject_constant)
            except (ValueError, UnicodeError, RecursionError):
                emit_error(None, -32700, "Parse error")
                continue
            if (
                not isinstance(request, dict)
                or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
                or ("id" in request and not valid_id(request["id"]))
                or not valid_json_value(request)
            ):
                emit_error(None, -32600, "Invalid JSON-RPC request")
                continue
            params = request.get("params", {})
            if not isinstance(params, dict) or (
                request["method"] == "tools/call"
                and (
                    not isinstance(params.get("name"), str)
                    or not isinstance(params.get("arguments", {}), dict)
                )
            ):
                if "id" in request:
                    emit_error(request["id"], -32602, "Expected params and tool arguments objects")
                continue
            try:
                token = token_from_file(token_file)
            except (ValueError, OSError):
                print("Bridge token unavailable; check the private PAT file.", file=sys.stderr)
                if "id" in request:
                    emit_error(
                        request["id"],
                        -32001,
                        "Bridge token unavailable; check the private PAT file",
                        {"retryable": False, "forwarded": False},
                    )
                continue
            try:
                request = prepare_request(request)
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Authorization": "Bearer " + token,
                    "MCP-Protocol-Version": version,
                }
                if (
                    request["method"] == "tools/call"
                    and request["params"].get("name") == LOCAL_UPLOAD_TOOL
                ):
                    payload = handle_local_upload(
                        client, base, request, headers, upload_roots, retry_seconds
                    )
                else:
                    payload = forward(
                        client,
                        base,
                        request,
                        headers,
                        retry_seconds=retry_seconds,
                        profile=profile,
                        on_progress=_emit_message,
                    )
                if payload is None:
                    continue
                if request["method"] == "initialize" and "result" in payload:
                    version = payload["result"]["protocolVersion"]
                if request["method"] == "tools/list" and "result" in payload:
                    payload = add_local_upload_tool(payload, upload_roots, request)
                    for tool in payload["result"]["tools"]:
                        tool.setdefault("_meta", {}).pop("securitySchemes", None)
                        tool.pop("securitySchemes", None)
                if request["method"] == "tools/call" and isinstance(payload.get("result"), dict):
                    # A private stdio PAT is not an OAuth client; do not launch host OAuth.
                    payload["result"].get("_meta", {}).pop("mcp/www_authenticate", None)
                if "id" in request:
                    _emit_message(payload)
            except Exception as exc:
                status = (
                    exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                )
                params = request.get("params", {}) if isinstance(request, dict) else {}
                arguments = params.get("arguments", {}) if isinstance(params, dict) else {}
                key = arguments.get("idempotency_key") if isinstance(arguments, dict) else None
                recovery_tool, workflow_id = recovery_hint(profile, params, arguments)
                workflow_call = workflow_id is not None
                message = (
                    "Hub authorization rejected; renew the bridge PAT"
                    if status in (401, 403)
                    else "The upstream outcome is unknown; the bridge did not repeat this request."
                    if isinstance(exc, UnconfirmedRequest)
                    else f"Transport retries exhausted. The request may already be saved. Recover via {recovery_tool} or resend the identical arguments with the SAME idempotency_key; never start another mutation/task with a new key."
                )
                print(f"Bridge failure: {type(exc).__name__}; HTTP={status}", file=sys.stderr)
                if isinstance(request, dict) and "id" in request:
                    emit_error(
                        request["id"],
                        -32000,
                        message,
                        {
                            "retryable": not isinstance(exc, UnconfirmedRequest)
                            and (status is None or status in RETRY_STATUSES),
                            "idempotency_key": key,
                            "next": recovery_tool,
                            **(
                                {"workflow_id": workflow_id}
                                if workflow_call and workflow_id
                                else {}
                            ),
                        },
                    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
