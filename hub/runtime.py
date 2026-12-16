from __future__ import annotations

import asyncio
import collections
import contextlib
import copy
import inspect
import json
import sqlite3
import time
import unicodedata
import uuid
from dataclasses import dataclass
import weakref
from contextvars import ContextVar
from hub.access_profiles import (
    effective_grant,
    refresh_profile_principal,
    current_profile,
    access_context,
)
from hub.roles import require_role, role_project_scopes
from hub import iam
from hub.principal import Principal, refresh_principal
from hub.queue_contention import baseline_admission_detail, baseline_completion_detail
from shared.config import RuntimeConfig
from shared.core_contracts import READ_BATCH_PAYLOAD_BYTES

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from hub.store import Store
from hub.computer_approvals import ComputerApprovals
from shared.computer_diagnostics import safe_detail
from hub.workflows import Workflows
from hub.diagnostics import Diagnostics
from hub import delivery_candidates
from hub.delivery_metrics import DeliveryMetrics, DeliveryTiming, monitor_loop_lag, timed_phase
from hub.device_delivery import DeviceDelivery
from hub.call_log import operation_summary
from hub.artifacts import ArtifactService
from hub.native_cli import NativeService
from shared.agent_lifecycle import DEVICE_ACTIONS, public_management
from shared.runtime_panel_contracts import PANEL_RUNTIME_TOOLS
from shared.agent_roots_contracts import PANEL_ROOTS_TOOLS
from shared.contracts import (
    TOOLS,
    PROCESS_TOOLS,
    MUTATING,
    OPERATION_WAIT_SECONDS,
    OPERATION_OUTPUT_LIMIT,
    required_scope,
)
from shared.computer_contracts import COMPUTER_TOOLS
from shared.computer_media import scrub_expired, purge_database
from shared.crypto import SecureChannel, digest, pack_channel, token, unpack_channel
from shared.util import DevError, safe_summary
from shared.filesystem_errors import safe_filesystem_error_detail, safe_review_error_detail
from shared.tool_protocol import (
    advertisement,
    catalog_digest,
    negotiate,
    require_compatible,
    validate_call_epoch,
    wire_version,
)
from shared.execution_policy import (
    DENIAL_MESSAGE,
    COMPUTER_DENIAL_MESSAGE,
    COMPUTER_DENIAL_CODE,
    InvocationInspector,
    hub_blocks_codex,
    hub_blocks_computer,
    hub_execution_policy,
    computer_denial,
    codex_computer_target,
)

ACTIVE = {"queued", "running", "reconnecting", "cancelling"}
TERMINAL = {"succeeded", "failed", "cancelled", "needs_review", "interrupted"}
PROJECT_DISCOVERY_PAGE_SIZE = 100
MAINTENANCE_SECONDS = 15
MAINTENANCE_MEDIA_BATCH = 4
MAINTENANCE_MEDIA_LIMIT = 64
PRESENCE_PERSIST_INTERVAL = 60.0

# Authoritative read-only remote tools cancellable with `read` scope by the
# owning principal; cross-principal or write/exec tools still require `execute`.
CANCELLABLE_READ_TOOLS = frozenset(
    {
        name
        for name, tool in TOOLS.items()
        if tool.scope == "read"
        and not tool.local
        and name not in MUTATING
        and name not in PROCESS_TOOLS
    }
    | {
        "read",
        "project_context",
        "open_workspace",
        "project_knowledge_query",
        "project_knowledge_refresh",
        "searches_start",
    }
)


def operation_same_principal(op: dict | None, principal: Principal | None) -> bool:
    """Strict Redline #3 check: caller must match operation space and grant/user."""
    if not op or not principal:
        return False
    if op.get("space_id") != principal.space_id:
        return False
    op_grant = op.get("grant_id")
    if principal.grant_id is not None or op_grant is not None:
        if not (principal.grant_id and op_grant and op_grant == principal.grant_id):
            return False
    op_user = op.get("owner_user_id")
    if op_user is not None:
        return bool(principal.user_id and op_user == principal.user_id)
    return bool(principal.actor and op.get("actor") == principal.actor)


_CONTROL_FRAME_TYPES = frozenset(
    {
        "ack",
        "heartbeat",
        "cancel",
        "cancel_pending",
        "going_away",
        "scheduler_config",
        "native_ack",
    }
)
_SEND_QUEUE_LIMIT = 512
_REPLY_ENQUEUE_TIMEOUT_SECONDS = 45.0


# Caller-owned synchronous wait budget (seconds) for the first dispatch round.
# ``None`` keeps the legacy HUB_CALL_WAIT_SECONDS behavior; the unified
# query/act entry point sets it so one call never waits longer than ``wait``.
call_wait_deadline: ContextVar[float | None] = ContextVar(
    "codepier_call_wait_deadline", default=None
)


class _OutboundFrame:
    __slots__ = ("body", "before_send", "future", "cancelled")

    def __init__(self, body, before_send=None, future=None):
        self.body = body
        self.before_send = before_send
        self.future = future
        self.cancelled = False


def alias_key(value: str):
    return unicodedata.normalize("NFKC", value).casefold()


def remote_execution_denial(name: str, args: dict, principal: Principal) -> tuple[str, str] | None:
    """Independent invocation/desktop floors; authentication decides exemption."""
    if principal.admin:
        return None
    if hub_blocks_codex() and (
        codex_computer_target(name, args)
        or name in {"shell_exec", "exec"}
        and InvocationInspector(env=args.get("env")).shell(args.get("command", ""))
    ):
        return "CODEX_REMOTE_DISABLED", DENIAL_MESSAGE
    if hub_blocks_computer() and computer_denial(name, args):
        return COMPUTER_DENIAL_CODE, COMPUTER_DENIAL_MESSAGE
    return None


class Connection:
    def __init__(self, socket: WebSocket, channel: SecureChannel):
        self.socket, self.channel = socket, channel
        self.lock = asyncio.Lock()
        self.last_seen = time.time()
        self._persisted_last_seen = 0.0
        self.runtime_snapshot = None
        self.journal_id = None
        self.protocol = 1
        self.cancel_pending_protocol = 0
        self.unusable = False
        self.device_secret = None
        self.native_protocol = 0
        self.native_chat_protocol = 0
        self.native_security_protocol = 0
        self.tool_protocol = None
        self.resource_semantics_protocol = 0
        self.queue_deadline_protocol = 0
        self.project_view_protocol = 0
        self.project_runtime_protocol = 0
        self.project_runtime_profiles = []
        self.agent_vps_ssh = None
        from hub.admission_policy import AdmissionWindow

        self.admission = AdmissionWindow()
        self._control_queue: asyncio.Queue[_OutboundFrame] | None = None
        self._data_queue: asyncio.Queue[_OutboundFrame] | None = None
        self._queue_event: asyncio.Event | None = None
        self._writer_task: asyncio.Task | None = None
        self._closing = False
        self._draining = False
        self.registration = None

    @staticmethod
    def _is_control_frame(body) -> bool:
        return isinstance(body, dict) and body.get("type") in _CONTROL_FRAME_TYPES

    def _socket_closed_or_stalled(self) -> bool:
        for attr in ("application_state", "client_state"):
            state = getattr(self.socket, attr, None)
            if state is not None and getattr(state, "name", None) not in {None, "CONNECTED"}:
                return True
        return False

    def _ensure_writer(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._control_queue is None:
            self._control_queue = asyncio.Queue(maxsize=_SEND_QUEUE_LIMIT)
            self._data_queue = asyncio.Queue(maxsize=_SEND_QUEUE_LIMIT)
            self._queue_event = asyncio.Event()
        if self._writer_task is None or self._writer_task.done():
            self._writer_task = loop.create_task(self._writer_loop(), name="hub-ws-writer")
        return loop

    def close(self):
        self._closing = True
        self.unusable = True
        task = self._writer_task
        self._writer_task = None
        if task is not None and not task.done():
            task.cancel()
        self._fail_pending_frames()

    def _fail_pending_frames(self):
        for queue in (self._control_queue, self._data_queue):
            if queue is None:
                continue
            while not queue.empty():
                try:
                    item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item.future is not None and not item.future.done():
                    with contextlib.suppress(RuntimeError):
                        item.future.set_exception(
                            ConnectionError("Authenticated channel is no longer usable")
                        )

    @staticmethod
    def _resolve_frame(item, value):
        if item.future is not None and not item.future.done():
            item.future.set_result(value)

    @staticmethod
    def _fail_frame(item, exc):
        if item.future is not None and not item.future.done():
            item.future.set_exception(exc)

    async def _allow_outbound_frame(self, item):
        if item.before_send is None:
            return True
        try:
            allowed = await item.before_send()
        except BaseException as exc:
            self._fail_frame(item, exc)
            return False
        if not allowed:
            self._resolve_frame(item, False)
            return False
        return True

    async def _write_one(self, item: _OutboundFrame):
        if item.body is None:
            self._resolve_frame(item, True)
            return
        if item.cancelled or (item.future is not None and item.future.done()):
            return
        if self._draining and item.body.get("type") == "call":
            self._resolve_frame(item, False)
            return
        if self.unusable or self._closing:
            self._fail_frame(item, ConnectionError("Authenticated channel is no longer usable"))
            return
        async with self.lock:
            if item.cancelled or (item.future is not None and item.future.done()):
                return
            if self.unusable or self._closing:
                self._fail_frame(item, ConnectionError("Authenticated channel is no longer usable"))
                return
            # Waiting for another writer must not retain an authorization decision.
            # A rejected guard has not packed ciphertext or advanced its sequence.
            if not await self._allow_outbound_frame(item):
                return
            # Backpressure/state check before advancing SecureChannel sequence: if the
            # socket already disconnected, fail cleanly without corrupting ciphertext state.
            if self.unusable or self._closing or self._socket_closed_or_stalled():
                self.unusable = True
                self._fail_frame(item, ConnectionError("Authenticated channel is no longer usable"))
                return
            if item.cancelled:
                return
            await self._send_outbound_frame(item)

    async def _send_outbound_frame(self, item):
        try:
            packed = await pack_channel(self.channel, item.body)
            payload_mb = len(packed) / (1024 * 1024)
            send_timeout = max(10.0, 10.0 + payload_mb * 2.0)
            await asyncio.wait_for(self.socket.send_text(packed), send_timeout)
        except BaseException as exc:
            # Verify socket state/backpressure once packed ciphertext consumed a sequence;
            # closed/unhealthy tunnels cannot safely reuse a desynced stream.
            self.unusable = True
            if not self._socket_closed_or_stalled() or isinstance(
                exc, (TimeoutError, asyncio.TimeoutError)
            ):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.socket.close(code=1011), 1)
            self._fail_frame(item, exc)
            return
        self._resolve_frame(item, True)

    async def _writer_loop(self):
        try:
            while not self._closing and not self.unusable:
                while True:
                    item = None
                    if self._control_queue is not None and not self._control_queue.empty():
                        item = self._control_queue.get_nowait()
                    elif self._data_queue is not None and not self._data_queue.empty():
                        item = self._data_queue.get_nowait()
                    if item is None:
                        break
                    await self._write_one(item)
                    if self.unusable or self._closing:
                        return
                if self._queue_event is None:
                    return
                self._queue_event.clear()
                if (self._control_queue is not None and not self._control_queue.empty()) or (
                    self._data_queue is not None and not self._data_queue.empty()
                ):
                    continue
                await self._queue_event.wait()
        except asyncio.CancelledError:
            raise
        finally:
            self._fail_pending_frames()

    def send_nowait(self, body) -> bool:
        """Non-blocking control/reply enqueue for the WebSocket receive loop."""
        if self.unusable or self._closing:
            return False
        try:
            self._ensure_writer()
        except RuntimeError:
            return False
        queue = self._control_queue if self._is_control_frame(body) else self._data_queue
        if queue is None:
            return False
        try:
            queue.put_nowait(_OutboundFrame(body))
        except asyncio.QueueFull:
            return False
        if self._queue_event is not None:
            self._queue_event.set()
        return True

    async def enqueue_reply(self, body) -> bool:
        """Admit a reply without waiting for earlier frames to finish sending."""
        if self.send_nowait(body):
            return True
        if self.unusable or self._closing:
            return False
        queue = self._control_queue if self._is_control_frame(body) else self._data_queue
        if queue is None or self._queue_event is None:
            return False
        item = _OutboundFrame(body)
        try:
            async with asyncio.timeout(_REPLY_ENQUEUE_TIMEOUT_SECONDS):
                await queue.put(item)
        except TimeoutError:
            return False
        if self.unusable or self._closing:
            # Close or writer failure can drain the queue while we wait for a
            # slot. No frame admitted after that fence may reach the channel.
            item.cancelled = True
            self._fail_pending_frames()
            return False
        self._queue_event.set()
        return True

    async def send(self, body, *, before_send=None):
        if self.unusable or self._closing:
            raise ConnectionError("Authenticated channel is no longer usable")
        loop = self._ensure_writer()
        queue = self._control_queue if self._is_control_frame(body) else self._data_queue
        assert queue is not None and self._queue_event is not None
        future = loop.create_future()
        item = _OutboundFrame(body, before_send=before_send, future=future)
        await queue.put(item)
        if self.unusable or self._closing:
            item.cancelled = True
            raise ConnectionError("Authenticated channel is no longer usable")
        self._queue_event.set()
        try:
            return await future
        except BaseException:
            item.cancelled = True
            raise

    async def send_shutdown(self, window: float) -> None:
        # Calls already being transmitted always precede this control frame.
        # Calls still queued must not follow a reconnect advisory on the wire.
        self._draining = True
        await self.send({"type": "going_away", "reconnect_window_seconds": window})

    async def flush_control(self, wait_seconds: float = 1.0) -> None:
        """Drain queued priority control frames (e.g., ACKs) before WebSocket detach."""
        if (
            self.unusable
            or self._closing
            or self._control_queue is None
            or self._writer_task is None
            or self._writer_task.done()
            or self._socket_closed_or_stalled()
        ):
            return
        future = asyncio.get_running_loop().create_future()
        try:
            self._control_queue.put_nowait(_OutboundFrame(None, future=future))
        except asyncio.QueueFull:
            return
        if self._queue_event is not None:
            self._queue_event.set()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(future, wait_seconds)


async def _flush_control(connection, wait_seconds: float = 1.0) -> None:
    """Best-effort ACK drain before a writer task is cancelled."""
    flush = getattr(connection, "flush_control", None)
    if not callable(flush):
        return
    with contextlib.suppress(Exception):
        result = flush(wait_seconds=wait_seconds)
        if inspect.isawaitable(result):
            await result


@dataclass(frozen=True)
class DeferredCall:
    """Loop-side continuation produced by synchronous, worker-owned validation."""

    action: str
    arguments: dict
    project: dict | None = None


class CoalescingQueue(asyncio.Queue):
    """Bounded subscriber queue that replaces a still-pending frame in place.

    It owns its storage through asyncio.Queue's subclass hooks
    (``_init``/``_put``/``_get``) instead of Runtime reaching into a plain
    queue's private deque, so high-frequency output updates keep one slot per
    operation.
    """

    def _init(self, maxsize):
        # The storage this subclass creates through the documented hook (the
        # same way stdlib LifoQueue/PriorityQueue do), not another object's.
        self._queue = collections.deque()

    def _put(self, item):
        self._queue.append(item)

    def _get(self):
        return self._queue.popleft()

    @staticmethod
    def _key(item):
        if not isinstance(item, dict) or item.get("type") not in {"output", "trace"}:
            return None
        return item["type"], (item.get("data") or {}).get("id")

    def replace_pending(self, key, message) -> bool:
        for index, existing in enumerate(self._queue):
            if self._key(existing) == key:
                self._queue[index] = message
                return True
        return False


class Runtime:
    def __init__(self, store: Store, *, collaboration_config=None):
        self.store = store
        # Lazily created by hub.token_dashboard; declared here so its lifecycle
        # is explicit instead of being added and deleted from outside.
        self._token_dashboard_service = None
        from hub.operation_output import OperationOutput

        self.outputs = OperationOutput(store)
        from hub.collaboration.lifecycle import install as install_collaboration

        install_collaboration(self, config=collaboration_config)
        self._loop = None
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        self.workflows = Workflows(self)
        from hub.integrations import HubIntegrations

        self.integrations = HubIntegrations(self)
        from hub.vps import VPSService

        self.vps = VPSService(self)
        self.diagnostics = Diagnostics(self)
        self.artifacts = ArtifactService(self)
        self.native = NativeService(self)
        self.connections: dict[str, Connection] = {}
        self.futures: dict[str, asyncio.Future] = {}
        # Read waiters never own/cancel execution or retain a command's result.
        self.operation_waiters: dict[str, set[asyncio.Event]] = {}
        self.watchers: set[asyncio.Queue] = set()
        self.dispatch_locks = weakref.WeakValueDictionary()
        self.delivery_locks = weakref.WeakValueDictionary()
        self._evidence_contexts: dict[str, tuple[dict, object, object, tuple[int, int]]] = {}
        self._handshake_tokens = 16.0
        self._handshake_updated = time.monotonic()
        self.stopping = False
        self.wake = asyncio.Event()
        self.worker = None
        self.wal_observer = None
        self.computer_approvals = ComputerApprovals(self)
        config = RuntimeConfig.from_env()
        self.delivery_config = config
        self.queue_seconds = config.queue_seconds
        self.wait_seconds = config.wait_seconds
        self.retry_seconds = config.retry_seconds
        self.delivery_slots = asyncio.Semaphore(config.delivery_slots)
        self.delivery_prefetch = config.delivery_prefetch
        self.delivery_metrics = DeliveryMetrics()
        self.maintenance_worker = None
        self.loop_monitor = None
        from hub.knowledge_maintenance import KnowledgeMaintenance

        self.knowledge_maintenance = KnowledgeMaintenance(self)

    async def start(self):
        self._loop = asyncio.get_running_loop()
        self.stopping = False
        # Requests and their IDs are durable; restarting the Hub is not a task failure.
        await self.store.run(
            self.store.execute,
            "UPDATE operations SET state='reconnecting',next_attempt=0,transport_error='Hub restarted; reconciling with Agent' WHERE state IN ('running','reconnecting','cancelling') AND payload IS NOT NULL",
        )
        await self.store.run(
            self.store.execute,
            "UPDATE operations SET state='needs_review',error='Legacy operation has no durable request; inspect its outcome' WHERE state IN ('queued','running','reconnecting','cancelling','unknown','interrupted') AND payload IS NULL AND result IS NULL",
        )
        self.worker = asyncio.create_task(self.delivery_loop(), name="durable-delivery")
        await self.knowledge_maintenance.start()
        self.wal_observer = asyncio.create_task(self._observe_wal(), name="observe-wal")
        # Periodic cleanup runs beside, not in front of, durable delivery.
        self.maintenance_worker = asyncio.create_task(
            self._maintenance_loop(), name="hub-maintenance"
        )
        self.loop_monitor = asyncio.create_task(
            monitor_loop_lag(self.delivery_metrics, lambda: self.stopping),
            name="delivery-loop-lag",
        )

    async def _observe_wal(self):
        while not self.stopping:
            await asyncio.sleep(300)
            if self.stopping:
                return
            try:
                await self.store.run(self.store.sample_wal_checkpoint)
            except (OSError, sqlite3.Error):
                # A later sample can recover after a transient filesystem error.
                continue

    def operation_result(self, row):
        from hub.operation_history import result

        return result(self.store, row)

    def on_loop(self, callback, *args):
        loop = self._loop or self.store._event_loop
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if loop is None or current is loop:
            callback(*args)
        elif not loop.is_closed():
            loop.call_soon_threadsafe(callback, *args)

    def wake_delivery(self):
        self.store.after_commit(lambda: self.on_loop(self.wake.set))

    def publish(self, kind: str, data=None, *, audience=None):
        self.store.after_commit(lambda: self.on_loop(self._publish, kind, data, audience))

    @staticmethod
    def _signal_owner(owner, callback, *args):
        loop = owner.get_loop() if hasattr(owner, "get_loop") else getattr(owner, "_loop", None)
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if loop is None or current is loop:
            callback(*args)
        elif not loop.is_closed():
            loop.call_soon_threadsafe(callback, *args)

    @staticmethod
    def _enqueue(q, message):
        kind = message.get("type") if isinstance(message, dict) else None
        op_id = (message.get("data") or {}).get("id") if kind in {"output", "trace"} else None
        replace = getattr(q, "replace_pending", None)
        if op_id and callable(replace) and replace((kind, op_id), message):
            return
        if q.full():
            while not q.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            # An explicit invalidation replaces lost deltas; never silently
            # leave a subscriber believing that its view is current.
            q.put_nowait({"type": "resync", "data": {}})
            return
        with contextlib.suppress(asyncio.QueueFull):
            q.put_nowait(message)

    def _operation_audience(self, row: dict | None):
        if not row or not row.get("space_id"):
            return None
        from shared.integration_contracts import INCOMING_UPLOAD_TOOLS

        tool = row.get("tool") or ""
        try:
            raw_args = row.get("args_summary")
            summary = raw_args if isinstance(raw_args, dict) else json.loads(raw_args or "{}")
        except (TypeError, ValueError):
            summary = None
        scope = required_scope(tool, summary) if tool in TOOLS else "read"
        special = bool(
            tool in PANEL_ROOTS_TOOLS
            or tool in PANEL_RUNTIME_TOOLS
            or tool in INCOMING_UPLOAD_TOOLS
            or (not row.get("project_id") and tool == "system_validate")
        )
        return {
            "fast_auth": not special,
            "space_id": row["space_id"],
            "owner_user_id": row.get("owner_user_id"),
            "visibility": row.get("visibility") or "private",
            "grant_id": row.get("grant_id"),
            "project_id": row.get("project_id"),
            "scope": scope,
            "needs_computer": bool(
                scope == "computer"
                or tool in {"browser_open", "browser_snapshot", "browser_action", "browser_close"}
            ),
        }

    @staticmethod
    def _derive_queue_stage(state: str, accepted) -> str:
        if state in TERMINAL:
            return "terminal"
        if state == "running":
            return "running"
        if state in {"reconnecting", "unknown", "cancelling"}:
            return "unknown"
        return "agent_waiting" if accepted else "hub_queue"

    def _publish_operation(
        self,
        id: str,
        state: str,
        *,
        tool: str | None = None,
        exit_code=None,
        row: dict | None = None,
    ):
        loaded = row
        if loaded is None or "space_id" not in loaded:
            loaded = self.store.one(
                "SELECT id,project_id,device_id,tool,grant_id,state,created,updated,"
                "space_id,owner_user_id,visibility,args_summary,accepted_at "
                "FROM operations WHERE id=?",
                (id,),
            )
        stage = self._derive_queue_stage(state, loaded.get("accepted_at") if loaded else None)
        payload = {"id": id, "state": state, "queue_stage": stage}
        actual_tool = tool or (loaded["tool"] if loaded else None)
        if actual_tool:
            payload["tool"] = actual_tool
        for field in ("project_id", "created", "updated"):
            if loaded and loaded.get(field) is not None:
                payload[field] = loaded[field]
        if type(exit_code) is int:
            payload["exit_code"] = exit_code
        self.publish("operation", payload, audience=self._operation_audience(loaded))

    def _publish(self, kind: str, data=None, audience=None):
        message = {"type": kind, "at": time.time(), "data": data or {}}
        if audience is not None:
            message["_audience"] = audience  # Server-only routing; stripped by SSE.
        space = audience.get("space_id") if isinstance(audience, dict) else None
        for q in list(self.watchers):
            owner = getattr(q, "_stream_owner", None)
            watcher_space = getattr(q, "_stream_space", None) or (owner[0] if owner else None)
            if space and watcher_space and watcher_space != space:
                continue
            self._signal_owner(q, self._enqueue, q, message)

    def online(self, device_id: str) -> bool:
        connection = self.connections.get(device_id)
        if not (connection and not connection.unusable and time.time() - connection.last_seen < 45):
            return False
        if getattr(self.connection_authorized, "__func__", None) is Runtime.connection_authorized:
            return bool(self.connection_authorized(device_id, connection, allow_cache=True))
        try:
            return bool(self.connection_authorized(device_id, connection, allow_cache=True))
        except TypeError:
            return bool(self.connection_authorized(device_id, connection))

    def security_epoch(self) -> int:
        return self.store.security_epoch()

    def epoch_stamp(self) -> tuple[int, int]:
        return self.store.epoch_stamp()

    @property
    def session_revision(self) -> int:
        return self.store.session_revision

    def device_last_seen(self, device_id: str, db_last_seen: float | None = None) -> float | None:
        connection = self.connections.get(device_id)
        if (
            connection is not None
            and not connection.unusable
            and getattr(connection, "last_seen", None) is not None
        ):
            return connection.last_seen
        presence = self.store.one(
            "SELECT last_seen FROM device_presence WHERE device_id=?",
            (device_id,),
        )
        if presence and presence.get("last_seen") is not None:
            return presence["last_seen"]
        return db_last_seen

    def device_runtime_snapshot(self, device_id: str, fallback_info: dict | None = None):
        connection = self.connections.get(device_id)
        if connection is not None and not connection.unusable:
            return getattr(connection, "runtime_snapshot", None)
        presence = self.store.one(
            "SELECT runtime_info FROM device_presence WHERE device_id=?",
            (device_id,),
        )
        if presence and presence.get("runtime_info"):
            try:
                parsed = json.loads(presence["runtime_info"])
                if isinstance(parsed, dict):
                    return parsed
            except (TypeError, ValueError):
                pass
        if isinstance(fallback_info, dict):
            sched = fallback_info.get("scheduler")
            if isinstance(sched, dict):
                return sched
        return None

    def _upsert_device_presence(self, device_id: str, last_seen: float, runtime_snapshot=None):
        runtime_json = (
            json.dumps(runtime_snapshot, ensure_ascii=False)
            if runtime_snapshot is not None
            else None
        )
        self.store.execute(
            "INSERT INTO device_presence(device_id,last_seen,runtime_info,updated_at) "
            "SELECT ?,?,?,? WHERE EXISTS (SELECT 1 FROM devices WHERE id=?) "
            "ON CONFLICT(device_id) DO UPDATE SET "
            "last_seen=excluded.last_seen,runtime_info=excluded.runtime_info,"
            "updated_at=excluded.updated_at WHERE excluded.last_seen >= device_presence.last_seen "
            "OR device_presence.last_seen IS NULL",
            (device_id, last_seen, runtime_json, time.time(), device_id),
            security_write=False,
        )

    def _remember_evidence_context(
        self, operation_id: str, *, payload: dict, principal, project, tool
    ):
        if tool != "read" or principal is None or not principal.grant_id or project is None:
            return
        try:
            epoch = self.store.epoch_stamp()
        except Exception:
            # Optional evidence must not change the admission outcome.
            return
        if len(self._evidence_contexts) >= 2048:
            with contextlib.suppress(StopIteration):
                self._evidence_contexts.pop(next(iter(self._evidence_contexts)))
        self._evidence_contexts[operation_id] = (
            payload,
            principal,
            project,
            epoch,
        )

    def connection_authorized(self, device_id, connection, *, allow_cache=False):
        # A reader transaction can observe an earlier SQLite snapshot even
        # while a newer process revision is visible. Its decision stays local
        # until Store finishes validating that read phase; it cannot seed or
        # depend on the mutable, process-wide connection authorization cache.
        in_read_phase = getattr(self.store, "in_read_phase", False)
        rev = getattr(self.store, "session_revision", None)
        cached = getattr(connection, "_auth_cache", None)
        if (
            allow_cache
            and not in_read_phase
            and rev is not None
            and cached is not None
            and cached[:2] == (rev, device_id)
        ):
            return cached[2]
        device = self.store.one(
            "SELECT id,enabled,secret,space_id,owner_user_id FROM devices WHERE id=?", (device_id,)
        )
        ok = bool(
            iam.device_identity_active(self.store, device)
            and (
                getattr(connection, "device_secret", None) is None
                or connection.device_secret == device["secret"]
            )
        )
        if not in_read_phase and rev is not None and self.store.session_revision == rev:
            try:
                connection._auth_cache = (rev, device_id, ok)
            except (AttributeError, TypeError):
                pass
        return ok

    def _attach_connection(self, device_id, connection):
        old = self.connections.get(device_id)
        connection.last_seen = time.time()
        self.connections[device_id] = connection
        self.delivery_metrics.connection("replaced" if old else "connected")
        return old

    def _detach_fence(self, device_id, connection):
        self.native.detach(connection)
        # Production attach/detach runs on the owning event loop. Keep this
        # identity check and removal synchronous: an old socket must never
        # remove the authenticated replacement while awaiting its cleanup.
        current = self.connections.get(device_id) is connection
        if current:
            self.connections.pop(device_id, None)
        if hasattr(connection, "close"):
            connection.close()
        else:
            connection.unusable = True
        if not current:
            return False
        self.delivery_metrics.connection("disconnected")
        return True

    def _record_disconnect(self, device_id, connection):
        self.computer_approvals.drop(connection)
        if device_id in self.connections:
            return
        last_seen = getattr(connection, "last_seen", None)
        if last_seen is not None:
            with contextlib.suppress(Exception):
                self._upsert_device_presence(
                    device_id,
                    last_seen,
                    getattr(connection, "runtime_snapshot", None),
                )
        with contextlib.suppress(Exception):
            self.store.execute(
                "UPDATE operations SET state='reconnecting',transport_error='Agent disconnected; durable recovery pending',next_attempt=0 WHERE device_id=? AND state IN ('running','cancelling')",
                (device_id,),
            )
        self.publish("device", {"id": device_id, "online": False})

    async def detach(self, device_id, connection):
        if not self._detach_fence(device_id, connection):
            return False
        await self.store.run(self._record_disconnect, device_id, connection)
        return True

    async def disconnect_device(self, device_id, reason):
        connection = self.connections.get(device_id)
        if connection:
            # Committed results already have queued ACKs; write them before the
            # writer task is cancelled so the Agent does not replay its Outbox.
            await _flush_control(connection)
            # Fence admission and late events before awaiting the close handshake.
            await self.detach(device_id, connection)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(connection.socket.close(code=4003, reason=reason), 2)

    def grant_principal(self, grant):
        scopes, projects, _ = effective_grant(self.store, grant)
        return Principal(
            "mcp:" + grant["id"] + ":" + grant["label"],
            grant["user_id"],
            scopes,
            projects,
            grant_id=grant["id"],
            profile_id=grant.get("profile_id"),
            authorization_mode=grant.get("authorization_mode", "fixed"),
            role_id=grant.get("role_id"),
            space_id=grant.get("space_id", "legacy"),
            identity_id=grant.get("identity_id"),
            user_epoch=grant.get("user_epoch", 1),
        )

    def authorize(self, principal, action, *, project_id=None, device_id=None, creation=None):
        try:
            return require_role(
                self.store,
                principal,
                action,
                project_id=project_id,
                device_id=device_id,
                creation=creation,
            )
        except DevError as exc:
            # Readers collect denial audits for the original writer after the
            # snapshot ends. Never commit a caller's mutation transaction here.
            target, detail = project_id or device_id or "", {"action": action, "code": exc.code}
            if not self.store.defer_read_denial(principal.actor, target, detail):
                with self.store.lock:
                    if not self.store.db.in_transaction:
                        self.store.audit(principal.actor, "role.denied", target, "denied", detail)
            raise

    def visible_project(self, p: dict, principal: Principal):
        return p.get("space_id", "legacy") == principal.space_id and (
            principal.admin or "*" in principal.projects or p["id"] in principal.projects
        )

    @iam.read_decision
    def project(self, value: str, principal: Principal):
        principal = refresh_profile_principal(self.store, principal)
        row = self.store.one(
            "SELECT p.*,d.name AS device_name,d.enabled AS device_enabled FROM projects p JOIN devices d ON d.id=p.device_id WHERE (p.id=? OR p.alias_key=?) AND p.space_id=?",
            (value, alias_key(value), principal.space_id),
        )
        if not row or not self.visible_project(row, principal):
            raise DevError(
                "PROJECT_NOT_FOUND", "未找到此已授权项目；请核对明确的项目别名或 ID", 404
            )
        self.authorize(principal, "read", project_id=row["id"])
        return row

    def project_public(self, p, *, online=None):
        return {
            k: p[k]
            for k in (
                "id",
                "alias",
                "device_id",
                "root",
                "description",
                "mode",
                "allow_tasks",
                "device_name",
            )
            if k in p
        } | {
            "online": self.online(p["device_id"]) if online is None else online,
            "allow_tasks": bool(p.get("allow_tasks")),
        }

    @iam.read_decision
    def _project_rows_page(self, principal, after):
        principal = refresh_profile_principal(self.store, principal)
        self.authorize(principal, "read")
        where, parameters = "p.space_id=?", [principal.space_id]
        if not principal.admin and "*" not in principal.projects:
            if not principal.projects:
                return []
            # JSON membership avoids both interpolated IDs and SQLite's bound
            # variable limit when a credential contains many project IDs.
            where += " AND p.id IN (SELECT value FROM json_each(?))"
            parameters.append(json.dumps(principal.projects))
        if after is not None:
            where += " AND (p.alias_key>? OR (p.alias_key=? AND p.id>?))"
            parameters.extend((after[0], after[0], after[1]))
        parameters.append(PROJECT_DISCOVERY_PAGE_SIZE)
        return self.store.all(
            "SELECT p.*,d.name AS device_name FROM projects p "
            "JOIN devices d ON d.id=p.device_id WHERE "
            + where
            + " ORDER BY p.alias_key,p.id LIMIT ?",
            tuple(parameters),
        )

    def iter_project_rows(self, principal):
        """Bounded, ordered candidates; callers still apply per-project roles."""
        after = None
        while True:
            rows = self._project_rows_page(principal, after)
            if not rows:
                return
            yield from rows
            if len(rows) < PROJECT_DISCOVERY_PAGE_SIZE:
                return
            after = rows[-1]["alias_key"], rows[-1]["id"]

    @iam.read_decision
    def list_projects(self, principal):
        # Legacy panel/internal consumers still receive the complete list.
        # Connection state is a request-local observation, never a grant cache.
        result, online = [], {}
        for row in self.iter_project_rows(principal):
            device_id = row["device_id"]
            if device_id not in online:
                online[device_id] = self.online(device_id)
            result.append(self.project_public(row, online=online[device_id]))
        return result

    @iam.read_decision
    def operation_row(
        self,
        id: str,
        principal: Principal,
        *,
        status_only=False,
        include_output=True,
        compact_output=False,
        compact_result=False,
    ):
        principal = refresh_profile_principal(self.store, principal)
        # These two projections are code-defined; operation IDs remain bound
        # parameters and both projections pass the same live record/IAM checks.
        columns = (
            "id,grant_id,project_id,device_id,tool,state,space_id,owner_user_id,visibility,args_summary"
            if status_only
            else "*"
        )
        if not status_only and (compact_output or compact_result):
            # Keep the public metadata shape compatible with additive Hub
            # schemas while omitting known-count output and unrequested bodies.
            fields = [field["name"] for field in self.store.all("PRAGMA table_info(operations)")]
            projection = []
            for name in fields:
                column = '"' + name.replace('"', '""') + '"'
                if name == "output" and compact_output and "terminal_output_chars" in fields:
                    projection.append(
                        "CASE WHEN terminal_output_chars IS NULL OR output LIKE 'archive:v1:%' "
                        "THEN output ELSE '' END AS output"
                    )
                elif name == "result" and compact_result:
                    projection.append("CASE WHEN result IS NULL THEN NULL ELSE 1 END AS result")
                else:
                    projection.append(column)
            columns = ",".join(projection)
        row = self.store.one(f"SELECT {columns} FROM operations WHERE id=?", (id,))
        return self._authorize_operation_row(row, principal, status_only, include_output)

    @iam.read_decision
    def authorize_loaded_operation_row(self, row: dict, principal: Principal):
        principal = refresh_profile_principal(self.store, principal)
        return self._authorize_operation_row(row, principal, True, False)

    def _authorize_operation_row(self, row, principal, status_only, include_output):
        if row is None:
            raise DevError("OPERATION_NOT_FOUND", "找不到此身份授权范围内的操作", 404)
        principal = iam.require_record(self.store, principal, row)
        if row["tool"] in PANEL_ROOTS_TOOLS:
            from hub.agent_roots import authorize

            principal, _ = authorize(self, principal, row["device_id"])
        if row["tool"] in PANEL_RUNTIME_TOOLS:
            from hub.runtime_panel import authorize

            principal = authorize(
                self, principal, {"id": row["project_id"], "device_id": row["device_id"]}
            )
        try:
            summary = json.loads(row["args_summary"])
        except (TypeError, ValueError):
            summary = None
        scope = required_scope(row["tool"], summary) if row["tool"] in TOOLS else "read"
        if row["project_id"]:
            self.authorize(principal, scope, project_id=row["project_id"])
        from shared.integration_contracts import INCOMING_UPLOAD_TOOLS

        if row["tool"] in INCOMING_UPLOAD_TOOLS:
            service = getattr(self, "incoming_files", None)
            if service is None:
                raise DevError("FILE_IMPORT_GATEWAY_REQUIRED", "上传回执绑定不可用", 403)
            service.authorize_operation(row, principal)
        if not row["project_id"] and row["tool"] == "system_validate":
            self.authorize(principal, "projects.create", device_id=row["device_id"])
        if (
            scope == "computer"
            or row["tool"]
            in {"browser_open", "browser_snapshot", "browser_action", "browser_close"}
        ) and "computer" not in principal.scopes:
            raise DevError("INSUFFICIENT_SCOPE", "读取桌面操作结果仍需 computer 权限", 403)
        if not status_only and include_output:
            row["output"], _ = self.outputs.read(row)
        return row

    def _visible_operations(self, identifiers, principal, device_id, *, anonymous=None):
        visible, restricted = [], False
        ids = [
            v.get("operation_id") if isinstance(v, dict) else v
            for v in (identifiers[:64] if isinstance(identifiers, list) else [])
        ]
        ids = [key for key in ids if isinstance(key, str) and 1 <= len(key) <= 100]
        if not ids:
            return visible, restricted
        placeholders = ",".join("?" for _ in ids)
        rows = self.store.all(
            "SELECT id,actor,grant_id,project_id,device_id,tool,state,space_id,owner_user_id,"
            "visibility,args_summary,created,updated,"
            "(SELECT at FROM operation_events WHERE operation_id=operations.id "
            "AND stage='executing' ORDER BY id DESC LIMIT 1) AS started "
            f"FROM operations WHERE device_id=? AND id IN ({placeholders})",
            (device_id, *ids),
        )
        indexed = {row["id"]: row for row in rows}
        for identifier in ids:
            current = None
            candidate = indexed.get(identifier)
            try:
                current = refresh_profile_principal(self.store, principal)
                row = self._authorize_operation_row(candidate, current, True, False)
                from hub.call_log import argument_summary
                from shared.audit_redaction import display_value

                summary, _, _ = display_value(
                    json.loads(row.get("args_summary") or "{}"), text_limit=300, budget=2000
                )
                if not isinstance(summary, dict):
                    summary = {}
                visible.append(
                    {
                        "operation_id": identifier,
                        "tool": row["tool"],
                        "state": row["state"],
                        "elapsed_s": round(
                            max(
                                0,
                                (
                                    time.time()
                                    if row["state"] in ACTIVE | {"unknown"}
                                    else row["updated"]
                                )
                                - (
                                    row["started"] if row["started"] is not None else row["created"]
                                ),
                            ),
                            1,
                        ),
                        "summary": argument_summary(summary)[:300],
                    }
                )
            except (DevError, ValueError, TypeError):
                restricted = True
                if anonymous is not None and current and candidate:
                    anonymous.append(self._anonymous_blocker(candidate, current))
        return visible, restricted

    @staticmethod
    def _anonymous_blocker(row, principal):
        same_space = row["space_id"] == principal.space_id
        tool = row["tool"] if same_space else ""
        if tool.startswith("worktrees_"):
            kind = "worktree"
        elif tool in {"exec", "shell_exec", "ssh_exec", "tasks_run", "validation_run"}:
            kind = "command"
        elif tool in MUTATING:
            kind = "write"
        else:
            kind = "operation"
        started = row["started"] if same_space else None
        return {
            "kind": kind,
            "same_identity": same_space and row["actor"] == principal.actor,
            "held_ms": max(0, round((time.time() - started) * 1000)) if started else None,
            "can_cancel": False,
        }

    def _project_visible_blocker_map(self, identifiers, principal, *, now: float):
        clean_ids = list(
            dict.fromkeys(
                key for key in identifiers if isinstance(key, str) and 1 <= len(key) <= 100
            )
        )
        if not clean_ids:
            return {}
        loaded = {}
        for offset in range(0, len(clean_ids), 400):
            batch = clean_ids[offset : offset + 400]
            marks = ",".join("?" for _ in batch)
            for item in self.store.all(
                "SELECT id,actor,grant_id,project_id,device_id,tool,state,space_id,owner_user_id,"
                "visibility,args_summary,created,updated,"
                "(SELECT at FROM operation_events WHERE operation_id=operations.id "
                "AND stage='executing' ORDER BY id DESC LIMIT 1) AS started "
                f"FROM operations WHERE id IN ({marks})",
                tuple(batch),
            ):
                loaded[item["id"]] = item
        current = refresh_profile_principal(self.store, principal)
        from hub.call_log import argument_summary
        from shared.audit_redaction import display_value

        resolved = {}
        for identifier, candidate in loaded.items():
            try:
                auth_row = self._authorize_operation_row(candidate, current, True, False)
                summary, _, _ = display_value(
                    json.loads(auth_row.get("args_summary") or "{}"), text_limit=300, budget=2000
                )
                if not isinstance(summary, dict):
                    summary = {}
                end_ts = now if auth_row["state"] in ACTIVE | {"unknown"} else auth_row["updated"]
                start_ts = (
                    auth_row["started"] if auth_row["started"] is not None else auth_row["created"]
                )
                resolved[identifier] = (
                    True,
                    candidate["device_id"],
                    {
                        "operation_id": identifier,
                        "tool": auth_row["tool"],
                        "state": auth_row["state"],
                        "elapsed_s": round(max(0, end_ts - start_ts), 1),
                        "summary": argument_summary(summary)[:300],
                    },
                )
            except (DevError, ValueError, TypeError):
                resolved[identifier] = (
                    False,
                    candidate["device_id"],
                    self._anonymous_blocker(candidate, current),
                )
        return resolved

    def _annotate_single_row(self, row, latest, blocker_map, principal, now: float):
        if row["state"] not in ACTIVE | {"unknown"}:
            return {"queue_stage": "terminal"}
        stage_summary = (
            {
                "stage": latest["stage"],
                "stage_age_ms": max(0, round((now - latest["at"]) * 1000)),
            }
            if latest
            else {}
        )
        if row["state"] in {"reconnecting", "unknown", "cancelling"}:
            return {
                **stage_summary,
                "queue_stage": "unknown",
                "last_observed_stage": latest["stage"] if latest else None,
                "last_observed_at": latest["at"] if latest else None,
            }
        if row["state"] == "running":
            return {"queue_stage": "running", "stage": "running", **stage_summary}
        if latest and latest["stage"] in {"waiting_resource", "waiting_project", "waiting_worker"}:
            detail = latest["_parsed_detail"]
            from shared.scheduler_config import safe_queue_detail

            safe = safe_queue_detail(detail)
            blockers, anonymous, restricted = [], [], False
            raw_ids = detail.get("blocked_by", [])
            ids = [
                v.get("operation_id") if isinstance(v, dict) else v
                for v in (raw_ids[:64] if isinstance(raw_ids, list) else [])
            ]
            for key in (k for k in ids if isinstance(k, str) and 1 <= len(k) <= 100):
                entry = blocker_map.get(key)
                if not entry or entry[1] != row["device_id"]:
                    restricted = True
                elif entry[0]:
                    blockers.append(entry[2])
                else:
                    restricted = True
                    anonymous.append(entry[2])
            queue_age_ms = safe.get("queue_age_ms", 0) + max(0, round((now - latest["at"]) * 1000))
            waiting = {
                "reason": safe.get("queue_reason", latest["stage"]),
                "lane": safe.get("lane"),
                "queue_age_ms": queue_age_ms,
                "blocked_by": blockers,
            }
            if restricted:
                waiting["blocker_visibility"] = "restricted_or_unavailable"
            return {
                "queue_stage": "agent_waiting",
                "waiting": waiting,
                **stage_summary,
                "queue_reason": waiting["reason"],
                "blocked_count": safe.get("blocked_count", len(blockers) + len(anonymous)),
                **({"restricted_blockers": anonymous} if anonymous else {}),
            }
        accepted = row.get("accepted_at")
        if "accepted_at" not in row:
            current = self.store.one("SELECT accepted_at FROM operations WHERE id=?", (row["id"],))
            accepted = current["accepted_at"] if current else None
        age_ms = max(0, round((now - (accepted or row.get("created") or now)) * 1000))
        return {
            "queue_stage": "agent_waiting" if accepted else "hub_queue",
            "stage": "accepted" if accepted else "hub_queue",
            "queue_reason": "agent_pending" if accepted else "hub_delivery",
            "stage_age_ms": age_ms,
            "waiting": {
                "reason": "agent_pending" if accepted else "hub_delivery",
                "lane": None,
                "queue_age_ms": age_ms,
                "blocked_by": [],
            },
        }

    @iam.read_decision
    def batch_queue_annotations(self, rows, principal, *, now: float | None = None):
        observed = time.time() if now is None else now
        active_ids = [
            row["id"]
            for row in rows
            if row.get("state") in ACTIVE | {"unknown"} and isinstance(row.get("id"), str)
        ]
        latest_by_id = {}
        for offset in range(0, len(active_ids), 400):
            batch = active_ids[offset : offset + 400]
            marks = ",".join("?" for _ in batch)
            for event in self.store.all(
                "SELECT e.operation_id,e.stage,e.at,e.detail FROM operation_events e "
                "JOIN (SELECT operation_id,MAX(seq) AS max_seq FROM operation_events "
                f"WHERE source='agent' AND operation_id IN ({marks}) GROUP BY operation_id) latest "
                "ON e.operation_id=latest.operation_id AND e.seq=latest.max_seq "
                "WHERE e.source='agent'",
                tuple(batch),
            ):
                try:
                    parsed = json.loads(event["detail"])
                    event["_parsed_detail"] = parsed if isinstance(parsed, dict) else {}
                except (ValueError, TypeError):
                    event["_parsed_detail"] = {}
                latest_by_id[event["operation_id"]] = event
        blocker_ids = []
        for row in rows:
            latest = latest_by_id.get(row.get("id"))
            if (
                row.get("state") == "queued"
                and latest
                and latest["stage"] in {"waiting_resource", "waiting_project", "waiting_worker"}
            ):
                raw = latest["_parsed_detail"].get("blocked_by", [])
                if isinstance(raw, list):
                    blocker_ids.extend(
                        v.get("operation_id") if isinstance(v, dict) else v for v in raw[:64]
                    )
        blocker_map = self._project_visible_blocker_map(blocker_ids, principal, now=observed)
        return {
            row["id"]: self._annotate_single_row(
                row, latest_by_id.get(row["id"]), blocker_map, principal, observed
            )
            for row in rows
        }

    @iam.read_decision
    def queue_annotations(self, row, principal):
        """Skinny authorized-row annotation shared by receipts and panel lists."""
        return self.batch_queue_annotations([row], principal)[row["id"]]

    def _filter_concurrency(self, result, principal, device_id):
        """Never disclose Agent-supplied operation IDs without current IAM."""
        result = copy.deepcopy(result)

        def clean(data):
            if not isinstance(data, dict):
                return
            concurrency = data.get("concurrency")
            if isinstance(concurrency, dict):
                writers, hidden = self._visible_operations(
                    concurrency.get("overlapping_writers", []), principal, device_id
                )
                data["concurrency"] = {"mode": "live", "overlapping_writers": writers}
                if hidden:
                    data["concurrency"]["writer_visibility"] = "restricted_or_unavailable"
            # Only defined result containers, not source content or arbitrary JSON.
            for key in ("files", "results"):
                if isinstance(data.get(key), list):
                    for item in data[key][:64]:
                        clean(item)

        clean(result)
        if isinstance(result, dict):
            clean(result.get("data"))
            error = result.get("error")
            if isinstance(error, dict) and "blocked_by" in error:
                blocks, hidden = self._visible_operations(error["blocked_by"], principal, device_id)
                error["blocked_by"] = blocks
                if hidden:
                    error["blocker_visibility"] = "restricted_or_unavailable"
        return result

    async def _wait_for_operation_signal(self, operation_id, event, cancel_event, remaining):
        wait_task = asyncio.create_task(event.wait())
        watch: set[asyncio.Future] = {wait_task}
        future = self.futures.get(operation_id)
        if future is not None and not future.done():
            # asyncio.wait does not cancel its inputs on timeout or upon
            # observer cancellation. No dangling shield wrapper is needed.
            watch.add(future)
        cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
        if cancel_task is not None:
            watch.add(cancel_task)
        try:
            done, _ = await asyncio.wait(
                watch, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (wait_task, cancel_task):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        return bool(done) and (cancel_task is None or cancel_task not in done)

    async def wait_for_operation(
        self,
        operation_id: str,
        wait_seconds: float,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> dict | None:
        event = asyncio.Event()
        waiters = self.operation_waiters.setdefault(operation_id, set())
        waiters.add(event)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(wait_seconds))
        query = (
            "SELECT id,device_id,project_id,actor,grant_id,tool,state,updated,result,error,"
            "output,cancel_requested,accepted_at,deadline,args_summary,space_id,owner_user_id,"
            "visibility,created FROM operations WHERE id=?"
        )
        try:
            while True:
                event.clear()
                row = await self.store.run_hint_read(self.store.one, query, (operation_id,))
                if row is None or row["state"] not in ACTIVE | {"unknown"}:
                    return row
                if self.stopping or (cancel_event is not None and cancel_event.is_set()):
                    return None
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return None
                if not await self._wait_for_operation_signal(
                    operation_id, event, cancel_event, remaining
                ):
                    return None
        finally:
            waiters.discard(event)
            if not waiters:
                self.operation_waiters.pop(operation_id, None)

    async def wait_operation(
        self,
        id: str,
        principal: Principal,
        seconds: float | int,
        *,
        cancel_event: asyncio.Event | None = None,
    ):
        event = asyncio.Event()
        waiters = self.operation_waiters.setdefault(id, set())
        waiters.add(event)
        try:
            # Register before checking the durable state so completion cannot
            # fall between the check and subscription. Reauthorize on return.
            row = await self.store.run_read(self.operation_row, id, principal, status_only=True)
            wait_seconds = max(0.0, float(seconds))
            if (
                wait_seconds > 0
                and not self.stopping
                and row["state"] in ACTIVE | {"unknown"}
                and not (cancel_event is not None and cancel_event.is_set())
            ):
                if cancel_event is None:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(event.wait(), wait_seconds)
                else:
                    wait_task = asyncio.create_task(event.wait())
                    cancel_task = asyncio.create_task(cancel_event.wait())
                    try:
                        await asyncio.wait(
                            {wait_task, cancel_task},
                            timeout=wait_seconds,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        for task in (wait_task, cancel_task):
                            if not task.done():
                                task.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await task
        finally:
            waiters.discard(event)
            if not waiters:
                self.operation_waiters.pop(id, None)

    async def wait_operations(self, ids, principal, seconds):
        """Wait for any authorized terminal state, not for every operation.

        Register before querying and re-read after every wake. Output events
        alone do not finish a batch wait. No task, result or IAM memo is retained.
        """
        ids = list(dict.fromkeys(ids))
        event = asyncio.Event()
        for identifier in ids:
            self.operation_waiters.setdefault(identifier, set()).add(event)
        deadline = asyncio.get_running_loop().time() + max(0, seconds)
        try:
            while True:
                event.clear()

                def states():
                    rows = []
                    for identifier in ids:
                        try:
                            rows.append(self.operation_row(identifier, principal, status_only=True))
                        except DevError:
                            # The real per-ID endpoint returns its current error.
                            # Hidden operations never influence the wake decision.
                            pass
                    return rows

                rows = await self.store.run_read(states)
                if not rows or any(row["state"] not in ACTIVE | {"unknown"} for row in rows):
                    return
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0 or self.stopping:
                    return
                try:
                    await asyncio.wait_for(event.wait(), remaining)
                except asyncio.TimeoutError:
                    return
        finally:
            for identifier in ids:
                waiters = self.operation_waiters.get(identifier)
                if waiters is not None:
                    waiters.discard(event)
                    if not waiters:
                        self.operation_waiters.pop(identifier, None)

    def notify_operation(self, id: str):
        self.store.after_commit(lambda: self.on_loop(self._notify_operation, id))

    def _notify_operation(self, id: str):
        for event in self.operation_waiters.get(id, ()):
            self._signal_owner(event, event.set)

    @staticmethod
    def operation_next_call(id: str, *, pending: bool, after_output_seq=None, fetch_result=False):
        if not pending and not fetch_result:
            return None
        args = {
            "operation_id": id,
            "include_output": True,
            "include_result": True,
            "output_limit": OPERATION_OUTPUT_LIMIT,
        }
        if pending:
            args["wait_seconds"] = OPERATION_WAIT_SECONDS
            if after_output_seq is not None:
                args["after_output_seq"] = after_output_seq
        return {"name": "operations_wait" if pending else "operations_get", "arguments": args}

    @iam.read_decision
    def _render_operation_output(
        self,
        id,
        row,
        result,
        data,
        *,
        pending,
        include_result,
        include_output,
        limit,
        offset,
        unchanged,
    ):
        output, output_chars = self.outputs.read(
            row, limit=limit, include_body=include_output, offset=offset
        )
        if offset is not None and offset > output_chars:
            raise DevError("INVALID_ARGUMENTS", "output_offset exceeds the saved output length")
        result["output_chars"] = output_chars
        if include_output:
            from shared.output_fidelity import output_page, output_next

            start = output_chars - len(output) if offset is None else offset
            evidence = data if include_result else (self.operation_result(row) or {}).get("data")
            upstream = output_chars >= 131072 or bool(
                isinstance(evidence, dict) and evidence.get("output_truncated")
            )
            if isinstance(evidence, dict):
                for key in ("output_total_bytes", "output_total_sha256"):
                    if key in evidence:
                        result[key] = evidence[key]
            output_page(result, output, output_chars, start=start, upstream=upstream)
            output_next(result, operation_id=id, pending=pending)
            if isinstance(data, dict) and "output" in data:
                # Both receipt slots describe the same durable tail window.
                output_page(data, output, output_chars, start=start, upstream=upstream)
                output_next(data, operation_id=id, pending=pending)
        else:
            result.pop("output", None)
            result["output_omitted"] = True
            result["output_unchanged"] = unchanged
            if isinstance(data, dict) and "output" in data:
                data.pop("output")
                data["output_omitted"] = True

    def operation(self, id: str, principal: Principal, view: dict | None = None):
        options = view or {}
        include_result = options.get("include_result", True)
        include_output = options.get("include_output", True)
        row = self.operation_row(
            id,
            principal,
            include_output=False,
            compact_output=not include_output,
            compact_result=not include_result and not include_output,
        )
        result = dict(row)
        result.pop("terminal_output_chars", None)
        unchanged = (
            options.get("after_output_seq") is not None
            and options["after_output_seq"] == row["output_seq"]
        )
        include_output = include_output and not unchanged
        limit = options.get("output_limit", 131072)
        offset = options.get("output_offset")
        pending = row["state"] in ACTIVE or row["state"] == "unknown"
        if offset is not None and (
            pending
            or not include_output
            or limit <= 0
            or options.get("after_output_seq") is not None
        ):
            raise DevError(
                "INVALID_ARGUMENTS",
                "output_offset requires terminal output; use after_output_seq while running",
            )
        data = None
        result["args_summary"] = json.loads(row["args_summary"]) if row["args_summary"] else None
        if include_result:
            result["result"] = self._filter_concurrency(
                self.operation_result(row), principal, row["device_id"]
            )
            if isinstance(result["result"], dict):
                result["result"].pop("trace", None)
                if row["tool"] in COMPUTER_TOOLS or row["tool"] in {
                    "browser_open",
                    "browser_snapshot",
                    "browser_action",
                    "browser_close",
                }:
                    scrub_expired(result["result"])
            # Current MCP context reuse is distinct from the authorized panel's
            # immutable historical audit. operation_row above still enforces IAM.
            if (
                principal.grant_id
                and row["tool"] == "open_workspace"
                and (result["result"] or {}).get("ok")
            ):
                from hub.project_views import validate_context

                validate_context(
                    self,
                    result["args_summary"],
                    result["result"].get("data") or {},
                    principal,
                    operation=id,
                )
            if (
                principal.grant_id
                and row["tool"] == "readiness_get"
                and (result["args_summary"] or {}).get("operation_kind")
                and (result["result"] or {}).get("ok")
            ):
                from hub.project_views import enrich_readiness

                result["result"]["data"] = enrich_readiness(
                    self, result["args_summary"], result["result"].get("data") or {}, principal
                )
            data = (result["result"] or {}).get("data")
        else:
            result.pop("result", None)
            result["result_omitted"] = True
        self._render_operation_output(
            id,
            row,
            result,
            data,
            pending=pending,
            include_result=include_result,
            include_output=include_output,
            limit=limit,
            offset=offset,
            unchanged=unchanged,
        )
        for key in ("fingerprint", "idem", "payload", "journal_id"):
            result.pop(key, None)
        result.update(self.queue_annotations(row, principal))
        result["operation_id"] = id
        result["pending"] = row["state"] in ACTIVE or row["state"] == "unknown"
        result["next"] = "operations_wait" if result["pending"] else None
        result["retry_after_seconds"] = 2 if result["pending"] else None
        result["elapsed_seconds"] = round(
            max(0, (time.time() if result["pending"] else row["updated"]) - row["created"]), 1
        )
        # Only advance the log cursor after delivering output (or confirming a
        # cursor the caller already has); compact status reads must not skip it.
        cursor = (
            row["output_seq"]
            if include_output and limit > 0 or unchanged
            else options.get("after_output_seq")
        )
        result["next_call"] = self.operation_next_call(
            id,
            pending=result["pending"],
            after_output_seq=cursor,
            fetch_result=not include_result and bool(row["result"]),
        )
        from shared.operation_recovery import operation_recovery

        result["recovery"] = operation_recovery(
            result,
            online=bool(row["device_id"] and self.online(row["device_id"])),
            after_output_seq=cursor,
        )
        return result

    def list_operations(self, args, principal):
        principal = refresh_profile_principal(self.store, principal)
        clause, values = iam.private_sql(principal)
        clauses = [clause]
        if not principal.admin and "*" not in principal.projects:
            from hub.room_scope import current

            nullable = "" if current(self.store, principal.grant_id) else "project_id IS NULL OR "
            clauses.append(
                "("
                + nullable
                + "project_id IN (%s))" % (",".join("?" for _ in principal.projects) or "NULL")
            )
            values.extend(principal.projects)
        if args["project"]:
            clauses.append("project_id=?")
            values.append(self.project(args["project"], principal)["id"])
        for key, column in (("state", "state"), ("tool", "tool"), ("idempotency_key", "idem")):
            if args[key]:
                clauses.append(column + "=?")
                values.append(args[key])
        from hub.call_log import _cursor, _decode_cursor

        filters = {key: args[key] for key in ("project", "state", "tool", "idempotency_key")}
        cursor = args.get("cursor")
        if cursor:
            if args["before_created"] is not None:
                raise DevError("INVALID_CURSOR", "不能同时使用 cursor 与 before_created")
            created, op_id = _decode_cursor(cursor, filters)
            clauses.append("(created<? OR (created=? AND id<?))")
            values.extend((created, created, op_id))
        elif args["before_created"] is not None:
            clauses.append("created<?")
            values.append(args["before_created"])
        sql = "SELECT id,project_id,tool,state,created,updated,attempts,accepted_at,cancel_requested,error FROM operations"
        rows = self.store.all(
            sql
            + (" WHERE " + " AND ".join(clauses) if clauses else "")
            + " ORDER BY created DESC,id DESC LIMIT ?",
            (*values, args["limit"] + 1),
        )
        last = rows[args["limit"] - 1] if len(rows) > args["limit"] else None
        return {
            "operations": rows[: args["limit"]],
            "next_before_created": last["created"] if last else None,
            "next_cursor": _cursor(last["created"], last["id"], filters) if last else None,
        }

    async def invoke(self, name: str, raw: dict, principal: Principal):
        context = iam.audit_context.set(
            (self.store, principal.actor, principal.space_id, principal.user_id)
        )
        try:
            return await self._invoke_async(name, raw, principal)
        finally:
            iam.audit_context.reset(context)

    async def _invoke_async(self, name: str, raw: dict, principal: Principal):
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.get_running_loop()
        from shared.collaboration_contracts import TOOL_MODELS as COLLABORATION_TOOLS
        from shared.public_collaboration import resolve as resolve_collaboration

        name, raw = resolve_collaboration(name, raw)
        if name == "collaboration_work_execute":
            return await self.collaboration.coordination.execute(raw, principal)
        if name == "collaboration_room_channel_action":
            return await self.collaboration.room_channels.action(raw, principal)
        if name in COLLABORATION_TOOLS:
            from hub.collaboration.telemetry import (
                Action,
                Channel,
                Stage,
                TOOL_ACTIONS,
                collaboration_telemetry,
            )

            action = TOOL_ACTIONS.get(name)
            if action is None:
                return await self.store.run(self.collaboration.invoke, name, raw, principal)
            collaboration_telemetry.record(action, Stage.ATTEMPTED, channel=Channel.ROOM)
            try:
                value = await self.store.run(self.collaboration.invoke, name, raw, principal)
            except Exception:
                collaboration_telemetry.record(action, Stage.ERROR, channel=Channel.ROOM)
                raise
            stage = Stage.ERROR if value.get("error") else Stage.SUCCEEDED
            if stage is Stage.SUCCEEDED and value.get("replayed") is True:
                stage = Stage.REPLAYED
            elif stage is Stage.SUCCEEDED and (
                (action is Action.BEGIN and value.get("replayed") is False)
                or (action is Action.REPLY and value.get("effects_created") is True)
            ):
                stage = Stage.COMMITTED
            collaboration_telemetry.record(action, stage, channel=Channel.ROOM)
            return value
        from shared.query_contracts import QUERY_TOOLS

        if name in QUERY_TOOLS:
            from hub.core_tools import invoke_query

            return await invoke_query(self, name, raw, principal)
        from shared.core_contracts import CORE_FACADES, CORE_ACTIONS

        if name in CORE_FACADES or (
            name in CORE_ACTIONS
            and raw.get("operation", "file") != "file"
            and not (name == "read" and raw.get("operation") == "batch")
        ):
            from hub.core_tools import invoke as invoke_core

            return await invoke_core(self, name, raw, principal)
        if name in {"download_artifact", "inspect_file_source"}:

            def authorize_ingress():
                caller = refresh_principal(self.store, principal)
                from hub.room_scope import require_tool

                require_tool(self.store, caller, name, raw)
                return caller

            principal = await self.store.run(authorize_ingress)
            from hub.native_file_ingress import (
                native_ingress_enabled,
                import_native_file,
                inspect_native_file,
            )

            if not await self.store.run(native_ingress_enabled, self.store):
                # Disabling this entry never falls back to a different node policy.
                raise DevError("FILE_IMPORT_DISABLED", "Hub native-file relay is disabled", 403)
            adapter = import_native_file if name == "download_artifact" else inspect_native_file
            return await adapter(self, raw, principal)
        prepared = await self.store.run(self._invoke, name, raw, principal)
        if not isinstance(prepared, DeferredCall):
            return prepared
        if prepared.action == "read_operation":
            args = prepared.arguments
            await self.store.run(
                self.store.audit,
                principal.actor,
                name,
                args.get("operation_id", args.get("project", "")),
            )
            return await self.store.run_read(self._read_operation, name, args, principal)
        if prepared.action == "project_create":
            return await self.project_creator(prepared.arguments, principal)
        if prepared.action == "cancel":
            return await self.cancel(prepared.arguments["operation_id"], principal)
        if prepared.action == "wait":
            args = prepared.arguments
            await self.wait_operation(args["operation_id"], principal, args["wait_seconds"])
            await self.store.run(
                self.store.audit, principal.actor, "operations_wait", args["operation_id"]
            )
            return await self.store.run_read(self._read_after_wait, args, principal)
        receipt = await self.dispatch(
            name, prepared.arguments, prepared.project, principal, background=name in PROCESS_TOOLS
        )
        if name in {"project_knowledge_build", "project_knowledge_query"}:
            receipt["auto_refresh"] = await self.store.run_read(
                self.knowledge_maintenance.status, prepared.project, prepared.arguments
            )
            if (
                name == "project_knowledge_build"
                and prepared.arguments.get("auto_refresh")
                and not principal.grant_id
            ):
                receipt["auto_refresh_request"] = {
                    "state": "unsupported_subject",
                    "reason": "Background registration requires a grant-bound identity; manual build remains supported.",
                }
        yield_seconds = prepared.arguments.get("yield_seconds", 0)
        # This is response waiting, not execution intent. Keep the normalized
        # arguments/fingerprint unchanged so pre-upgrade idempotency keys still
        # recover their original operation. Explicit async waits remain honored.
        if (
            name == "exec"
            and "yield_seconds" not in raw
            and prepared.arguments["target"].startswith("vps:")
        ):
            yield_seconds = 10
        if name == "exec" and receipt.get("pending") and yield_seconds:
            await self.wait_operation(receipt["operation_id"], principal, yield_seconds)
            await self.store.run(
                self.store.audit, principal.actor, "operations_wait", receipt["operation_id"]
            )
            return await self.store.run_read(
                self._read_after_wait,
                {"operation_id": receipt["operation_id"], "output_limit": 8000},
                principal,
            )
        return receipt

    def _read_operation(self, name, args, principal):
        principal = refresh_principal(self.store, principal)
        from hub.room_scope import require_tool

        require_tool(self.store, principal, name, args)
        if name == "operations_get":
            return self.operation(args["operation_id"], principal, args)
        if name == "operations_trace":
            return self.diagnostics.trace(args, principal)
        return self.list_operations(args, principal)

    def _read_after_wait(self, args, principal):
        principal = refresh_principal(self.store, principal)
        result = self.operation(args["operation_id"], principal, args)
        return result

    def _invoke(self, name: str, raw: dict, principal: Principal):
        principal = refresh_principal(self.store, principal)
        if name in PANEL_ROOTS_TOOLS:
            raise DevError("OWNER_REQUIRED", "目录授权必须使用已登录面板的专用设备管理入口", 403)
        tool = TOOLS.get(name)
        if not tool:
            raise DevError("UNKNOWN_TOOL", "不存在此工具", 404)
        try:
            args = tool.model.model_validate(raw).model_dump()
            if args.get("workspace_id") == "":
                args.pop("workspace_id", None)
        except ValidationError as exc:
            issues = [
                {"field": ".".join(map(str, x["loc"])), "message": x["msg"]} for x in exc.errors()
            ]
            raise DevError(
                "INVALID_ARGUMENTS", json.dumps(issues, ensure_ascii=False)[:1500]
            ) from exc
        from hub.room_scope import require_tool

        if name in PANEL_RUNTIME_TOOLS:
            from hub.runtime_panel import authorize

            principal = authorize(self, principal, self.project(args["project"], principal))
        require_tool(self.store, principal, name, args)
        # B8: Defer fine-grained cancel scope validation (read for own cancellable
        # reads vs execute for writes/exec/cross-principal) to _cancel().
        scope = "read" if name == "operations_cancel" else required_scope(name, args)
        if scope not in principal.scopes:
            self.store.audit(principal.actor, name, status="denied", detail={"reason": "scope"})
            code = (
                "ROLE_POLICY_DENIED"
                if principal.authorization_mode == "role"
                else "INSUFFICIENT_SCOPE"
            )
            raise DevError(code, f"当前凭据/角色缺少 {scope} 权限", 403, required_scope=scope)
        policy_denial = remote_execution_denial(name, args, principal)
        if policy_denial:
            self.store.audit(
                principal.actor,
                name,
                args.get("project", ""),
                status="denied",
                detail={"reason": "remote_execution_policy", "code": policy_denial[0]},
            )
            raise DevError(policy_denial[0], policy_denial[1], 403)
        if name in {"get_profile", "get_access_context"}:
            self.authorize(principal, name)
        elif name == "projects_create":
            self.authorize(principal, "projects.create", device_id=args["device_id"], creation=args)
            return DeferredCall("project_create", args, None)
        elif name == "devices_list":
            self.authorize(principal, "read")
            devices = []
            for device in self.store.all(
                "SELECT id,name,enabled FROM devices WHERE space_id=? ORDER BY name,id",
                (principal.space_id,),
            ):
                try:
                    require_role(self.store, principal, "devices.read", device_id=device["id"])
                except DevError as exc:
                    if exc.code == "ROLE_POLICY_DENIED":
                        continue
                    raise
                devices.append(
                    {
                        **device,
                        "enabled": bool(device["enabled"]),
                        "online": self.online(device["id"]),
                    }
                )
            return {"devices": devices}
        else:
            self.authorize(principal, "read")
            if args.get("project"):
                scoped_project = self.project(args["project"], principal)
                self.authorize(principal, scope, project_id=scoped_project["id"])
        from shared.integration_contracts import (
            ADMIN_TOOLS,
            REMOTE_TOOLS as INTEGRATION_REMOTE_TOOLS,
        )

        if name in ADMIN_TOOLS and not principal.admin:
            raise DevError("OWNER_REQUIRED", "此操作只允许面板主理人执行", 403)
        if name == "workflows_handoff":
            return self.integrations.handoff(args, principal)
        if name == "activity_list":
            return self.integrations.activity(args, principal)
        if name == "get_profile":
            result = current_profile(self.store, principal)[0]
        elif name == "get_access_context":
            result = access_context(self.store, principal)
        elif name == "projects_list":
            from hub.project_views import list_projects

            result = list_projects(self, args, principal)
        elif (
            name == "readiness_get"
            and args.get("operation_kind")
            and (
                not self.online(scoped_project["device_id"])
                or getattr(
                    self.connections.get(scoped_project["device_id"]), "project_view_protocol", 0
                )
                != 1
            )
        ):
            from hub.project_views import enrich_readiness

            reason = (
                "AGENT_OFFLINE"
                if not self.online(scoped_project["device_id"])
                else "AGENT_VIEW_UPGRADE_REQUIRED"
            )
            result = enrich_readiness(self, args, {"compatibility": reason}, principal)
        elif name == "vps":
            result = self.vps.list(args, principal)
        elif name == "projects_resolve":
            result = self.project_public(self.project(args["project"], principal))
        elif name == "workspace_status":
            from hub.workspace_status import workspace_status

            result = workspace_status(self, args, principal)
        elif name == "diagnostics_get":
            result = self.diagnostics.get(args, principal)
        elif name == "operations_trace":
            return DeferredCall("read_operation", args)
        elif name == "artifacts_get":
            result = self.artifacts.get(args, principal)
        elif name == "artifacts_list":
            result = self.artifacts.list(args, principal)
        elif name == "operations_list":
            return DeferredCall("read_operation", args)
        elif name in {"workflows_create", "workflows_update"}:
            method = self.workflows.create if name == "workflows_create" else self.workflows.update
            result = method(args, principal)
            self.publish(
                "workflow",
                {
                    "id": result["workflow_id"],
                    "state": result["state"],
                    "version": result["version"],
                },
            )
            return result
        elif name == "workflows_get":
            result = self.workflows.get(args, principal)
        elif name == "workflows_list":
            result = self.workflows.list(args, principal)
        elif name in {"operations_get", "operations_wait"}:
            if name == "operations_wait":
                return DeferredCall("wait", args)
            return DeferredCall("read_operation", args)
        elif name == "operations_cancel":
            return DeferredCall("cancel", args)
        else:
            project = self.project(args["project"], principal)
            if (
                name in MUTATING
                and name not in PANEL_RUNTIME_TOOLS | {"computer_session_close"}
                and project["mode"] != "write"
            ):
                raise DevError("READ_ONLY", "面板中的这个项目设为只读", 403)
            if name in PROCESS_TOOLS and not project["allow_tasks"]:
                raise DevError("TASKS_DISABLED", "面板中的这个项目没有允许执行任务", 403)
            if name in (
                COMPUTER_TOOLS
                | INTEGRATION_REMOTE_TOOLS
                | {
                    "review_snapshots",
                    "review_snapshots_manage",
                    "open_workspace",
                    "show_changes",
                    "apply_patch",
                    "skills_list",
                    "skills_read",
                    "agent_diagnostics",
                    "artifacts_register",
                    "searches_start",
                    "searches_get",
                    "searches_cancel",
                    "code_symbols",
                }
            ) and self.online(project["device_id"]):
                device = self.store.one(
                    "SELECT info FROM devices WHERE id=?", (project["device_id"],)
                )
                capabilities = json.loads(device["info"]).get("capabilities") if device else None
                if isinstance(capabilities, list) and name not in capabilities:
                    raise DevError(
                        "AGENT_UPGRADE_REQUIRED",
                        "在线 Agent 未报告此工具能力；先用 diagnostics_get 核对版本，不要重复提交命令",
                        409,
                    )
            if name in {"searches_get", "searches_cancel"}:
                source = self.operation(args["search_id"], principal, {"include_output": False})
                data = (source.get("result") or {}).get("data") or {}
                if (
                    source["tool"] != "searches_start"
                    or source["project_id"] != project["id"]
                    or source["device_id"] != project["device_id"]
                ):
                    raise DevError("SEARCH_NOT_FOUND", "搜索不属于当前项目和授权", 404)
                source_workspace = (source.get("args_summary") or {}).get("workspace_id", "")
                if source_workspace != args.get("workspace_id", ""):
                    raise DevError(
                        "SEARCH_MAPPING_CHANGED", "搜索属于另一工作目录，请使用原 workspace_id", 409
                    )
                if not source_workspace and data.get("project_root") != project["root"]:
                    raise DevError(
                        "SEARCH_MAPPING_CHANGED", "搜索尚未就绪或项目路径已变化，先核对原操作", 409
                    )
            if name == "artifacts_register" and args["source_operation_id"]:
                source = self.operation(
                    args["source_operation_id"],
                    principal,
                    {"include_output": False, "include_result": False},
                )
                if (
                    source["project_id"] != project["id"]
                    or source["device_id"] != project["device_id"]
                    or source["state"] != "succeeded"
                ):
                    raise DevError(
                        "ARTIFACT_SOURCE_INVALID", "来源操作必须是同项目、同设备的真实成功操作", 409
                    )
            if (
                name == "computer_session_close"
                and args.get("force")
                and not principal.instance_admin
            ):
                raise DevError("COMPUTER_FORCE_DENIED", "只有面板管理员可以强制停止其他会话", 403)
            return DeferredCall("dispatch", args, project)
        self.store.audit(
            principal.actor,
            name,
            args.get("project", args.get("operation_id", args.get("workflow_id", ""))),
        )
        return result

    def device_dispatch_lock(self, device_id):
        # Only the event loop accesses this map. Weak values avoid retaining a
        # lock for every device ever registered; active callers retain theirs.
        lock = self.dispatch_locks.get(device_id)
        if lock is None:
            lock = self.dispatch_locks[device_id] = asyncio.Lock()
        return lock

    def device_delivery_lock(self, device_id):
        # Separate per-device delivery lock so admission/cancel never block _prepare_for_send.
        lock = self.delivery_locks.get(device_id)
        if lock is None:
            lock = self.delivery_locks[device_id] = asyncio.Lock()
        return lock

    async def cancel(self, id, principal):
        await self.store.run_read(self.operation_row, id, principal, status_only=True)
        return await self.store.run(self._cancel, id, principal)

    def _cancel(self, id, principal):
        principal = refresh_principal(self.store, principal)
        op = self.operation(id, principal)
        raw_summary = op.get("args_summary")
        if isinstance(raw_summary, dict):
            op_args = raw_summary
        else:
            try:
                op_args = json.loads(raw_summary or "{}")
            except (TypeError, ValueError):
                op_args = None
        op_tool = op.get("tool") or ""
        op_tool_scope = (
            required_scope(op_tool, op_args)
            if op_tool in TOOLS
            else ("read" if op_tool == "project_knowledge_refresh" else "execute")
        )
        is_cancellable_read = op_tool in CANCELLABLE_READ_TOOLS and op_tool_scope == "read"
        cancel_scope = (
            "read" if is_cancellable_read and operation_same_principal(op, principal) else "execute"
        )
        if cancel_scope not in principal.scopes:
            self.store.audit(
                principal.actor,
                "operations_cancel",
                id,
                status="denied",
                detail={"reason": "scope", "required_scope": cancel_scope},
            )
            code = (
                "ROLE_POLICY_DENIED"
                if principal.authorization_mode == "role"
                else "INSUFFICIENT_SCOPE"
            )
            raise DevError(
                code,
                f"当前凭据/角色缺少 {cancel_scope} 权限",
                403,
                required_scope=cancel_scope,
            )
        if op["project_id"]:
            self.authorize(principal, cancel_scope, project_id=op["project_id"])
        if not op["pending"]:
            return {"operation_id": id, "state": op["state"], "cancel_requested": False}
        if op["tool"] in DEVICE_ACTIONS:
            raise DevError(
                "NOT_CANCELLABLE",
                "Agent 生命周期操作不能在准备或交接过程中取消；请等待结果后再处理",
                409,
            )
        if op_tool not in PROCESS_TOOLS and not is_cancellable_read and op["attempts"]:
            raise DevError(
                "NOT_CANCELLABLE", "已投递的文件操作不能中途撤销；可在完成后使用备份恢复"
            )
        # The Agent atomically cancels accepted jobs still waiting for resources.
        # A read already executing may instead finish; never claim it was stopped
        # until the durable Agent result confirms cancellation.
        self.store.execute(
            "UPDATE operations SET cancel_requested=1,next_attempt=0 WHERE id=?", (id,)
        )
        if not op["attempts"]:
            self.complete(
                op, {"ok": False, "error": {"code": "CANCELLED", "message": "操作尚未投递，已取消"}}
            )
        else:
            self.store.execute(
                "UPDATE operations SET state='cancelling',updated=? WHERE id=?", (time.time(), id)
            )
        self.store.audit(
            principal.actor,
            "operations_cancel",
            id,
            detail={"cancel_requested": True, "durable": True},
        )
        self.wake_delivery()
        return {
            "operation_id": id,
            "cancel_requested": True,
            "state": self.store.one("SELECT state FROM operations WHERE id=?", (id,))["state"],
            "next": "operations_wait",
        }

    async def dispatch_device_action(
        self, name: str, args: dict, device_id: str, principal: Principal
    ):
        project = await self.store.run(
            self._device_action_project, name, args, device_id, principal
        )
        return await self.dispatch(name, args, project, principal, background=True)

    def _device_action_project(self, name: str, args: dict, device_id: str, principal: Principal):
        if getattr(self, "panel_maintenance", None):
            self.panel_maintenance.guard()
        principal = refresh_profile_principal(self.store, principal)
        if name not in DEVICE_ACTIONS or principal.grant_id:
            raise DevError(
                "INSUFFICIENT_SCOPE", "Agent 生命周期只能由有设备管理权限的面板用户操作", 403
            )
        iam.require_device(self.store, principal, device_id, manage=True)
        device = self.store.one("SELECT id,name,enabled,info FROM devices WHERE id=?", (device_id,))
        if not device:
            raise DevError("NOT_FOUND", "设备不存在", 404)
        if not device["enabled"]:
            raise DevError("DEVICE_DISABLED", "设备已停用；启用并重新上线后再管理 Agent", 409)
        if not self.online(device_id):
            raise DevError(
                "DEVICE_OFFLINE",
                "设备当前离线；生命周期操作不会排队等待未知时间，请上线后重试",
                409,
            )
        try:
            info = json.loads(device["info"] or "{}")
        except (TypeError, ValueError):
            info = {}
        actions = info.get("device_actions") if isinstance(info, dict) else None
        management = info.get("management") if isinstance(info, dict) else None
        if not isinstance(actions, list) or name not in actions:
            reason = management.get("reason") if isinstance(management, dict) else ""
            if not isinstance(reason, str) or not reason:
                reason = "当前在线 Agent 版本尚未声明安全生命周期能力；请先重新执行一次安装命令升级基础组件"
            raise DevError("AGENT_UPGRADE_REQUIRED", reason, 409)
        project = {
            "id": None,
            "alias": "",
            "root": "",
            "mode": "write",
            "allow_tasks": False,
            "device_id": device_id,
        }
        return project

    async def dispatch(
        self,
        name: str,
        args: dict,
        project: dict,
        principal: Principal,
        background=False,
        maintenance=None,
    ):
        async with self.device_dispatch_lock(project["device_id"]):
            id, completed = await self.store.run(
                self._admit_operation, name, args, project, principal, background, maintenance
            )
            if completed is not None:
                return await self.store.run_read(self.authorized_result, id, completed, principal)
            future = self.futures.get(id)
            if future is None:
                future = asyncio.get_running_loop().create_future()
                self.futures[id] = future
                expiry = asyncio.get_running_loop().call_later(30, self.expire_waiter, id, future)
                # Completed reads can hold multi-MiB results. Release the timer's
                # future reference promptly rather than retaining every result
                # for the full receipt-waiter lifetime.
                future.add_done_callback(lambda done, handle=expiry: handle.cancel())
        self.wake_delivery()
        # Offline and long task submissions return a durable receipt immediately.
        if not background and await self.store.run_read(self.online, project["device_id"]):
            if await self._first_receipt_ready(future):
                return await self.store.run_read(
                    self.authorized_result, id, future.result(), principal
                )
        return await self.store.run(self._pending_receipt, id, principal)

    async def _first_receipt_ready(self, future):
        from hub.mcp_streams import wait_cancelled

        if future.done():
            return not future.cancelled()
        deadline = call_wait_deadline.get()
        remaining = self.wait_seconds
        if deadline is not None:
            remaining = min(remaining, deadline - time.monotonic())
        stop = wait_cancelled.get()
        if remaining <= 0 or (stop is not None and stop.is_set()):
            return False
        if stop is None:
            await asyncio.wait({future}, timeout=remaining)
        else:
            cancel_wait = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait(
                    {future, cancel_wait}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                cancel_wait.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cancel_wait
        return future.done() and not future.cancelled()

    def _pending_receipt(self, id, principal):
        with iam.read_scope(self.store):
            try:
                self.operation_row(id, principal, status_only=True)
            except DevError as exc:
                raise DevError(exc.code, exc.message, exc.status, operation_id=id) from exc
            op = self.store.one(
                "SELECT state,deadline,result,created,updated,device_id,cancel_requested,accepted_at,args_summary FROM operations WHERE id=?",
                (id,),
            )
            if op["result"]:
                return self.authorized_result(id, self.operation_result(op), principal)
        pending = op["state"] in ACTIVE or op["state"] == "unknown"
        try:
            args = json.loads(op.get("args_summary") or "{}")
        except (ValueError, TypeError):
            args = {}
        if not isinstance(args, dict):
            args = {}
        root_write = args.get("cwd", ".") == "." and any(
            item.get("kind", "path") == "path"
            and item.get("name") == "."
            and item.get("mode", "write") == "write"
            for item in args.get("resources", [])
            if isinstance(item, dict)
        )
        warning = (
            {
                "resource_warning": "Project-root write claims serialize overlapping writes and processes; in strict mode they also block file reads. Put temporary outputs in CODEPIER_RUN_DIR."
            }
            if root_write
            else {}
        )
        from shared.operation_recovery import operation_recovery

        recovery = operation_recovery(
            {**op, "operation_id": id, "pending": pending, "result": None},
            online=self.online(op["device_id"]),
        )
        return {
            **warning,
            **self.queue_annotations({"id": id, **op}, principal),
            "recovery": recovery,
            "operation_id": id,
            "pending": pending,
            "state": op["state"],
            "next": "operations_wait" if pending else None,
            "retry_after_seconds": 2 if pending else None,
            "next_call": self.operation_next_call(id, pending=pending),
            "elapsed_seconds": round(
                max(0, (time.time() if pending else op["updated"]) - op["created"]), 1
            ),
            "deadline": op["deadline"],
            "note": "已持久保存。网络恢复后继续同一操作；请查询 operation_id，不要换新幂等键重复提交。",
        }

    @staticmethod
    def _normalize_admission_args(name, args):
        if name == "exec":
            # Additive defaults must neither change pre-upgrade idempotency
            # fingerprints nor reach older extra=forbid Agent models.
            args = dict(args)
            if args.get("isolation") == "none":
                args.pop("isolation")
            if not args.get("snapshot_artifacts"):
                args.pop("snapshot_artifacts", None)
            options = {
                key: value
                for key, value in (args.get("options") or {}).items()
                if (key, value) not in (("order", "default"), ("wait_policy", "queue"))
            }
            if options:
                args["options"] = options
            else:
                args.pop("options", None)
        return args

    def _admit_operation(
        self,
        name: str,
        args: dict,
        project: dict,
        principal: Principal,
        background=False,
        maintenance=None,
    ):
        args = self._normalize_admission_args(name, args)
        principal = refresh_principal(self.store, principal)
        if name in PANEL_ROOTS_TOOLS:
            from hub.agent_roots import authorize

            principal, _ = authorize(self, principal, project["device_id"])
            if project.get("id") is not None or args.get("device_id") != project["device_id"]:
                raise DevError(
                    "ROOTS_DEVICE_MISMATCH", "目录授权必须绑定原设备，不能借用项目或工作树", 409
                )
        if name in PANEL_RUNTIME_TOOLS:
            from hub.runtime_panel import authorize

            principal = authorize(self, principal, project)
        if getattr(self, "panel_maintenance", None):
            self.panel_maintenance.guard()
        idem = args.get("idempotency_key")
        if name == "tasks_list" and not idem:
            # Resolve alias casing before identifying an unkeyed metadata query.
            args = {**args, "project": project["alias"]}
        principal = refresh_profile_principal(self.store, principal)
        if project.get("id"):
            scope = required_scope(name, args)
            if scope not in principal.scopes:
                raise DevError(
                    "INSUFFICIENT_SCOPE", f"当前凭据缺少 {scope} 权限", 403, required_scope=scope
                )
            if (
                name == "computer_session_close"
                and args.get("force")
                and not principal.instance_admin
            ):
                raise DevError("COMPUTER_FORCE_DENIED", "强制关闭需要当前面板管理员权限", 403)
            self.authorize(principal, scope, project_id=project["id"])
        elif name == "system_validate" and not principal.admin:
            self.authorize(
                principal, "projects.create", device_id=project["device_id"], creation=project
            )
        elif name in DEVICE_ACTIONS:
            if principal.grant_id:
                raise DevError("INSUFFICIENT_SCOPE", "MCP 不允许设备生命周期操作", 403)
            iam.require_device(self.store, principal, project["device_id"], manage=True)
        snapshot = {
            k: project[k] for k in ("id", "alias", "root", "mode", "allow_tasks") if k in project
        }
        if name in {
            "review_snapshots",
            "review_snapshots_manage",
            "open_workspace",
            "show_changes",
            "apply_patch",
            "edit",
        } or (name == "read" and (args.get("options") or {}).get("read_snapshot")):
            snapshot["_coding_owner"] = (
                "grant:" + principal.grant_id if principal.grant_id else principal.actor
            )
            snapshot["_coding_device"] = project["device_id"]
            snapshot["_coding_scopes"] = sorted(
                role_project_scopes(self.store, principal, project["id"])
            )
        if name in COMPUTER_TOOLS:
            snapshot["_computer_owner"] = (
                "grant:" + principal.grant_id if principal.grant_id else principal.actor
            )
            snapshot["_computer_admin"] = principal.instance_admin
        fingerprint_args = args
        if name == "project_knowledge_build":
            # Additive defaults must recover the original pre-maintenance key,
            # never execute or enable maintenance again for that old operation.
            fingerprint_args = dict(args)
            if fingerprint_args.get("auto_refresh") is True:
                fingerprint_args.pop("auto_refresh")
            if fingerprint_args.get("incremental") is False:
                fingerprint_args.pop("incremental")
            for field, default in (
                ("batch_size", 2000),
                ("time_budget_seconds", 30),
                ("cursor", ""),
                ("paths", []),
                ("exclude_paths", []),
            ):
                if fingerprint_args.get(field) == default:
                    fingerprint_args.pop(field, None)
        fingerprint = digest(
            json.dumps(
                {
                    "tool": name,
                    "args": fingerprint_args,
                    "project": snapshot,
                    "device": project["device_id"],
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )
        # Count, same-key recovery and durable insertion share one SQLite write
        # transaction, including direct/multi-connection admission callers.
        with self.store.transaction():
            self.knowledge_maintenance.guard(maintenance)
            from shared.integration_contracts import INCOMING_UPLOAD_TOOLS

            if name in INCOMING_UPLOAD_TOOLS:
                service = getattr(self, "incoming_files", None)
                if service is None:
                    raise DevError(
                        "FILE_IMPORT_GATEWAY_REQUIRED", "文件导入必须通过已认证的上传入口", 403
                    )
                service.validate_admission(name, args, project, principal)
            old = (
                self.store.one(
                    "SELECT * FROM operations WHERE space_id=? AND actor=? AND idem=?",
                    (principal.space_id, principal.actor, idem),
                )
                if idem
                else None
            )
            if name == "tasks_list" and not idem:
                # Reuse only an outstanding metadata query from this exact grant.
                # Explicit keys retain their own receipts; completed results are
                # never cached and file reads retain their submission ordering.
                old = self.store.one(
                    """SELECT * FROM operations WHERE actor=? AND grant_id IS ?
                    AND device_id=? AND project_id=? AND tool='tasks_list' AND fingerprint=?
                    AND idem IS NULL AND state IN ('queued','running') AND result IS NULL
                    AND payload IS NOT NULL AND cancel_requested=0 AND deadline>?
                    ORDER BY created LIMIT 1""",
                    (
                        principal.actor,
                        principal.grant_id,
                        project["device_id"],
                        project["id"],
                        fingerprint,
                        time.time(),
                    ),
                )
            if old:
                # Replay is not an exception to current visibility, even when
                # a caller already knows its own formerly permitted request key.
                self.operation_row(old["id"], principal, status_only=True)
                if old["fingerprint"] != fingerprint:
                    raise DevError(
                        "IDEMPOTENCY_CONFLICT",
                        "幂等键已经用于不同请求；未执行新操作",
                        409,
                        operation_id=old["id"],
                    )
                id = old["id"]
                if old["result"]:
                    return id, self.operation_result(old)
                # A retry wakes the durable worker; it does not allocate another operation.
                self.store.execute("UPDATE operations SET next_attempt=0 WHERE id=?", (id,))
            else:
                device_online = self.online(project["device_id"])
                if device_online:
                    require_compatible(
                        getattr(self.connections.get(project["device_id"]), "tool_protocol", None),
                        name,
                    )
                if name in TOOLS:
                    self.integrations.guard(name, args, project, principal)
                if name in (COMPUTER_TOOLS - {"computer_session_close"}) | {
                    "browser_open",
                    "browser_snapshot",
                    "browser_action",
                } and not self.online(project["device_id"]):
                    raise DevError(
                        "COMPUTER_OFFLINE",
                        "设备不在线，不排队保存延迟桌面操作；恢复后重新观察",
                        409,
                        admitted=False,
                    )
                if name in DEVICE_ACTIONS | PANEL_ROOTS_TOOLS and not self.online(
                    project["device_id"]
                ):
                    raise DevError("DEVICE_OFFLINE", "设备当前离线；生命周期操作未排队", 409)
                device = self.store.one(
                    "SELECT enabled FROM devices WHERE id=?", (project["device_id"],)
                )
                if not device or not device["enabled"]:
                    raise DevError("DEVICE_DISABLED", "设备已停用；请先在面板启用", 409)
                active = self.store.one(
                    "SELECT count(*) AS n FROM operations WHERE device_id=? AND state IN ('queued','running','reconnecting','cancelling')",
                    (project["device_id"],),
                )["n"]
                if name in DEVICE_ACTIONS and active:
                    raise DevError(
                        "DEVICE_BUSY",
                        "该设备还有操作未完成；为避免更新或卸载中断任务，请先等待现有操作结束",
                        409,
                    )
                id, now = uuid.uuid4().hex, time.time()
                self.integrations.prepare(id, name, args, project, principal)
                request = {
                    "tool": name,
                    "args": args,
                    "project": snapshot,
                    "tool_contract_version": wire_version(name),
                    "principal_context": {
                        "user_id": principal.user_id,
                        "space_id": principal.space_id,
                        "user_epoch": principal.user_epoch,
                        "identity_id": principal.identity_id,
                    },
                }
                if maintenance is not None:
                    request["knowledge_maintenance"] = list(maintenance)
                if name == "exec" and args["target"].startswith("vps:"):
                    self.vps.prepare_exec_request(self, args, project, principal, request)
                if project.get("id"):
                    from hub.project_runtimes import attach_requirement

                    attach_requirement(self, request, principal, project, admission=True)
                payload = self.store.encrypt(json.dumps(request, ensure_ascii=False))
                admission_detail = self._check_durable_admission(
                    project, name, args, len(payload), device_online=device_online
                )
                lifecycle_ttl = 900 if name == "agent_update" else 120
                deadline_seconds = (
                    min(self.queue_seconds, 15)
                    if name in {"computer_action", "browser_action"}
                    else min(self.queue_seconds, 60)
                    if name in COMPUTER_TOOLS | {"browser_open", "browser_snapshot"}
                    else min(self.queue_seconds, 60)
                    if name in PANEL_ROOTS_TOOLS
                    else min(self.queue_seconds, lifecycle_ttl)
                    if name in DEVICE_ACTIONS
                    else self.queue_seconds
                )
                self.store.execute(
                    "INSERT INTO operations(id,device_id,project_id,actor,grant_id,tool,args_summary,fingerprint,idem,state,created,updated,payload,deadline,space_id,owner_user_id) VALUES (?,?,?,?,?,?,?,?,?,'queued',?,?,?,?,?,?)",
                    (
                        id,
                        project["device_id"],
                        project.get("id"),
                        principal.actor,
                        principal.grant_id,
                        name,
                        json.dumps(
                            operation_summary(
                                args,
                                maintenance=maintenance is not None,
                                source_effect=self.knowledge_maintenance.source_effect(name, args),
                            ),
                            ensure_ascii=False,
                        ),
                        fingerprint,
                        idem,
                        now,
                        now,
                        payload,
                        now + deadline_seconds,
                        principal.space_id,
                        principal.user_id,
                    ),
                )
                self.store.audit(
                    principal.actor,
                    name,
                    project.get("alias", ""),
                    "queued",
                    {
                        "operation_id": id,
                        "args": operation_summary(args, maintenance=maintenance is not None),
                    },
                )
                self.diagnostics.record(id, "hub_received", detail=admission_detail)
                self.knowledge_maintenance.admitted(name, args, project, principal, id, maintenance)
                if maintenance is None:
                    self.knowledge_maintenance.enroll_on_write(name, args, project, principal)
                self._publish_operation(id, "queued", tool=name)
                self._remember_evidence_context(
                    id,
                    payload={
                        "project": {"root": project.get("root", "")},
                        "args": {"workspace_id": args.get("workspace_id")},
                    },
                    principal=principal,
                    project=project,
                    tool=name,
                )
        return id, None

    def _check_durable_admission(self, project, name, args, payload_size, *, device_online):
        from hub.admission_policy import check_admission, usage

        budget = self._admission_budget(project["device_id"])
        check_admission(
            budget,
            usage(self.store, project["device_id"], project.get("id")),
            name,
            payload_size,
            args=args,
        )
        return baseline_admission_detail(device_online, budget)

    def _admission_budget(self, device_id):
        from hub.admission_policy import Budget
        from hub.scheduler_settings import stored_config

        con = self.connections.get(device_id)
        if (
            con is None
            or not self.online(device_id)
            or not self.connection_authorized(device_id, con)
            or getattr(con, "scheduler_protocol", 0) != 1
            or not hasattr(con, "admission")
        ):
            return Budget()
        try:
            expected = stored_config(self.store, device_id)["revision"]
        except DevError:
            return Budget(reason="unavailable", paused=con.admission.paused)
        return con.admission.current(time.monotonic(), expected)

    def authorized_result(self, identifier, result, principal):
        """A stored result is not authority to disclose it after a policy change."""
        try:
            row = self.operation_row(identifier, principal, status_only=True)
        except DevError as exc:
            # Keep the original receipt so a lost permission is not mistaken for
            # a failed execution and replayed with a fresh idempotency key.
            raise DevError(exc.code, exc.message, exc.status, operation_id=identifier) from exc
        result = self._filter_concurrency(result, principal, row["device_id"])
        value = self.unwrap(identifier, result, tool=row["tool"])
        if row["tool"] == "open_workspace":
            from hub.project_views import validate_context

            args = json.loads(row["args_summary"]) if row.get("args_summary") else {}
            validate_context(self, args, value, principal, operation=identifier)
        if row["tool"] == "readiness_get":
            args = json.loads(row["args_summary"]) if row.get("args_summary") else {}
            if args.get("operation_kind"):
                from hub.project_views import enrich_readiness

                value = {
                    **enrich_readiness(self, args, value, principal),
                    "operation_id": identifier,
                }
        return value

    def expire_waiter(self, id, future):
        if self.futures.get(id) is future:
            self.futures.pop(id, None)

    @staticmethod
    def unwrap(id, result, *, tool=None):
        if not result.get("ok"):
            error = result.get("error") or {}
            details = safe_detail(error)
            details.update(safe_filesystem_error_detail(tool, error.get("code"), error))
            details.update(safe_review_error_detail(error.get("code"), error))
            # The synchronous error already carries retryable=False below;
            # keep one explicit value, independent from remote details.
            details.pop("retryable", None)
            if error.get("code") == "RESOURCE_BUSY":
                details["blocked_by"] = error.get("blocked_by", [])
                if error.get("blocker_visibility"):
                    details["blocker_visibility"] = error["blocker_visibility"]
            if error.get("next") == "computer_observe":
                details["next"] = "computer_observe"
            if error.get("input_sent") is False:
                details["input_sent"] = False
            raise DevError(
                error.get("code", "REMOTE_ERROR"),
                error.get("message", "远端操作失败") + f" [operation_id={id}]",
                409,
                operation_id=id,
                retryable=False,
                **details,
            )
        scrub_expired(result)
        return {"operation_id": id, **(result.get("data") or {})}

    def operation_principal(self, op, request=None):
        if op.get("grant_id"):
            grant = self.store.one("SELECT * FROM grants WHERE id=?", (op["grant_id"],))
            return self.grant_principal(grant)
        context = (request or {}).get("principal_context") or {}
        owner = op.get("owner_user_id")
        if not owner:
            raise DevError("ACCOUNT_DISABLED", "原操作缺少可信用户归属", 401)
        principal = Principal(
            op["actor"],
            owner,
            {"read"},
            [],
            space_id=op.get("space_id", "legacy"),
            user_epoch=context.get("user_epoch"),
            identity_id=context.get("identity_id"),
        )
        return iam.live_principal(self.store, principal)

    def permission_error(self, op, request):
        return self._delivery_authority(op, request)[0]

    @iam.read_decision
    def _delivery_authority(self, op, request):
        """Resolve current authority and mapping within one synchronous decision."""
        caller = None
        try:
            self.knowledge_maintenance.guard(request.get("knowledge_maintenance"))
            caller = self.operation_principal(op, request)
            if op["tool"] in PANEL_ROOTS_TOOLS:
                from hub.agent_roots import authorize

                caller, _ = authorize(self, caller, op["device_id"])
            if op["tool"] in PANEL_RUNTIME_TOOLS:
                from hub.runtime_panel import authorize

                caller = authorize(
                    self, caller, {"id": op["project_id"], "device_id": op["device_id"]}
                )
            from hub.room_scope import require_tool

            require_tool(self.store, caller, op["tool"], request["args"])
            if (
                op["tool"] == "computer_session_close"
                and request["args"].get("force")
                and not caller.instance_admin
            ):
                return "强制关闭的面板管理员权限已撤销", caller, None
            if op["project_id"]:
                scope = required_scope(op["tool"], request["args"])
                self.authorize(caller, scope, project_id=op["project_id"])
            else:
                iam.require_device(
                    self.store,
                    caller,
                    op["device_id"],
                    manage=op["tool"] != "system_validate",
                    creation=request["project"] if op["tool"] == "system_validate" else None,
                )
        except DevError as exc:
            return exc.message, caller, None
        if not op["project_id"]:
            if op["grant_id"]:
                try:
                    if op["tool"] != "system_validate":
                        return "MCP 不允许设备生命周期操作", caller, None
                    require_role(
                        self.store,
                        caller,
                        "projects.create",
                        device_id=op["device_id"],
                        creation=request["project"],
                    )
                except DevError as exc:
                    return exc.message, caller, None
            return None, caller, None
        project = self.store.one("SELECT * FROM projects WHERE id=?", (op["project_id"],))
        return self._delivery_project_denial(op, request, project, caller, scope), caller, project

    def _delivery_project_denial(self, op, request, project, caller, scope):
        if (
            not project
            or project["root"] != request["project"]["root"]
            or project["device_id"] != op["device_id"]
            or project["alias"] != request["project"].get("alias")
        ):
            return "项目映射在排队期间被删除或修改，未在新的路径执行"
        if "vps_ref" in request:
            denied = self.vps.permission_error(request, op["project_id"])
            if denied:
                return denied
        if request.get("artifact_stage_record") is not None:
            try:
                current = self.vps.artifact_stage_record(self, request["args"], project, caller)
                if current != request["artifact_stage_record"]:
                    return "构建产物已经变化，传包未下发"
            except DevError as exc:
                return exc.message
        if (
            op["tool"] in MUTATING
            and op["tool"] not in PANEL_RUNTIME_TOOLS | {"computer_session_close"}
            and project["mode"] != "write"
            or op["tool"] in PROCESS_TOOLS
            and not project["allow_tasks"]
        ):
            return "排队操作的项目写入/任务权限已撤销"
        # operation_principal resolved the grant's effective scope and projects
        # above, and authorize applied the live role and room action gates.
        if op["grant_id"] and (
            scope not in caller.scopes
            or "*" not in caller.projects
            and op["project_id"] not in caller.projects
        ):
            return "排队操作的 MCP 授权或访问 Profile 已缩小"
        return None

    def _purge_computer(self, now, *, legacy):
        with self.store.lock, self.store.db:
            if legacy:
                return purge_database(
                    self.store.db, "operations", now, limit=MAINTENANCE_MEDIA_BATCH
                )
            # Preserve the existing screenshot TTL for the new encrypted form.
            # This is the same media-only expiry policy, not history retention.
            from hub.operation_history import seal

            rows = self.store.all(
                """SELECT id,result FROM operations
                WHERE media_expires_at IS NOT NULL AND media_expires_at<=?
                ORDER BY media_expires_at LIMIT ?""",
                (now, MAINTENANCE_MEDIA_BATCH),
            )
            for row in rows:
                value = self.operation_result(row)
                scrub_expired(value, now)
                self.store.execute(
                    "UPDATE operations SET result=?,media_expires_at=NULL WHERE id=?",
                    (seal(self.store, json.dumps(value, ensure_ascii=False)), row["id"]),
                )
            return len(rows)

    def _delivery_candidates(self, busy_devices):
        return delivery_candidates.candidates(
            self.store, time.time(), busy_devices, self.delivery_config
        )

    def _device_delivery_refill(self, device_id, seen):
        return delivery_candidates.refill(
            self.store, time.time(), device_id, seen, self.delivery_config.delivery_device_chunk
        )

    async def _audit_hub_error(self, action, exc):
        # A failed audit must not kill a durable background loop.
        with contextlib.suppress(Exception):
            await self.store.run(
                self.store.audit,
                "hub",
                action,
                status="error",
                detail={"type": type(exc).__name__},
            )

    async def _maintenance_phase(self, now, *, legacy):
        submitted = time.monotonic()
        queue_ms = run_ms = None

        def purge():
            nonlocal queue_ms, run_ms
            started = time.monotonic()
            queue_ms = (started - submitted) * 1000
            try:
                return self._purge_computer(now, legacy=legacy)
            finally:
                run_ms = (time.monotonic() - started) * 1000

        try:
            return await self.store.run(purge)
        finally:
            self.delivery_metrics.maintenance(
                (time.monotonic() - submitted) * 1000, queue_ms=queue_ms, run_ms=run_ms
            )

    async def _run_maintenance(self):
        now = time.time()
        for legacy in (True, False):
            try:
                for _ in range(MAINTENANCE_MEDIA_LIMIT // MAINTENANCE_MEDIA_BATCH):
                    if self.stopping:
                        return
                    if await self._maintenance_phase(now, legacy=legacy) < MAINTENANCE_MEDIA_BATCH:
                        break
            except Exception as exc:
                # A failed sweep does not strand the other storage format or
                # terminate the worker. The next cycle reselects durable rows.
                await self._audit_hub_error("maintenance.error", exc)

    async def _maintenance_loop(self):
        # Formerly run inside delivery_loop before candidate selection, where a
        # slow purge delayed every due operation. Give shared writer work a
        # turn between small, independently committed media cleanup phases.
        while not self.stopping:
            await self._run_maintenance()
            await asyncio.sleep(MAINTENANCE_SECONDS)

    def _start_device_deliveries(self, active_devices, rows):
        devices = {}
        for row in rows:
            devices.setdefault(row["device_id"], []).append(row)
        for device, selected in devices.items():
            task = asyncio.create_task(
                self.deliver_device(
                    [row["id"] for row in selected], device_id=device, selected=selected
                ),
                name="device-delivery",
            )
            active_devices[device] = task
            task.add_done_callback(lambda _: self.wake.set())

    async def delivery_loop(self):
        active_devices = {}
        try:
            while not self.stopping:
                self.wake.clear()
                try:
                    for device, task in list(active_devices.items()):
                        if task.done():
                            active_devices.pop(device)
                            # Detaching a socket may cancel its in-flight send.
                            # Only external cancellation should stop this loop.
                            if not task.cancelled():
                                task.result()
                    # A stale candidate is harmless. Preparation rechecks it on
                    # the writer. Selection never retries against that writer.
                    started = time.monotonic()
                    rows = await self.store.run_hint_read(
                        self._delivery_candidates, tuple(active_devices)
                    )
                    self.delivery_metrics.round(
                        len(rows), elapsed_ms=(time.monotonic() - started) * 1000
                    )
                    self._start_device_deliveries(active_devices, rows)
                    if self.stopping:
                        break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await self._audit_hub_error("delivery.error", exc)
                try:
                    await asyncio.wait_for(self.wake.wait(), 1)
                except asyncio.TimeoutError:
                    pass
        finally:
            tasks = list(active_devices.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _delivery_failed(self, identifier, exc):
        with contextlib.suppress(Exception):
            await self.store.run(
                self.store.execute,
                "UPDATE operations SET transport_error=?,next_attempt=? WHERE id=? "
                "AND state IN ('queued','running','reconnecting','cancelling')",
                (
                    "Delivery interrupted: " + type(exc).__name__,
                    time.time() + self.retry_seconds,
                    identifier,
                ),
            )
        # Keep the original durable request and receipt when send outcome is unknown.

    async def _prepare_for_send(self, identifier, *, device_id=None, timing=None):
        # The scheduler already knows an operation's (immutable) device; only
        # direct callers pay for this lookup.
        scheduled_device = device_id
        if device_id is None:
            row = await self.store.run_read(
                self.store.one, "SELECT device_id FROM operations WHERE id=?", (identifier,)
            )
            if row is None:
                return None
            device_id = row["device_id"]
        timing = timing or DeliveryTiming(identifier)
        waited = time.monotonic()
        async with self.device_delivery_lock(device_id):
            timing.add("device_lock_wait", waited)
            return await self.store.run(
                timed_phase(
                    timing,
                    "prepare_queue",
                    "prepare_run",
                    self._prepare_delivery,
                    identifier,
                    retain_source=True,
                    scheduled_device=scheduled_device,
                    timing=timing,
                )
            )

    async def deliver_device(self, ids, *, device_id=None, selected=()):
        # Ordered sends, bounded refills from the durable queue and stage
        # timings; see hub/device_delivery.py. Without device_id (direct
        # callers) the task delivers exactly ids and never refills.
        await DeviceDelivery(self, ids, device_id, selected).run()

    async def deliver(self, id):
        prepared = await self._prepare_for_send(id)
        if prepared is not None:
            await self._send_prepared(id, prepared)

    @staticmethod
    def require_file_options(connection, tool, args):
        if getattr(connection, "file_options_protocol", 0) == 1:
            return
        if tool in {"fs_search", "searches_start"}:
            advanced = bool(args.get("context_lines") or args.get("include_sha256"))
        elif tool == "read":
            advanced = bool((args.get("options") or {}).get("read_snapshot"))
        elif tool in {"edit", "apply_patch"}:
            advanced = any(edit.get("replace_all") for edit in args.get("edits", ())) or any(
                change.get("action") == "edit" for change in args.get("changes", ())
            )
        else:
            return
        if advanced:
            raise DevError(
                "AGENT_FILE_OPTIONS_REQUIRED",
                "当前 Agent 不支持此搜索或编辑选项，请更新 Agent",
                409,
            )

    @staticmethod
    def require_resource_semantics(connection, args):
        options = args.get("options") or {}
        if options.get("max_queue_ms") is not None and (
            getattr(connection, "queue_deadline_protocol", 0) != 1
        ):
            raise DevError(
                "AGENT_RESOURCE_SEMANTICS_REQUIRED",
                "max_queue_ms requires Agent queue deadline protocol 1",
                409,
            )
        advanced = (
            args.get("isolation", "none") == "snapshot"
            or any(
                resource.get("mode") == "read_stable"
                for resource in args.get("resources", [])
                if isinstance(resource, dict)
            )
            or options.get("order", "default") != "default"
            or options.get("wait_policy", "queue") != "queue"
        )
        if advanced and getattr(connection, "resource_semantics_protocol", 0) != 2:
            raise DevError(
                "AGENT_RESOURCE_SEMANTICS_REQUIRED",
                "This operation requires Agent resource semantics protocol 2",
                409,
            )

    @iam.read_decision
    def _delivery_packet_current(self, identifier, device_id, con, packet, source=None):
        # Preparation can overlap an earlier send. Recheck current authority
        # immediately before this packet, without caching an authorization result.
        with self.store.transaction():
            if (
                self.connections.get(device_id) is not con
                or con.unusable
                or not self.connection_authorized(device_id, con)
            ):
                return False
            op = self.store.one(
                "SELECT id,device_id,project_id,actor,grant_id,tool,state,payload,deadline,cancel_requested,accepted_at,attempts,journal_id,space_id,owner_user_id,visibility,created,updated FROM operations WHERE id=?",
                (identifier,),
            )
            if (
                not op
                or op["state"] not in ACTIVE
                or op["device_id"] != device_id
                or (op["journal_id"] and op["journal_id"] != con.journal_id)
            ):
                return False
            if packet["type"] != "call":
                return True
            # A prepared source carries no authorization. A changed ciphertext
            # invalidates this packet, including any stale VPS transport data.
            if source is not None:
                if source[0] != op["payload"]:
                    return False
                request = source[1]
            else:
                request = json.loads(self.store.decrypt(op["payload"]))
            denied, principal, project = self._delivery_authority(op, request)
            denied = denied or self.collaboration.coordination.operation_denial(op)
            panel = not op["grant_id"] and op["actor"].startswith("panel:")
            runtime_requirement = None
            try:
                if project and not denied:
                    self.integrations.guard(op["tool"], request["args"], project, principal)
                policy = remote_execution_denial(
                    op["tool"],
                    request["args"],
                    Principal(op["actor"], "", set(), [], grant_id=op["grant_id"], admin=panel),
                )
                denied = denied or (policy[1] if policy else None)
                require_compatible(getattr(con, "tool_protocol", None), op["tool"])
                self.require_resource_semantics(con, request["args"])
                self.require_file_options(con, op["tool"], request["args"])
                if project and not denied:
                    from hub.project_runtimes import attach_requirement

                    runtime_requirement = attach_requirement(self, packet, principal, project, con)
                if (
                    request.get("bounded_execution") is not None
                    and getattr(con, "bounded_execution_protocol", 0) != 1
                ):
                    raise DevError(
                        "AGENT_BOUNDED_EXECUTION_REQUIRED",
                        "当前连接不能确认原有界命令预算，禁止重投执行",
                        409,
                    )
            except DevError as exc:
                denied = denied or exc.message
            expired = bool(op["deadline"] and time.time() > op["deadline"])
            if (
                denied
                or expired
                or op["cancel_requested"]
                or op["accepted_at"]
                or not op["attempts"]
            ):
                # The preparation decision is durable; never reinterpret an
                # earlier ambiguous attempt as definitely not sent. Next tick
                # reconciles this same ID through the existing probe/cancel path.
                self.store.execute(
                    "UPDATE operations SET next_attempt=? WHERE id=?", (time.time(), identifier)
                )
                return False
            scopes = (
                sorted(role_project_scopes(self.store, principal, op["project_id"]))
                if op["project_id"]
                else []
            )
            if "_coding_scopes" in packet["project"]:
                packet["project"]["_coding_scopes"] = scopes
            if op["tool"] in COMPUTER_TOOLS:
                packet["project"]["_computer_admin"] = principal.instance_admin
            packet["integration_context"] = {
                "owner": "grant:" + op["grant_id"] if op["grant_id"] else op["actor"],
                "admin": principal.admin,
                "device_id": op["device_id"],
                "scopes": scopes,
                "runtime_requirement": runtime_requirement,
            }
            from hub.project_views import prepare_view_packet

            prepare_view_packet(self, packet, principal, con)
            packet["execution_policy"] = hub_execution_policy(panel=panel)
            packet["response_bytes"] = READ_BATCH_PAYLOAD_BYTES
            packet["not_after"] = op["deadline"]
            self.diagnostics.record(identifier, "dispatched")
            return True

    async def _send_prepared(self, identifier, prepared, *, timing=None):
        """Send each prepared packet; False when the final fence withheld one."""
        device_id, con, packets, *source = prepared
        timing = timing or DeliveryTiming(identifier)
        for packet in packets:
            requested = time.monotonic()
            send_started = None

            async def current(packet=packet, requested=requested):
                nonlocal send_started
                # This final current-authority fence holds the socket send
                # lock. It must not strand receipt ACKs behind normal DB work.
                timing.add("send_lock_wait", requested)
                allowed = await self.store.run_control(
                    timed_phase(
                        timing,
                        "fence_queue",
                        "fence_run",
                        self._delivery_packet_current,
                        identifier,
                        device_id,
                        con,
                        packet,
                        *source,
                    )
                )
                if allowed:
                    send_started = time.monotonic()
                return allowed

            try:
                if not await con.send(packet, before_send=current):
                    return False
            except (ConnectionError, TimeoutError):
                # Registration/detach already rescheduled work for the current
                # peer. Do not replace its durable due time with old backoff.
                if self.connections.get(device_id) is not con:
                    return False
                raise
            finally:
                if send_started is not None:
                    timing.add("send", send_started)
        return True

    @iam.read_decision
    def _decode_delivery_request(self, op, timing):
        raw = self.store.decrypt_bytes(op["payload"])
        if timing is not None:
            timing.payload_bytes = len(raw)
        request = json.loads(raw.decode("utf-8"))
        del raw
        if (
            not isinstance(request, dict)
            or request.get("tool") != op["tool"]
            or not isinstance(request.get("args"), dict)
            or not isinstance(request.get("project"), dict)
            or not isinstance(request["project"].get("root"), str)
            or op["tool"] not in TOOLS
            and op["tool"] != "system_validate"
            and op["tool"] not in DEVICE_ACTIONS
        ):
            raise ValueError("Invalid durable request")
        return request

    def _validate_delivery_connection(self, op, request, con, project, delivery_principal, denied):
        """Check the negotiated connection and attach any first-send runtime requirement."""
        validate_call_epoch(op["tool"], request.get("tool_contract_version"))
        require_compatible(getattr(con, "tool_protocol", None), op["tool"])
        self.require_resource_semantics(con, request["args"])
        self.require_file_options(con, op["tool"], request["args"])
        if not op["accepted_at"] and project and not denied:
            from hub.project_runtimes import attach_requirement

            request["integration_context"]["runtime_requirement"] = attach_requirement(
                self, request, delivery_principal, project, con
            )
        if (
            request.get("bounded_execution") is not None
            and getattr(con, "bounded_execution_protocol", 0) != 1
        ):
            raise DevError(
                "AGENT_BOUNDED_EXECUTION_REQUIRED",
                "当前连接不能确认原有界命令预算，禁止重投执行",
                409,
            )

    def _prepare_delivery(self, id, *, retain_source=False, scheduled_device=None, timing=None):
        # Reuse existing authorization memoization only within this synchronous
        # phase. Every write invalidates it; no decision survives the next await.
        packets = []
        with self.store.lock:
            op = self.store.one(
                "SELECT id,device_id,project_id,actor,grant_id,tool,state,payload,deadline,cancel_requested,accepted_at,attempts,journal_id,space_id,owner_user_id,visibility,created,updated,next_attempt FROM operations WHERE id=?",
                (id,),
            )
            if not op or op["state"] not in ACTIVE:
                return
            now = time.time()
            if scheduled_device is not None and (
                op["device_id"] != scheduled_device or op["next_attempt"] > now
            ):
                return
            if not op["payload"]:
                return
            if timing is not None:
                timing.attempts = op["attempts"]
            try:
                request = self._decode_delivery_request(op, timing)
            except Exception:
                self.complete(
                    op,
                    {
                        "ok": False,
                        "error": {
                            "code": "RECOVERY_DATA_INVALID",
                            "message": "持久请求无法解密，请检查 Hub 数据库与 master.key 是否配套",
                        },
                    },
                )
                return
            denied, delivery_principal, project = self._delivery_authority(op, request)
            self._remember_evidence_context(
                id,
                payload={
                    "project": {"root": request["project"].get("root", "")},
                    "args": {"workspace_id": request["args"].get("workspace_id")},
                },
                principal=delivery_principal if not denied else None,
                project=project if not denied else None,
                tool=op["tool"],
            )
            denied = denied or self.collaboration.coordination.operation_denial(op)
            if retain_source:
                source = (op["payload"], request)
                # Assembly replaces envelope fields and only mutates the
                # project copy. Keep the original decoded request for fencing.
                request = {**request, "project": dict(request["project"])}
            # Never trust a client-supplied origin, UA or project field. Durable
            # actor/grant columns originate from Auth, not tool arguments.
            panel = not op["grant_id"] and op["actor"].startswith("panel:")
            delivery_scopes = []
            if not denied and project:
                try:
                    delivery_scopes = sorted(
                        role_project_scopes(self.store, delivery_principal, project["id"])
                    )
                except DevError as exc:
                    denied = exc.message
            if "_coding_scopes" in request["project"]:
                request["project"]["_coding_scopes"] = delivery_scopes
            request["integration_context"] = {
                "owner": "grant:" + op["grant_id"] if op["grant_id"] else op["actor"],
                "admin": bool(delivery_principal and delivery_principal.admin),
                "device_id": op["device_id"],
                "scopes": delivery_scopes,
            }
            if not op["accepted_at"] and project and not denied and op["tool"] in TOOLS:
                try:
                    self.integrations.guard(
                        op["tool"], request["args"], project, delivery_principal
                    )
                except DevError as exc:
                    denied = exc.message
            request.update(
                execution_policy=hub_execution_policy(panel=panel),
                response_bytes=READ_BATCH_PAYLOAD_BYTES,
            )
            policy_denied = None
            if not op["accepted_at"]:
                policy_code = "CODEX_REMOTE_DISABLED"
                try:
                    policy_denial = remote_execution_denial(
                        op["tool"],
                        request["args"],
                        Principal(op["actor"], "", set(), [], grant_id=op["grant_id"], admin=panel),
                    )
                    if policy_denial:
                        policy_code, policy_denied = policy_denial
                except DevError as exc:
                    # Missing grammar/analysis limits are terminal for unsent work,
                    # not a transport fault that should remain queued forever.
                    policy_code, policy_denied = exc.code, exc.message
                if policy_denied and not op["attempts"]:
                    self.complete(
                        op, {"ok": False, "error": {"code": policy_code, "message": policy_denied}}
                    )
                    return
                denied = denied or policy_denied
            # Already accepted/ambiguous work is probed, never silently replayed or killed.
            expired = bool(op["deadline"] and now > op["deadline"])
            if not op["attempts"] and (expired or denied or op["cancel_requested"]):
                code = (
                    "AUTHORIZATION_CHANGED"
                    if denied
                    else "CANCELLED"
                    if op["cancel_requested"]
                    else "QUEUE_EXPIRED"
                )
                self.complete(
                    op,
                    {
                        "ok": False,
                        "error": {
                            "code": code,
                            "message": denied or "排队操作已取消或超过首次执行期限；没有执行",
                        },
                    },
                )
                return
            con = self.connections.get(op["device_id"])
            if not con or not self.online(op["device_id"]):
                self.store.execute(
                    "UPDATE operations SET next_attempt=? WHERE id=?",
                    (now + self.retry_seconds, id),
                )
                if timing is not None:
                    timing.kind = "offline_backoff"
                return
            try:
                self._validate_delivery_connection(
                    op, request, con, project, delivery_principal, denied
                )
            except DevError as exc:
                if not op["attempts"]:
                    self.complete(
                        op, {"ok": False, "error": {"code": exc.code, "message": exc.message}}
                    )
                    return
                # An older send may have executed: recover its receipt, not a
                # newly interpreted call under changed tool semantics.
                denied = denied or exc.message
            if op.get("journal_id") and op["journal_id"] != con.journal_id:
                self.complete(
                    op,
                    {
                        "ok": False,
                        "error": {
                            "code": "JOURNAL_CHANGED",
                            "message": "Agent 操作账本已变化，不能证明旧操作是否执行；停止重放，请检查本机结果",
                        },
                    },
                )
                return
            self.store.execute(
                "UPDATE operations SET next_attempt=? WHERE id=?",
                (now + (15 if op["accepted_at"] else self.retry_seconds), id),
            )
            # Commit the send decision without holding the global admission lock
            # across network I/O. Another device/HTTP caller must not wait for a
            # half-open home connection. A concurrent cancel is durable and follows
            # the same operation; it cannot be mistaken for an unsent cancellation.
            if op["cancel_requested"]:
                packets.append({"type": "cancel", "id": id})
            elif denied and op["attempts"] and getattr(con, "cancel_pending_protocol", 0) == 1:
                # A capability-gated conditional fence is safe even if the
                # accepted/started ACK was lost. The Agent ignores it once
                # running; never turn revocation into an unconditional kill.
                packets.append({"type": "cancel_pending", "id": id})
            if op["accepted_at"] or expired or denied or op["cancel_requested"] and op["attempts"]:
                packets.append({"type": "probe", "id": id})
            else:
                if "vps_ref" in request or op["tool"] == "ssh_exec":
                    from hub.vps_connection import require_vps_capability
                    from shared.vps_transport import (
                        VpsTransportContract,
                        decode_legacy_ssh_request,
                    )

                    try:
                        if "vps_ref" in request:
                            request = self.vps.transport(request, op["project_id"], agent=con)
                        else:
                            require_vps_capability(con, "exec", device_online=True)
                            cleaned_args = decode_legacy_ssh_request(request["args"])
                            request = {
                                **request,
                                "args": cleaned_args,
                                "vps_transport": VpsTransportContract().model_dump(),
                            }
                    except DevError as exc:
                        if op["attempts"]:
                            # An earlier send may already have executed. Recover
                            # that journal result instead of claiming no execution.
                            packets.append({"type": "probe", "id": id})
                        else:
                            self.complete(
                                op,
                                {"ok": False, "error": {"code": exc.code, "message": exc.message}},
                            )
                        request = None
                if request is not None:
                    request = self._delivery_wire_request(op["tool"], request, con)
                    self.store.execute(
                        "UPDATE operations SET attempts=attempts+1,journal_id=COALESCE(journal_id,?),updated=? WHERE id=?",
                        (con.journal_id, now, id),
                    )
                    packets.append(
                        {
                            "type": "call",
                            "id": id,
                            **request,
                            "not_after": op["deadline"],
                            "tool_contract_version": request.get("tool_contract_version", 1),
                        }
                    )
        if retain_source:
            return op["device_id"], con, packets, source
        return op["device_id"], con, packets

    @staticmethod
    def _delivery_wire_request(tool, request, con):
        # Match legacy wire models without changing the retained request.
        if tool == "exec" and getattr(con, "resource_semantics_protocol", 0) != 2:
            request = {**request, "args": dict(request["args"])}
            for field in ("isolation", "snapshot_artifacts", "options"):
                request["args"].pop(field, None)
        if (
            tool == "read"
            and getattr(con, "file_options_protocol", 0) != 1
            and "include_knowledge" in (request["args"].get("options") or {})
        ):
            options = dict(request["args"]["options"])
            options.pop("include_knowledge")
            request = {**request, "args": {**request["args"], "options": options}}
        if tool == "fs_tree" and getattr(con, "tree_options_protocol", 0) != 1:
            request = {
                **request,
                "args": {
                    key: value
                    for key, value in request["args"].items()
                    if key not in {"scope", "per_dir"}
                },
            }
        return request

    @staticmethod
    def _annotate_completion_result(op, result):
        if result["ok"] and isinstance(result.get("data"), dict) and "exit_code" in result["data"]:
            data = dict(result["data"])
            for key in ("runtime_cleanup", "runtime_outcome", "output_capture"):
                if key in data and not isinstance(data[key], dict):
                    data[key] = {
                        "state": "unconfirmed",
                        "pending": True,
                        "code": "INVALID_RUNTIME_RESULT",
                        "complete": False,
                    }
            data["command_ok"] = (
                type(data["exit_code"]) is int
                and data["exit_code"] == 0
                and not data.get("timed_out")
                and not data.get("cancelled")
                and not (data.get("runtime_cleanup") or {}).get("pending")
                and (data.get("output_capture") or {}).get("complete", True)
                and (data.get("runtime_outcome") or {}).get("state", "confirmed") == "confirmed"
            )
            from shared.runtime_results import failure_context

            data["failure_context"] = failure_context(
                data=data, operation_id=op["id"], source="hub_operation_receipt"
            )
            result = {**result, "data": data}
        elif not result["ok"] and op["tool"] in {
            "read",
            "write",
            "edit",
            "exec",
            "fs_read",
            "fs_write",
            "fs_edit",
            "shell_exec",
            "tasks_run",
            "validation_run",
        }:
            from shared.runtime_results import failure_context

            result = {
                **result,
                "error": {
                    **(result.get("error") or {}),
                    "failure_context": failure_context(
                        error=result.get("error"),
                        operation_id=op["id"],
                        source="codepier_operation_error",
                    ),
                },
            }
        return result

    @staticmethod
    def _normalize_agent_completion(result):
        if (
            not isinstance(result, dict)
            or type(result.get("ok")) is not bool
            or result.get("data") is not None
            and not isinstance(result["data"], dict)
            or result.get("error") is not None
            and not isinstance(result["error"], dict)
            or isinstance(result.get("error"), dict)
            and any(
                k in result["error"] and not isinstance(result["error"][k], str)
                for k in ("code", "message")
            )
        ):
            result = {
                "ok": False,
                "error": {
                    "code": "INVALID_AGENT_RESULT",
                    "message": "Agent 返回的结果格式无效，请检查本机执行结果",
                },
            }
        return result

    def _register_artifact_completion(self, op, result):
        if op["tool"] == "artifacts_register" and result["ok"]:
            try:
                self.artifacts.register_result(op, result.get("data") or {})
            except DevError as exc:
                result = {
                    "ok": False,
                    "error": {"code": exc.code, "message": exc.message, **exc.details},
                }
        return result

    def complete(self, op, result):
        # Callers may hold an old row while a newer result/output was committed.
        op = self.store.one("SELECT * FROM operations WHERE id=?", (op["id"],))
        if not op:
            return
        if op["state"] in {"succeeded", "failed", "cancelled"}:
            return
        result = self._normalize_agent_completion(result)
        result = self._annotate_completion_result(op, result)
        artifact_stage = self.vps.is_artifact_stage(op)
        result = self.vps.validate_artifact_receipt(op, result, artifact_stage)
        self.integrations.complete(op, result)
        result = self._register_artifact_completion(op, result)
        self.diagnostics.ingest(op["id"], result.get("trace"))
        encoded = json.dumps(result, ensure_ascii=False)
        from hub.operation_history import seal, unseal

        if unseal(self.store, op["result"]) == encoded:
            return
        data = result.get("data") or {}
        media_expiry = data.get("computer_expires_at")
        if type(media_expiry) not in (int, float) or not (
            op["tool"].startswith("computer_") or op["tool"] in {"browser_snapshot", "read"}
        ):
            media_expiry = None
        error = result.get("error") or {}
        state = "succeeded" if result["ok"] else "failed"
        if error.get("code") in {
            "ARTIFACT_BINDING_UNAVAILABLE",
            "INTERRUPTED",
            "JOURNAL_CHANGED",
            "RECOVERY_DATA_INVALID",
            "INVALID_AGENT_RESULT",
            "DURABILITY_UNCONFIRMED",
            "WRITE_OUTCOME_UNCONFIRMED",
            "STAGING_CLEANUP_UNCONFIRMED",
            "VPS_STAGE_COMMIT_UNKNOWN",
            "COMPUTER_ACTION_UNCERTAIN",
            "BROWSER_ACTION_UNCERTAIN",
            "RUNTIME_CONTROL_UNCERTAIN",
            "RUNTIME_CREATION_UNCERTAIN",
            "RUNTIME_CLEANUP_PENDING",
            "RUNTIME_OPERATION_REQUIRES_RECOVERY",
        }:
            state = "needs_review"
        elif error.get("code") == "CANCELLED" or data.get("cancelled"):
            state = "cancelled"
        elif (
            op["tool"]
            in {
                "tasks_run",
                "shell_exec",
                "ssh_exec",
                "vps_exec",
                "exec",
                "validation_run",
                "git_status",
                "git_diff",
                "git_log",
            }
            and result["ok"]
            and not artifact_stage
        ):
            if not data.get("command_ok", False):
                state = "failed"
                error = {
                    "message": "运行时清理结果尚未确认；请查询原操作"
                    if data.get("runtime_cleanup", {}).get("pending")
                    else "项目命令执行超时"
                    if data.get("timed_out")
                    else "项目命令输出未完整收集；请查询原操作，勿盲目重试"
                    if (data.get("output_capture") or {}).get("complete") is False
                    else f"项目命令退出码 {data.get('exit_code')}；请查看原操作输出"
                }
        if (
            isinstance(data.get("runtime_cleanup"), dict)
            and data["runtime_cleanup"].get("pending")
            or isinstance(data.get("runtime_outcome"), dict)
            and data["runtime_outcome"].get("state") == "unconfirmed"
        ):
            state = "needs_review"
        if (
            op["tool"] == "agent_roots_set"
            and result["ok"]
            and (data.get("state") == "needs_review" or data.get("outcome_confirmed") is False)
        ):
            state = "needs_review"
        if op["tool"] in COMPUTER_TOOLS and data.get("native_is_error"):
            state = "needs_review" if data.get("action_outcome") == "uncertain" else "failed"
            error = {"message": "原生桌面工具报错；检查本机权限与界面，勿盲目重放输入"}
        if op["tool"] in {"apply_patch", "edit"} and data.get("success") is False:
            state = "needs_review" if data.get("outcome") == "partial" else "failed"
            error = data.get("error") or {"message": "批量补丁未完成，请核查备份与回滚结果"}
        # Persist the terminal result and exact-subscription completion hint
        # atomically. A failed outbox write must leave the original operation
        # recoverable; unrelated evidence/audit failures stay outside this unit.
        with self.store.transaction():
            current = self.store.one(
                "SELECT id,state,output,output_seq FROM operations WHERE id=?", (op["id"],)
            )
            if not current or current["state"] in {"succeeded", "failed", "cancelled"}:
                return
            previous, _ = self.outputs.read(current)
            output = str(data.get("output", previous))[-131072:]
            pending_binding = (
                self.artifacts.pending_binding(op)
                if state == "needs_review" and op["tool"] == "artifacts_register"
                else None
            )
            changed = self.store.execute(
                "UPDATE operations SET state=?,result=?,error=?,output=?,terminal_output_chars=?,updated=?,output_seq=output_seq+?,media_expires_at=?,payload=?,transport_error=NULL WHERE id=? AND state NOT IN ('succeeded','failed','cancelled')",
                (
                    state,
                    seal(self.store, encoded),
                    error.get("message"),
                    seal(self.store, output),
                    len(output),
                    time.time(),
                    int(output != previous),
                    media_expiry,
                    pending_binding,
                    op["id"],
                ),
            )
            if not changed.rowcount:
                return
            self.outputs.discard(op["id"])
            # Passive/offline collaboration services may have no event adapter.
            # Completion must still commit; configured adapters retain the atomic outbox.
            if self.collaboration.events is not None:
                self.collaboration.events.operation_completed(op["id"])
        self._finalize_completion(op, result, state, error, data)

    def _finalize_completion(self, op, result, state, error, data):
        # Capture only non-secret completion evidence from the old in-memory
        # request. The durable encrypted payload was already cleared above.
        ctx = self._evidence_contexts.pop(op["id"], None)
        evidence_kwargs = {"state": state, "completed_at": time.time()}
        try:
            if ctx is not None:
                cached_payload, cached_principal, cached_project, cached_epoch = ctx
                evidence_kwargs["payload"] = cached_payload
                if cached_epoch == self.store.epoch_stamp():
                    evidence_kwargs["principal"] = cached_principal
                    evidence_kwargs["project"] = cached_project
            self.diagnostics.connection.completed(op, result, **evidence_kwargs)
        except Exception:
            self.diagnostics.connection.write_errors += 1
        # Notify after commit, even if auxiliary auditing subsequently fails.
        self.notify_operation(op["id"])
        try:
            admission_meta = json.loads(op.get("args_summary") or "{}").get("_log") or {}
            effect = admission_meta.get("source_effect", "possible")
        except (AttributeError, TypeError, ValueError):
            effect = "possible"
        snapshot = data.get("snapshot_execution") or {}
        if not (
            effect == "snapshot_scoped"
            and state == "succeeded"
            and isinstance(snapshot, dict)
            and snapshot.get("mode") == "copy_on_write"
            and snapshot.get("retained") is False
        ):
            self.store.after_commit(
                lambda: self.knowledge_maintenance.nudge(
                    op.get("project_id"), op["device_id"], op["tool"]
                )
            )
        self.store.audit(
            op["actor"],
            op["tool"],
            op["id"],
            state,
            {
                "operation_id": op["id"],
                "duration_ms": round((time.time() - op["created"]) * 1000),
                "error": error.get("message"),
                "path": data.get("path"),
                "backup_id": data.get("backup_id"),
                "exit_code": data.get("exit_code"),
            },
            target_kind="operation",
        )
        self.diagnostics.record(
            op["id"], "hub_completed", detail=baseline_completion_detail(result)
        )
        self._publish_operation(op["id"], state, tool=op["tool"], exit_code=data.get("exit_code"))
        self.store.after_commit(lambda: self.on_loop(self._resolve_result, op["id"], result))

    def _resolve_result(self, identifier, result):
        future = self.futures.pop(identifier, None)
        if future and not future.done():
            self._signal_owner(future, self._set_result, future, result)

    @staticmethod
    def _set_result(future, result):
        if not future.done():
            future.set_result(result)

    def _receive_operation_event(self, device_id, connection, data, *, authenticated=False):
        if self.connections.get(device_id) is not connection or (
            not authenticated and not self.connection_authorized(device_id, connection)
        ):
            return None
        kind, id = data.get("type"), data.get("id")
        op = self.store.one(
            """SELECT id,project_id,device_id,tool,grant_id,state,journal_id,output_seq,
            accepted_at,cancel_requested,deadline,created,updated,space_id,owner_user_id,
            visibility,args_summary
            FROM operations WHERE id=? AND device_id=?""",
            (id, device_id),
        )
        if not op:
            if kind == "result" and isinstance(id, str):
                return {"type": "ack", "id": id}
            return None
        if op["journal_id"] and op["journal_id"] != connection.journal_id:
            # Outbox replay races with the delivery worker after hello.
            # Apply the same epoch fence to inbound events as to calls.
            self.complete(
                op,
                {
                    "ok": False,
                    "error": {
                        "code": "JOURNAL_CHANGED",
                        "message": "Agent 操作账本已变化，不能证明旧操作结果；请检查本机",
                    },
                },
            )
            if kind == "result":
                return {"type": "ack", "id": id}
            return None
        if kind == "trace":
            self.diagnostics.ingest(id, data.get("trace"))
            self.publish("trace", {"id": id}, audience=self._operation_audience(op))
            return None
        if kind in {"accepted", "started"} and op["state"] in ACTIVE:
            now = time.time()
            self.store.execute(
                "UPDATE operations SET last_operation_verified_at=? WHERE id=?", (now, id)
            )
            state = (
                "cancelling"
                if op["cancel_requested"]
                else "running"
                if kind == "started" or op["state"] == "running"
                else "queued"
            )
            self.store.execute(
                "UPDATE operations SET accepted_at=COALESCE(accepted_at,?),state=?,transport_error=NULL,updated=? WHERE id=?",
                (now, state, now, id),
            )
            self._publish_operation(
                id,
                state,
                tool=op["tool"],
                row={**op, "state": state, "accepted_at": op["accepted_at"] or now, "updated": now},
            )
        elif kind == "status" and op["state"] in ACTIVE:
            if data.get("status") in {"running", "accepted"}:
                self.store.execute(
                    "UPDATE operations SET last_operation_verified_at=? WHERE id=?",
                    (time.time(), id),
                )
                state = (
                    "cancelling"
                    if op["cancel_requested"]
                    else "running"
                    if data["status"] == "running" or op["state"] == "running"
                    else "queued"
                )
                self.store.execute(
                    "UPDATE operations SET accepted_at=COALESCE(accepted_at,?),state=?,transport_error=NULL WHERE id=?",
                    (time.time(), state, id),
                )
            elif data.get("status") in {"missing", "retryable"}:
                # retryable is issued only for a read or a command that had
                # not started before an Agent restart. Never rerun side effects.
                if data["status"] == "missing" and op["accepted_at"]:
                    self.complete(
                        op,
                        {
                            "ok": False,
                            "error": {
                                "code": "JOURNAL_CHANGED",
                                "message": "Agent 找不到已确认接收的操作记录；请检查本机，不自动重跑",
                            },
                        },
                    )
                elif op["cancel_requested"] or op["deadline"] and time.time() > op["deadline"]:
                    self.complete(
                        op,
                        {
                            "ok": False,
                            "error": {
                                "code": "CANCELLED" if op["cancel_requested"] else "QUEUE_EXPIRED",
                                "message": "Agent 确认没有开始执行，该排队操作已取消或过期",
                            },
                        },
                    )
                else:
                    # Revalidate current permissions in deliver() before replay.
                    self.store.execute(
                        "UPDATE operations SET accepted_at=NULL,next_attempt=0,state='queued',attempts=0 WHERE id=?",
                        (id,),
                    )
                    self.wake_delivery()
        elif (
            kind == "output"
            and op["tool"] in PROCESS_TOOLS
            and op["state"] in ACTIVE | {"unknown", "needs_review"}
        ):
            if self.outputs.receive(id, data):
                self.publish("output", {"id": id}, audience=self._operation_audience(op))
        elif kind == "result":
            result = data.get("result")
            self.complete(op, result)
            current = self.store.one("SELECT state FROM operations WHERE id=?", (id,))
            if (
                op["state"] not in {"succeeded", "failed", "cancelled"}
                and current
                and current["state"] in {"succeeded", "failed", "cancelled"}
                and isinstance(result, dict)
                and type(result.get("ok")) is bool
            ):
                self.store.execute(
                    "UPDATE operations SET last_operation_verified_at=? WHERE id=?",
                    (time.time(), id),
                )
            return {"type": "ack", "id": id}

    @staticmethod
    def _read_scheduler_heartbeat(connection, info, data):
        from hub.scheduler_settings import public_snapshot

        changed = False
        snapshot = public_snapshot(data.get("scheduler"))
        if snapshot is not None:
            connection.runtime_snapshot = snapshot
        scheduler_error = data.get("scheduler_error")
        if scheduler_error in (
            "",
            "SCHEDULER_SETTINGS_INVALID",
        ) and scheduler_error != info.get("scheduler_error"):
            info["scheduler_error"] = scheduler_error
            changed = True
        reported_revision = data.get("scheduler_revision")
        if (
            isinstance(reported_revision, str)
            and len(reported_revision) == 64
            and all(char in "0123456789abcdef" for char in reported_revision)
            and reported_revision != info.get("scheduler_revision")
        ):
            info["scheduler_revision"] = reported_revision
            changed = True
        return changed

    def _heartbeat(self, device_id, connection, info, data, *, authenticated=False):
        if self.connections.get(device_id) is not connection or (
            not authenticated and not self.connection_authorized(device_id, connection)
        ):
            return
        changed = False
        build = data.get("build")
        if (
            isinstance(build, dict)
            and len(json.dumps(build)) <= 12000
            and build != info.get("build")
        ):
            info["build"] = build
            changed = True
        actions = data.get("device_actions")
        if (
            isinstance(actions, list)
            and len(actions) <= 16
            and all(isinstance(x, str) and len(x) <= 100 for x in actions)
        ):
            normalized_actions = sorted(set(actions) & DEVICE_ACTIONS)
            if normalized_actions != info.get("device_actions"):
                info["device_actions"] = normalized_actions
                changed = True
        management = public_management(data.get("management"))
        if management != info.get("management"):
            info["management"] = management
            changed = True
        desired = None
        if getattr(connection, "scheduler_protocol", 0) == 1:
            from hub.scheduler_settings import packet

            changed = self._read_scheduler_heartbeat(connection, info, data) or changed
            try:
                candidate = packet(self.store, device_id)
                if candidate["revision"] != info.get("scheduler_revision"):
                    desired = candidate
                from hub.admission_policy import AdmissionWindow

                if not hasattr(connection, "admission"):
                    connection.admission = AdmissionWindow()
                # Never reuse info["scheduler"] or an old revision when this
                # heartbeat omits data. Only this current authenticated sample
                # can refresh the in-memory receipt timestamp.
                connection.admission.observe(
                    data.get("scheduler"),
                    data.get("admission") if data.get("scheduler_error", "") == "" else None,
                    data.get("scheduler_revision"),
                    candidate["revision"],
                    time.monotonic(),
                )
            except DevError:
                pass
        if changed:
            self.store.execute(
                "UPDATE devices SET info=? WHERE id=?",
                (json.dumps(info, ensure_ascii=False), device_id),
                security_write=False,
            )
        return desired

    def _touch_agent(self, device_id, connection):
        if self.connections.get(device_id) is not connection or not self.connection_authorized(
            device_id, connection
        ):
            return False
        connection.last_seen = time.time()
        if (
            connection.last_seen - getattr(connection, "_persisted_last_seen", 0)
            >= PRESENCE_PERSIST_INTERVAL
        ):
            self._upsert_device_presence(
                device_id,
                connection.last_seen,
                getattr(connection, "runtime_snapshot", None),
            )
            connection._persisted_last_seen = connection.last_seen
        return True

    def _register_agent(self, device_id, connection, info, device):
        if not self._touch_agent(device_id, connection):
            return False
        with self.store.lock, self.store.db:
            self.store.execute(
                "UPDATE devices SET info=? WHERE id=?",
                (json.dumps(info, ensure_ascii=False), device_id),
                security_write=False,
            )
            self.store.execute(
                "UPDATE operations SET next_attempt=0 WHERE device_id=? AND state IN ('queued','running','reconnecting','cancelling')",
                (device_id,),
            )
            self.store.audit(
                "device:" + device["name"], "device.connected", device_id, target_kind="device"
            )
            self.store.after_commit(lambda: self._publish_registration(device_id, connection, info))
        return True

    def _publish_registration(self, device_id, connection, info):
        if self.connections.get(device_id) is not connection:
            return
        connection.registration = (time.time(), dict(info))
        self.publish("device", {"id": device_id, "online": True})
        self.wake_delivery()

    def _receive_agent_frame(self, device_id, connection, info, data):
        """One queued phase per authenticated frame, in wire receive order.

        Keep existing transaction boundaries: a completion may already be
        durable when auxiliary audit work fails. ACKs leave this phase only
        after its normal persistence path completes. Async native/artifact
        receivers stay on their owning event loop after this current fence.
        """
        if not self._touch_agent(device_id, connection):
            return False, None
        kind = data.get("type")
        if kind == "heartbeat":
            return True, self._heartbeat(device_id, connection, info, data, authenticated=True)
        if kind in {"computer_approval", "computer_approval_closed"}:
            self.computer_approvals.receive(device_id, connection, data)
            return True, None
        if kind in {"native_reply", "native_sync", "artifact_chunk"}:
            return True, None
        return True, self._receive_operation_event(device_id, connection, data, authenticated=True)

    def _receive_timed_receipt(self, device_id, connection, info, data, unpack_ms, queued_at):
        started = time.monotonic()
        current, reply = self._receive_agent_frame(device_id, connection, info, data)
        if current:
            self.delivery_metrics.receipt(
                data["type"],
                unpack_ms,
                (started - queued_at) * 1000,
                (time.monotonic() - started) * 1000,
            )
        return current, reply

    @staticmethod
    async def _read_wire_frame(websocket, channel):
        packet = await asyncio.wait_for(websocket.receive_text(), 45)
        started = time.monotonic()
        data = await unpack_channel(channel, packet)
        return data, (time.monotonic() - started) * 1000

    async def _submit_control_frame(self, device_id, connection, info, data, unpack_ms):
        if data.get("type") in ("accepted", "started", "status", "result"):
            return await self.store.run_control(
                self._receive_timed_receipt,
                device_id,
                connection,
                info,
                data,
                unpack_ms,
                time.monotonic(),
            )
        return await self.store.run_control(
            self._receive_agent_frame, device_id, connection, info, data
        )

    @staticmethod
    def _read_agent_protocol(connection, hello):
        from hub.project_runtimes import parse_advertisement

        def version(name, accepted):
            value = hello.get(name)
            return value if type(value) is int and value in accepted else 0

        connection.tool_protocol = negotiate(hello)
        for name, accepted in (
            ("file_options_protocol", (1,)),
            ("queue_deadline_protocol", (1,)),
            ("resource_semantics_protocol", (2,)),
            ("project_view_protocol", (1,)),
            ("cancel_pending_protocol", (1,)),
            ("bounded_execution_protocol", (1,)),
            ("scheduler_protocol", (1,)),
            ("native_chat_protocol", (1, 2, 3)),
        ):
            setattr(connection, name, version(name, accepted))
        tree = hello.get("tree_options_protocol")
        connection.tree_options_protocol = tree if type(tree) is int else 0
        connection.native_protocol = 1 if hello.get("native_protocol") == 1 else 0
        connection.project_runtime_protocol, connection.project_runtime_profiles = (
            parse_advertisement(hello)
        )
        from hub.vps_connection import parse_agent_vps_ssh

        connection.agent_vps_ssh = parse_agent_vps_ssh(hello)
        connection.journal_id = hello.get("journal_id")
        connection.protocol = hello.get("delivery_protocol", 1)
        if (
            type(connection.protocol) is not int
            or connection.protocol != 2
            or not isinstance(connection.journal_id, str)
            or not 1 <= len(connection.journal_id) <= 128
        ):
            raise ValueError("Agent must support durable delivery protocol 2 with a journal ID")

    def _handshake_available(self):
        # Only a peer that proved possession of its device key reaches this
        # limit. Allow a burst of 16 registrations, then replenish at 8/s.
        now = time.monotonic()
        self._handshake_tokens = min(
            16, self._handshake_tokens + (now - self._handshake_updated) * 8
        )
        self._handshake_updated = now
        if self._handshake_tokens < 1:
            return False
        self._handshake_tokens -= 1
        return True

    async def _admit_agent_handshake(self, connection, device_id):
        if self.stopping:
            return False
        if not self._handshake_available():
            await connection.send({"type": "going_away", "reconnect_window_seconds": 10})
            return False
        return await self.store.run(self.connection_authorized, device_id, connection)

    @staticmethod
    def _read_agent_hello_metadata(connection, hello, info):
        if type(hello.get("computer_enabled")) is bool:
            info["computer_enabled"] = hello["computer_enabled"]
        capabilities = hello.get("capabilities")
        if (
            isinstance(capabilities, list)
            and len(capabilities) <= 256
            and all(isinstance(x, str) and len(x) <= 100 for x in capabilities)
        ):
            info["capabilities"] = capabilities
        actions = hello.get("device_actions")
        if (
            isinstance(actions, list)
            and len(actions) <= 16
            and all(isinstance(x, str) and len(x) <= 100 for x in actions)
        ):
            info["device_actions"] = sorted(set(actions) & DEVICE_ACTIONS)
        info["management"] = public_management(hello.get("management"))
        info["cancel_pending_protocol"] = connection.cancel_pending_protocol
        info["bounded_execution_protocol"] = connection.bounded_execution_protocol
        connection.native_security_protocol = 1 if hello.get("native_security_protocol") == 1 else 0
        info["native_security_protocol"] = connection.native_security_protocol
        info["native_protocol"] = connection.native_protocol
        info["scheduler_protocol"] = connection.scheduler_protocol
        info["resource_semantics_protocol"] = connection.resource_semantics_protocol
        info["native_chat_protocol"] = connection.native_chat_protocol
        info["tool_protocol"] = connection.tool_protocol.public(catalog_digest())
        info["project_view_protocol"] = connection.project_view_protocol
        info["project_runtime_protocol"] = connection.project_runtime_protocol
        info["project_runtime_profiles"] = connection.project_runtime_profiles
        if connection.agent_vps_ssh is not None:
            info["agent_vps_ssh"] = connection.agent_vps_ssh
        build = hello.get("build")
        if isinstance(build, dict) and len(json.dumps(build)) <= 12000:
            info["build"] = build

    async def agent_socket(self, websocket: WebSocket, device_id: str):
        device = await self.store.run(
            self.store.one, "SELECT * FROM devices WHERE id=?", (device_id,)
        )
        if not device or not device["enabled"]:
            await websocket.close(code=4404)
            return
        await websocket.accept()
        challenge = token(32)
        connection = None
        authenticated = False
        try:
            await asyncio.wait_for(
                websocket.send_json({"type": "challenge", "challenge": challenge}), 4
            )
            channel = SecureChannel(
                self.store.decrypt(device["secret"]), challenge, device_id, "hub"
            )
            connection = Connection(websocket, channel)
            connection.device_secret = device["secret"]
            hello = await unpack_channel(
                channel, await asyncio.wait_for(websocket.receive_text(), 10)
            )
            if hello.get("type") != "hello":
                raise ValueError("Invalid hello")
            self._read_agent_protocol(connection, hello)
            if not await self._admit_agent_handshake(connection, device_id):
                return
            authenticated = True
            info = {
                k: safe_summary(hello[k], 1024)
                for k in (
                    "name",
                    "version",
                    "platform",
                    "hostname",
                    "python",
                    "roots",
                    "journal_id",
                    "delivery_protocol",
                )
                if k in hello
            }
            self._read_agent_hello_metadata(connection, hello, info)
            # Complete the handshake before making this connection available for calls.
            scheduler = {}
            if connection.scheduler_protocol == 1:
                from hub.scheduler_settings import packet

                try:
                    scheduler = {
                        "scheduler_config": await self.store.run(packet, self.store, device_id)
                    }
                except DevError:
                    pass
            binding = hello.get("channel_binding")
            channel_binding = {}
            if binding is not None:
                if (
                    not isinstance(binding, dict)
                    or type(binding.get("version")) is not int
                    or binding["version"] != 1
                    or not isinstance(binding.get("agent_nonce"), str)
                    or not 32 <= len(binding["agent_nonce"]) <= 128
                    or not binding["agent_nonce"].isascii()
                ):
                    raise ValueError("Invalid Agent channel binding")
                channel_binding = {
                    "channel_binding": {"version": 1, "agent_nonce": binding["agent_nonce"]}
                }
            await connection.send(
                {
                    "type": "ready",
                    "heartbeat_seconds": 12,
                    "delivery_protocol": 2,
                    **channel_binding,
                    **scheduler,
                    **advertisement(catalog_digest()),
                }
            )
            if self.stopping or not await self.store.run(
                self.connection_authorized, device_id, connection
            ):
                return
            old = self._attach_connection(device_id, connection)
            if old:
                old.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        old.socket.close(
                            code=4001, reason="Replaced by new authenticated connection"
                        ),
                        2,
                    )
            if self.connections.get(device_id) is not connection or not await self.store.run(
                self.connection_authorized, device_id, connection
            ):
                return
            if not await self.store.run(self._register_agent, device_id, connection, info, device):
                return
            while not self.stopping:
                data, unpack_ms = await self._read_wire_frame(websocket, channel)
                kind = data.get("type")
                if (
                    kind in {"artifact_chunk", "native_sync", "native_reply"}
                    and time.time() - getattr(connection, "_persisted_last_seen", 0)
                    < PRESENCE_PERSIST_INTERVAL
                ):
                    current = await self.store.run_read(
                        self.connection_authorized, device_id, connection
                    )
                    reply = None
                    if current and self.connections.get(device_id) is connection:
                        connection.last_seen = time.time()
                else:
                    current, reply = await self._submit_control_frame(
                        device_id, connection, info, data, unpack_ms
                    )
                if (
                    not current
                    or self.connections.get(device_id) is not connection
                    or connection.unusable
                ):
                    break  # Fence a replaced socket before accepting its late events.
                if kind == "heartbeat":
                    if reply is not None:
                        if not await connection.enqueue_reply(reply):
                            break
                    continue
                if kind in {"computer_approval", "computer_approval_closed"}:
                    continue
                if kind in {"native_reply", "native_sync"}:
                    # Never await transcript persistence here: the next frame may
                    # be an accepted/started/result receipt. Sync runs on a
                    # per-connection lane in wire order (NativeService.submit).
                    self.native.submit(device_id, connection, data)
                    continue
                if kind == "artifact_chunk":
                    self.artifacts.receive(connection, data)
                    continue
                if reply is not None:
                    if not await connection.enqueue_reply(reply):
                        break

        except (WebSocketDisconnect, asyncio.TimeoutError):
            pass
        except Exception as exc:
            with contextlib.suppress(Exception):
                await self.store.run(
                    self.store.audit,
                    "device:" + device["name"],
                    "device.protocol_error",
                    device_id,
                    "error",
                    {"type": type(exc).__name__},
                    target_kind="device",
                )
        finally:
            if connection is not None and await self.detach(device_id, connection):
                if authenticated:
                    with contextlib.suppress(Exception):
                        await self.store.run(
                            self.store.audit,
                            "device:" + device["name"],
                            "device.disconnected",
                            device_id,
                            "offline",
                            target_kind="device",
                        )
            with contextlib.suppress(Exception):
                await asyncio.wait_for(websocket.close(), 2)

    async def announce_shutdown(self):
        """Give authenticated Agents a bounded reconnect window before WebSocket drain."""
        connections = [
            connection for connection in self.connections.values() if not connection.unusable
        ]
        window = min(60, max(3, len(connections) / 2))

        async def notify(connection):
            with contextlib.suppress(ConnectionError, OSError, TimeoutError, RuntimeError):
                await connection.send_shutdown(window)

        if connections:
            try:
                async with asyncio.timeout(1):
                    await asyncio.gather(
                        *(notify(connection) for connection in connections), return_exceptions=True
                    )
            except TimeoutError:
                pass

    async def stop(self):
        try:
            await self._stop_runtime()
        finally:
            from hub.token_dashboard import aclose_token_dashboard

            await aclose_token_dashboard(self)

    async def _stop_runtime(self):
        self.stopping = True
        for background in (self.wal_observer, self.maintenance_worker, self.loop_monitor):
            if background:
                background.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await background
        await self.knowledge_maintenance.stop()
        for id in self.operation_waiters:
            self.notify_operation(id)
        self.artifacts.close()
        await self.native.close()
        self.wake_delivery()
        if self.worker:
            self.worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.worker

        async def close_connection(c):
            # Drain ACKs queued during the shutdown HTTP drain window.
            await _flush_control(c)
            if hasattr(c, "close"):
                c.close()
            else:
                c.unusable = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(c.socket.close(code=1001), 2)

        await asyncio.gather(*(close_connection(c) for c in list(self.connections.values())))
        for future in self.futures.values():
            if not future.done():
                self._signal_owner(future, future.cancel)
        self.futures.clear()
