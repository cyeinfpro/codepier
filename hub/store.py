from __future__ import annotations
import json
from contextlib import contextmanager, nullcontext
import os
import re
import sqlite3
import tempfile
import asyncio
from anyio import CancelScope
from contextvars import copy_context
from functools import partial
from hub.store_contract import CheckedConnection, OwnedRLock
from hub.worker_metrics import WorkerMetrics
from hub.store_metrics import LockMetrics, TransactionMetrics
from hub.store_worker import StoreWorker
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from cryptography.fernet import Fernet

_VALID_SYNCHRONOUS_MODES = frozenset({"NORMAL", "FULL", "EXTRA"})

# Explicit authorization-critical tables covered by transactional security_epoch triggers
# and synchronous session_revision invalidation.
_SECURITY_TABLES = frozenset(
    {
        "sessions",
        "session_security",
        "users",
        "iam_users",
        "spaces",
        "memberships",
        "membership_blocks",
        "external_identities",
        "oidc_providers",
        "access_roles",
        "access_profiles",
        "role_assignments",
        "role_created_projects",
        "grants",
        "grant_expirations",
        "tokens",
        "projects",
        "devices",
        "vps_connections",
        "vps_projects",
        "group_mappings",
        "oauth_lifetime_grants",
        "oauth_lifetime_access",
        "oauth_lifetime_credentials",
        "room_scope_manifests",
        "conversation_project_revocations",
        "conversation_project_scopes",
        "conversation_projects",
        "conversation_working_scopes",
        "delegation_policies",
        "oauth_clients",
        "oauth_client_scopes",
        "room_host_connections",
        "room_member_paused_policies",
        "room_member_scopes",
        "room_members",
        "room_permission_policies",
        "gateway_secrets",
        "gateway_connectors",
        "gateway_accounts",
        "gateway_bindings",
        "gateway_consents",
        "collaboration_rooms",
        "conversation_rooms",
        "native_ownership",
        "space_invites",
        "oauth_requests",
        "oauth_codes",
        "room_host_control_handles",
        "integration_admission",
    }
)

# Only security/ownership/secret columns on `devices` invalidate authorization decisions.
_DEVICE_SECURITY_COLUMNS = frozenset({"id", "secret", "enabled", "space_id", "owner_user_id"})
_DEVICE_ROUTINE_COLUMNS = frozenset({"name", "info", "last_seen", "created"})

# Operational/business-state tables whose concurrent non-security writes are safe to read
# within a single consistent WAL snapshot as long as security_epoch & schema are unchanged.
_SNAPSHOT_TABLES = frozenset(
    {
        "operations",
        "operation_events",
        "operation_output_tails",
        "device_presence",
        "mcp_activity",
        "mcp_usage",
        "mcp_connection_evidence",
        "mcp_tasks",
        "knowledge_maintenance",
        "audit",
        "login_attempts",
        "login_account_attempts",
        "artifacts",
        "workflows",
        "workflow_events",
        "workflow_replays",
        "token_dashboard_revision",
    }
)


# Only reviewed operational tables bypass write invalidation. Keeping this
# separate from snapshot eligibility avoids expanding the reader fast path.
_NON_SECURITY_WRITE_TABLES = _SNAPSHOT_TABLES | {"gateway_calls"}


def _table_write_kind(table: str) -> tuple[bool, bool]:
    if table == "meta":
        return False, True
    return table not in _NON_SECURITY_WRITE_TABLES, False


# Routine cursor progression is not an authorization change. Direct settings
# writes, including unknown keys and grant project revisions, are fenced.
_META_ROUTINE_KEYS = ("security_epoch", "room_waiting_inputs_cursor")
_META_CURSOR_WRITE = re.compile(
    r"\s*INSERT\s+OR\s+REPLACE\s+INTO\s+meta(?:\(key,value\))?\s+VALUES"
    r"\s*\('room_waiting_inputs_cursor',\s*\?\s*\)\s*;?\s*",
    re.I,
)


def _meta_epoch_condition(operation: str) -> str:
    routine = ", ".join(repr(key) for key in _META_ROUTINE_KEYS)
    if operation == "INSERT":
        return f"NEW.key NOT IN ({routine})"
    if operation == "DELETE":
        return f"OLD.key NOT IN ({routine})"
    return f"OLD.key NOT IN ({routine}) OR NEW.key NOT IN ({routine})"


def _read_quoted_token(sql: str, start: int, quote: str):
    j = start + 1
    buf = []
    while j < len(sql):
        if sql[j] == quote:
            if sql[j + 1 : j + 2] == quote:
                buf.append(quote)
                j += 2
                continue
            end = j + 1
            if quote == "'":
                return ("STRING", sql[start:end]), end
            return ("IDENT", "".join(buf).lower()), end
        buf.append(sql[j])
        j += 1
    return None


def _skip_sql_comment(sql: str, start: int) -> int | None:
    if sql[start] == "-":
        end = sql.find("\n", start + 2)
        return len(sql) if end == -1 else end + 1
    end = sql.find("*/", start + 2)
    return None if end == -1 else end + 2


def _sql_word_end(sql: str, start: int) -> int:
    j = start + 1
    while j < len(sql) and (sql[j].isalnum() or sql[j] in {"_", "$"}):
        j += 1
    return j


def _sql_character_token(ch: str) -> tuple[str, str]:
    return ("SYM" if ch in {"(", ")", ",", ".", "=", ";"} else "OTHER", ch)


def _tokenize_sql(sql: str):
    tokens = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if sql[i : i + 2] in {"--", "/*"}:
            end = _skip_sql_comment(sql, i)
            if end is None:
                return None
            i = end
            continue
        if ch in {"'", '"', "`"}:
            quoted = _read_quoted_token(sql, i, ch)
            if quoted is None:
                return None
            token, i = quoted
            tokens.append(token)
            continue
        if ch == "[":
            end = sql.find("]", i + 1)
            if end == -1:
                return None
            tokens.append(("IDENT", sql[i + 1 : end].lower()))
            i = end + 1
            continue
        if ch.isalpha() or ch == "_":
            j = _sql_word_end(sql, i)
            tokens.append(("WORD", sql[i:j].lower()))
            i = j
            continue
        tokens.append(_sql_character_token(ch))
        i += 1
    return tokens


def _read_table_name(tokens, idx: int):
    if idx >= len(tokens) or tokens[idx][0] not in {"IDENT", "WORD"}:
        return None, idx
    name = tokens[idx][1]
    idx += 1
    if idx < len(tokens) and tokens[idx] == ("SYM", "."):
        idx += 1
        if idx >= len(tokens) or tokens[idx][0] not in {"IDENT", "WORD"}:
            return None, idx
        name = tokens[idx][1]
        idx += 1
    return name, idx


def _read_assignment_columns(tokens, idx: int, cols: set[str]) -> int | None:
    kind, name = tokens[idx]
    if kind in {"IDENT", "WORD"}:
        cols.add(name)
        return idx + 1
    if (kind, name) != ("SYM", "("):
        return None
    idx += 1
    while idx < len(tokens):
        kind, name = tokens[idx]
        if (kind, name) == ("SYM", ")"):
            return idx + 1
        if kind not in {"IDENT", "WORD"}:
            return None
        cols.add(name)
        idx += 1
        if idx < len(tokens) and tokens[idx] == ("SYM", ","):
            idx += 1
        elif idx < len(tokens) and tokens[idx] != ("SYM", ")"):
            return None
    return None


def _scan_assignment_value(tokens, idx: int) -> tuple[bool, int]:
    depth = 0
    while idx < len(tokens):
        cur = tokens[idx]
        if cur == ("SYM", "("):
            depth += 1
        elif cur == ("SYM", ")"):
            if depth == 0:
                return False, idx
            depth -= 1
        elif depth == 0:
            if cur == ("SYM", ","):
                return True, idx + 1
            if cur[0] == "WORD" and cur[1] in {"where", "from", "returning", "order", "limit"}:
                return True, len(tokens)
        idx += 1
    return True, idx


def _parse_update_columns(tokens, idx: int) -> set[str] | None:
    cols: set[str] = set()
    while idx < len(tokens):
        next_idx = _read_assignment_columns(tokens, idx, cols)
        if next_idx is None or next_idx >= len(tokens) or tokens[next_idx] != ("SYM", "="):
            return None
        ok, idx = _scan_assignment_value(tokens, next_idx + 1)
        if not ok:
            return None
    return cols or None


def _classify_update(tokens, idx: int) -> tuple[bool, bool]:
    table, idx = _read_table_name(tokens, idx)
    if not table:
        return True, False
    if table != "devices":
        return _table_write_kind(table)
    while idx < len(tokens) and tokens[idx] != ("WORD", "set"):
        idx += 1
    if idx >= len(tokens):
        return True, False
    cols = _parse_update_columns(tokens, idx + 1)
    return not cols or not cols <= _DEVICE_ROUTINE_COLUMNS, False


def _cte_select_only(tokens) -> bool:
    """Recognize a SELECT only after the final top-level CTE body closes."""
    depth = 0
    for i, token in enumerate(tokens[1:], 1):
        if token == ("SYM", "("):
            depth += 1
        elif token == ("SYM", ")"):
            depth -= 1
            if depth == 0 and tokens[i + 1 : i + 2] == [("WORD", "select")]:
                return True
    return False


def _classify_complex_sql(op, tokens) -> tuple[bool, bool]:
    write = op != "with" or not _cte_select_only(tokens)
    return write, write


def _classify_write(sql: str) -> tuple[bool, bool]:
    """Return (is_security_write, is_meta_write) failing closed on unknown/complex SQL."""
    tokens = _tokenize_sql(sql)
    if tokens is None:
        return True, False
    while tokens and tokens[-1] == ("SYM", ";"):
        tokens.pop()
    if not tokens:
        return False, False
    kind, op = tokens[0]
    if kind != "WORD" or ("SYM", ";") in tokens:
        return True, False
    if op in {
        "select",
        "explain",
        "pragma",
        "begin",
        "commit",
        "end",
        "rollback",
        "savepoint",
        "release",
    }:
        return False, False
    idx = 1
    if op in _COMPLEX_SQL_VERBS:
        return _classify_complex_sql(op, tokens)
    if op in {"insert", "update"} and tokens[idx : idx + 1] == [("WORD", "or")]:
        idx += 2
    if op == "update":
        return _classify_update(tokens, idx)
    preposition = {"insert": "into", "replace": "into", "delete": "from"}.get(op)
    if preposition is None or tokens[idx : idx + 1] != [("WORD", preposition)]:
        return True, False
    table, _ = _read_table_name(tokens, idx + 1)
    return _table_write_kind(table) if table else (True, False)


_DDL_VERBS = frozenset(
    {"create", "alter", "drop", "vacuum", "attach", "detach", "reindex", "analyze"}
)


_COMPLEX_SQL_VERBS = _DDL_VERBS | {"with"}


def _is_ddl_sql(sql: str) -> bool:
    tokens = _tokenize_sql(sql)
    if not tokens:
        return False
    first = tokens[0]
    return first[0] == "WORD" and first[1] in _DDL_VERBS


def _has_non_schema_ddl_effect(sql: str) -> bool:
    tokens = _tokenize_sql(sql)
    return bool(
        tokens
        and tokens[0]
        in {
            ("WORD", "attach"),
            ("WORD", "detach"),
            ("WORD", "reindex"),
            ("WORD", "analyze"),
            ("WORD", "vacuum"),
        }
    )


class _StoreWriterConnection(CheckedConnection):
    """CheckedConnection subclass notifying Store when internal DDL commits."""

    def __init__(self, connection, lock, on_write=None, on_transaction=None, on_ddl=None):
        super().__init__(connection, lock, on_write=on_write, on_transaction=on_transaction)
        self._on_ddl = on_ddl

    def execute(self, sql, parameters=()):
        if not _is_ddl_sql(sql):
            return super().execute(sql, parameters)
        self._require()
        before = self._schema_version()
        cursor = super().execute(sql, parameters, _track_change=False)
        if before != self._schema_version():
            self._changed(sql)
            if self._on_ddl is not None:
                self._on_ddl()
        elif _has_non_schema_ddl_effect(sql):
            self._changed(sql)
        return cursor

    def _schema_version(self):
        return self._connection.execute("PRAGMA schema_version").fetchone()[0]

    def executescript(self, script):
        self._require()
        before = self._schema_version()
        try:
            return super().executescript(script)
        finally:
            if self._on_ddl is not None and before != self._schema_version():
                self._on_ddl()


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (id_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, csrf TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, name TEXT NOT NULL, secret TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, info TEXT NOT NULL DEFAULT '{}', last_seen REAL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS device_presence (device_id TEXT PRIMARY KEY, last_seen REAL, runtime_info TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, alias TEXT NOT NULL, alias_key TEXT UNIQUE NOT NULL, device_id TEXT NOT NULL REFERENCES devices(id), root TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'write', allow_tasks INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS vps_connections (id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT UNIQUE NOT NULL, host TEXT NOT NULL, port INTEGER NOT NULL CHECK(port BETWEEN 1 AND 65535), username TEXT NOT NULL, secret TEXT NOT NULL, host_key_policy TEXT NOT NULL DEFAULT 'strict', host_key_fingerprint TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL DEFAULT '', region TEXT NOT NULL DEFAULT '', system TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 1, connection_revision INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL, updated REAL NOT NULL, UNIQUE(host,port,username));
CREATE TABLE IF NOT EXISTS vps_projects (vps_id TEXT NOT NULL REFERENCES vps_connections(id) ON DELETE CASCADE, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, binding_id TEXT NOT NULL, PRIMARY KEY(vps_id,project_id));
CREATE INDEX IF NOT EXISTS vps_project_lookup ON vps_projects(project_id,vps_id);
CREATE TABLE IF NOT EXISTS access_roles (id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), label TEXT NOT NULL, label_key TEXT NOT NULL, policy TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), version INTEGER NOT NULL CHECK(version>0), created REAL NOT NULL, updated REAL NOT NULL, create_key TEXT NOT NULL, create_fingerprint TEXT NOT NULL, UNIQUE(user_id,label_key), UNIQUE(user_id,create_key));
CREATE TABLE IF NOT EXISTS role_created_projects (role_id TEXT NOT NULL REFERENCES access_roles(id), project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, created REAL NOT NULL, PRIMARY KEY(role_id,project_id));
CREATE TABLE IF NOT EXISTS access_profiles (id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), label TEXT NOT NULL, label_key TEXT NOT NULL, scopes TEXT NOT NULL, projects TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), version INTEGER NOT NULL CHECK(version>0), created REAL NOT NULL, updated REAL NOT NULL, create_key TEXT NOT NULL, create_fingerprint TEXT NOT NULL, UNIQUE(user_id,label_key), UNIQUE(user_id,create_key));
CREATE TABLE IF NOT EXISTS grants (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, label TEXT NOT NULL, client_id TEXT, scopes TEXT NOT NULL, projects TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (id TEXT PRIMARY KEY, hash TEXT UNIQUE NOT NULL, grant_id TEXT NOT NULL REFERENCES grants(id), kind TEXT NOT NULL, expires REAL NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_clients (id TEXT PRIMARY KEY, name TEXT NOT NULL, redirects TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_client_scopes (client_id TEXT PRIMARY KEY REFERENCES oauth_clients(id) ON DELETE CASCADE, scopes TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_requests (id TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL, challenge TEXT NOT NULL, state TEXT NOT NULL, scopes TEXT NOT NULL, resource TEXT NOT NULL, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS oauth_codes (hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL, challenge TEXT NOT NULL, resource TEXT NOT NULL, grant_id TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, device_id TEXT, project_id TEXT, actor TEXT NOT NULL, grant_id TEXT, tool TEXT NOT NULL, args_summary TEXT NOT NULL, fingerprint TEXT NOT NULL, idem TEXT, state TEXT NOT NULL, result TEXT, error TEXT, output TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL);

CREATE INDEX IF NOT EXISTS oauth_requests_expiry ON oauth_requests(expires);
CREATE INDEX IF NOT EXISTS oauth_requests_used ON oauth_requests(used) WHERE used=1;
CREATE INDEX IF NOT EXISTS oauth_codes_expiry ON oauth_codes(expires);
CREATE INDEX IF NOT EXISTS tokens_expiry ON tokens(expires);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires);
CREATE INDEX IF NOT EXISTS op_recent ON operations(created DESC);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT, status TEXT NOT NULL, detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_recent ON audit(at DESC);
CREATE TABLE IF NOT EXISTS login_attempts (ip TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS login_attempts_ip_time ON login_attempts(ip,at);
CREATE TABLE IF NOT EXISTS operation_events (id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL, source TEXT NOT NULL, seq INTEGER NOT NULL, stage TEXT NOT NULL, at REAL NOT NULL, elapsed_ms INTEGER, detail TEXT NOT NULL DEFAULT '{}', UNIQUE(operation_id,source,seq));
CREATE INDEX IF NOT EXISTS operation_events_lookup ON operation_events(operation_id,id);
CREATE TABLE IF NOT EXISTS artifacts (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, device_id TEXT NOT NULL, grant_id TEXT, actor TEXT NOT NULL, root TEXT NOT NULL, name TEXT NOT NULL, bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, source_operation_id TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS artifacts_scope ON artifacts(grant_id,project_id,created DESC,id DESC);
CREATE TABLE IF NOT EXISTS workflows (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, device_id TEXT NOT NULL, root TEXT NOT NULL, actor TEXT NOT NULL, grant_id TEXT, title TEXT NOT NULL, goal TEXT NOT NULL, template TEXT NOT NULL, state TEXT NOT NULL, steps TEXT NOT NULL, summary TEXT NOT NULL, version INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
CREATE INDEX IF NOT EXISTS workflow_recent ON workflows(created DESC,id DESC);
CREATE INDEX IF NOT EXISTS workflow_scope ON workflows(grant_id,project_id,state,created DESC,id DESC);
CREATE TABLE IF NOT EXISTS workflow_events (id INTEGER PRIMARY KEY AUTOINCREMENT, workflow_id TEXT NOT NULL REFERENCES workflows(id), action TEXT NOT NULL, summary TEXT NOT NULL, evidence TEXT NOT NULL, at REAL NOT NULL, version INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS workflow_event_recent ON workflow_events(workflow_id,id DESC);
CREATE TABLE IF NOT EXISTS workflow_replays (actor TEXT NOT NULL, idem TEXT NOT NULL, fingerprint TEXT NOT NULL, workflow_id TEXT NOT NULL REFERENCES workflows(id), receipt TEXT NOT NULL, PRIMARY KEY(actor,idem));
"""


class Store:
    def __init__(self, directory: str | Path, *, read_workers=3, initialize_host_contract=False):
        if type(read_workers) is not int or not 2 <= read_workers <= 4:
            raise ValueError("read_workers must be between 2 and 4")
        self._reader_state = threading.local()
        self._read_started = {}
        self._wal_sample_lock = threading.Lock()
        self._wal_checkpoint = None
        self._read_connections = []
        self._read_connections_lock = threading.Lock()
        self.directory = Path(directory).resolve()
        from hub.state_layout import state_directory

        self.state_directory = state_directory(self.directory)
        from hub.collaboration.delivery_compatibility import check_database as check_delivery_path

        check_delivery_path(self.state_directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        from shared.hub_data_contract import check_path
        from shared.util import VERSION

        check_path(self.state_directory, VERSION)
        connection = sqlite3.connect(
            self.state_directory / "hub.sqlite3", check_same_thread=False, timeout=30
        )
        connection.row_factory = sqlite3.Row
        self.lock_metrics = LockMetrics()
        self._writer_lock = OwnedRLock(on_release=self.lock_metrics.observe)
        self.iam_enabled = True
        self.session_revision = 0
        self.config_revision = 0
        self._write_override = threading.local()
        self._epoch_tables = frozenset()
        self._epoch_schema = None
        self._refreshing_epoch = False
        self._event_loop = None
        self.transaction_metrics = TransactionMetrics()
        self._writer_db = _StoreWriterConnection(
            connection,
            self.lock,
            self._security_write,
            on_transaction=self.transaction_metrics.observe,
            on_ddl=self._handle_internal_ddl,
        )
        self._executor = StoreWorker()
        self.worker_metrics = WorkerMetrics()
        self._initialize_database(initialize_host_contract)

        self._read_executor = ThreadPoolExecutor(
            max_workers=read_workers, thread_name_prefix="hub-sqlite-read"
        )
        self.read_worker_metrics = WorkerMetrics()

    def _initialize_database(self, initialize_host_contract):
        from hub.collaboration.delivery_compatibility import raise_floor_in_transaction
        from shared.hub_data_contract import check_database, initialize_fresh_contract
        from shared.util import VERSION

        with self.lock:
            try:
                if not self.db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                self._enable_wal()
                # An acknowledged authorization change must survive a power loss
                # by default. NORMAL remains an explicit performance opt-in.
                sync_mode = (os.getenv("CODEPIER_SQLITE_SYNCHRONOUS") or "FULL").strip().upper()
                if sync_mode not in _VALID_SYNCHRONOUS_MODES:
                    raise ValueError(
                        f"Invalid CODEPIER_SQLITE_SYNCHRONOUS={sync_mode!r}; expected NORMAL, FULL, or EXTRA"
                    )
                self.db.execute(f"PRAGMA synchronous={sync_mode}")
                self.db.execute("PRAGMA foreign_keys=OFF")
                with self.db:
                    # Serialize the reads that decide which migrations/key creation
                    # are needed with all writes made by other Store instances.
                    self.db.execute("BEGIN IMMEDIATE")
                    check_database(self.db, VERSION)
                    fresh = (
                        initialize_host_contract
                        and not self.db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
                        ).fetchone()
                    )
                    self._migrate()
                    if fresh:
                        initialize_fresh_contract(self.db, VERSION)
                    if check_database(self.db, VERSION):
                        raise_floor_in_transaction(self.db)
                    self.cipher = self._load_cipher()
                    self._install_security_epoch()
                    if self.db.execute("PRAGMA foreign_key_check").fetchall():
                        raise RuntimeError("Hub migration has invalid foreign-key relationships")
                self.db.execute("PRAGMA foreign_keys=ON")
                os.chmod(self.state_directory / "hub.sqlite3", 0o600)
            except BaseException:
                self.db.close()
                raise

    def _enable_wal(self):
        # Changing a new database to WAL can return BUSY without invoking
        # SQLite's busy handler when another opener is doing the same.
        deadline = time.monotonic() + 30
        while True:
            try:
                self.db.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if (
                    getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.05)

    @property
    def in_read_phase(self) -> bool:
        """True when the caller is inside a worker's SQLite read snapshot."""
        return getattr(self._reader_state, "binding", None) is not None

    @property
    def lock(self):
        binding = getattr(self._reader_state, "binding", None)
        return binding[0] if binding else self._writer_lock

    @property
    def db(self):
        binding = getattr(self._reader_state, "binding", None)
        return binding[1] if binding else self._writer_db

    def _install_security_epoch(self):
        # A fast read may depend only on tables with transactional triggers.
        # Unknown tables and later schema changes keep the conservative fence.
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self._epoch_tables = frozenset(tables & _SECURITY_TABLES)
        if not self.db.execute("SELECT 1 FROM meta WHERE key='security_epoch'").fetchone():
            self.db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('security_epoch','0')")
        # Drop any stale epoch triggers from excluded non-security tables (e.g. gateway_calls).
        for row in self.db.execute(
            "SELECT name, tbl_name FROM sqlite_master WHERE type='trigger' AND name LIKE 'cp_epoch_%'"
        ).fetchall():
            if row["tbl_name"] not in self._epoch_tables:
                self.db.execute(f'DROP TRIGGER IF EXISTS "{row["name"]}"')

        device_columns = {r[1] for r in self.db.execute("PRAGMA table_info(devices)").fetchall()}
        watched_device_cols = [
            col for col in sorted(_DEVICE_SECURITY_COLUMNS) if col in device_columns
        ]
        for table in sorted(self._epoch_tables):
            for operation in ("INSERT", "UPDATE", "DELETE"):
                trigger_name = f"cp_epoch_{table}_{operation}"
                if table == "devices" and operation == "UPDATE" and watched_device_cols:
                    cols_sql = ", ".join(f'"{col}"' for col in watched_device_cols)
                    create_sql = (
                        f'CREATE TRIGGER "{trigger_name}" AFTER UPDATE OF {cols_sql} ON "devices" '
                        "BEGIN UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='security_epoch'; END"
                    )
                    existing = self.db.execute(
                        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                        (trigger_name,),
                    ).fetchone()
                    if existing and existing[0] != create_sql:
                        self.db.execute(f'DROP TRIGGER IF EXISTS "{trigger_name}"')
                        existing = None
                    if existing is None:
                        self.db.execute(create_sql)
                else:
                    self.db.execute(
                        f'CREATE TRIGGER IF NOT EXISTS "{trigger_name}" AFTER {operation} ON "{table}" '
                        "BEGIN UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='security_epoch'; END"
                    )
        self._install_meta_epoch_triggers()
        self._epoch_schema = self.db.execute("PRAGMA schema_version").fetchone()[0]

    def _install_meta_epoch_triggers(self):
        # Separate names keep meta out of arbitrary read snapshot eligibility.
        for operation in ("INSERT", "UPDATE", "DELETE"):
            self.db.execute(
                f'CREATE TRIGGER IF NOT EXISTS "cp_meta_auth_{operation}" '
                f"AFTER {operation} ON meta WHEN {_meta_epoch_condition(operation)} "
                "BEGIN UPDATE meta SET value=CAST(value AS INTEGER)+1 "
                "WHERE key='security_epoch'; END"
            )

    def _handle_internal_ddl(self):
        if self._epoch_schema is None or self._refreshing_epoch:
            return
        if self._writer_db.depth:
            if self._refresh_epoch_schema not in self._writer_db._callbacks:
                self._writer_db.after_commit(self._refresh_epoch_schema)
        else:
            self._refresh_epoch_schema()

    def _refresh_epoch_schema(self):
        if self._epoch_schema is None or self._refreshing_epoch:
            return
        self._refreshing_epoch = True
        try:
            with self.lock, self._writer_db:
                self._install_security_epoch()
        finally:
            self._refreshing_epoch = False

    @contextmanager
    def _read_transaction_timing(self):
        worker = threading.get_ident()
        with self._wal_sample_lock:
            self._read_started[worker] = time.monotonic()
        try:
            yield
        finally:
            with self._wal_sample_lock:
                self._read_started.pop(worker, None)

    def _reader_connection(self):
        # One connection belongs to each worker.
        binding = getattr(self._reader_state, "connection", None)
        if binding is None:
            connection = sqlite3.connect(
                (self.state_directory / "hub.sqlite3").as_uri() + "?mode=ro",
                uri=True,
                check_same_thread=False,
                timeout=30,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA cache_size=-2048")
            lock = OwnedRLock()
            binding = (lock, CheckedConnection(connection, lock))
            self._reader_state.connection = binding
            with self._read_connections_lock:
                self._read_connections.append(binding)
        return binding

    def _read_phase(self, call, *, hint_only=False):
        # No transaction, authorization memo or connection binding survives
        # this synchronous phase.
        self._reader_state.binding = self._reader_connection()
        self._reader_state.denial_audits = None
        try:
            if hint_only:
                # Durable delivery selection is only a hint. The writer repeats
                # its state/authority checks before preparing or sending a call.
                with self.lock, self._read_transaction_timing(), self.db:
                    self.db.execute("BEGIN")
                    return call()
            for attempt in range(4):
                # Discard audits from invalidated snapshots. Only the final
                # accepted/failed phase produces externally visible records.
                self._reader_state.denial_audits = []
                # A security write during the snapshot invalidates the entire
                # decision. Under sustained churn make the last pass while
                # briefly fencing the writer, rather than return stale authority.
                fence = self._writer_lock if attempt == 3 else nullcontext()
                with fence:
                    fence_started = time.monotonic() if attempt == 3 else None
                    revision = self.session_revision
                    with self.lock:
                        version = self.db.execute("PRAGMA data_version").fetchone()[0]
                    with self.lock, self._read_transaction_timing(), self.db:
                        self.db.execute("BEGIN")
                        schema_before = self.db.execute("PRAGMA schema_version").fetchone()[0]
                        epoch = self.db.execute(
                            "SELECT value FROM meta WHERE key='security_epoch'"
                        ).fetchone()
                        with self.db.read_dependencies() as dependencies:
                            value = call()
                    with self.lock:
                        current_version = self.db.execute("PRAGMA data_version").fetchone()[0]
                        if (
                            current_version != version
                            and epoch
                            and dependencies <= (self._epoch_tables | _SNAPSHOT_TABLES)
                        ):
                            # Validate both values in one current snapshot. A schema edit
                            # (including removal of a trigger) disables this shortcut.
                            with self.db:
                                self.db.execute("BEGIN")
                                schema = self.db.execute("PRAGMA schema_version").fetchone()[0]
                                current_epoch = self.db.execute(
                                    "SELECT value FROM meta WHERE key='security_epoch'"
                                ).fetchone()
                            if (
                                schema == schema_before
                                and schema == self._epoch_schema
                                and current_epoch
                                and current_epoch[0] == epoch[0]
                            ):
                                current_version = version
                    changed = revision != self.session_revision
                    data_changed = version != current_version
                    if fence_started is not None:
                        self.read_worker_metrics.read_fenced(fence_started)
                    if not changed and not data_changed:
                        return value
                    self.read_worker_metrics.read_retry(changed, data_changed)
            from shared.util import DevError

            raise DevError(
                "AUTHORIZATION_CHANGED",
                "Authorization changed during read; retry the read request",
                503,
                retry_after=1,
            )
        finally:
            audits = self._reader_state.denial_audits
            del self._reader_state.binding
            del self._reader_state.denial_audits
            # Both the reader transaction and final writer fence are released.
            # Keep this admitted worker alive until its audit write settles, so
            # cancellation and close drain the read and necessary audit together.
            if audits:

                def flush():
                    for context, call in audits:
                        context.run(call)

                self._executor.submit(flush).result()

    def defer_read_denial(self, actor, target, detail):
        """Collect role denials only; never allow arbitrary writes in readers."""
        if getattr(self._reader_state, "binding", None) is None:
            return False
        audits = self._reader_state.denial_audits
        if audits is None:
            raise RuntimeError("Authorization decisions require Store.run_read")
        audits.append(
            (
                copy_context(),
                partial(self.audit, actor, "role.denied", target, "denied", dict(detail)),
            )
        )
        return True

    def _load_cipher(self):
        key_path = self.state_directory / "master.key"
        if not key_path.exists():
            from hub.keyring import CIPHER_COLUMNS, PREFIXED_CIPHER_COLUMNS

            for table, column in CIPHER_COLUMNS:
                columns = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
                if (
                    column in columns
                    and self.db.execute(
                        f"SELECT 1 FROM {table} WHERE {column} IS NOT NULL AND {column}!='' LIMIT 1"
                    ).fetchone()
                ):
                    raise RuntimeError(
                        "master.key is missing for an encrypted Hub database; restore the matching master.key from backup"
                    )
            for table, column, prefix in PREFIXED_CIPHER_COLUMNS:
                columns = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
                if (
                    column in columns
                    and self.db.execute(
                        f"SELECT 1 FROM {table} WHERE {column} LIKE ? LIMIT 1", (prefix + "%",)
                    ).fetchone()
                ):
                    raise RuntimeError(
                        "master.key is missing for an encrypted Hub database; restore the matching master.key from backup"
                    )
            fd, temporary = tempfile.mkstemp(prefix=".master-key-", dir=self.state_directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(Fernet.generate_key())
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    # Publish a complete, durable file without replacing an
                    # existing key, including one installed by an administrator.
                    os.link(temporary, key_path)
                except FileExistsError:
                    pass
                if os.name != "nt":
                    directory_fd = os.open(
                        self.state_directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                    )
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
            finally:
                os.unlink(temporary)
        from hub.keyring import CipherSuite, private_read

        return CipherSuite(self.state_directory, private_read(key_path).strip())

    def _migrate_login_admission(self):
        # Additive login-admission indexes; the legacy two-column IP table and
        # its login_attempts_ip_time index are created with the base schema.
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS login_account_attempts (username_hash TEXT NOT NULL, at REAL NOT NULL)"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS login_account_attempts_subject ON login_account_attempts(username_hash,at)"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS login_account_attempts_expiry ON login_account_attempts(at)"
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS login_attempts_expiry ON login_attempts(at)")

    def _migrate_vps_host_pin(self):
        vps_columns = {r[1] for r in self.db.execute("PRAGMA table_info(vps_connections)")}
        if "host_key_fingerprint" not in vps_columns:
            self.db.execute(
                "ALTER TABLE vps_connections ADD COLUMN host_key_fingerprint TEXT NOT NULL DEFAULT ''"
            )

    def _migrate(self):
        # Execute DDL within the caller's transaction; executescript would
        # implicitly commit it before applying the schema.
        for statement in SCHEMA.split(";"):
            if statement.strip() and not statement.lstrip().startswith("PRAGMA"):
                self.db.execute(statement)
        self.db.execute("INSERT OR IGNORE INTO meta VALUES ('schema', '1')")
        version = self.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0]
        from hub.collaboration.delivery_compatibility import (
            PROTECTED_SCHEMA_VERSION,
            assert_compatible,
        )

        assert_compatible(self.db)
        if version not in {
            "1",
            "2",
            "3",
            "4",
            "5",
            "6",
            "7",
            "8",
            "9",
            "10",
            PROTECTED_SCHEMA_VERSION,
        }:
            raise RuntimeError(f"Unsupported Hub database schema version: {version}")
        # Additive migration: v1 databases and their audit history remain readable.
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(operations)")}
        additions = {
            "payload": "TEXT",
            "journal_id": "TEXT",
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "next_attempt": "REAL NOT NULL DEFAULT 0",
            "deadline": "REAL",
            "accepted_at": "REAL",
            "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
            "output_seq": "INTEGER NOT NULL DEFAULT 0",
            "transport_error": "TEXT",
        }
        for name, definition in additions.items():
            if name not in columns:
                self.db.execute(f"ALTER TABLE operations ADD COLUMN {name} {definition}")
        self._migrate_vps_host_pin()
        grant_columns = {r[1] for r in self.db.execute("PRAGMA table_info(grants)")}
        if "resource" not in grant_columns:
            self.db.execute("ALTER TABLE grants ADD COLUMN resource TEXT")
        self.db.execute("CREATE INDEX IF NOT EXISTS op_pending ON operations(state,next_attempt)")
        from hub.delivery_candidates import migrate as migrate_delivery_candidates

        migrate_delivery_candidates(self.db)
        if "profile_id" not in grant_columns:
            self.db.execute(
                "ALTER TABLE grants ADD COLUMN profile_id TEXT REFERENCES access_profiles(id)"
            )
        self.db.execute("CREATE INDEX IF NOT EXISTS grants_profile ON grants(profile_id)")
        if "authorization_mode" not in grant_columns:
            self.db.execute(
                "ALTER TABLE grants ADD COLUMN authorization_mode TEXT NOT NULL DEFAULT 'fixed' CHECK(authorization_mode IN ('fixed','role'))"
            )
        if "role_id" not in grant_columns:
            self.db.execute(
                "ALTER TABLE grants ADD COLUMN role_id TEXT REFERENCES access_roles(id)"
            )
        profile_columns = {r[1] for r in self.db.execute("PRAGMA table_info(access_profiles)")}
        if "role_id" not in profile_columns:
            self.db.execute(
                "ALTER TABLE access_profiles ADD COLUMN role_id TEXT REFERENCES access_roles(id)"
            )
        self.db.execute("CREATE INDEX IF NOT EXISTS profiles_role ON access_profiles(role_id)")
        self.db.execute("CREATE INDEX IF NOT EXISTS grants_role ON grants(role_id)")
        from hub.iam_schema import migrate

        migrate(self.db)
        from hub.gateway.schema import migrate as migrate_gateway

        migrate_gateway(self.db)
        from hub.mcp_tasks_schema import migrate as migrate_tasks

        migrate_tasks(self.db)
        from hub.collaboration.schema import migrate as migrate_collaboration

        migrate_collaboration(self.db)
        self._migrate_login_admission()
        from hub.operation_output import migrate as migrate_output

        migrate_output(self.db)
        from hub.operation_history import migrate as migrate_history

        migrate_history(self.db)
        from hub.grant_expiry import migrate as migrate_grant_expiry

        migrate_grant_expiry(self.db)
        from hub.oauth_lifetime import migrate_schema as migrate_oauth_lifetime

        migrate_oauth_lifetime(self.db)
        self._migrate_vps_ssh_v2_triggers()
        # Backfill non-null devices.last_seen into device_presence once if absent.
        self.db.execute(
            "INSERT OR IGNORE INTO device_presence(device_id,last_seen,updated_at) "
            "SELECT id,last_seen,COALESCE(last_seen,created) FROM devices WHERE last_seen IS NOT NULL"
        )

    def _migrate_vps_ssh_v2_triggers(self):
        """Idempotent, versioned migration replacing legacy vps_connections update triggers.

        Replaces room_input_history_target_update in-transaction so retired
        host_key_policy / host_key_fingerprint edits are ignored while real
        host/port/username/secret/enabled changes continue to be recorded.
        """
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not {"vps_connections", "room_input_resource_revisions"} <= tables:
            return
        from hub.collaboration.room_input_authority import vps_target_update_trigger_sql

        expected_sql = vps_target_update_trigger_sql()
        existing = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='room_input_history_target_update'"
        ).fetchone()
        if existing is None or existing[0] != expected_sql:
            self.db.execute("DROP TRIGGER IF EXISTS room_input_history_target_update")
            self.db.execute(expected_sql)
        self.db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES ('vps_ssh_v2_trigger_migration', '1')"
        )

    @contextmanager
    def transaction(self, *, immediate=True):
        """Join the checked outer context; any nested failure is rollback-only."""
        with self.lock, self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield self.db

    @contextmanager
    def savepoint(self):
        """Opt-in local rollback; requires an enclosing active transaction."""
        with self.lock:
            with self.db.savepoint() as db:
                yield db

    def execute(self, sql: str, args=(), *, security_write: bool | None = None):
        with self.lock, self.db:
            if security_write is None or self.db is not self._writer_db:
                return self.db.execute(sql, args)
            previous = getattr(self._write_override, "security_write", None)
            self._write_override.security_write = bool(security_write)
            try:
                return self.db.execute(sql, args)
            finally:
                self._write_override.security_write = previous

    def security_epoch(self) -> int:
        with self.lock:
            row = self.db.execute("SELECT value FROM meta WHERE key='security_epoch'").fetchone()
        return int(row[0]) if row else 0

    def epoch_stamp(self) -> tuple[int, int]:
        return (self.security_epoch(), self.session_revision)

    async def async_epoch_stamp(self) -> tuple[int, int]:
        return await self.run_hint_read(self.epoch_stamp)

    def one(self, sql: str, args=()):
        with self.lock:
            row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, args=()):
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    def encrypt(self, value: str):
        return self.cipher.encrypt(value.encode()).decode()

    def decrypt_bytes(self, value: str) -> bytes:
        return self.cipher.decrypt(value.encode())

    def decrypt(self, value: str):
        return self.decrypt_bytes(value).decode()

    def audit(
        self,
        actor: str,
        action: str,
        target: str = "",
        status: str = "ok",
        detail=None,
        *,
        commit=True,
        target_kind=None,
    ):
        from hub.iam import audit_context

        context = audit_context.get()
        # Context is trusted only for its originating Store AND actor. A task
        # can outlive the HTTP request, and direct callers may use another Store.
        scoped = bool(context and context[0] is self and context[1] == actor)
        sid, uid = context[2:] if scoped else ("legacy", None)
        if not scoped and actor.startswith("mcp:"):
            grant = self.one(
                "SELECT space_id,user_id FROM grants WHERE id=?", (actor.split(":", 2)[1],)
            )
            if grant:
                sid, uid = grant["space_id"], grant["user_id"]
        elif actor.startswith("panel:") and uid is None:
            user = self.one("SELECT id FROM users WHERE username=?", (actor[6:],))
            if user:
                uid = user["id"]
        # Do not retarget a scoped caller's audit entry using an untrusted ID
        # from a denied cross-Space request. Also avoid loading operation bodies
        # just to audit a thin status read.
        tables = {
            "operation": "operations",
            "project": "projects",
            "device": "devices",
            "profile": "access_profiles",
            "role": "access_roles",
            "workflow": "workflows",
            "artifact": "artifacts",
            "grant": "grants",
            "vps": "vps_connections",
        }
        if target_kind is not None and target_kind not in tables:
            raise ValueError("Unknown audit target kind")
        # A verified caller scope (including MCP) takes precedence even when the
        # target is an ID in another Space. Free-form names/URLs never cause lookup.
        if target_kind and target and not scoped and not actor.startswith("mcp:"):
            row = self.one(
                f"SELECT space_id,owner_user_id FROM {tables[target_kind]} WHERE id=?", (target,)
            )
            if row:
                sid = row["space_id"]
        sql = "INSERT INTO audit(at,actor,action,target,status,detail,space_id,owner_user_id) VALUES(?,?,?,?,?,?,?,?)"
        args = (
            time.time(),
            actor,
            action,
            target,
            status,
            json.dumps(detail or {}, ensure_ascii=False),
            sid,
            uid,
        )
        if commit:
            self.execute(sql, args)
        else:
            self.db.execute(sql, args)

    def _security_write(self, sql):
        # Conservative invalidation is safe even if the transaction rolls back.
        # No SQL text or bound value is retained in this process-local revision.
        override = getattr(self._write_override, "security_write", None)
        is_security, is_meta = (True, True) if sql is None else _classify_write(sql)
        if override is not None:
            is_security = bool(override)
        elif is_meta and sql is not None:
            # In-process hot caches key on session_revision; other processes
            # see the same authority change via committed SQLite triggers.
            is_security = _META_CURSOR_WRITE.fullmatch(sql) is None
        if is_meta:
            self.config_revision += 1
            self._writer_db.after_commit(self._advance_config_revision)
        if is_security:
            self.session_revision += 1
            # A reader can observe the increment while this writer is still
            # uncommitted, and cache the old permissions with the new revision.
            # Invalidate again after COMMIT so that cache cannot survive the
            # revocation becoming durable. Rollbacks need no second increment.
            self._writer_db.after_commit(self._advance_session_revision)

    def _advance_session_revision(self):
        self.session_revision += 1

    def _advance_config_revision(self):
        self.config_revision += 1

    def after_commit(self, callback):
        if self.lock.owned:
            self.db.after_commit(callback)
        else:
            callback()

    def require_transaction(self):
        self.lock.require()
        if not self.db.depth:
            raise RuntimeError("This helper requires an enclosing Store database context")

    async def run(self, function, /, *args, **kwargs):
        """Run a whole synchronous DB phase on this Store's single worker.

        Cancellation waits for the admitted phase to settle before releasing the
        caller's async admission lock. No transaction or thread lock crosses an
        await; cancellation is not a claim that a durable write did not happen.
        """
        return await self._run(function, args, kwargs, control=False)

    async def run_read(self, function, /, *args, **kwargs):
        """Explicit pure read phase on a fresh WAL snapshot; SQL writes fail closed.

        Rechecked from scratch after each await. Callers must not perform
        network I/O or non-database side effects inside this retryable phase.
        """
        return await self._run(function, args, kwargs, control=False, read_only=True)

    async def run_hint_read(self, function, /, *args, **kwargs):
        """Read internal delivery candidates once, even under concurrent writes.

        Stale hints are safe only because prepare and send recheck durable state
        on the writer. Use run_read for authority and user-visible reads.
        """
        return await self._run(
            function, args, kwargs, control=False, read_only=True, hint_only=True
        )

    async def run_control(self, function, /, *args, **kwargs):
        """Internal authenticated Agent receipt/final-send-fence path only.

        No request parameter selects this lane. Normal phases make progress
        after a bounded control burst; running work is never interrupted.
        """
        return await self._run(function, args, kwargs, control=True)

    async def _run(self, function, args, kwargs, *, control, read_only=False, hint_only=False):
        if self.lock.owned:
            raise RuntimeError("Do not await Store.run while holding Store.lock")
        loop = asyncio.get_running_loop()
        self._event_loop = loop
        context = copy_context()
        call = partial(function, *args, **kwargs)
        metrics = self.read_worker_metrics if read_only else self.worker_metrics
        submitted = metrics.submit()

        def measured():
            started = metrics.start(submitted)
            failed = False
            try:
                if read_only:
                    return context.run(self._read_phase, call, hint_only=hint_only)
                return context.run(call)
            except BaseException:
                failed = True
                raise
            finally:
                metrics.finish(started, failed=failed)

        try:
            submit = (
                self._read_executor.submit
                if read_only
                else self._executor.submit_control
                if control
                else self._executor.submit
            )
            future = asyncio.wrap_future(submit(measured), loop=loop)
        except BaseException:
            metrics.reject()
            raise
        return await self._settle(future)

    @staticmethod
    async def _settle(future):
        """Cancellation cannot detach an admitted phase or database close."""
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # ASGI task groups use level cancellation: a cancelled parent scope
            # cancels every await, including asyncio.shield(). Shield that scope
            # while draining the admitted job, otherwise disconnects busy-loop.
            # Direct Task.cancel() still reaches us and is drained by the loop.
            # Never abandon the worker or release admission before it settles.
            with CancelScope(shield=True):
                while not future.done():
                    try:
                        await asyncio.shield(future)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
            # Retrieve a failing job's exception without masking cancellation.
            if not future.cancelled():
                future.exception()
            raise

    def sample_wal_checkpoint(self):
        """Measure a nonblocking PASSIVE checkpoint on the writer connection."""
        with self.lock:
            row = self.db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        with self._wal_sample_lock:
            self._wal_checkpoint = {
                "at": time.time(),
                "busy": row[0],
                "log": row[1],
                "checkpointed": row[2],
            }
            return dict(self._wal_checkpoint)

    def wal_snapshot(self):
        path = self.state_directory / "hub.sqlite3-wal"
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            size = 0
        except OSError:
            size = None
        with self._wal_sample_lock:
            oldest = min(self._read_started.values(), default=None)
            return {
                "bytes": size,
                "checkpoint": dict(self._wal_checkpoint) if self._wal_checkpoint else None,
                "oldest_read_transaction_ms": (
                    max(0, round((time.monotonic() - oldest) * 1000))
                    if oldest is not None
                    else None
                ),
            }

    def stats_snapshot(self):
        """Internal bounded process and WAL metrics; never queries or mutates SQLite.

        Each group is consistent under its own lock. This aggregate is not a
        tenant endpoint and must not be exposed as a user's room statistics.
        """
        return {
            "schema_version": 1,
            "scope": "hub_process",
            "read_only": True,
            "worker": self.worker_metrics.snapshot(),
            "read_worker": self.read_worker_metrics.snapshot(),
            "lock": self.lock_metrics.snapshot(),
            "transactions": self.transaction_metrics.snapshot(),
            "wal": self.wal_snapshot(),
        }

    async def aclose(self):
        await self._settle(asyncio.create_task(asyncio.to_thread(self.close)))

    def close(self):
        if self.lock.owned:
            raise RuntimeError("Release Store.lock before closing the database worker")
        self._read_executor.shutdown(wait=True, cancel_futures=False)
        self._executor.shutdown(wait=True, cancel_futures=False)
        for lock, db in self._read_connections:
            with lock:
                db.close()
        with self.lock:
            self.db.close()
