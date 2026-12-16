from __future__ import annotations
from agent.run_directories import run_environment
import asyncio
from collections import deque
import contextlib
import codecs
import json
import logging
import hashlib
import inspect
import ipaddress
import math
import os
import platform
import random
import signal
import sqlite3
import subprocess
import time
from pathlib import Path
import websockets
from agent.async_work import disk_call
from agent.communication import MetadataSampler
from agent.connection_diagnostics import safe_connection_error
from agent.filesystem import FileEngine
from agent.core_files import CoreFiles
from agent import workspace_probe
from agent.resource_queue import (
    Claim,
    ResourceQueue,
    claims_for,
    canonical_path,
    PATH_READ_TOOLS,
    SCOPED_READ_TOOLS,
    BOUNDED_FILE_TOOLS,
)
from agent.scheduler import ProjectScheduler
from agent.resource_pressure import ResourceSampler
from shared.scheduler_config import (
    effective_scheduler,
    validate_scheduler_overrides,
    is_metadata_observation,
    is_read_only_exec,
)
from shared.core_contracts import CORE_REMOTE
from agent.journal import Journal, output_journal_busy
from agent.telemetry import AgentTelemetry
from agent.artifacts import Artifacts
from agent.searches import Searches
from agent.computer import Computer
from agent.computer_approvals import AgentApprovals
from agent.lifecycle import LifecycleManager
from agent.native_cli import NativeCLI
from shared.agent_lifecycle import DEVICE_ACTIONS
from shared.computer_diagnostics import safe_detail
from shared.computer_contracts import COMPUTER_TOOLS
from shared.build_info import BuildIdentity
from agent.config import validate_config
from agent.shell import execution_info, prepare_shell
from shared.contracts import TOOLS, MUTATING, required_scope
from shared.runtime_panel_contracts import PANEL_RUNTIME_TOOLS
from shared.agent_roots_contracts import PANEL_ROOTS_TOOLS
from shared.crypto import SecureChannel, pack_channel, unpack_channel
from shared.util import DevError, VERSION
from shared.file_sources import safe_import_error_detail
from shared.filesystem_errors import safe_filesystem_error_detail, safe_review_error_detail
from shared.tool_protocol import advertisement, negotiate, validate_call_epoch
from shared.execution_policy import (
    enforce_argv,
    agent_blocks_codex,
    agent_blocks_computer,
    computer_denial,
    codex_computer_target,
    DENIAL_MESSAGE,
    COMPUTER_DENIAL_MESSAGE,
    COMPUTER_DENIAL_CODE,
)
from shared.instance_lock import InstanceLock


LOGGER = logging.getLogger("codepier.agent")
HEARTBEAT_INTERVAL_SECONDS = 12.0
OUTBOX_INTERVAL_SECONDS = 12.0
PACK_TIMEOUT_SECONDS = 10.0


async def _persist_output_snapshot(agent, identifier, output, sequence, persisted, *, final):
    delays = (0.0, 0.05, 0.1, 0.2) if final else (0.0,)
    for delay in delays:
        if delay:
            await asyncio.sleep(delay)
        try:
            await agent.disk_call(agent.journal.update_output, identifier, output, sequence)
            return sequence
        except sqlite3.OperationalError as exc:
            if not output_journal_busy(exc):
                raise
            if final and (agent.journal.is_cancelled(identifier) or agent.stop_event.is_set()):
                return persisted
    if final:
        raise DevError(
            "JOURNAL_OUTPUT_BUSY",
            "命令可能已经执行，输出记录暂不可写；请核对原操作和本机结果，不要重跑",
        )
    return persisted


def _response_page_budget(request):
    budget = request.get("response_bytes")
    return budget if type(budget) is int and 8 * 1024 <= budget <= 1024 * 1024 else None


class Agent:
    def __init__(self, config_path: Path):
        self.config_path = config_path.expanduser().resolve()
        self.config = self.load_config()
        self.state_dir = (
            Path(self.config.get("state_dir", str(self.config_path.parent / "state")))
            .expanduser()
            .resolve()
        )
        self.instance_lock = InstanceLock(self.state_dir / ".agent.lock")
        try:
            self._initialize_services()
        except BaseException:
            if hasattr(self, "journal"):
                self.journal.db.close()
            self.instance_lock.close()
            raise
        self.socket = None
        self.channel = None
        # Control receipts (accepted/started/result/heartbeat) are served before
        # queued bulk frames (native transcript backfill, artifact chunks).
        from agent.send_priority import PrioritySendLock

        self.send_lock = PrioritySendLock()
        # Small nodes: keep the Agent's own heap from triggering admission pause.
        from agent import memory_relief

        memory_relief.configure()
        self.memory_relief = memory_relief.MemoryRelief()
        self.jobs: dict[str, asyncio.Task] = {}
        self.processes: dict[str, asyncio.subprocess.Process] = {}
        self.cancelled: set[str] = set()
        self.shutdown_interrupted: set[str] = set()
        self.slot_owners = {}
        self.active_roots: set[Path] = set()
        self._active_slots: dict[object, tuple[Path, bool]] = {}
        self._waiting_writes: list[tuple[object, Path]] = []
        self._initialize_scheduler_state()
        self.stop_event = asyncio.Event()
        from agent.ssh_terminal_link import AgentTerminalLink

        self.ssh_terminal = AgentTerminalLink(self)
        self.connection_number = 0
        self.pending_output: dict[str, dict] = {}
        self.output_wake = asyncio.Event()
        self.kill_tasks: set[asyncio.Task] = set()
        self.finishing: set[str] = set()
        self.transfer_tasks = set()
        self.integration_projects = {}
        self.integration_tool_names = {}
        self.active_states = self.journal.active_states
        self._journal_persist_queue: deque[tuple[str, tuple]] = deque()
        self._journal_persist_task: asyncio.Task | None = None
        self._ack_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=4096)
        self._queued_ack_ids: set[str] = set()
        self._ack_task: asyncio.Task | None = None
        self._init_probe_replies()
        self.metadata = MetadataSampler(self.build, self.lifecycle)
        self._metadata_task = None
        self._outbox_task = None
        self._outbox_wake = asyncio.Event()
        self.lifecycle.activity_check = self.check_maintenance_idle

    def _initialize_services(self):
        self.journal = Journal(self.state_dir)
        self.engine = FileEngine(self.config, self.journal, self.config_path)
        self._read_workers = {}
        self._run_cleanup_projects = {}
        self._run_cleanup_wake = asyncio.Event()
        self.telemetry = AgentTelemetry(
            self.journal,
            process_diagnostics=os.environ.get("CODEPIER_TEST_PROCESS_DIAGNOSTICS") == "1",
            deferred_persist=True,
        )
        self.build = BuildIdentity("agent")
        self.lifecycle = LifecycleManager(self.config_path, self.state_dir, lambda: self.config)
        self.native = NativeCLI(self)
        self.lifecycle.native_live = self.native.live
        self.artifacts = Artifacts(self.engine)
        self.searches = Searches(self.engine)
        self.computer_approvals = AgentApprovals(self.send)
        self.computer = Computer(
            lambda: self.config, self.state_dir, self.journal, approvals=self.computer_approvals
        )
        from agent.integrations import Integrations

        self.integrations = Integrations(self)

    def check_maintenance_idle(self, operation_id):
        if getattr(self.computer, "session", None):
            raise DevError("COMPUTER_BUSY", "请先结束桌面控制会话，再维护 Agent", 409)
        terminal = getattr(getattr(self, "ssh_terminal", None), "manager", None)
        if terminal is not None and terminal.maintenance_busy():
            raise DevError(
                "AGENT_BUSY",
                "Web SSH 正在使用或状态尚未确认，Agent 维护未开始。"
                "如果任务还在运行，请保留原会话；不要为升级结束 tmux。",
                409,
                reason_code="WEB_SSH_ACTIVITY",
            )
        busy = [key for key, task in self.jobs.items() if key != operation_id and not task.done()]
        if (
            busy
            or self.processes
            or any(not task.done() for task in self.transfer_tasks)
            or any(not task.done() for task in self.kill_tasks)
        ):
            raise DevError("AGENT_BUSY", "设备仍有活动工作，维护交接尚未开始", 409)

    def load_config(self):
        from agent.runtime_config import read_json

        try:
            value, _, _ = read_json(self.config_path)
            return validate_config(value, self.config_path)
        except RecursionError as exc:
            raise ValueError("Agent 配置嵌套过深") from exc
        except DevError as exc:
            raise ValueError("Agent 配置读取期间发生变化，保留原运行配置") from exc

    async def send(self, body: dict, *, expected_socket=None):
        from agent.send_priority import is_bulk

        async with self.send_lock.hold(is_bulk(body)):
            socket, channel = self.socket, self.channel
            if expected_socket is not None and socket is not expected_socket:
                return False
            if not socket or not channel:
                return False
            try:
                # Large envelopes use the default worker pool. A stalled
                # worker must not hold this socket's priority gate indefinitely.
                # Timeout discards this captured channel; a late pure-crypto
                # result is never sent or reused by the replacement connection.
                packed = await asyncio.wait_for(pack_channel(channel, body), PACK_TIMEOUT_SECONDS)
                payload_bytes = len(packed) if isinstance(packed, (str, bytes)) else 0
                send_timeout = max(10.0, 10.0 + (payload_bytes / (1024 * 1024)) * 2.0)
                await asyncio.wait_for(socket.send(packed), send_timeout)
                return True
            except (Exception, asyncio.CancelledError) as exc:
                # A failed send consumes a sequence number; discard this channel.
                if self.socket is socket:
                    self.socket = self.channel = None
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(socket.close(), 1)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return False

    async def output_sender(self):
        """Coalesced snapshots; stdout draining never waits for the network."""
        while not self.stop_event.is_set():
            self.output_wake.clear()
            for id, packet in list(self.pending_output.items()):
                if not await self.send(packet):
                    break
                if self.pending_output.get(id) is packet:
                    self.pending_output.pop(id, None)
            try:
                await asyncio.wait_for(self.output_wake.wait(), 1)
            except asyncio.TimeoutError:
                pass
            # Bound update rate even for tasks printing thousands of lines/second.
            await asyncio.sleep(0.2)

    def _enqueue_journal_persist(self, kind: str, *args):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if kind == "mark_running":
                self.journal.mark_running_db(*args)
            elif kind == "cancel":
                self.journal.cancel_db(*args)
            elif kind == "telemetry":
                self.telemetry.flush()
            return
        if kind == "telemetry":
            if not any(item[0] == "telemetry" for item in self._journal_persist_queue):
                self._journal_persist_queue.append((kind, args))
        else:
            while (
                len(self._journal_persist_queue) >= 8192
                and self._journal_persist_queue[0][0] == "telemetry"
            ):
                self._journal_persist_queue.popleft()
            self._journal_persist_queue.append((kind, args))
        if self._journal_persist_task is None or self._journal_persist_task.done():
            self._journal_persist_task = asyncio.create_task(self._drain_journal_persist())

    def _persist_journal_batch(self, items):
        for index, (kind, args) in enumerate(items):
            try:
                if kind == "mark_running":
                    self.journal.mark_running_db(*args)
                elif kind == "cancel":
                    self.journal.cancel_db(*args)
                elif kind == "telemetry":
                    self.telemetry.flush()
            except (sqlite3.Error, OSError) as exc:
                LOGGER.warning("Agent 日志异步持久化异常（%s）", type(exc).__name__)
                return index
        return len(items)

    async def _drain_journal_persist(self):
        failures = 0
        while self._journal_persist_queue:
            batch = []
            while self._journal_persist_queue and len(batch) < 128:
                batch.append(self._journal_persist_queue.popleft())
            completed = 0
            try:
                completed = await self.disk_call(self._persist_journal_batch, batch)
            except (sqlite3.Error, OSError) as exc:
                LOGGER.warning("Agent 日志工作线程异常（%s）", type(exc).__name__)
            finally:
                # Keep only the unacknowledged suffix. Its writes are idempotent
                # if cancellation races with the disk worker completing.
                self._journal_persist_queue.extendleft(reversed(batch[completed:]))
            if completed == len(batch):
                failures = 0
                continue
            failures = min(failures + 1, 7)
            if self.stop_event.is_set() and failures >= 3:
                LOGGER.error(
                    "Agent 停机时仍有 %s 条持久化记录待写入", len(self._journal_persist_queue)
                )
                return
            await asyncio.sleep(min(2.0, 0.05 * 2 ** (failures - 1)))

    def _mark_running(self, id):
        if self.journal.mark_running_memory(id):
            self._enqueue_journal_persist("mark_running", id)

    async def _begin_operation(self, id, tool, args, *, deadline=None):
        """Commit a write-ahead start receipt before acknowledging or executing."""
        if (
            tool in TOOLS
            and TOOLS[tool].scope == "read"
            and workspace_probe.eligible(tool, args)
            and not self.journal.recovering_start(id)
        ):
            self._mark_running(id)
        else:
            # Do not use caller-declared read_only or scheduler lane as proof
            # that a command cannot produce externally visible side effects.
            if not await self.disk_call(self.journal.mark_running_db, id):
                raise DevError("JOURNAL_STATE_CONFLICT", "操作开始记录无法持久化；已停止执行")
        if id in self.cancelled or self.journal.is_cancelled(id) or self.stop_event.is_set():
            raise DevError("CANCELLED", "操作开始前已取消")
        if deadline is not None and time.time() > deadline:
            # The durable fence remains in effect; expiry must never restore
            # an accepted receipt or allow a timed-out mutation to execute.
            raise DevError("QUEUE_EXPIRED", "超过首次执行期限，尚未开始操作；请确认后重新提交")

    def _init_probe_replies(self):
        self._reply_tasks: set[asyncio.Task] = set()
        # Probe replies are advisory; an original accepted or terminal receipt
        # never needs a slot in this queue. A later probe can recover by ID.
        self._status_replies: dict[tuple[int, str], asyncio.Event] = {}
        self._status_reply_slots = asyncio.Semaphore(8)
        self._status_replies_deferred = 0

    def _dispatch_status_reply(self, identifier: str):
        socket = self.socket
        if socket is None:
            return
        key = (id(socket), identifier)
        pending = self._status_replies.get(key)
        if pending is not None:
            pending.set()
            return
        if len(self._status_replies) >= 256:
            self._status_replies_deferred += 1
            return
        pending = self._status_replies[key] = asyncio.Event()

        task = asyncio.create_task(self._send_status_replies(key, socket, identifier, pending))
        self._reply_tasks.add(task)
        task.add_done_callback(lambda done: self._status_reply_done(key, pending, done))

    def _release_status_reply(self, key, pending):
        if self._status_replies.get(key) is pending:
            self._status_replies.pop(key, None)

    def _status_reply_done(self, key, pending, task):
        self._release_status_reply(key, pending)  # Also cancellation before the coroutine starts.
        self._reply_done(task)

    async def _send_status_replies(self, key, socket, identifier, pending):
        try:
            while self.socket is socket:
                # Retake the snapshot only after reaching the front of this queue.
                async with self._status_reply_slots:
                    if self.socket is not socket:
                        return
                    pending.clear()
                    await self.report_status(identifier, expected_socket=socket)
                if not pending.is_set():
                    return
        finally:
            self._release_status_reply(key, pending)

    def _reply_done(self, task: asyncio.Task):
        self._reply_tasks.discard(task)
        if not task.cancelled() and task.exception():
            LOGGER.warning("状态回复发送异常（%s）", type(task.exception()).__name__)

    def _enqueue_ack(self, identifier: str):
        if identifier in self._queued_ack_ids:
            return
        self._queued_ack_ids.add(identifier)
        try:
            self._ack_queue.put_nowait(identifier)
        except asyncio.QueueFull:
            task = asyncio.create_task(self.disk_call(self.journal.ack, identifier))
            self._reply_tasks.add(task)

            def done_cb(done, key=identifier):
                self._queued_ack_ids.discard(key)
                self._reply_done(done)

            task.add_done_callback(done_cb)
            return
        if self._ack_task is None or self._ack_task.done():
            self._ack_task = asyncio.create_task(self._drain_acks())

    async def _drain_acks(self):
        while not self._ack_queue.empty():
            # Yield once so burst ACK frames coalesce into a single SQLite batch.
            await asyncio.sleep(0)
            batch: list[str] = []
            while len(batch) < 256:
                try:
                    item = self._ack_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                self._queued_ack_ids.discard(item)
                batch.append(item)
            if not batch:
                continue
            try:
                await self.disk_call(self.journal.acks_batch, batch)
            except (sqlite3.Error, OSError) as exc:
                LOGGER.warning("批量确认 ACK 持久化失败（%s）", type(exc).__name__)
            finally:
                for _ in batch:
                    self._ack_queue.task_done()

    def _agent_vps_ssh_capabilities(self):
        from agent.vps_ssh import agent_vps_ssh_capabilities

        terminal_caps = self.ssh_terminal.capabilities()
        terminal_ready = bool(terminal_caps.get("protocol"))
        caps = agent_vps_ssh_capabilities(
            exec_supported=True,
            terminal_supported=terminal_ready,
            probe_supported=terminal_ready,
        )
        return {**caps, "artifact_stage": caps["exec"] is True}

    def phase(self, id, stage, *, publish_trace=True, **detail):
        if not self.telemetry.record(id, stage, **detail):
            return None
        trace = self.telemetry.snapshot(id)
        if publish_trace:
            self._queue_trace(id, trace)
        self._enqueue_journal_persist("telemetry")
        return trace

    def _queue_trace(self, id, trace):
        self.pending_output["trace:" + id] = {"type": "trace", "id": id, "trace": trace}
        self.output_wake.set()

    async def report_status(self, id, *, expected_socket=None):
        state = self.journal.active_status(id)
        if state is None:
            state = await self.disk_call(self.journal.status, id)
        packet = (
            {"type": "result", "id": id, "result": state["result"]}
            if state.get("result") is not None
            else {"type": "status", "id": id, "status": state["status"]}
        )
        send_options = {} if expected_socket is None else {"expected_socket": expected_socket}
        if not await self.send(packet, **send_options):
            return
        if expected_socket is not None and self.socket is not expected_socket:
            return
        # Phase events have their own coalesced transport. No telemetry
        # database read or separate packet is required before a status reply.
        if (seq := state.get("output_seq")) and seq >= self.pending_output.get(id, {}).get(
            "seq", 0
        ):
            self.pending_output[id] = {
                "type": "output",
                "id": id,
                "snapshot": True,
                "seq": state["output_seq"],
                "text": state["output"],
            }
            self.output_wake.set()

    async def report_outbox(self, *, expected_socket=None):
        for item in await self.disk_call(self.journal.outbox):
            if expected_socket is not None:
                if self.socket is not expected_socket:
                    return False
                sent = await self.send({"type": "result", **item}, expected_socket=expected_socket)
            else:
                sent = await self.send({"type": "result", **item})
            if not sent:
                return False
        return True

    async def outbox_sender(self):
        """One receipt-recovery task for the process, independent of heartbeats."""
        while not self.stop_event.is_set():
            self._outbox_wake.clear()
            socket = self.socket
            if socket is not None:
                try:
                    await self.report_outbox(expected_socket=socket)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.warning("结果补发异常（%s）；保留原回执等待恢复", type(exc).__name__)
                    # A late worker failure belongs to the captured connection,
                    # never a replacement authenticated socket.
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(socket.close(), 1)
                if self.socket is not socket:
                    continue  # Re-read durable ACK state on the current channel.
            try:
                await asyncio.wait_for(self._outbox_wake.wait(), OUTBOX_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def heartbeat(self):
        socket = self.socket
        try:
            while not self.stop_event.is_set():
                if socket is not None and self.socket is not socket:
                    return
                body = {
                    "type": "heartbeat",
                    "at": time.time(),
                    "running": len(self.jobs),
                    **self.metadata.snapshot(),
                    **self.job_counts(),
                    "scheduler": self.scheduler.snapshot(),
                    "admission": self.scheduler.admission_snapshot(),
                    "scheduler_revision": self.scheduler_revision,
                    "scheduler_error": self.scheduler_error,
                }
                if socket is None:
                    await self.send(body)
                elif not await self.send(body, expected_socket=socket):
                    return
                await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        except Exception:
            # Only this heartbeat's captured reader is ended on failure.
            if socket is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(socket.close(), 1)
            raise

    async def apply_scheduler_config(self, packet):
        try:
            if not isinstance(packet, dict):
                raise ValueError("Invalid scheduler configuration packet")
            requested = validate_scheduler_overrides(packet.get("config", {}))
            expected = hashlib.sha256(
                json.dumps(requested, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            if packet.get("revision") != expected:
                raise ValueError("Scheduler revision does not match configuration")
            effective = effective_scheduler(self.config.get("scheduler"), requested)
            # Replayed preferences/reconnects must not reset resource hysteresis.
            if effective != self.scheduler.config:
                await self.scheduler.reconfigure(effective)
        except (ValueError, TypeError):
            # Performance preferences are not a transport prerequisite. Preserve
            # the last good limits/revision and keep receipt recovery available.
            if not self.scheduler_error:
                LOGGER.warning("调度设置无效，保留原限额；认证连接继续使用。")
            self.scheduler_error = "SCHEDULER_SETTINGS_INVALID"
            return False
        self.scheduler_requested = requested
        self.scheduler_revision = expected
        self.scheduler_error = ""
        return True

    async def watch_scheduler(self):
        from agent import lsp_navigation, memory_relief

        while not self.stop_event.is_set():
            try:
                sample = await asyncio.wait_for(asyncio.to_thread(self.resource_sampler.sample), 2)
            except (TimeoutError, OSError, ValueError, TypeError):
                sample = None
            await self.scheduler.update_pressure(sample)
            if sample is not None:
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(self.memory_relief.observe, sample, idle=not self.jobs), 5
                    )
                except (TimeoutError, OSError, ValueError):
                    pass
            if getattr(self.scheduler.capacity, "memory_paused", False) or (
                sample is not None and memory_relief.below_recovery(sample)
            ):
                with contextlib.suppress(Exception):
                    await lsp_navigation.evict_for_memory_pressure(self)
            try:
                await asyncio.wait_for(self.stop_event.wait(), 3)
            except TimeoutError:
                pass

    def job_counts(self):
        # Journal active_states distinguish accepted queue entries from admitted work in O(1).
        states = [self.journal.fast_status(identifier)["status"] for identifier in list(self.jobs)]
        return {
            "running_jobs": states.count("running"),
            "queued_jobs": states.count("accepted"),
            "jobs_total": len(self.jobs),
        }

    async def watch_config(self):
        # The file can be temporarily absent during an editor's save/replace.
        old = None
        while not self.stop_event.is_set():
            await asyncio.sleep(2)
            try:
                stat = self.config_path.stat()
                current = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
                if current != old:
                    c = self.load_config()
                    if c.get(
                        "state_dir", str(self.config_path.parent / "state")
                    ) != self.config.get("state_dir", str(self.config_path.parent / "state")):
                        LOGGER.warning("state_dir 更改需要手动重启。")
                    if (
                        c.get("device_id") != self.config["device_id"]
                        or c.get("secret") != self.config["secret"]
                    ):
                        LOGGER.warning(
                            "设备身份/密钥更改需要停止 Agent 后重新启动；未在运行中切换身份。"
                        )
                        old = current
                        continue
                    # Do not pretend a hot-reloaded state_dir changed the open journal.
                    c["state_dir"] = str(self.state_dir)
                    if c == self.config:
                        old = current
                        continue
                    await self.scheduler.reconfigure(
                        effective_scheduler(c.get("scheduler"), self.scheduler_requested)
                    )
                    # A loaded profile is not yet an available control channel.
                    self.runtime_reload_pending = True
                    self.config = c
                    self.engine.config = c
                    old = current
                    LOGGER.info("配置已重新加载，连接新的面板地址。")
                    if self.socket:
                        await self.socket.close(code=1000, reason="Configuration reloaded")
            except (ValueError, OSError, TypeError, KeyError) as exc:
                LOGGER.warning("新配置无效，继续使用原配置（%s）", type(exc).__name__)

    def _apply_reconnect_notice(self, data):
        window = data.get("reconnect_window_seconds")
        if type(window) in (int, float) and 1 <= window <= 60:
            self.reconnect_window = window

    def _ready_reply(self, reply):
        if reply.get("type") == "going_away":
            self._apply_reconnect_notice(reply)
            return False
        if reply.get("type") != "ready":
            raise ValueError("面板未确认 Agent 身份")
        return True

    async def _handle_native_request(self, data, socket):
        if self.lifecycle.handoff_pending:
            await self.send(
                {
                    "type": "native_reply",
                    "request_id": data.get("request_id"),
                    "result": {
                        "ok": False,
                        "error": {
                            "code": "AGENT_MAINTENANCE",
                            "message": "CodePier 正在交接更新，请稍后重试",
                        },
                    },
                }
            )
        elif len(self.transfer_tasks) >= 8:
            await self.send(
                {
                    "type": "native_reply",
                    "request_id": data.get("request_id"),
                    "result": {
                        "ok": False,
                        "error": {"code": "CLI_BUSY", "message": "控制通道繁忙"},
                    },
                }
            )
        else:
            task = asyncio.create_task(self.native.handle(data, socket))
            self.transfer_tasks.add(task)
            task.add_done_callback(self.transfer_done)

    async def _handle_artifact_read(self, data, socket):
        request_id = data.get("request_id")
        if self.lifecycle.handoff_pending:
            await self.send(
                {
                    "type": "artifact_chunk",
                    "request_id": request_id,
                    "result": {
                        "ok": False,
                        "error": {
                            "code": "AGENT_MAINTENANCE",
                            "message": "CodePier 正在安全切换，请稍后重试",
                        },
                    },
                }
            )
            return
        if not isinstance(request_id, str) or len(request_id) != 32:
            raise ValueError("Invalid artifact request ID")
        if len(self.transfer_tasks) >= 4:
            await self.send(
                {
                    "type": "artifact_chunk",
                    "request_id": request_id,
                    "result": {
                        "ok": False,
                        "error": {
                            "code": "ARTIFACT_BUSY",
                            "message": "产物通道繁忙",
                        },
                    },
                }
            )
        else:
            task = asyncio.create_task(self.send_artifact(data, socket))
            self.transfer_tasks.add(task)
            task.add_done_callback(self.transfer_done)

    def _initialize_scheduler_state(self) -> None:
        self.resources = ResourceQueue()
        self.scheduler = ProjectScheduler(self.config.get("scheduler"), resources=self.resources)
        self.resource_sampler = ResourceSampler()
        self.scheduler_requested = {}
        self.scheduler_revision = ""
        self.scheduler_error = ""

    def _activate_hub_connection(self, socket, channel) -> None:
        self.socket, self.channel = socket, channel
        self.runtime_reload_pending = False
        self.connection_number += 1
        LOGGER.info(
            "已连接面板；设备 %s；授权目录 %s 个。",
            self.config["device_id"],
            len(self.config["allowed_roots"]),
        )

        self.output_wake.set()

    async def connect_once(self):
        from agent.project_runtime import advertised_profiles

        config = self.config
        base = config["hub_url"]
        ws_url = (
            ("wss://" if base.startswith("https://") else "ws://")
            + base.split("://", 1)[1]
            + "/agent/ws/"
            + config["device_id"]
        )
        async with websockets.connect(
            ws_url,
            open_timeout=15,
            ping_interval=20,
            ping_timeout=25,
            max_size=16 * 1024 * 1024,
            compression=None,
            proxy=None,
            close_timeout=3,
        ) as socket:
            challenge = json.loads(await asyncio.wait_for(socket.recv(), 10))
            if not isinstance(challenge, dict) or challenge.get("type") != "challenge":
                raise ValueError("面板握手无效")
            channel = SecureChannel(
                config["secret"], challenge["challenge"], config["device_id"], "agent"
            )
            from agent.channel_binding import new_binding, verify_binding

            binding = new_binding()
            await socket.send(
                await pack_channel(
                    channel,
                    {
                        "type": "hello",
                        "channel_binding": binding,
                        "name": config.get("name", platform.node()),
                        "version": VERSION,
                        **self.metadata.snapshot(),
                        "platform": platform.system(),
                        "hostname": platform.node(),
                        "python": platform.python_version(),
                        "roots": config["allowed_roots"],
                        "capabilities": list(TOOLS),
                        "computer_enabled": config.get("computer", {}).get("enabled") is True,
                        "scheduler_protocol": 1,
                        "resource_semantics_protocol": 2,
                        "queue_deadline_protocol": 1,
                        "snapshot_execution_protocol": 1,
                        "bounded_execution_protocol": 1,
                        "project_runtime_protocol": 1,
                        "project_runtime_profiles": advertised_profiles(config),
                        "journal_id": self.journal.journal_id,
                        "delivery_protocol": 2,
                        "cancel_pending_protocol": 1,
                        "native_security_protocol": 1,
                        "native_protocol": 1,
                        "native_chat_protocol": 3,
                        "ssh_terminal": self.ssh_terminal.capabilities(),
                        "agent_vps_ssh": self._agent_vps_ssh_capabilities(),
                        **advertisement(self.build.catalog_sha256),
                    },
                )
            )
            reply = await unpack_channel(channel, await asyncio.wait_for(socket.recv(), 10))
            if not self._ready_reply(reply):
                return
            await self.disk_call(verify_binding, self.journal, binding, reply)
            self.hub_protocol = negotiate(reply)
            empty_revision = hashlib.sha256(b"{}").hexdigest()
            await self.apply_scheduler_config(
                reply.get("scheduler_config", {"config": {}, "revision": empty_revision})
            )
            if self.stop_event.is_set() or self.config is not config:
                return
            self._activate_hub_connection(socket, channel)
            self._outbox_wake.set()
            # Process-owned outbox recovery continues independently while this
            # connection reads ACKs. Its old pages are fenced from replacements.
            heartbeat = asyncio.create_task(self.heartbeat())
            native_sync = asyncio.create_task(self.native.sync())
            terminal_link = asyncio.create_task(self.ssh_terminal.run(config, socket))
            try:
                async for packet in socket:
                    data = await unpack_channel(channel, packet)
                    kind = data.get("type")
                    if kind == "going_away":
                        self._apply_reconnect_notice(data)
                        continue
                    if kind in {"call", "probe", "ack", "cancel", "cancel_pending"}:
                        id = data.get("id", "")
                        if not isinstance(id, str) or not id or len(id) > 100:
                            raise ValueError("Invalid operation ID")
                    if kind == "scheduler_config":
                        await self.apply_scheduler_config(data)
                        continue
                    if kind == "native_ack":
                        # Applies offsets, per-session rejection/deferral and
                        # releases the bounded in-flight transcript window.
                        self.native.on_ack(data)
                        continue
                    if kind == "native_request":
                        await self._handle_native_request(data, socket)
                        continue
                    if kind == "computer_approval_decision":
                        self.computer_approvals.decide(data)
                        continue
                    if kind == "artifact_read":
                        await self._handle_artifact_read(data, socket)
                        continue
                    if kind == "call":
                        if id not in self.jobs:
                            task = asyncio.create_task(self.handle(data))
                            self.jobs[id] = task
                            task.add_done_callback(lambda done, key=id: self.job_done(key, done))
                        else:
                            self._dispatch_status_reply(id)
                    elif kind == "probe":
                        self._dispatch_status_reply(data["id"])
                    elif kind == "ack":
                        ack_id = data["id"]
                        if self.lifecycle.has_pending(ack_id):
                            try:
                                lifecycle_started = await self.lifecycle.acknowledge(ack_id)
                            except Exception as exc:
                                # Keep the durable result in the outbox. A repeated Hub ACK
                                # will retry the handoff without creating another operation.
                                LOGGER.warning(
                                    "生命周期操作交接失败，将等待重试（%s）", type(exc).__name__
                                )
                                continue
                            await self.disk_call(self.journal.ack, ack_id)
                            if lifecycle_started:
                                self.stop_event.set()
                                with contextlib.suppress(Exception):
                                    await socket.close(code=1000, reason="Agent lifecycle change")
                        else:
                            self._enqueue_ack(ack_id)
                    elif kind == "cancel":
                        self.cancel_call(id)
                    elif kind == "cancel_pending":
                        await self._cancel_pending_frame(id)
            finally:
                self.computer_approvals.cancel()
                terminal_link.cancel()
                await asyncio.gather(terminal_link, return_exceptions=True)
                native_sync.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await native_sync
                heartbeat.cancel()
                try:
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat
                    if not self.stop_event.is_set() and self._reply_tasks:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(
                                asyncio.gather(*list(self._reply_tasks), return_exceptions=True),
                                2,
                            )
                    if self._ack_task is not None and not self._ack_task.done():
                        with contextlib.suppress(TimeoutError, Exception):
                            await asyncio.wait_for(asyncio.shield(self._ack_task), 5)
                finally:
                    if self.socket is socket:
                        self.socket = self.channel = None

    async def _cancel_pending_frame(self, id):
        if self.journal.fast_status(id)["status"] == "missing":
            # A bounded in-memory cache cannot distinguish an unknown ID from
            # an old terminal tombstone. Never recreate a cancellation for that
            # terminal receipt; the DB check runs outside the event loop.
            status = await self.disk_call(self.journal.durable_status, id)
            if status not in {"accepted", "missing", "retryable"}:
                return
        if self._fence_pending_call(id) and self._journal_persist_task is not None:
            # A pending revocation can be ordered before delivery on this
            # socket. Keep retries alive if the socket closes, and do not
            # accept the next frame before this cancellation is durable.
            await asyncio.shield(self._journal_persist_task)

    def cancel_pending_call(self, id):
        """Synchronous compatibility path; check cold tombstones before fencing."""
        if self.journal.fast_status(id)["status"] == "missing" and self.journal.durable_status(
            id
        ) not in {"accepted", "missing", "retryable"}:
            return False
        return self._fence_pending_call(id)

    def _fence_pending_call(self, id):
        """Fence revoked work only before execution; never kill running work.

        There is no await between the local state check and cancellation.
        A concurrent durable start must still recheck cancellation before it
        can execute. Missing/retryable IDs also retain a durable fence.
        """
        if id in self.finishing or self.journal.fast_status(id)["status"] not in {
            "accepted",
            "missing",
            "retryable",
        }:
            return False
        self.cancel_call(id)
        return True

    def cancel_call(self, id):
        at = self.journal.cancel_memory(id)
        self._enqueue_journal_persist("cancel", id, at)
        self.cancelled.add(id)
        process = self.processes.get(id)
        if process:
            task = asyncio.create_task(self.kill_process(process, include_finished=True))
            self.kill_tasks.add(task)
            task.add_done_callback(self.kill_done)
        job = self.jobs.get(id)
        # Wake accepted work waiting behind a long task. Never cancel a thread
        # already mutating files: it must keep its project lock until it finishes.
        if (
            job
            and id not in self.finishing
            and self.journal.fast_status(id)["status"] == "accepted"
        ):
            job.cancel()
        if not job:
            self.cancelled.discard(id)

    def kill_done(self, task):
        self.kill_tasks.discard(task)
        if not task.cancelled() and task.exception():
            LOGGER.error("停止任务进程失败（%s）", type(task.exception()).__name__)

    def job_done(self, id, task):
        self.jobs.pop(id, None)
        self.finishing.discard(id)
        self.cancelled.discard(id)
        if not task.cancelled() and task.exception():
            # Storage errors must be observable; never send success without a durable result.
            LOGGER.error("操作 %s 结果持久化异常（%s）", id, type(task.exception()).__name__)

    @staticmethod
    def _projects_overlap(left: Path, right: Path) -> bool:
        return left == right or left in right.parents or right in left.parents

    @contextlib.contextmanager
    def _project_tracking(self, root, write, operation_id):
        """Legacy ownership diagnostics; the resource queue owns exclusion."""
        token = object()
        if operation_id:
            self.slot_owners[token] = operation_id
        if write:
            self._waiting_writes.append((token, root))

        def admitted():
            self._waiting_writes[:] = [
                item for item in self._waiting_writes if item[0] is not token
            ]
            self._active_slots[token] = (root, write)
            self.active_roots.add(root)

        try:
            yield admitted
        finally:
            self._waiting_writes[:] = [
                item for item in self._waiting_writes if item[0] is not token
            ]
            self._active_slots.pop(token, None)
            self.slot_owners.pop(token, None)
            if not any(active_root == root for active_root, _ in self._active_slots.values()):
                self.active_roots.discard(root)

    @contextlib.asynccontextmanager
    async def project_slot(self, root, write=True, operation_id=None):
        def resolve_claim():
            resolved = Path(root).expanduser().resolve()
            return resolved, Claim("agent", "path", canonical_path(resolved), write)

        # A network volume can stall path resolution. Keep heartbeat/cancel and
        # unrelated projects live; all queue/tracking changes stay on this loop.
        root, claim = await self.disk_call(resolve_claim)
        with self._project_tracking(root, write, operation_id) as admitted:
            async with self.resources.slot(
                operation_id or "local",
                [claim],
                lambda blockers: (
                    self.phase(operation_id, "waiting_resource", blocked_by=blockers)
                    if operation_id
                    else None
                ),
            ):
                admitted()
                yield

    @contextlib.asynccontextmanager
    async def execution_slot(
        self,
        identifier,
        tool,
        project,
        args,
        root,
        write,
        deadline,
        *,
        read_admission=None,
        reserved=False,
    ):
        if reserved:
            yield
            return
        # Only queue acquisition has this deadline. Once execution begins the
        # command timeout / file commit rules own cancellation and durability.
        timeout = max(0, deadline - time.time()) if deadline is not None else None
        async with contextlib.AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(timeout) as timer:
                    if tool == "exec" and args.get("isolation") == "snapshot":
                        await self.prepare_snapshot(identifier, project, args, root, deadline)
                        stack.push_async_callback(self.finish_snapshot, identifier)
                    # Imports publish one destination. A project-wide writer
                    # here also stalls unrelated projects under a mapped parent.
                    if workspace_probe.eligible(tool, args):
                        if read_admission is None:
                            async with self._read_preflight_slot(identifier, project):
                                read_admission = await workspace_probe.probe(
                                    self.engine,
                                    tool,
                                    project,
                                    args,
                                    phase="claims",
                                    expected_root=root,
                                    **self._probe_timeout_kwargs(
                                        workspace_probe.probe, deadline, allow_outer_margin=True
                                    ),
                                )
                        claims = [Claim(**item) for item in read_admission["claims"]]
                    elif (
                        tool in CORE_REMOTE
                        or tool == "download_artifact"
                        or tool in PATH_READ_TOOLS
                        or tool in SCOPED_READ_TOOLS
                        or tool in {"project_checkpoint", "worktrees_create"}
                    ):
                        claims = claims_for(
                            self.engine, tool, project, args, root, operation_id=identifier
                        )
                    else:
                        claims = [
                            Claim(
                                "agent",
                                "path",
                                canonical_path(root),
                                write,
                                "process"
                                if tool in {"shell_exec", "tasks_run", "ssh_exec", "validation_run"}
                                else "file",
                                tool == "tasks_run",
                            )
                        ]
                    if tool == "exec" and args.get("target", "agent") == "agent":
                        if args.get("isolation") == "snapshot":
                            # File paths refer to the private cloned tree. Service
                            # resources still name shared external dependencies.
                            claims = [claim for claim in claims if claim.kind == "service"]
                        claims.append(
                            Claim(
                                "agent",
                                "path",
                                canonical_path(root / ".codepier" / "runs" / identifier),
                                True,
                                "process",
                            )
                        )
                    metadata = is_metadata_observation(tool, args)
                    if metadata:
                        # The index is a bounded observation with per-file
                        # authorization/SHA checks, not a repository snapshot.
                        # Explicit document previews and baseline capture retain
                        # their root claim and consistent exclusion from writes.
                        claims = []
                    # The panel still uses legacy bounded file reads. Give them
                    # the existing file-I/O lane, just like core read, so long
                    # commands cannot starve directory navigation or searches.
                    lane = "read" if metadata or tool in BOUNDED_FILE_TOOLS else "execution"
                    # Match the typed execution dispatcher, including the panel's
                    # legacy SSH entry. Never infer remote work from shell text.
                    remote = args if tool == "ssh_exec" else None
                    if tool == "exec" and not args.get("task") and args.get("target") != "agent":
                        remote = project.get("_core_ssh")
                    target = ""
                    if isinstance(remote, dict):
                        lane = "remote"
                        host = str(remote["host"])
                        try:
                            host = str(ipaddress.ip_address(host))
                        except ValueError:
                            host = host.rstrip(".").lower()
                        target = host + ":" + str(remote["port"])
                    # Managed worktrees retain the authenticated parent project
                    # ID; a new workspace cannot manufacture a new quota.
                    project_id = (
                        read_admission["project_key"]
                        if read_admission is not None
                        else project.get("id")
                        or canonical_path(project.get("_original_root", root))
                    )
                    admitted = None
                    if (
                        not metadata
                        and tool not in CORE_REMOTE
                        and tool not in PATH_READ_TOOLS
                        and tool != "download_artifact"
                    ):
                        admitted = stack.enter_context(
                            self._project_tracking(root, write, identifier)
                        )
                    queued_at = time.monotonic()
                    await stack.enter_async_context(
                        self.scheduler.slot(
                            identifier,
                            project_id,
                            lane,
                            target,
                            lambda reason: self.phase(
                                identifier,
                                "waiting_worker",
                                queue_reason=reason,
                                lane=lane,
                                queue_age_ms=round((time.monotonic() - queued_at) * 1000),
                            ),
                            claims=claims,
                            strict_order=args.get("options", {}).get("order") == "strict",
                            wait_policy=args.get("options", {}).get("wait_policy", "queue"),
                            initial_wait_seconds=max(0.01, args.get("yield_seconds", 1)),
                            max_queue_ms=args.get("options", {}).get("max_queue_ms"),
                            on_bypass=lambda count: self.phase(
                                identifier, "bypassed", bypassed_count=count, lane=lane
                            ),
                            on_resource_wait=lambda blockers: self.phase(
                                identifier,
                                "waiting_resource",
                                blocked_by=blockers,
                                queue_reason="resource_conflict",
                                lane=lane,
                                blocked_count=len(blockers),
                                resource_kinds=sorted({claim.kind for claim in claims}),
                                queue_age_ms=round((time.monotonic() - queued_at) * 1000),
                            ),
                        )
                    )
                    if admitted is not None:
                        admitted()
                    timer.reschedule(None)
            except TimeoutError as exc:
                raise DevError("QUEUE_EXPIRED", "超过首次执行期限，未开始操作") from exc
            yield

    @contextlib.asynccontextmanager
    async def _read_preflight_slot(self, identifier, project):
        # Root validation itself can block. Bound its processes with the existing
        # fair read lane, but release BEFORE waiting on any filesystem resource.
        # Unresolved legacy roots share a conservative key: resolving a path here
        # would defeat isolation, and caller aliases must not mint new quotas.
        project_id = project.get("id")
        if not isinstance(project_id, str) or not project_id:
            project_id = "__unresolved_read_preflight__"
        async with self.scheduler.slot(
            identifier,
            project_id,
            "read",
            on_wait=lambda reason: self.phase(
                identifier, "waiting_worker", queue_reason=reason, lane="read"
            ),
        ) as ticket:
            yield ticket

    @staticmethod
    def _probe_timeout(deadline, *, allow_outer_margin=False):
        if deadline is None:
            return workspace_probe.PROBE_TIMEOUT
        remaining = max(0.0, deadline - time.time())
        if allow_outer_margin:
            remaining += 0.05
        return min(float(workspace_probe.PROBE_TIMEOUT), remaining)

    def _probe_timeout_kwargs(self, fn, deadline, *, allow_outer_margin=False):
        if deadline is None:
            return {}
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return {}
        if "timeout_seconds" not in params and not any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return {}
        return {
            "timeout_seconds": self._probe_timeout(deadline, allow_outer_margin=allow_outer_margin)
        }

    async def _read_admission(self, identifier, tool, project, args, deadline):
        remaining = max(0, deadline - time.time()) if deadline is not None else None
        try:
            async with asyncio.timeout(remaining):
                async with self._read_preflight_slot(identifier, project):
                    return await workspace_probe.probe(
                        self.engine,
                        tool,
                        project,
                        args,
                        phase="admission",
                        **self._probe_timeout_kwargs(
                            workspace_probe.probe, deadline, allow_outer_margin=True
                        ),
                    )
        except TimeoutError as exc:
            raise DevError("QUEUE_EXPIRED", "超过首次执行期限，未开始操作") from exc

    @contextlib.asynccontextmanager
    async def _read_admission_context(self, identifier, tool, project, args, deadline):
        if not workspace_probe.eligible(tool, args):
            yield None, None, False
            return
        metadata = is_metadata_observation(tool, args)
        if tool != "read" and tool not in PATH_READ_TOOLS and not metadata:
            yield await self._read_admission(identifier, tool, project, args, deadline), None, False
            return
        remaining = max(0, deadline - time.time()) if deadline is not None else None
        try:
            async with asyncio.timeout(remaining) as timer:
                async with self._read_preflight_slot(identifier, project) as ticket:
                    async with self._read_worker(admission=True) as worker:
                        admission = await workspace_probe.probe(
                            self.engine,
                            tool,
                            project,
                            args,
                            phase="admission",
                            worker=worker,
                            **self._probe_timeout_kwargs(
                                workspace_probe.probe, deadline, allow_outer_margin=True
                            ),
                        )
                        claims = [] if metadata else [Claim(**item) for item in admission["claims"]]
                        lane = "read"
                        # One synchronous decision converts the preflight ticket
                        # and reserves resources. Failure leaves neither a path
                        # reservation nor a fairness turn behind while reaping.
                        reserved = (
                            self.scheduler.try_reserve(
                                identifier,
                                admission["project_key"],
                                lane,
                                replace=ticket,
                                claims=claims,
                                strict_order=args.get("options", {}).get("order") == "strict",
                                on_bypass=lambda count: self.phase(
                                    identifier, "bypassed", bypassed_count=count, lane=lane
                                ),
                            )
                            is not None
                        )
                        if reserved:
                            timer.reschedule(None)
                            yield admission, worker, True
                            return
                        await worker.abandon_admission(
                            **self._probe_timeout_kwargs(
                                worker.abandon_admission, deadline, allow_outer_margin=True
                            )
                        )
                    # The child is closed/reaped BEFORE waiting on either queue.
        except TimeoutError as exc:
            if not timer.expired():
                raise
            raise DevError("QUEUE_EXPIRED", "超过首次执行期限，未开始操作") from exc
        # Contended paths use the unchanged blocking queues, without a resident
        # child; execution will open a fresh worker and recheck current authority.
        yield admission, None, False

    def _read_worker(self, *, admission=False):
        pool = getattr(self, "_read_pool", None)
        if pool is None:
            return workspace_probe.ReadWorker(admission=admission)
        return workspace_probe.ReadWorker(admission=admission, pool=pool)

    @contextlib.asynccontextmanager
    async def _read_execution_worker(self, identifier, tool, args, root, *, existing=None):
        if not workspace_probe.eligible(tool, args):
            yield None
            return
        if existing is not None:
            self._read_workers[identifier] = (existing, root)
            try:
                yield existing
            finally:
                self._read_workers.pop(identifier, None)
            return
        async with self._read_worker() as worker:
            self._read_workers[identifier] = (worker, root)
            try:
                yield worker
            finally:
                self._read_workers.pop(identifier, None)

    async def _operation_root(
        self,
        tool,
        project,
        args,
        *,
        preflight_id=None,
        preflight_deadline=None,
        worker=None,
        expected_root=None,
        deadline=None,
    ):
        if workspace_probe.eligible(tool, args):
            if preflight_id is not None:
                remaining = (
                    max(0, preflight_deadline - time.time())
                    if preflight_deadline is not None
                    else None
                )
                try:
                    async with asyncio.timeout(remaining):
                        async with self._read_preflight_slot(preflight_id, project):
                            return await workspace_probe.root(
                                self.engine,
                                tool,
                                project,
                                args,
                                **self._probe_timeout_kwargs(
                                    workspace_probe.root,
                                    preflight_deadline,
                                    allow_outer_margin=True,
                                ),
                            )
                except TimeoutError as exc:
                    raise DevError("QUEUE_EXPIRED", "超过首次执行期限，未开始操作") from exc
            # These rechecks already hold the execution slot. Re-entering the
            # lane here could deadlock when all slots are occupied by readers.
            return await self._recheck_probe_root(
                tool, project, args, worker, expected_root, deadline
            )
        return await self.disk_call(self.engine.root, project, tool in MUTATING)

    async def _recheck_probe_root(self, tool, project, args, worker, expected_root, deadline):
        kwargs = self._probe_timeout_kwargs(workspace_probe.root, deadline)
        if kwargs.get("timeout_seconds", workspace_probe.PROBE_TIMEOUT) <= 0:
            raise DevError("QUEUE_EXPIRED", "超过首次执行期限，未开始操作")
        try:
            return await workspace_probe.root(
                self.engine,
                tool,
                project,
                args,
                worker=worker,
                expected_root=expected_root,
                **kwargs,
            )
        except DevError as exc:
            if (
                exc.code == "PROJECT_DISCOVERY_TIMEOUT"
                and deadline is not None
                and time.time() >= deadline
            ):
                raise DevError("QUEUE_EXPIRED", "超过首次执行期限，未开始操作") from exc
            raise

    @staticmethod
    def _resource_busy_detail(detail):
        from shared.scheduler_config import safe_queue_detail

        return {
            **safe_queue_detail({"queue_reason": detail.get("reason")}),
            "blocked_by": [
                value
                for value in detail.get("blocked_by", [])[:64]
                if isinstance(value, str) and len(value) <= 100
            ],
        }

    async def _execution_metadata(self, tool, project, spec, root):
        if tool != "agent_diagnostics":
            return execution_info(self.config, project, spec, root)
        observed = await self.metadata.refresh()
        return {
            "build": observed["build"],
            "metadata_observation": self.metadata.observation(),
            **self.job_counts(),
            "scheduler": self.scheduler.snapshot(project.get("id") or canonical_path(root)),
            "telemetry_errors": self.telemetry.errors,
            "telemetry_dropped": getattr(self.telemetry, "dropped", 0),
            "probe_replies_deferred": self._status_replies_deferred,
        }

    def _register_call(self, identifier, request, queued_at):
        started = time.monotonic()
        previous = self.journal.start(identifier, request)
        return previous, {
            "register_queue_ms": round((started - queued_at) * 1000),
            "register_run_ms": round((time.monotonic() - started) * 1000),
        }

    @staticmethod
    def _is_knowledge_maintenance(request):
        maintenance = request.get("knowledge_maintenance")
        return (
            isinstance(maintenance, list)
            and len(maintenance) == 3
            and all(isinstance(value, str) and value for value in maintenance)
        )

    async def _report_accepted(self, id, bounded_execution):
        sending = time.monotonic()
        await self.send(
            {
                "type": "accepted",
                "id": id,
                **({"bounded_execution": bounded_execution} if bounded_execution else {}),
            }
        )
        self.phase(id, "accepted", receipt_send_ms=round((time.monotonic() - sending) * 1000))

    async def handle(self, request):
        id = request["id"]
        not_after = request.get("not_after")
        tool_contract_version = request.get("tool_contract_version")
        # Hub-authenticated delivery metadata is not part of the journal request
        # fingerprint: tightening policy must not break receipt recovery.
        execution_policy = request.get("execution_policy")
        integration_context = request.get("integration_context")
        core_ssh = request.get("core_ssh")
        bounded_execution = request.get("bounded_execution")
        runtime_requirement = request.get("project_runtime_requirement")
        knowledge_maintenance = self._is_knowledge_maintenance(request)
        request = {k: request.get(k) for k in ("tool", "project", "args")}
        if bounded_execution is not None:
            # Unlike mutable transport policy, a time budget is immutable work
            # identity: changing it under the same operation ID is a conflict.
            request["bounded_execution"] = bounded_execution
        if runtime_requirement is not None:
            request["project_runtime_requirement"] = runtime_requirement
        try:
            previous, registration = await self.disk_call(
                self._register_call, id, request, time.monotonic()
            )
            if previous is not None:
                await self.send({"type": "result", "id": id, "result": previous})
                return
        except DevError as exc:
            if exc.code == "ALREADY_RUNNING":
                await self.report_status(id)
            else:
                await self.send(
                    {
                        "type": "result",
                        "id": id,
                        "result": {
                            "ok": False,
                            "error": {"code": exc.code, "message": exc.message},
                        },
                    }
                )
            return
        self.phase(id, "registered", publish_trace=False, **registration)
        try:
            if (
                self.lifecycle.handoff_pending
                or self.lifecycle.base
                and (self.lifecycle.base / ".install.lock").exists()
            ):
                raise DevError(
                    "AGENT_MAINTENANCE", "Agent 正在本机安装、升级或卸载，请完成后重试", 409
                )
            if bounded_execution is not None:
                from shared.bounded_execution import validate_budget

                bounded_execution = validate_budget(bounded_execution)
                if (
                    request.get("tool") != "exec"
                    or not isinstance(request.get("project"), dict)
                    or request["project"].get("id") != bounded_execution["project_id"]
                    or not isinstance(request.get("args"), dict)
                    or request["args"].get("task")
                    or request["args"].get("timeout_seconds")
                    != bounded_execution["timeout_seconds"]
                    or type(not_after) not in (int, float)
                    or not math.isfinite(not_after)
                    or not_after
                    > min(
                        bounded_execution["consumer_lease_until"], bounded_execution["hard_until"]
                    )
                ):
                    raise DevError(
                        "BOUNDED_EXECUTION_MISMATCH", "原命令预算和首次执行身份不匹配", 409
                    )
            await self._report_accepted(id, bounded_execution)
            tool, project, args = request["tool"], request["project"], request["args"]
            if (
                not isinstance(tool, str)
                or not isinstance(project, dict)
                or not isinstance(args, dict)
            ):
                raise DevError("INVALID_REQUEST", "操作必须包含 tool、project 和 args 对象")
            validate_call_epoch(tool, tool_contract_version)
            # Never accept a project/argument-supplied exemption. Legacy frames
            # without metadata still obey the independently configured local floor.
            project = {
                **project,
                "_execution_policy": execution_policy,
                "_knowledge_maintenance": tool == "project_knowledge_build"
                and knowledge_maintenance,
                # Hub response budget (CODEPIER_MCP_RESPONSE_BYTES); never from args.
                "_response_bytes": _response_page_budget(request),
                "_core_ssh": core_ssh,
                "_bounded_execution": bounded_execution,
                "_runtime_requirement": None,
                "_integration_admin": False,
                "_roots_admin": False,
                "_integration_owner": None,
                "_computer_scopes": [],
            }
            if isinstance(integration_context, dict):
                owner = integration_context.get("owner")
                if (
                    not isinstance(owner, str)
                    or not 1 <= len(owner) <= 600
                    or integration_context.get("device_id") != self.config["device_id"]
                ):
                    raise DevError("INTEGRATION_IDENTITY", "经过认证的执行身份无效", 403)
                admin = (
                    integration_context.get("admin") is True
                    and isinstance(execution_policy, dict)
                    and execution_policy.get("origin") == "panel"
                )
                project.update(
                    _integration_owner=owner,
                    _integration_admin=admin,
                    _roots_admin=bool(
                        admin and tool in PANEL_ROOTS_TOOLS and project.get("id") is None
                    ),
                    _coding_owner=owner,
                    _coding_device=integration_context["device_id"],
                    device_id=integration_context["device_id"],
                    _coding_scopes=integration_context.get("scopes", []),
                    _computer_scopes=integration_context.get("scopes", []),
                    _authority_revision=integration_context.get("authority_revision"),
                    _runtime_requirement=integration_context.get("runtime_requirement"),
                )
                self.integrations.remember_project(project)
            if runtime_requirement is not None:
                from shared.runtime_requirements import valid_requirement

                if (
                    not valid_requirement(runtime_requirement, project.get("id"))
                    or project.get("_runtime_requirement") != runtime_requirement
                ):
                    raise DevError(
                        "RUNTIME_REQUIREMENT_INVALID",
                        "Runtime requirement lacks matching authenticated delivery metadata",
                        403,
                    )
            elif project.get("_runtime_requirement") is not None:
                raise DevError(
                    "RUNTIME_REQUIREMENT_INVALID",
                    "Runtime requirement is missing from original operation identity",
                    403,
                )
            if args.get("workspace_id"):
                project = await self.disk_call(self.integrations.project, project, args)
            self.integration_projects[id] = project
            self.integration_tool_names[id] = tool
            await self.disk_call(self.integrations.control.guard, tool, project)
            if not_after is not None and (
                type(not_after) not in {int, float} or not math.isfinite(not_after)
            ):
                raise DevError("INVALID_REQUEST", "操作期限必须是有限时间戳")
            if (
                self.stop_event.is_set()
                and id not in self.cancelled
                and not self.journal.is_cancelled(id)
            ):
                raise asyncio.CancelledError
            if id in self.cancelled or self.journal.is_cancelled(id):
                raise DevError("CANCELLED", "操作开始前已取消")
            if not_after is not None and time.time() > not_after:
                raise DevError("QUEUE_EXPIRED", "超过首次执行期限，尚未开始操作；请确认后重新提交")
            if tool == "system_validate":
                root, spec = self.engine.root(project)
                await self._begin_operation(id, tool, args, deadline=not_after)
                result = {
                    "root": str(root),
                    "writable": spec.get("writable", True),
                    "allow_tasks": spec.get("allow_tasks", False),
                }
            elif tool in DEVICE_ACTIONS:
                if getattr(self.computer, "session", None):
                    raise DevError(
                        "COMPUTER_BUSY", "请先结束桌面控制会话，再更新、重启或卸载 Agent", 409
                    )
                live_cli = self.native.live()
                if live_cli:
                    raise DevError(
                        "CLI_BUSY",
                        "先显式停止原生会话，再更新、重启或卸载 Agent",
                        409,
                        sessions=[{"id": r["id"], "project_id": r["project_id"]} for r in live_cli],
                    )
                if any(job_id != id for job_id in self.jobs) or self.processes:
                    raise DevError("AGENT_BUSY", "设备仍有本机操作在执行；等待完成后再管理 Agent")
                from agent import lsp_navigation

                await self._begin_operation(id, tool, args, deadline=not_after)
                with contextlib.suppress(Exception):
                    await lsp_navigation.shutdown_all(self)
                await self.send({"type": "started", "id": id})
                self.phase(id, "preparing_lifecycle", action=tool)
                result = await self.lifecycle.prepare(id, tool, args)
                self.phase(id, "lifecycle_prepared", action=tool)
            elif tool not in TOOLS or TOOLS[tool].local:
                raise DevError("UNKNOWN_TOOL", "该操作不能由 Agent 执行")
            elif tool in PANEL_ROOTS_TOOLS:
                from agent.roots_panel import call as roots_settings_call

                args = TOOLS[tool].model.model_validate(args).model_dump()
                await self._begin_operation(id, tool, args, deadline=not_after)
                await self.send({"type": "started", "id": id})
                self.phase(id, "directory_grants")
                result = await self._committed_io(roots_settings_call, self, tool, project, args)
            elif tool in PANEL_RUNTIME_TOOLS:
                from agent.runtime_panel import call as runtime_settings_call

                args = TOOLS[tool].model.model_validate(args).model_dump()
                await self._begin_operation(id, tool, args, deadline=not_after)
                await self.send({"type": "started", "id": id})
                self.phase(id, "runtime_settings")
                result = await self._committed_io(runtime_settings_call, self, tool, project, args)
            elif tool in {"execution_info", "agent_diagnostics"}:
                TOOLS[tool].model.model_validate(args)
                root, spec = await self.disk_call(self.engine.root, project)
                await self._begin_operation(id, tool, args, deadline=not_after)
                result = await self._execution_metadata(tool, project, spec, root)
            elif tool in COMPUTER_TOOLS:
                args = TOOLS[tool].model.model_validate(args).model_dump()
                self.engine.root(project, tool in MUTATING and tool != "computer_session_close")
                if agent_blocks_codex(self.config, project) and codex_computer_target(
                    tool, args, self.computer.session
                ):
                    raise DevError("CODEX_REMOTE_DISABLED", DENIAL_MESSAGE, 403)
                if agent_blocks_computer(self.config, project) and computer_denial(tool, args):
                    raise DevError(COMPUTER_DENIAL_CODE, COMPUTER_DENIAL_MESSAGE, 403)
                scopes = project.get("_computer_scopes")
                if required_scope(tool, args) == "computer" and (
                    not isinstance(scopes, list) or "computer" not in scopes
                ):
                    raise DevError(
                        "INSUFFICIENT_SCOPE",
                        "原生 computer 调用需要当前已认证的 computer 权限",
                        403,
                    )
                await self._begin_operation(id, tool, args, deadline=not_after)
                await self.send({"type": "started", "id": id})
                self.phase(id, "executing")
                result = await self.computer.execute(
                    tool,
                    project,
                    args,
                    not_after=not_after,
                    operation_id=id,
                    phase=lambda stage, **detail: self.phase(id, stage, **detail),
                )
            elif tool in {
                "tasks_list",
                "searches_get",
                "searches_cancel",
                "readiness_get",
                "lsp_status",
                "browser_status",
                "integration_control",
                "validations_list",
                "browser_close",
            }:
                # Config/status queries do not read project contents. Keep them
                # available while a shell owns the project and all workers are busy.
                args = TOOLS[tool].model.model_validate(args).model_dump()
                if tool != "readiness_get" or not args.get("operation_kind"):
                    self.engine.root(project)
                await self._begin_operation(id, tool, args, deadline=not_after)
                await self.send({"type": "started", "id": id})
                self.phase(id, "executing")
                result = await self.execute(id, tool, project, args)
            else:
                args = TOOLS[tool].model.model_validate(args).model_dump()
                async with self._read_admission_context(id, tool, project, args, not_after) as (
                    admission,
                    admission_worker,
                    reserved,
                ):
                    if admission is not None:
                        root = Path(admission["root"])
                    else:
                        root, _ = await self._operation_root(
                            tool, project, args, deadline=not_after
                        )
                    # Resource ownership and execution capacity are one grant;
                    # waiting work owns neither and independent projects can run.
                    slot_write = tool in MUTATING
                    if tool == "tasks_run":
                        task_config = self.config.get("tasks", {}).get(args["task"], {})
                        slot_write = task_config.get("allow_read_concurrency") is not True
                    elif tool == "exec" and is_read_only_exec(tool, args, config=self.config):
                        slot_write = False
                    async with self.execution_slot(
                        id,
                        tool,
                        project,
                        args,
                        root,
                        slot_write,
                        not_after,
                        read_admission=admission,
                        reserved=reserved,
                    ):
                        if (
                            self.stop_event.is_set()
                            and id not in self.cancelled
                            and not self.journal.is_cancelled(id)
                        ):
                            raise asyncio.CancelledError
                        if id in self.cancelled or self.journal.is_cancelled(id):
                            raise DevError("CANCELLED", "操作开始前已取消")
                        if not_after is not None and time.time() > not_after:
                            raise DevError(
                                "QUEUE_EXPIRED", "超过首次执行期限，尚未开始操作；请确认后重新提交"
                            )
                        async with self._read_execution_worker(
                            id, tool, args, root, existing=admission_worker
                        ) as read_worker:
                            await self.disk_call(self.integrations.control.guard, tool, project)
                            if args.get("workspace_id"):
                                project = await self.disk_call(
                                    self.integrations.project, project, args
                                )
                            current_root, _ = await self._operation_root(
                                tool,
                                project,
                                args,
                                worker=read_worker,
                                expected_root=root,
                                deadline=not_after,
                            )
                            if current_root != root:
                                raise DevError(
                                    "ROOT_CHANGED",
                                    "排队期间项目根目录发生变化，请确认映射后重新提交",
                                )
                            await self._begin_operation(id, tool, args, deadline=not_after)
                            await self.send({"type": "started", "id": id})
                            if (
                                id in self.cancelled
                                or self.journal.is_cancelled(id)
                                or self.stop_event.is_set()
                            ):
                                raise DevError("CANCELLED", "操作开始前已取消")
                            self.phase(id, "executing")
                            result = await self._execute_started(id, tool, project, args, not_after)
                            concurrency = self.resources.concurrency_for(id)
                            if concurrency and isinstance(result, dict):
                                result["concurrency"] = concurrency
            if id in self.shutdown_interrupted:
                raise DevError(
                    "INTERRUPTED", "Agent 停止时中断了执行中的进程；请核对本机结果，不自动重跑"
                )
            result = {"ok": True, "data": result}
        except asyncio.CancelledError:
            if self.journal.fast_status(id)[
                "status"
            ] == "accepted" and not self.journal.is_cancelled(id):
                # No side effect began. Leave the durable accepted receipt for
                # startup's accepted -> retryable recovery, never finish it.
                self.telemetry.abandon(id)
                self.pending_output.pop(id, None)
                self.pending_output.pop("trace:" + id, None)
                self.integration_projects.pop(id, None)
                self.integration_tool_names.pop(id, None)
                raise
            result = {
                "ok": False,
                "error": {
                    "code": "CANCELLED" if self.journal.is_cancelled(id) else "INTERRUPTED",
                    "message": "操作已取消"
                    if self.journal.is_cancelled(id)
                    else "Agent 进程被停止；检查本机结果后再决定是否重做",
                },
            }
        except DevError as exc:
            if (
                exc.code == "AGENT_STOPPING"
                and self.journal.fast_status(id)["status"] == "accepted"
                and not self.journal.is_cancelled(id)
            ):
                # Scheduler.close may wake the waiter before shutdown cancels
                # its task. It has exactly the same never-started receipt.
                self.telemetry.abandon(id)
                self.pending_output.pop(id, None)
                self.pending_output.pop("trace:" + id, None)
                self.integration_projects.pop(id, None)
                self.integration_tool_names.pop(id, None)
                raise asyncio.CancelledError from exc
            result = {"ok": False, "error": {"code": exc.code, "message": exc.message}}
            result["error"].update(
                safe_filesystem_error_detail(request.get("tool"), exc.code, exc.details)
            )
            result["error"].update(safe_review_error_detail(exc.code, exc.details))
            if exc.code == "RESOURCE_BUSY":
                result["error"].update(self._resource_busy_detail(exc.details))
            if request.get("tool") == "download_artifact":
                result["error"].update(safe_import_error_detail(exc.details))
            if isinstance(request.get("tool"), str) and request["tool"] in COMPUTER_TOOLS:
                result["error"].update(safe_detail(exc.details))
                if exc.details.get("next") == "computer_observe":
                    result["error"]["next"] = "computer_observe"
                if exc.details.get("input_sent") is False:
                    result["error"]["input_sent"] = False
        except Exception as exc:
            # Pydantic model errors may include raw input (including passwords).
            from pydantic import ValidationError

            if isinstance(exc, ValidationError):
                issues = [
                    {"field": ".".join(map(str, e["loc"])), "message": e["msg"]}
                    for e in exc.errors()
                ]
                result = {
                    "ok": False,
                    "error": {
                        "code": "INVALID_ARGUMENTS",
                        "message": json.dumps(issues, ensure_ascii=False)[:1500],
                    },
                }
            else:
                result = {"ok": False, "error": {"code": "AGENT_ERROR", "message": str(exc)[:1500]}}
        finally:
            self.cancelled.discard(id)
            self.shutdown_interrupted.discard(id)
        self.finishing.add(id)
        result["trace"] = self.phase(id, "persisting") or self.telemetry.snapshot(id)
        delay = 1
        while True:
            try:
                await self.disk_call(self.journal.finish, id, result)
                break
            except (sqlite3.Error, OSError) as exc:
                # Keep the real result in this job while a transient disk fault
                # recovers; reporting running forever after dropping it loses
                # the only safe way to acknowledge an already executed write.
                LOGGER.warning("操作 %s 结果暂时无法持久化，将重试（%s）", id, type(exc).__name__)
                if self.stop_event.is_set():
                    raise
                try:
                    await asyncio.wait_for(self.stop_event.wait(), delay)
                except asyncio.TimeoutError:
                    pass
                delay = min(delay * 2, 30)
        await self._send_finished(id, result)

    async def _send_finished(self, id, result):
        final_trace = self.phase(id, "result_ready", publish_trace=False)
        self.telemetry.abandon(id)
        self.pending_output.pop(id, None)
        self.pending_output.pop("trace:" + id, None)
        self.finishing.discard(id)
        self.integration_projects.pop(id, None)
        self.integration_tool_names.pop(id, None)
        sent = await self.send({"type": "result", "id": id, "result": result})
        if sent and final_trace and final_trace[-1]["stage"] == "result_ready":
            # Publish after (and independently of) the durable reply. Replaying
            # the result keeps its immutable payload unchanged.
            self._queue_trace(id, final_trace[-1:])

    def transfer_done(self, task):
        self.transfer_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def send_artifact(self, request, socket):
        try:
            work = asyncio.create_task(
                asyncio.to_thread(
                    self.artifacts.chunk,
                    request["project"],
                    request["artifact_id"],
                    request["offset"],
                )
            )
            try:
                data = await asyncio.shield(work)
            except asyncio.CancelledError:
                await work
                raise
            result = {"ok": True, "data": data}
        except DevError as exc:
            result = {"ok": False, "error": {"code": exc.code, "message": exc.message}}
        except (OSError, KeyError, TypeError):
            result = {
                "ok": False,
                "error": {"code": "ARTIFACT_UNAVAILABLE", "message": "产物快照不可读取"},
            }
        if self.socket is socket:
            await self.send(
                {"type": "artifact_chunk", "request_id": request["request_id"], "result": result}
            )

    @staticmethod
    def bounded_timeout(project, local_timeout):
        budget = project.get("_bounded_execution")
        if budget is None:
            return local_timeout
        from shared.bounded_execution import execution_timeout

        remaining = execution_timeout(
            budget,
            project_id=project.get("id"),
            requested_seconds=budget["timeout_seconds"],
            now=time.time(),
        )
        return min(local_timeout, remaining)

    @staticmethod
    async def _committed_io(function, *args, **kwargs):
        """Keep ownership until uncancellable I/O settles, even after repeated cancel.

        Once dispatched, file/config mutation must report its actual outcome,
        not cancellation after a successful commit. Only the wrapper is shielded;
        worker exceptions still propagate unchanged to the durable receipt.
        """
        work = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
        return work.result()

    @staticmethod
    async def _snapshot_io(function, *args, **kwargs):
        """Do not release source claims while an uncancellable clone is running."""
        work = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        cancelled = False
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                cancelled = True
        result = work.result()
        if cancelled:
            raise asyncio.CancelledError
        return result

    def _preflight_local_execution(self, project, args, root):
        from agent.project_runtime import prepare, selected, legacy_environment

        current_root, spec = self.engine.root(project, True)
        if current_root != root:
            raise DevError("ROOT_CHANGED", "Workspace mapping changed before preparation", 409)
        if args.get("task"):
            task = self.config.get("tasks", {}).get(args["task"])
            if not project.get("allow_tasks") or not spec.get("allow_tasks"):
                raise DevError("TASKS_DISABLED", "Project execution is disabled", 403)
            if not task or not self.task_allowed(task, project):
                raise DevError("TASK_NOT_ALLOWED", "Task is not authorized for this project", 403)
            command = task.get("command")
            if (
                not isinstance(command, list)
                or not command
                or any(not isinstance(x, str) or "\x00" in x for x in command)
            ):
                raise DevError("TASK_CONFIG", "Task command must be an argument array")
            cwd = self.engine.path(root, task.get("cwd", "."))
            env = task.get("env", {})
        else:
            command, cwd, env = prepare_shell(self.config, project, spec, root, args)
        env = {key: value for key, value in env.items() if key != "CODEPIER_RUN_DIR"}
        profile = selected(self.config, project)
        if profile["mode"] == "native_compat":
            environment = legacy_environment(
                self.config["shell"]["inherit_env"] if not args.get("task") else False,
                env,
                full_access=not args.get("task"),
            )
            enforce_argv(self.config, project, command, cwd, environment)
        elif args.get("task"):
            # Named tasks keep one executable-resolution point: run_process.
            # Preflight validates authorization/environment without duplicating
            # runtime preparation or changing the configured-task dispatcher.
            from agent.project_runtime import build_environment

            environment = build_environment(self.config, project, root, env, create=False)
            enforce_argv(self.config, project, command, cwd, environment)
        else:
            plan = prepare(self.config, project, root, command, cwd, env, create=False)
            enforce_argv(self.config, project, plan.command, plan.cwd, plan.environment)
        return command, cwd, env

    async def prepare_snapshot(self, id, project, args, root, deadline):
        from agent.project_runtime import selected, descriptor
        from agent.snapshots import SnapshotManager

        if args.get("target", "agent") != "agent":
            raise DevError("SNAPSHOT_RUNTIME_UNSUPPORTED", "Snapshot execution is local only")
        if args.get("options", {}).get("wait_policy") == "fail_fast":
            raise DevError(
                "INVALID_ARGUMENT", "Snapshot preparation cannot be combined with fail_fast"
            )
        command, cwd, env = self._preflight_local_execution(project, args, root)
        if selected(self.config, project)["mode"] != "project_clean_v1" or project.get(
            "_runtime_requirement"
        ):
            raise DevError(
                "SNAPSHOT_RUNTIME_UNSUPPORTED",
                "Snapshots require project_clean_v1; native and container runtimes must use worktrees",
            )
        if not cwd.is_relative_to(root):
            raise DevError(
                "SNAPSHOT_UNSAFE", "Snapshot cwd must remain inside the source workspace"
            )
        for resource in args.get("resources", []):
            if resource.get("kind", "path") != "path":
                continue
            path = Path(resource["name"])
            path = (path if path.is_absolute() else cwd / path).resolve()
            if not path.is_relative_to(root):
                raise DevError(
                    "SNAPSHOT_UNSAFE",
                    "Snapshot resource paths must remain inside the source workspace",
                )
        if not hasattr(self, "_execution_snapshots"):
            self._execution_snapshots = {}
        if id in self._execution_snapshots:
            raise DevError("SNAPSHOT_EXISTS", "This operation already owns a snapshot", 409)
        project_id = project.get("id") or canonical_path(project.get("_original_root", root))
        claim = Claim("agent", "path", canonical_path(root), False, "process", True)
        async with self.scheduler.slot(
            id,
            project_id,
            "execution",
            claims=[claim],
            strict_order=True,
            on_resource_wait=lambda blockers: self.phase(
                id,
                "waiting_resource",
                blocked_by=blockers,
                queue_reason="resource_conflict",
                lane="execution",
            ),
        ):
            if deadline is not None and time.time() >= deadline:
                raise DevError("QUEUE_EXPIRED", "Snapshot preparation deadline expired")
            self._preflight_local_execution(project, args, root)
            runtime = descriptor(self.config, project, root)
            holder = {}

            def clone():
                manager = SnapshotManager(self.state_dir)
                manager.cleanup()
                snapshot = manager.create(root, id, str(cwd.relative_to(root)))
                holder.update(
                    manager=manager,
                    snapshot=snapshot,
                    root=root,
                    revision=runtime["revision"],
                    success=False,
                )

            try:
                await self._snapshot_io(clone)
            except BaseException:
                if holder:
                    await self._snapshot_io(
                        holder["manager"].finish, holder["snapshot"], success=False
                    )
                raise
            self._execution_snapshots[id] = holder

    async def finish_snapshot(self, id):
        holder = getattr(self, "_execution_snapshots", {}).pop(id, None)
        if holder:
            await self._snapshot_io(
                holder["manager"].finish, holder["snapshot"], success=holder["success"]
            )

    async def _allocate_output_log(self, identifier, project, root):
        from agent.operation_logs import OperationLog
        from agent.run_directories import prepare_run_directory

        if not hasattr(self, "_execution_run_dirs"):
            self._execution_run_dirs = {}
        if not hasattr(self, "_execution_logs"):
            self._execution_logs = {}
        if root not in self._run_cleanup_projects:
            self._run_cleanup_projects[root] = (project, 0.0)
            self._run_cleanup_wake.set()

        def allocate():
            path = prepare_run_directory(root, identifier)
            self._execution_run_dirs[identifier] = path
            self._execution_logs[identifier] = OperationLog(path)
            return path

        return await self._snapshot_io(allocate)

    async def _finalize_snapshot_execution(self, holder, args, run_dir, result):
        artifacts = await self._snapshot_io(
            holder["manager"].extract_artifacts,
            holder["snapshot"],
            args.get("snapshot_artifacts", []),
            run_dir,
        )
        holder["success"] = (
            result.get("exit_code") == 0
            and not result.get("timed_out")
            and not result.get("cancelled")
        )
        result.update(
            snapshot_artifacts=artifacts,
            snapshot_execution={
                "mode": "copy_on_write",
                "os_sandbox": False,
                "excluded": [".git", ".codepier"],
                "retained": not holder["success"],
            },
        )

    async def _attach_execution_log(self, id, root, args, result):
        log = self._execution_logs[id]
        await self._snapshot_io(log.close)
        result["output_log"] = log.receipt(id)
        result["run_directory"] = ".codepier/runs/" + id
        if any(
            resource.get("kind", "path") == "path"
            and resource.get("mode") == "write"
            and (
                Path(resource["name"])
                if Path(resource["name"]).is_absolute()
                else root / args.get("cwd", ".") / resource["name"]
            ).resolve()
            == root
            for resource in args.get("resources", [])
        ):
            result.setdefault("warnings", []).append(
                "根目录写声明会阻塞项目写入及其他进程；strict 模式也会阻塞文件读取。请按实际修改范围声明资源。"
            )

    def _prepare_ssh_command(self, project, args, saved_vps_target):
        root, spec = self.engine.root(project, True)
        # Preserve the original local denial before runtime compatibility
        # diagnostics; a disabled permission must not look like a request
        # to select a broader execution mode.
        from agent.shell import shell_denial

        denial = shell_denial(self.config, project, spec)
        if denial:
            raise DevError(*denial, 403)
        from agent.project_runtime import selected

        mode = selected(self.config, project)["mode"]
        # A saved VPS is an explicit, separately authorized remote target,
        # never a fallback for a failed local runtime. Only this internal
        # call path receives the transport prepared from the bound VPS.
        saved_transport = (
            isinstance(saved_vps_target, str)
            and saved_vps_target.startswith("vps:")
            and isinstance(project.get("_core_ssh"), dict)
            and TOOLS["ssh_exec"].model.model_validate(project["_core_ssh"]).model_dump() == args
        )
        if (
            project.get("_runtime_requirement")
            or mode == "container_v1"
            or (mode != "native_compat" and not saved_transport)
        ):
            raise DevError(
                "RUNTIME_REMOTE_TARGET_UNSUPPORTED",
                "This project runtime does not support native SSH transport; choose a separately authorized compatible target",
                403,
            )
        return root, saved_transport

    def _ssh_command_output_callbacks(self, id):
        seq = 0
        last_snapshot = 0.0
        last_snapshot_output = None

        async def on_chunk_text(text):
            log = getattr(self, "_execution_logs", {}).get(id)
            if log is not None:
                await self._snapshot_io(log.append, text)

        async def on_output(decoded_output, final):
            nonlocal seq, last_snapshot, last_snapshot_output
            now = time.monotonic()
            if not final and now - last_snapshot < 0.25:
                return
            if last_snapshot_output != decoded_output:
                seq += 1
                last_snapshot = now
                last_snapshot_output = decoded_output
                self.pending_output[id] = {
                    "type": "output",
                    "id": id,
                    "snapshot": True,
                    "seq": seq,
                    "text": decoded_output,
                }
                self.output_wake.set()

        return on_chunk_text, on_output

    async def _execute_ssh_command(self, id, project, args, saved_vps_target, not_after):
        root, saved_transport = self._prepare_ssh_command(project, args, saved_vps_target)
        from agent.vps_exec import execute_vps_command

        shell = self.config["shell"]
        if args["timeout_seconds"] > shell["max_timeout_seconds"]:
            raise DevError("SHELL_TIMEOUT_LIMIT", "请求超时超过本机 Shell 执行上限")
        timeout = self.bounded_timeout(project, args["timeout_seconds"])
        if saved_transport:
            await self._allocate_output_log(id, project, root)

        on_chunk_text, on_output = self._ssh_command_output_callbacks(id)

        # This is the existing authenticated Hub start deadline, not the
        # SSH transport timeout. A connection can span the deadline without
        # having sent the command. Once dispatched, its runtime budget owns it.
        def require_vps_start_deadline():
            if not_after is not None and time.time() > not_after:
                raise DevError(
                    "QUEUE_EXPIRED", "超过首次执行期限，尚未发送远程命令；请查询原操作回执"
                )

        require_vps_start_deadline()
        result = await execute_vps_command(
            operation_id=id,
            host=args["host"],
            port=args["port"],
            username=args["username"],
            password=args["password"],
            command=args["command"],
            timeout_seconds=timeout,
            credential_source="saved_vps" if saved_transport else "inline_compat",
            cancelled=lambda: id in self.cancelled or self.journal.is_cancelled(id),
            stopping=self.stop_event.is_set,
            record=lambda stage, **detail: self.phase(id, stage, **detail),
            on_chunk_text=on_chunk_text,
            on_output=on_output,
            require_authority=require_vps_start_deadline if not_after is not None else None,
        )
        result["transport_runtime"] = {
            "mode": "native_ssh_transport",
            "engine": result["transport_runtime"],
            "isolation": "none",
            "grants_authority": False,
            **({"target": saved_vps_target} if saved_transport else {}),
        }
        if saved_transport:
            log = self._execution_logs[id]
            if result.get("output_capture", {}).get("complete", True):
                log.finish()
            await self._snapshot_io(log.close)
            result["output_log"] = log.receipt(id)
        return {
            **result,
            "host": args["host"],
            "port": args["port"],
            "username": args["username"],
        }

    async def _execute_started(self, id, tool, project, args, not_after):
        if tool == "ssh_exec" or (tool == "exec" and args.get("target", "agent") != "agent"):
            return await self.execute(id, tool, project, args, not_after=not_after)
        return await self.execute(id, tool, project, args)

    async def _execute_vps_target(self, operation_id, project, args, not_after):
        if args.get("stage_artifact") is not None:
            from agent.vps_artifact_stage import stage_for_operation

            return await stage_for_operation(self, operation_id, project, args, not_after)
        from shared.contracts import SSHExec

        if not isinstance(project.get("_core_ssh"), dict):
            raise DevError("VPS_TRANSPORT_MISSING", "缺少 Hub 验证的 VPS 连接，未执行命令", 409)
        forwarded = SSHExec.model_validate(project["_core_ssh"]).model_dump()
        result = await self.execute(
            operation_id,
            "ssh_exec",
            project,
            forwarded,
            saved_vps_target=args["target"],
            not_after=not_after,
        )
        result.setdefault("warnings", []).append(
            "Remote execution does not provide CODEPIER_RUN_DIR; use a target-local unique output directory."
        )
        return result

    async def execute(self, id, tool, project, args, *, saved_vps_target=None, not_after=None):
        if workspace_probe.eligible(tool, args):
            entry = self._read_workers.get(id)
            if entry is None:
                worker, root = None, None
            else:
                worker, root = entry[0], entry[1]
            return await workspace_probe.probe(
                self.engine,
                tool,
                project,
                args,
                worker=worker,
                expected_root=root,
            )
        from shared.integration_contracts import REMOTE_TOOLS

        if tool == "exec":
            from agent.run_directories import finish_run_directory

            local = args.get("target", "agent") == "agent"
            run_dir = None
            holder = getattr(self, "_execution_snapshots", {}).get(id)
            if args.get("isolation") == "snapshot" and holder is None:
                raise DevError(
                    "SNAPSHOT_UNPREPARED", "Snapshot execution requires admitted preparation", 409
                )
            if local:
                root, _ = self.engine.root(project, True)
                self._preflight_local_execution(project, args, root)
            try:
                if local:
                    run_dir = await self._allocate_output_log(id, project, root)
                if args["task"]:
                    from shared.contracts import Task

                    forwarded = Task.model_validate(
                        {k: v for k, v in args.items() if k in Task.model_fields}
                    ).model_dump()
                    result = await self.execute(id, "tasks_run", project, forwarded)
                elif local:
                    from shared.contracts import ShellExec

                    forwarded = ShellExec.model_validate(
                        {k: v for k, v in args.items() if k in ShellExec.model_fields}
                    ).model_dump()
                    result = await self.execute(id, "shell_exec", project, forwarded)
                else:
                    result = await self._execute_vps_target(id, project, args, not_after)
                if holder:
                    await self._finalize_snapshot_execution(holder, args, run_dir, result)
                if run_dir is not None:
                    await self._attach_execution_log(id, root, args, result)
                output = result.get("output", "")
                tail = (
                    "\n".join(output.split("\n")[-2000:])
                    .encode("utf-8")[-50 * 1024 :]
                    .decode("utf-8", errors="ignore")
                )
                return {
                    **result,
                    "output": tail,
                    "output_truncated": bool(result.get("output_truncated") or tail != output),
                    **(
                        {
                            "execution_budget": project["_bounded_execution"],
                            "execution_budget_enforced": True,
                        }
                        if project.get("_bounded_execution")
                        else {}
                    ),
                    "target": args["target"],
                    "resource_coordination": "configured_task"
                    if args["task"]
                    else "declared"
                    if args["resources"]
                    else "independent",
                }
            finally:
                log = getattr(self, "_execution_logs", {}).pop(id, None)
                if log is not None:
                    await self._snapshot_io(log.close)
                owned_run = getattr(self, "_execution_run_dirs", {}).pop(id, None)
                if owned_run is not None:
                    await self._snapshot_io(finish_run_directory, owned_run)
        if tool in {"read", "write", "edit"}:
            return await self._committed_io(CoreFiles(self.engine).call, tool, project, args)
        if tool in REMOTE_TOOLS:
            return await self.integrations.execute(id, tool, project, args)
        if tool in {"searches_start", "searches_get", "searches_cancel"}:
            method = (
                self.searches.start
                if tool == "searches_start"
                else self.searches.get
                if tool == "searches_get"
                else self.searches.cancel
            )
            params = (id, project, args) if tool == "searches_start" else (project, args)
            return await self._committed_io(method, *params)
        if tool == "artifacts_register":
            return await self._committed_io(self.artifacts.register, id, project, args)
        if tool == "ssh_exec":
            return await self._execute_ssh_command(id, project, args, saved_vps_target, not_after)
        if tool == "shell_exec":
            root, spec = self.engine.root(project, True)
            command, cwd, env = prepare_shell(self.config, project, spec, root, args)
            timeout = self.bounded_timeout(project, args["timeout_seconds"])
            result = await self.run_process(
                id,
                command,
                cwd,
                timeout,
                stream=True,
                task_env=env,
                full_access=True,
                inherit_env=self.config["shell"]["inherit_env"],
                execution_project=project,
            )
            return {**result, "cwd": str(cwd), "shell": command[:-1]}
        if tool == "tasks_list":
            root, spec = self.engine.root(project)
            from agent.project_runtime import (
                build_environment,
                descriptor,
                resolve_executable,
                legacy_environment,
            )

            runtime = descriptor(self.config, project, root)

            def available(task):
                if runtime["mode"] == "container_v1":
                    return None
                try:
                    environment = (
                        legacy_environment(False, task.get("env", {}))
                        if runtime["mode"] == "native_compat"
                        else build_environment(self.config, project, root, task.get("env", {}))
                    )
                    resolve_executable(task["command"], environment, root / task.get("cwd", "."))
                    return True
                except DevError:
                    return False

            def readiness(task):
                from agent.task_preflight import inspect_requirements

                try:
                    environment = (
                        {}
                        if runtime["mode"] == "container_v1"
                        else legacy_environment(False, task.get("env", {}))
                        if runtime["mode"] == "native_compat"
                        else build_environment(self.config, project, root, task.get("env", {}))
                    )
                    return inspect_requirements(task, environment, root, mode=runtime["mode"])
                except DevError as exc:
                    return {"state": "blocked", "code": exc.code, "checks": []}

            enabled = project.get("allow_tasks", False) and spec.get("allow_tasks", False)
            return {
                "enabled": enabled,
                "runtime": runtime,
                "tasks": [
                    {
                        "name": name,
                        "description": t.get("description", ""),
                        "command": t.get("command"),
                        "timeout": t.get("timeout", 300),
                        "cwd": t.get("cwd", "."),
                        "executable_available": available(t),
                        "readiness": readiness(t),
                        "environment_keys": sorted(t.get("env", {})),
                        "allow_read_concurrency": bool(t.get("allow_read_concurrency", False)),
                    }
                    for name, t in self.config.get("tasks", {}).items()
                    if enabled and self.task_allowed(t, project)
                ],
                "warning": "Tasks execute project code with the Agent user's OS permissions. Not an OS sandbox.",
            }
        if tool == "tasks_run":
            root, spec = self.engine.root(project, True)
            if not project.get("allow_tasks") or not spec.get("allow_tasks"):
                raise DevError("TASKS_DISABLED", "面板项目与本机目录必须同时允许执行任务", 403)
            task = self.config.get("tasks", {}).get(args["task"])
            if not task or not self.task_allowed(task, project):
                raise DevError("TASK_NOT_ALLOWED", "任务未在本机为此项目授权", 403)
            command = task.get("command")
            if (
                not isinstance(command, list)
                or not command
                or any(not isinstance(x, str) or "\x00" in x for x in command)
            ):
                raise DevError("TASK_CONFIG", "本机 command 必须是命令参数数组")
            cwd = self.engine.path(root, task.get("cwd", "."))
            timeout = max(1, min(int(task.get("timeout", 300)), 3600))
            from copy import deepcopy

            task_project = {
                **project,
                "_runtime_task_binding": {"name": args["task"], "definition": deepcopy(task)},
            }
            return await self.run_process(
                id,
                command,
                cwd,
                timeout,
                stream=True,
                task_env=task.get("env", {}),
                execution_project=task_project,
            )
        if tool.startswith("git_"):
            root, _ = self.engine.root(project)
            # Git is only used for fixed read operations. Disable external helpers and hooks.
            flags = [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=" + str(self.state_dir / "no-hooks"),
                "-c",
                "diff.external=",
                "-c",
                "core.pager=cat",
            ]
            if tool == "git_status":
                cmd = flags + ["status", "--porcelain=v1", "--untracked-files=normal"]
            elif tool == "git_diff":
                cmd = (
                    flags
                    + ["diff", "--no-ext-diff", "--no-textconv", "--no-color"]
                    + (["--cached"] if args["staged"] else [])
                )
                # Pathspec exclusions keep common credential files out of diffs.
                cmd += [
                    "--",
                    ".",
                    ":(glob,exclude)**/.env",
                    ":(glob,exclude)**/.env.*",
                    ":(glob,exclude)**/*.pem",
                    ":(glob,exclude)**/*.key",
                    ":(glob,exclude)**/.npmrc",
                    ":(glob,exclude)**/.ssh/**",
                    ":(glob,exclude)**/.aws/**",
                    ":(glob,exclude)**/.kube/**",
                    ":(glob,exclude)**/*.p12",
                    ":(glob,exclude)**/*.pfx",
                    ":(glob,exclude)**/id_rsa",
                    ":(glob,exclude)**/id_ed25519",
                    ":(glob,exclude)**/.netrc",
                    ":(glob,exclude)**/.pypirc",
                    ":(glob,exclude)**/.azure/**",
                    ":(glob,exclude)**/.remote-dev*/**",
                    ":(glob,exclude)**/.codepier*/**",
                ]
            else:
                cmd = flags + [
                    "log",
                    f"-{args['limit']}",
                    "--format=%h %ad %an %s",
                    "--date=iso-strict",
                    "--no-show-signature",
                ]
            result = await self.run_process(id, cmd, root, 20)
            if result["exit_code"] != 0:
                raise DevError("GIT_ERROR", result["output"][-1500:] or "Git 命令失败")
            return result
        return await self._committed_io(self.engine.call, tool, project, args)

    @staticmethod
    def task_allowed(task, project):
        allowed = task.get("projects", [])
        return "*" in allowed or project.get("alias") in allowed or project.get("id") in allowed

    async def _guard_workload_launch(self, id, execution_project, full_access):
        tool = self.integration_tool_names.get(id, "shell_exec" if full_access else "tasks_run")
        await self.disk_call(self.integrations.control.guard, tool, execution_project)
        if id in self.cancelled or self.stop_event.is_set():
            raise DevError("CANCELLED", "Operation was cancelled before workload launch", 409)

    async def run_process(
        self,
        id,
        command,
        cwd,
        timeout,  # noqa: ASYNC109 -- External transport/process lifecycle owns this bounded wait.
        stream=False,
        task_env=None,  # noqa: ASYNC109 - Caller budget is enforced by the owned transport/process lifecycle.
        full_access=False,
        inherit_env=False,
        execution_project=None,
    ):
        from copy import deepcopy
        from agent.project_runtime import selected, prepare, descriptor
        from shared.runtime_results import decorate_result
        from shared.secret_output import credential_output_values

        if execution_project is None:
            return await self._run_process_account(
                id,
                command,
                cwd,
                timeout,
                stream,
                task_env,
                full_access,
                inherit_env,
                execution_project,
            )
        config = deepcopy(self.config)
        profile = selected(config, execution_project)
        root, _ = self.engine.root(execution_project)
        runtime = descriptor(config, execution_project, root)
        holder = getattr(self, "_execution_snapshots", {}).get(id)
        run_dir = getattr(self, "_execution_run_dirs", {}).get(id)
        task_env = dict(task_env or {})
        if run_dir is not None:
            task_env.pop("CODEPIER_RUN_DIR", None)
        execution_root = root
        if holder:
            if root != holder["root"]:
                raise DevError(
                    "ROOT_CHANGED", "Workspace mapping changed after snapshot creation", 409
                )
            if profile["mode"] != "project_clean_v1" or runtime["revision"] != holder["revision"]:
                raise DevError(
                    "RUNTIME_CONFIGURATION_CHANGED", "Snapshot runtime changed before launch", 409
                )
            execution_root = holder["snapshot"].root
            try:
                cwd = execution_root / Path(cwd).relative_to(root)
            except ValueError as exc:
                raise DevError("SNAPSHOT_UNSAFE", "Command cwd escapes the snapshot") from exc
            command = list(command)
            executable = Path(command[0])
            if executable.is_absolute() and executable.is_relative_to(root):
                command[0] = str(execution_root / executable.relative_to(root))
        if profile["mode"] == "native_compat":
            if execution_project.get("_runtime_requirement"):
                raise DevError(
                    "RUNTIME_ISOLATION_REQUIRED",
                    "This operation requires its approved isolated runtime",
                    403,
                )
            from agent.project_runtime import legacy_environment

            environment = legacy_environment(inherit_env, task_env, full_access=full_access)
            from agent.task_preflight import enforce_requirements

            enforce_requirements(
                execution_project.get("_runtime_task_binding", {}).get("definition", {}),
                environment,
                execution_root,
                mode=profile["mode"],
            )
            if run_dir is not None:
                environment.update(run_environment(run_dir))
            result = await self._run_process_account(
                id,
                command,
                cwd,
                timeout,
                stream,
                full_access=full_access,
                execution_project=execution_project,
                environment_override=environment,
            )
            return decorate_result(
                result, execution_project, id, runtime, root, cwd=cwd, command=command
            )
        from agent.task_preflight import enforce_requirements

        preflight_task = execution_project.get("_runtime_task_binding", {}).get("definition", {})
        if profile["mode"] == "container_v1":
            enforce_requirements(preflight_task, {}, execution_root, mode=profile["mode"])
        plan = prepare(config, execution_project, execution_root, command, cwd, task_env)
        if holder:
            for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
                plan.environment.pop(key, None)
            plan.environment["PATH"] = os.pathsep.join(
                str(execution_root / Path(entry).relative_to(root))
                if Path(entry).is_absolute() and Path(entry).is_relative_to(root)
                else entry
                for entry in plan.environment.get("PATH", "").split(os.pathsep)
            )
            if any(
                str(root) in value
                for key, value in plan.environment.items()
                if key not in {"PATH", "CODEPIER_RUN_DIR"}
            ):
                raise DevError(
                    "SNAPSHOT_UNSAFE", "Configured environment points to the original workspace"
                )
        if run_dir is not None:
            plan.environment["CODEPIER_RUN_DIR"] = (
                "/workspace/.codepier/runs/" + id
                if profile["mode"] == "container_v1"
                else str(run_dir)
            )
        enforce_requirements(
            preflight_task,
            plan.environment,
            execution_root,
            mode=profile["mode"],
        )
        # Check the exact workload before adding a trusted container transport.
        enforce_argv(config, execution_project, plan.command, plan.cwd, plan.environment)
        driver = None
        started = time.monotonic()
        try:
            if profile["mode"] == "container_v1":
                from agent.container_runtime import ContainerRuntime

                driver = ContainerRuntime(config, root, plan, id)
                actual = await driver.prepare_async()
                environment = driver.client_env
            else:
                actual, environment = plan.command, plan.environment
            if id in self.cancelled or self.journal.is_cancelled(id) or self.stop_event.is_set():
                raise DevError("CANCELLED", "Operation was cancelled before workload launch", 409)
            current_root, current_spec = self.engine.root(
                execution_project,
                write=full_access
                or self.integration_tool_names.get(id) in {"tasks_run", "exec", "validation_run"},
            )
            if current_root != root:
                raise DevError(
                    "ROOT_CHANGED", "Workspace mapping changed before workload launch", 409
                )
            await self._guard_workload_launch(id, execution_project, full_access)
            if full_access:
                from agent.shell import shell_denial

                denial = shell_denial(self.config, execution_project, current_spec)
                if denial:
                    raise DevError(*denial, 403)
            elif not execution_project.get("allow_tasks") or not current_spec.get("allow_tasks"):
                raise DevError(
                    "TASKS_DISABLED", "Project execution was disabled before launch", 403
                )
            task_binding = execution_project.get("_runtime_task_binding")
            if task_binding:
                current_task = self.config.get("tasks", {}).get(task_binding["name"])
                if current_task != task_binding["definition"] or not self.task_allowed(
                    current_task, execution_project
                ):
                    raise DevError(
                        "RUNTIME_CONFIGURATION_CHANGED",
                        "The configured task changed before workload launch",
                        409,
                    )
            if descriptor(self.config, execution_project, root)["revision"] != runtime["revision"]:
                raise DevError(
                    "RUNTIME_CONFIGURATION_CHANGED",
                    "Runtime configuration changed before launch; no workload was started",
                    409,
                )
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise DevError(
                    "RUNTIME_PREPARATION_TIMEOUT",
                    "The original command budget expired during runtime preparation",
                    409,
                )
            remaining = min(remaining, self.bounded_timeout(execution_project, timeout))
            result = await self._run_process_account(
                id,
                actual,
                plan.cwd,
                remaining,
                stream,
                full_access=full_access,
                execution_project=None if driver else execution_project,
                environment_override=environment,
                redaction_values=credential_output_values(plan.environment),
            )
            if driver:
                outcome = await driver.outcome_async()
                result["runtime_outcome"] = {**outcome, "transport_exit_code": result["exit_code"]}
                if outcome["state"] == "confirmed":
                    result["exit_code"] = outcome["workload_exit_code"]
        finally:
            if driver:
                await driver.cleanup_async()
        if driver:
            result.update(execution_isolation=driver.evidence, runtime_cleanup=driver.cleanup_state)
        return decorate_result(
            result,
            execution_project,
            id,
            runtime,
            root,
            cwd=plan.cwd,
            command=plan.command,
            workspace_root="/workspace" if driver else None,
        )

    async def _finish_stdout_capture(
        self, id, process, process_event, append_output, decoder, output_filter
    ):
        process_event("process_stdout_eof", pid=process.pid)
        await append_output(output_filter.feed(decoder.decode(b"", final=True), final=True))
        log = getattr(self, "_execution_logs", {}).get(id)
        if log is not None:
            log.finish()

    async def _run_process_account(
        self,
        id,
        command,
        cwd,
        timeout,  # noqa: ASYNC109 -- External transport/process lifecycle owns this bounded wait.
        stream=False,
        task_env=None,  # noqa: ASYNC109 - Caller budget is enforced by the owned transport/process lifecycle.
        full_access=False,
        inherit_env=False,
        execution_project=None,
        environment_override=None,
        redaction_value=None,
        redaction_values=None,
    ):
        from shared.secret_output import ProcessOutput, credential_output_values
        from agent.project_runtime import legacy_environment

        environment = (
            dict(environment_override)
            if environment_override is not None
            else legacy_environment(inherit_env, task_env, full_access=full_access)
        )
        protected_values = credential_output_values(environment) + list(redaction_values or [])
        if redaction_value is not None:
            protected_values.append(redaction_value)
        output_filter = ProcessOutput(protected_values)
        if execution_project is not None:
            # Inspect the exact argv, cwd and environment used below, including
            # local task definitions, PATH overrides and resolved symlink targets.
            enforce_argv(self.config, execution_project, command, cwd, environment)
        extra = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        spawn = asyncio.create_subprocess_exec
        if os.name != "nt":
            from agent.owned_subprocess import create_owned_process

            spawn = create_owned_process

        def process_event(stage, **detail):
            # Observations must never replace a process exception or await I/O.
            with contextlib.suppress(Exception):
                self.telemetry.process_event(id, stage, **detail)

        process_event("process_spawning")
        spawning = asyncio.create_task(
            spawn(
                *command,
                cwd=cwd,
                env=environment,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **extra,
            )
        )
        try:
            # Cancelling subprocess creation can leave a live child without a
            # Process handle. Keep creation alive until we can reap that child.
            process = await asyncio.shield(spawning)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                process = await spawning
                await self.kill_process(process, include_finished=True)
            raise
        except FileNotFoundError as exc:
            raise DevError(
                "COMMAND_MISSING", f"找不到本机命令 {command[0]}，请安装或使用绝对路径"
            ) from exc
        self.processes[id] = process
        process_event("process_spawned", pid=process.pid)
        output_truncated = False
        output_total_bytes = 0
        output_total_hash = hashlib.sha256()
        output_eof = False
        start = time.monotonic()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        decoded_output = ""
        seq = 0
        last_snapshot = 0.0
        last_snapshot_output = None
        last_persist = 0.0
        persisted_seq = -1

        async def snapshot(force=False):
            nonlocal seq, last_snapshot, last_snapshot_output, last_persist, persisted_seq
            now = time.monotonic()
            if not stream or not force and now - last_snapshot < 0.25:
                return
            if last_snapshot_output != decoded_output:
                seq += 1
                last_snapshot = now
                last_snapshot_output = decoded_output
                self.pending_output[id] = {
                    "type": "output",
                    "id": id,
                    "snapshot": True,
                    "seq": seq,
                    "text": decoded_output,
                }
                self.output_wake.set()
            if seq != persisted_seq and (force or now - last_persist >= 2.0):
                last_persist = now
                persisted_seq = await _persist_output_snapshot(
                    self, id, decoded_output, seq, persisted_seq, final=force
                )

        async def append_output(text):
            nonlocal decoded_output, output_truncated
            log = getattr(self, "_execution_logs", {}).get(id)
            if log is not None:
                await self._snapshot_io(log.append, text)
            output_truncated = output_truncated or len(decoded_output) + len(text) > 131072
            decoded_output = (decoded_output + text)[-131072:]

        async def drain():
            nonlocal output_total_bytes, output_eof
            while True:
                # Read available bytes in larger batches; StreamReader.read does not wait to fill n.
                chunk = await process.stdout.read(65536)
                if not chunk:
                    await self._finish_stdout_capture(
                        id, process, process_event, append_output, decoder, output_filter
                    )
                    output_eof = True
                    return
                # Fingerprint received pipe bytes before decoding/redaction/tail
                # limits. No raw log or credential-bearing byte buffer is kept.
                output_total_bytes += len(chunk)
                output_total_hash.update(chunk)
                await append_output(output_filter.feed(decoder.decode(chunk)))
                await snapshot()
                # stdout may remain immediately readable; let heartbeat/cancel run.
                await asyncio.sleep(0)

        async def exited():
            # Process.wait() may wait for inherited stdout to close as well as
            # process exit. Observe the leader so its children cannot extend a
            # completed task to its full timeout by retaining the pipe.
            from agent.owned_subprocess import OwnedProcess

            if isinstance(process, OwnedProcess):
                await process.wait()
            else:
                while process.returncode is None:  # noqa: ASYNC110 - Non-owned transport can retain inherited stdout after exit.
                    await asyncio.sleep(0.05)
            process_event("process_leader_exited", pid=process.pid, returncode=process.returncode)

        reader = waiter = None
        timed_out = False
        try:
            seq = (await self.disk_call(self.journal.status, id)).get("output_seq", 0)
            reader = asyncio.create_task(drain())
            waiter = asyncio.create_task(exited())
            if id in self.cancelled or self.journal.is_cancelled(id) or self.stop_event.is_set():
                if (
                    self.stop_event.is_set()
                    and process.returncode is None
                    and not self.journal.is_cancelled(id)
                ):
                    self.shutdown_interrupted.add(id)
                await self.kill_process(process, include_finished=True)
            async with asyncio.timeout(timeout):
                done, _ = await asyncio.wait({reader, waiter}, return_when=asyncio.FIRST_COMPLETED)
                if reader in done:
                    # A disk error in a streaming snapshot must stop the child
                    # immediately, otherwise its undrained pipe can deadlock it.
                    reader.result()
                await waiter
            try:
                await asyncio.wait_for(asyncio.shield(reader), 3)
            except asyncio.TimeoutError:
                await self.kill_process(process, include_finished=True)
        except TimeoutError:
            timed_out = True
        finally:
            process_event(
                "process_cleanup_started",
                pid=process.pid,
                reader_done=reader is not None and reader.done(),
            )
            try:
                await self.kill_process(process, include_finished=True)
                process_event("process_cleanup_finished", pid=process.pid)
                if reader is not None:
                    try:
                        await asyncio.wait_for(asyncio.shield(reader), 1)
                    except asyncio.TimeoutError:
                        reader.cancel()
            finally:
                for task in (reader, waiter):
                    if task is not None:
                        task.cancel()
                await asyncio.gather(
                    *(t for t in (reader, waiter) if t is not None), return_exceptions=True
                )
                self.processes.pop(id, None)
        # Final persistence has its own bounded retry. Do not let the pipe
        # drain's one-second cleanup window cancel a write after the child ran.
        await snapshot(True)
        return {
            "exit_code": process.returncode,
            **(
                {
                    "runtime_cleanup": {
                        "pending": not process.cleanup_confirmed,
                        "confirmed": process.cleanup_confirmed,
                        "state": "confirmed" if process.cleanup_confirmed else "unconfirmed",
                    }
                }
                if getattr(process, "cleanup_confirmed", None) is not None
                else {}
            ),
            "output": decoded_output,
            "output_truncated": output_truncated,
            "output_total_bytes": output_total_bytes,
            "output_total_sha256": output_total_hash.hexdigest(),
            "output_capture": {
                "complete": output_eof,
                "streams": {
                    "stdout": {
                        "bytes": output_total_bytes,
                        "sha256": output_total_hash.hexdigest(),
                        "state": "eof" if output_eof else "interrupted",
                    }
                },
            },
            "timed_out": timed_out,
            "cancelled": id in self.cancelled or self.journal.is_cancelled(id),
            "duration_ms": round((time.monotonic() - start) * 1000),
            "command": [output_filter.redact(value) for value in command],
        }

    @staticmethod
    async def kill_process(process, include_finished=False):
        from agent.owned_subprocess import OwnedProcess

        if isinstance(process, OwnedProcess):
            # This adapter deliberately retains the leader until all owned
            # descendants are stopped; finished leaders still pin the PGID.
            await process.stop_owned()
            return
        # asyncio has reaped a completed leader. Its numeric PID/PGID is no
        # longer an owned identity, even when descendant cleanup is requested.
        if process.returncode is not None:
            return
        if os.name == "nt":
            # Windows taskkill resolves a PID, not a process-group identity.
            # Once the leader exits that PID may already belong to another app.
            if process.returncode is not None:
                return
            killer = None
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), 3)
            except (OSError, asyncio.TimeoutError):
                pass
            finally:
                if killer is not None and killer.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        killer.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(killer.wait(), 1)
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
        else:

            def signal_group(sig):
                if process.returncode is not None:
                    return
                try:
                    os.killpg(process.pid, sig)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # macOS may report EPERM once an exited leader's group has
                    # been reaped. There is no owned live leader left to kill.
                    if process.returncode is None:
                        raise

            signal_group(signal.SIGTERM)
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except asyncio.TimeoutError:
                    pass
            signal_group(signal.SIGKILL)
        if process.returncode is None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), 5)

    disk_call = staticmethod(disk_call)

    async def maintain_run_directories(self):
        from agent.read_snapshots import TTL, prune_expired
        from agent.run_directories import cleanup_run_directories

        next_prune = 0.0
        while not self.stop_event.is_set():
            self._run_cleanup_wake.clear()
            if time.monotonic() >= next_prune:
                next_prune = time.monotonic() + TTL
                try:
                    await self.disk_call(prune_expired, self.journal.directory)
                except (OSError, sqlite3.Error) as exc:
                    LOGGER.warning("Read snapshot cleanup failed (%s)", type(exc).__name__)
            for root, (project, due) in list(self._run_cleanup_projects.items()):
                if due > time.monotonic():
                    continue
                self._run_cleanup_projects[root] = (project, time.monotonic() + 3600)
                active = set(self.jobs) | set(self.processes)

                def clean(*, project=project, root=root, active=active):
                    current, _ = self.engine.root(project, True)
                    if current != root:
                        return
                    cleanup_run_directories(
                        root,
                        terminal=lambda name: (
                            name not in active and self.journal.completed_run(name)
                        ),
                    )

                try:
                    await self.disk_call(clean)
                except (DevError, OSError, sqlite3.Error, ValueError) as exc:
                    LOGGER.warning("Run directory cleanup failed (%s)", type(exc).__name__)
                    self._run_cleanup_projects.pop(root, None)
            try:
                await asyncio.wait_for(
                    self._run_cleanup_wake.wait(), max(0, next_prune - time.monotonic())
                )
            except TimeoutError:
                pass

    async def maintain_journal(self):
        while not self.stop_event.is_set():
            try:

                def cleanup():
                    with self.engine.mutation_lock:
                        return self.journal.prune(**self.config.get("journal_retention", {}))

                await self.disk_call(cleanup)
            except (OSError, sqlite3.Error, ValueError) as exc:
                LOGGER.warning("Agent recovery retention failed (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self.stop_event.wait(), 6 * 3600)
            except TimeoutError:
                pass

    def _reconnect_delay(self, delay, previous_connection):
        if self.connection_number != previous_connection:
            delay = 1
        delay = random.uniform(1, min(30, delay * 3))
        window, self.reconnect_window = self.reconnect_window, 0
        return delay, max(delay, random.uniform(1, window)) if window else delay

    async def _finish_shutdown_jobs(self):
        # Shutdown is not a user cancellation. Preserve completed
        # successes and distinguish only processes actually interrupted.
        self.shutdown_interrupted.update(
            id for id, process in self.processes.items() if process.returncode is None
        )
        for id, job in list(self.jobs.items()):
            if id not in self.finishing and self.journal.fast_status(id)["status"] == "accepted":
                job.cancel()
        await asyncio.gather(
            *(self.kill_process(p, include_finished=True) for p in list(self.processes.values())),
            return_exceptions=True,
        )
        # Finish in-flight file operations and persist outcomes before exit.
        await asyncio.gather(*list(self.jobs.values()), return_exceptions=True)
        await asyncio.gather(*list(self.kill_tasks), return_exceptions=True)
        await asyncio.gather(*list(self.transfer_tasks), return_exceptions=True)
        await asyncio.gather(*list(self._reply_tasks), return_exceptions=True)
        while self._ack_task is not None and not self._ack_task.done():
            with contextlib.suppress(Exception):
                await self._ack_task
        while self._journal_persist_task is not None and not self._journal_persist_task.done():
            with contextlib.suppress(Exception):
                await self._journal_persist_task

    async def _stop_terminal_service(self) -> None:
        self.stop_event.set()
        await self.ssh_terminal.close()

    def _start_periodic_observers(self):
        watcher = asyncio.create_task(self.watch_config())
        sender = asyncio.create_task(self.output_sender())
        scheduler_monitor = asyncio.create_task(self.watch_scheduler())
        journal_maintenance = asyncio.create_task(self.maintain_journal())
        run_cleanup = asyncio.create_task(self.maintain_run_directories())
        self._metadata_task = asyncio.create_task(
            self.metadata.run(self.stop_event), name="agent-metadata"
        )
        self._outbox_task = asyncio.create_task(self.outbox_sender(), name="agent-outbox")
        return watcher, sender, scheduler_monitor, journal_maintenance, run_cleanup

    async def run(self):
        await self.integrations.start()
        self.computer.start_guard()
        self._read_pool = workspace_probe.ReadPool(scheduler=self.scheduler)
        watcher, sender, scheduler_monitor, journal_maintenance, run_cleanup = (
            self._start_periodic_observers()
        )
        stopping = asyncio.create_task(self.stop_event.wait())
        from agent.brand_upgrade import watch as watch_brand_upgrade

        branding = asyncio.create_task(watch_brand_upgrade(self))
        from agent.coding_reviews import watch_cleanup

        review_cleanup = asyncio.create_task(watch_cleanup(self.engine, self.stop_event))
        connection = None
        delay = 1
        self.reconnect_window = 0
        try:
            while not self.stop_event.is_set():
                before = self.connection_number
                try:
                    connection = asyncio.create_task(self.connect_once())
                    await asyncio.wait({connection, stopping}, return_when=asyncio.FIRST_COMPLETED)
                    if self.stop_event.is_set():
                        connection.cancel()
                    await connection
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    LOGGER.warning(
                        "连接断开；安全诊断 %s；将按原连接退避策略恢复", safe_connection_error(exc)
                    )
                delay, reconnect_after = self._reconnect_delay(delay, before)
                try:
                    await asyncio.wait_for(self.stop_event.wait(), reconnect_after)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self._stop_terminal_service()
            await self.scheduler.close()
            await self.computer.close()
            await self.integrations.close()
            with contextlib.suppress(Exception):
                from agent import lsp_navigation

                await lsp_navigation.shutdown_all(self)
            background = [
                watcher,
                sender,
                stopping,
                branding,
                scheduler_monitor,
                review_cleanup,
                journal_maintenance,
                run_cleanup,
                self._metadata_task,
                self._outbox_task,
            ] + ([connection] if connection else [])
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            try:
                try:
                    await self.metadata.close()
                finally:
                    await self._finish_shutdown_jobs()
            finally:
                await self._close_run_state()

    async def _close_run_state(self):
        try:
            await self._read_pool.close()
            await self.disk_call(self.telemetry.flush)
        finally:
            try:
                self.journal.db.close()
            finally:
                self.instance_lock.close()

    async def stop(self):
        self.stop_event.set()
        if self.socket:
            await self.socket.close()
