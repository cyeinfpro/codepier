"""Durable, independently owned knowledge maintenance with live authorization.

Never called by a read to create/register work. Each refresh is an ordinary
bounded Agent write operation, with the existing delivery authorization fences.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import asdict
import json
import logging
import time
import uuid

from cryptography.fernet import InvalidToken

from hub.principal import Principal, refresh_principal
from shared.config import env_bool
from shared.crypto import digest
from shared.util import DevError

INTERVAL = 120
NUDGE_DELAY = 10
MIN_GAP = 30
BUSY_RETRY = 20
AUTO_ENROLL_COOLDOWN = 900
IDLE_AFTER = 86400
IDLE_INTERVAL = 1800
MUTATING_TOOLS = frozenset(
    {
        "write",
        "edit",
        "apply_patch",
        "fs_write",
        "fs_edit",
        "fs_move",
        "fs_delete",
        "fs_mkdir",
        "fs_rmdir",
        "fs_restore",
        "edit_write",
        "exec",
        "shell_exec",
        "tasks_run",
    }
)
MAX_RECORDS = 128
MAX_DEVICE_RECORDS = 32
BATCH = 4
ACTIVE = {"queued", "running", "reconnecting", "cancelling", "unknown"}
LOGGER = logging.getLogger(__name__)
CURSOR_CONFLICT = "KNOWLEDGE_CURSOR_CONFLICT"
REVIEW_BUILD_ERRORS = frozenset(
    {
        CURSOR_CONFLICT,
        "KNOWLEDGE_CONFLICT",
        "KNOWLEDGE_MISSING",
        "KNOWLEDGE_PROGRESS_CORRUPT",
        "KNOWLEDGE_SCAN_LIMIT",
        "KNOWLEDGE_STORAGE_LIMIT",
    }
)
CURSOR_IDLE, CURSOR_REBASE, CURSOR_REBASED = 0, 1, 2


def _options(row):
    options = json.loads(row["build_options"])
    if not isinstance(options, dict):
        raise ValueError("Invalid stored knowledge build options")
    return options


def key_for(project, args):
    return digest(
        json.dumps(
            [project["id"], project["device_id"], project["root"], args.get("workspace_id", "")],
            sort_keys=True,
        )
    )


class KnowledgeMaintenance:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self.task = None
        self.auto_enroll = env_bool("CODEPIER_KNOWLEDGE_AUTO_ENROLL", True)

    def exists(self):
        return bool(
            self.store.one(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_maintenance'"
            )
        )

    def migrate(self):
        self.store.execute("""CREATE TABLE IF NOT EXISTS knowledge_maintenance (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, device_id TEXT NOT NULL,
            root TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL,
            generation TEXT NOT NULL, enabled INTEGER NOT NULL, state TEXT NOT NULL,
            max_files INTEGER NOT NULL, operation_id TEXT NOT NULL, pending_key TEXT NOT NULL,
            next_at REAL NOT NULL, failures INTEGER NOT NULL, last_error TEXT NOT NULL,
            last_success REAL, updated REAL NOT NULL)""")
        columns = {
            row["name"] for row in self.store.all("PRAGMA table_info(knowledge_maintenance)")
        }
        for name, definition in {
            "build_options": "TEXT NOT NULL DEFAULT '{}'",
            "cursor": "TEXT NOT NULL DEFAULT ''",
            "origin": "TEXT NOT NULL DEFAULT 'explicit'",
            "last_write": "REAL",
            "cursor_recovery_state": "INTEGER NOT NULL DEFAULT 0",
        }.items():
            if name not in columns:
                self.store.execute(
                    f"ALTER TABLE knowledge_maintenance ADD COLUMN {name} {definition}"
                )
        self._install_legacy_recovery_compat()

    def _install_legacy_recovery_compat(self):
        # An older Hub can settle a receipt during rollback but only writes
        # the cursor. Keep the additive state aligned in that same transaction.
        # Newer writers settle both fields explicitly in their receipt CAS.
        self.store.execute(f"""CREATE TRIGGER IF NOT EXISTS knowledge_maintenance_legacy_cursor
            AFTER UPDATE OF cursor ON knowledge_maintenance
            WHEN NEW.cursor <> OLD.cursor
                 AND NEW.cursor_recovery_state = OLD.cursor_recovery_state
                 AND (NEW.cursor_recovery_state = {CURSOR_REBASE}
                      OR (NEW.cursor_recovery_state = {CURSOR_REBASED} AND NEW.cursor = ''))
            BEGIN
                UPDATE knowledge_maintenance
                SET cursor_recovery_state = CASE WHEN NEW.cursor = ''
                    THEN {CURSOR_IDLE} ELSE {CURSOR_REBASED} END
                WHERE id = NEW.id;
            END""")
        # Older Hubs clear the reference before writing generic backoff.
        # If the bounded recovery has already failed or been cancelled, keep
        # its receipt even if the older process stops between those writes.
        self.store.execute(f"""CREATE TRIGGER IF NOT EXISTS knowledge_maintenance_legacy_failure
            AFTER UPDATE OF operation_id, state ON knowledge_maintenance
            WHEN NEW.cursor_recovery_state = {CURSOR_REBASE}
                 AND NEW.cursor_recovery_state = OLD.cursor_recovery_state
                 AND NEW.cursor = OLD.cursor
                 AND ((NEW.operation_id = '' AND NEW.pending_key = '')
                      OR (NEW.operation_id = OLD.operation_id AND NEW.state = 'backoff'
                          AND NEW.last_error = 'KNOWLEDGE_REFRESH_FAILED'))
                 AND EXISTS (SELECT 1 FROM operations
                             WHERE id = OLD.operation_id AND state IN ('failed', 'cancelled'))
            BEGIN
                UPDATE knowledge_maintenance
                SET operation_id = OLD.operation_id, pending_key = OLD.pending_key,
                    state = 'needs_review', enabled = 0, last_error = 'KNOWLEDGE_RECOVERY_UNCONFIRMED'
                WHERE id = NEW.id;
            END""")

    def guard(self, maintenance):
        if maintenance is None:
            return
        identifier, generation, pending_key = maintenance
        row = self.store.one("SELECT * FROM knowledge_maintenance WHERE id=?", (identifier,))
        if (
            not row
            or not row["enabled"]
            or row["generation"] != generation
            or row["pending_key"] != pending_key
        ):
            raise DevError("KNOWLEDGE_MAINTENANCE_CHANGED", "自动维护配置已变化；本轮未提交", 409)

    def admitted(self, name, args, project, principal, operation_id, maintenance=None):
        if name != "project_knowledge_build":
            return
        if maintenance is not None:
            self.guard(maintenance)
            self.store.execute(
                "UPDATE knowledge_maintenance SET operation_id=?,state=?,updated=? WHERE id=?",
                (operation_id, "refreshing", time.time(), maintenance[0]),
            )
            return
        enabled = args.get("auto_refresh")
        if enabled is None:
            return
        if enabled and not principal.grant_id:
            # Legacy panel/admin snapshots lack a durably refreshable grant.
            # Preserve manual build compatibility, but never retain authority.
            return
        self.migrate()
        identifier = key_for(project, args)
        old = self.store.one("SELECT id FROM knowledge_maintenance WHERE id=?", (identifier,))
        if not old and not enabled and not principal.grant_id:
            return
        if (
            not old
            and self.store.one("SELECT count(*) AS n FROM knowledge_maintenance")["n"]
            >= MAX_RECORDS
        ):
            raise DevError("KNOWLEDGE_MAINTENANCE_LIMIT", "自动维护登记已达上限；本次未提交", 409)
        if (
            enabled
            and self.store.one(
                "SELECT count(*) AS n FROM knowledge_maintenance WHERE device_id=? AND enabled=1 AND id<>?",
                (project["device_id"], identifier),
            )["n"]
            >= MAX_DEVICE_RECORDS
        ):
            raise DevError(
                "KNOWLEDGE_DEVICE_MAINTENANCE_LIMIT",
                "单设备自动维护已达 32 张地图上限；本次未提交",
                409,
            )
        options = {
            name: args[name]
            for name in ("paths", "exclude_paths", "batch_size", "time_budget_seconds")
            if name in args
        }
        self._register(
            identifier,
            project,
            args,
            principal,
            enabled=enabled,
            state="initializing" if enabled else "disabled",
            operation_id=operation_id,
            delay=INTERVAL,
            options=options,
        )

    def _register(
        self,
        identifier,
        project,
        args,
        principal,
        *,
        enabled,
        state,
        operation_id="",
        delay,
        options,
        origin="explicit",
    ):
        # Persist the originating grant and epoch, never a raw credential.
        value = asdict(principal)
        value["scopes"] = sorted(value["scopes"])
        value["token_hash"] = value["session_hash"] = ""
        now = time.time()
        self.store.execute(
            """INSERT OR REPLACE INTO knowledge_maintenance
            (id,project_id,device_id,root,workspace,principal,generation,enabled,state,max_files,
             operation_id,pending_key,next_at,failures,last_error,last_success,updated,build_options,cursor,
             origin,last_write) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                identifier,
                project["id"],
                project["device_id"],
                project["root"],
                args.get("workspace_id", ""),
                self.store.encrypt(json.dumps(value)),
                uuid.uuid4().hex,
                int(enabled),
                state,
                args.get("max_files", 0),
                operation_id,
                "",
                now + delay,
                0,
                "",
                None,
                now,
                json.dumps(options),
                args.get("cursor", ""),
                origin,
                now if origin == "auto" else None,
            ),
        )

    def _make_room(self, device_id, identifier, existing):
        total = self.store.one("SELECT count(*) AS n FROM knowledge_maintenance")["n"]
        on_device = self.store.one(
            """SELECT count(*) AS n FROM knowledge_maintenance
            WHERE device_id=? AND enabled=1 AND id<>?""",
            (device_id, identifier),
        )["n"]
        if on_device >= MAX_DEVICE_RECORDS:
            device_filter, parameters = "AND device_id=? AND enabled=1", (identifier, device_id)
        elif not existing and total >= MAX_RECORDS:
            device_filter, parameters = "", (identifier,)
        else:
            return True
        victim = self.store.one(
            f"""SELECT id FROM knowledge_maintenance
            WHERE origin='auto' AND id<>?
              AND state NOT IN ('needs_review','refreshing','submitting')
              AND operation_id='' AND pending_key='' AND cursor='' {device_filter}
            ORDER BY enabled, COALESCE(last_write, 0), id LIMIT 1""",
            parameters,
        )
        if not victim:
            return False
        self.store.execute("DELETE FROM knowledge_maintenance WHERE id=?", (victim["id"],))
        return True

    @staticmethod
    def source_effect(name, args):
        # This is a maintenance hint, not a permission claim. A requested
        # copy-on-write snapshot scopes normal writes but is not an OS sandbox.
        # Explicit writes and ordinary shell execution stay conservative.
        if (
            name == "exec"
            and args.get("isolation") == "snapshot"
            and args.get("target") == "agent"
            and not any(
                resource.get("mode", "write") == "write"
                for resource in args.get("resources", ())
                if isinstance(resource, dict)
            )
        ):
            return "snapshot_scoped"
        return "possible"

    def enroll_on_write(self, name, args, project, principal):
        if (
            not self.auto_enroll
            or name not in MUTATING_TOOLS
            or self.source_effect(name, args) == "snapshot_scoped"
            or not principal.grant_id
            or principal.admin
            or principal.instance_admin
            or not project.get("id")
            or not {"read", "write"} <= set(principal.scopes)
        ):
            return
        try:
            # The original admission must survive a failed optional enrollment.
            with self.store.savepoint():
                self.migrate()
                identifier = key_for(project, args)
                row = self.store.one(
                    "SELECT enabled,state,updated FROM knowledge_maintenance WHERE id=?",
                    (identifier,),
                )
                if row and (
                    row["enabled"]
                    or row["state"] not in {"paused", "initial_build_failed"}
                    or time.time() - row["updated"] < AUTO_ENROLL_COOLDOWN
                ):
                    return
                probe = {
                    "project": project["id"],
                    "auto_refresh": None,
                    "idempotency_key": "knowledge-auto-" + uuid.uuid4().hex,
                }
                if args.get("workspace_id"):
                    probe["workspace_id"] = args["workspace_id"]
                self.runtime._invoke("project_knowledge_build", probe, principal)
                if self._make_room(project["device_id"], identifier, existing=bool(row)):
                    self._register(
                        identifier,
                        project,
                        probe,
                        principal,
                        enabled=True,
                        state="initializing",
                        delay=NUDGE_DELAY,
                        options={"bootstrap": True},
                        origin="auto",
                    )
        except DevError:
            return
        except Exception as exc:
            LOGGER.warning("Knowledge auto-enroll skipped (%s)", type(exc).__name__)

    def nudge(self, project_id, device_id, name):
        if name not in MUTATING_TOOLS or not project_id:
            return
        try:
            if not self.exists():
                return
            now = time.time()
            self.store.execute(
                """UPDATE knowledge_maintenance SET last_write=?,
                next_at=CASE WHEN enabled=1 AND state IN ('watching','refreshing','deferred_busy','offline')
                    THEN MIN(next_at, MAX(?, updated + ?)) ELSE next_at END
                WHERE project_id=? AND device_id=?""",
                (now, now + NUDGE_DELAY, MIN_GAP, project_id, device_id),
            )
        except Exception as exc:
            LOGGER.warning("Knowledge nudge skipped (%s)", type(exc).__name__)

    def interval(self, row):
        if row.get("origin") == "auto" and time.time() - (row.get("last_write") or 0) >= IDLE_AFTER:
            return IDLE_INTERVAL
        return INTERVAL

    def status(self, project, args):
        if not self.exists():
            return {"state": "disabled", "enabled": False, "interval_seconds": INTERVAL}
        row = self.store.one(
            "SELECT * FROM knowledge_maintenance WHERE id=?", (key_for(project, args),)
        )
        if not row:
            return {"state": "disabled", "enabled": False, "interval_seconds": INTERVAL}
        return {
            "state": row["state"],
            "enabled": bool(row["enabled"]),
            "interval_seconds": self.interval(row),
            "next_check_at": row["next_at"],
            "last_success_at": row["last_success"],
            "last_error": row["last_error"],
            "operation_id": row["operation_id"],
            "freshness": "Bounded polling; queued work and backoff may delay refresh.",
        }

    async def start(self):
        # Lifecycle, not a query, owns schema and the independent task.
        await self.store.run(self.migrate)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run(), name="knowledge-maintenance")

    async def stop(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    def due(self):
        return self.store.all(
            """SELECT id FROM knowledge_maintenance
            WHERE enabled=1 AND next_at<=? ORDER BY next_at,id LIMIT ?""",
            (time.time(), BATCH),
        )

    def update(
        self, row, state, *, error="", delay=None, success=False, disable=False, success_at=None
    ):
        now = time.time()
        delay = self.interval(row) if delay is None else delay
        self.store.execute(
            """UPDATE knowledge_maintenance SET state=?,last_error=?,next_at=?,
            failures=?,last_success=?,enabled=?,updated=? WHERE id=? AND generation=?""",
            (
                state,
                error,
                now + delay,
                0 if success else row["failures"] + bool(error),
                (now if success_at is None else success_at) if success else row["last_success"],
                0 if disable else row["enabled"],
                now,
                row["id"],
                row["generation"],
            ),
        )

    def _finish_failed(self, row, operation):
        try:
            receipt = self.runtime.operation_result(operation)
        except (DevError, InvalidToken, ValueError, TypeError):
            receipt = None
        error = (
            receipt.get("error")
            if isinstance(receipt, dict) and receipt.get("ok") is False
            else None
        )
        code = error.get("code") if isinstance(error, dict) else None
        if not isinstance(code, str):
            code = ""
        if row["state"] == "initializing":
            self.update(
                row,
                "initial_build_failed",
                error=code if code in REVIEW_BUILD_ERRORS else "KNOWLEDGE_INITIAL_BUILD_FAILED",
                disable=True,
            )
            return

        options = _options(row)
        recover = (
            operation["state"] == "failed"
            and code == CURSOR_CONFLICT
            and row["cursor"]
            and row["cursor_recovery_state"] == CURSOR_IDLE
        )
        if (
            operation["state"] == "cancelled"
            or row["cursor_recovery_state"] == CURSOR_REBASE
            or (code in REVIEW_BUILD_ERRORS and not recover)
        ):
            reason = (
                code
                if code in REVIEW_BUILD_ERRORS
                else "CANCELLED"
                if operation["state"] == "cancelled"
                else "KNOWLEDGE_RECOVERY_UNCONFIRMED"
            )
            self.update(row, "needs_review", error=reason, disable=True)
            return
        if recover:
            # The existing cursor stays on the wire. A legacy Agent therefore
            # still fails closed rather than starting an unguarded first batch.
            options.pop("entries", None)
        with self.store.transaction():
            changed = self.store.execute(
                """UPDATE knowledge_maintenance
                   SET operation_id='',pending_key='',build_options=?,cursor_recovery_state=?
                   WHERE id=? AND enabled=1 AND generation=?
                     AND operation_id=? AND pending_key=? AND cursor=? AND cursor_recovery_state=?""",
                (
                    json.dumps(options),
                    CURSOR_REBASE if recover else row["cursor_recovery_state"],
                    row["id"],
                    row["generation"],
                    row["operation_id"],
                    row["pending_key"],
                    row["cursor"],
                    row["cursor_recovery_state"],
                ),
            )
            if changed.rowcount:
                self.update(
                    row,
                    "recovering_cursor" if recover else "backoff",
                    error=CURSOR_CONFLICT if recover else "KNOWLEDGE_REFRESH_FAILED",
                    delay=0 if recover else min(3600, INTERVAL * 2 ** min(row["failures"] + 1, 5)),
                )

    @staticmethod
    def _build_args(row):
        options = _options(row)
        bootstrap = options.pop("bootstrap", False)
        recovery_pending = row["cursor_recovery_state"] == CURSOR_REBASE
        args = {
            **options,
            "project": row["project_id"],
            "max_files": row["max_files"],
            "auto_refresh": None,
            "incremental": not (bootstrap or recovery_pending),
            "cursor": row["cursor"],
            "idempotency_key": row["pending_key"] or "knowledge-auto-" + uuid.uuid4().hex,
        }
        if recovery_pending:
            if not row["cursor"]:
                raise ValueError("Recovery requires the original cursor")
            args["expected_revision"] = "new"
        if row["workspace"]:
            args["workspace_id"] = row["workspace"]
        return args

    @staticmethod
    def _successor(row, args, outcome):
        options = _options(row)
        building = outcome["state"] == "building"
        recovery_state = row["cursor_recovery_state"]
        if building:
            continuation = outcome.get("continuation", {})
            if not isinstance(continuation, dict):
                raise DevError("KNOWLEDGE_OUTCOME_UNCONFIRMED", "续建回执无效；保留原操作", 409)
            args["cursor"] = outcome["cursor"]
            if continuation.get("entries"):
                args["entries"] = continuation["entries"]
            options["entries"] = args.get("entries", [])
            if recovery_state == CURSOR_REBASE:
                recovery_state = CURSOR_REBASED
                args.pop("expected_revision", None)
                args["incremental"] = True
        else:
            args.update(cursor="", incremental=True)
            args.pop("expected_revision", None)
            args.pop("entries", None)
            for field in ("entries", "bootstrap"):
                options.pop(field, None)
            recovery_state = CURSOR_IDLE
        args["idempotency_key"] = "knowledge-auto-" + uuid.uuid4().hex
        return options, building, recovery_state

    def _finish_succeeded(self, row, args, operation, outcome, principal):
        # Parse and validate the exact proposed continuation before clearing the
        # reference to the only durable receipt that knows the new cursor.
        options, building, recovery_state = self._successor(row, args, outcome)
        prepared = self.runtime._invoke("project_knowledge_build", args, principal)
        now = time.time()
        success_at = row["last_success"] if building else operation["updated"]
        with self.store.transaction():
            changed = self.store.execute(
                """UPDATE knowledge_maintenance
                   SET operation_id='',pending_key='',cursor=?,build_options=?,state=?,
                       next_at=?,failures=0,last_error='',last_success=?,updated=?,cursor_recovery_state=?
                   WHERE id=? AND enabled=1 AND generation=?
                     AND operation_id=? AND pending_key=? AND cursor=? AND cursor_recovery_state=?""",
                (
                    prepared.arguments["cursor"],
                    json.dumps(options),
                    "building" if building else "watching",
                    now if building else now + self.interval(row),
                    success_at,
                    now,
                    recovery_state,
                    row["id"],
                    row["generation"],
                    row["operation_id"],
                    row["pending_key"],
                    row["cursor"],
                    row["cursor_recovery_state"],
                ),
            )
        if not changed.rowcount:
            return None
        return {
            **row,
            "operation_id": "",
            "pending_key": "",
            "failures": 0,
            "last_success": success_at,
        }, prepared

    def _successful_outcome(self, operation):
        try:
            receipt = self.runtime.operation_result(operation)
        except (DevError, InvalidToken, ValueError, TypeError):
            return None
        if not isinstance(receipt, dict) or receipt.get("ok") is not True:
            return None
        outcome = receipt.get("data")
        if not isinstance(outcome, dict) or outcome.get("state") not in {"ready", "building"}:
            return None
        if outcome["state"] == "building" and not outcome.get("cursor"):
            return None
        return outcome

    def prepare(self, identifier):
        row = self.store.one("SELECT * FROM knowledge_maintenance WHERE id=?", (identifier,))
        if not row or not row["enabled"] or row["next_at"] > time.time():
            return None
        try:
            data = json.loads(self.store.decrypt(row["principal"]))
            data["scopes"] = set(data["scopes"])
            if not data.get("grant_id"):
                raise DevError(
                    "KNOWLEDGE_GRANT_REQUIRED", "自动维护需要可持续复核的原授权 grant", 403
                )
            if not self.store.one("SELECT id FROM users WHERE id=?", (data["user_id"],)):
                raise DevError("KNOWLEDGE_SUBJECT_REMOVED", "自动维护的原用户已不存在", 403)
            # A persisted panel/admin bit must never bypass live grant refresh,
            # including legacy installations without IAM migrations enabled.
            data["admin"] = data["instance_admin"] = False
            principal = refresh_principal(self.store, Principal(**data))
            args = self._build_args(row)
            # Reuse the complete public validation/room/role/project pathway.
            prepared = self.runtime._invoke("project_knowledge_build", args, principal)
            project = prepared.project
            if project["root"] != row["root"] or project["device_id"] != row["device_id"]:
                raise DevError("KNOWLEDGE_MAPPING_CHANGED", "项目映射已变化，请显式重新生成", 409)
            if row["operation_id"]:
                operation = self.store.one(
                    "SELECT state,result,updated FROM operations WHERE id=?", (row["operation_id"],)
                )
                if not operation or operation["state"] in {"needs_review", "interrupted"}:
                    self.update(
                        row, "needs_review", error="KNOWLEDGE_OUTCOME_UNCONFIRMED", disable=True
                    )
                    return None
                if operation["state"] in ACTIVE:
                    self.update(row, row["state"], delay=BUSY_RETRY)
                    return None
                if operation["state"] != "succeeded":
                    self._finish_failed(row, operation)
                    return None
                outcome = self._successful_outcome(operation)
                if outcome is None:
                    self.update(
                        row, "needs_review", error="KNOWLEDGE_OUTCOME_UNCONFIRMED", disable=True
                    )
                    return None
                successor = self._finish_succeeded(row, args, operation, outcome, principal)
                if successor is None:
                    return None
                row, prepared = successor
            if not self.runtime.online(project["device_id"]):
                self.update(row, "offline")
                return None
            # Do not add maintenance behind active user work on this device.
            if self.store.one(
                "SELECT 1 FROM operations WHERE device_id=? AND state IN ('queued','running','reconnecting','cancelling') LIMIT 1",
                (project["device_id"],),
            ):
                self.update(row, "deferred_busy", delay=BUSY_RETRY)
                return None
            self.store.execute(
                "UPDATE knowledge_maintenance SET pending_key=?,state=?,next_at=? WHERE id=? AND generation=?",
                (
                    args["idempotency_key"],
                    "submitting",
                    time.time() + self.interval(row),
                    row["id"],
                    row["generation"],
                ),
            )
            return (
                prepared.arguments,
                project,
                principal,
                (row["id"], row["generation"], args["idempotency_key"]),
            )
        except (InvalidToken, ValueError, TypeError, KeyError):
            # One corrupt registration must not starve the bounded due batch.
            # Database errors still propagate to lifecycle retry, not row repair.
            self.update(row, "paused", error="KNOWLEDGE_REGISTRATION_INVALID", disable=True)
            return None
        except DevError as exc:
            # Authorization/mapping errors require an explicit new build to resume.
            self.update(row, "paused", error=exc.code, disable=True)
            return None

    async def tick(self):
        for row in await self.store.run(self.due):
            prepared = await self.store.run(self.prepare, row["id"])
            if prepared:
                args, project, principal, guard = prepared
                try:
                    await self.runtime.dispatch(
                        "project_knowledge_build",
                        args,
                        project,
                        principal,
                        background=True,
                        maintenance=guard,
                    )
                except DevError as exc:

                    def failed(code=exc.code, *, guard=guard):
                        current = self.store.one(
                            "SELECT * FROM knowledge_maintenance WHERE id=?", (guard[0],)
                        )
                        if current and current["generation"] == guard[1]:
                            self.update(current, "backoff", error=code, delay=INTERVAL * 2)

                    await self.store.run(failed)

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception as exc:
                # Do not disclose source paths/credentials in diagnostics, or
                # turn an unknown dispatch outcome into a new operation key.
                LOGGER.warning("Knowledge maintenance cycle failed (%s)", type(exc).__name__)
            await asyncio.sleep(15)
