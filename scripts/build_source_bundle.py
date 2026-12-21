#!/usr/bin/env python3
"""Build a source-only CodePier ZIP without credentials, dependencies or databases.

The archive preserves executable modes and includes a per-file SHA256 manifest.
It is not an Agent state backup. Run from any cwd; only this source tree is read.
"""

from __future__ import annotations
import argparse
import fnmatch
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DIRECTORIES = {
    "agent",
    "hub",
    "shared",
    "web",
    "scripts",
    "deploy",
    "skills",
    "tests",
    "docs",
    ".github",
    "requirements",
}
DEPENDENCY_INPUTS = frozenset(
    {
        "requirements.in",
        "requirements-agent.in",
        "requirements-bridge.in",
        "requirements-compat.in",
        "requirements-dev.in",
        "requirements-tools.in",
    }
)
ROOT_FILES = {
    ".dockerignore",
    ".env.example",
    ".gitattributes",
    ".gitignore",
    ".prettierrc.json",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "Dockerfile",
    "LICENSE",
    "README.md",
    "RELEASE.json",
    "SECURITY.md",
    "codepier",
    "codepier.ps1",
    "compose.yml",
    "install.sh",
    "pyproject.toml",
    "requirements-agent.txt",
    "requirements-bridge.txt",
    "requirements-compat.txt",
    "requirements-dev.txt",
    "requirements-tools.txt",
    "requirements.txt",
    "ruff.toml",
}
# Development inputs remain in the full source archive, never the legacy updater package.
# Keep this explicit: newly added roots must fail the compatibility gate.
PANEL_UPDATE_EXCLUDES = frozenset(
    {".prettierrc.json", "pyproject.toml"} | {"requirements/" + name for name in DEPENDENCY_INPUTS}
)

EXTENSIONS = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".html",
    ".css",
    ".json",
    ".toml",
    ".yaml",
    ".yml",
    ".md",
    ".txt",
    ".sh",
    ".ps1",
    ".cmd",
    ".bat",
    ".svg",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".ico",
    ".xml",
    ".service",
    ".plist",
    ".example",
}
EXCLUDED_NAMES = {
    ".codepier-test-runs",
    ".rekey",
    ".codepier-updater",
    "__pycache__",
    "node_modules",
    ".git",
    ".pytest_cache",
    ".venv",
    ".venv-compat",
    "data",
    "private",
    "agent-state",
    "hub-data",
    "uploads",
    "backups",
    "checkpoints",
    ".DS_Store",
    ".work",
    "dist",
    ".ruff_cache",
    ".mypy_cache",
    ".idea",
    ".vscode",
}
PRIVATE_NAMES = {
    "master.keys.json",
    "next-keyring.json",
    "rekey.json",
    "auth.json",
    "config.json",
    "pairing.json",
    "master.key",
    ".env",
    "credentials.json",
}
INTEGRATION_EVIDENCE_FILES = {
    "verification.json",
    "feature-matrix.json",
    "source-changes.json",
    "full-regression.xml",
    "targeted.xml",
    "real-lsp.json",
    "browser-final.xml",
    "apps-final.xml",
    "distribution-check.json",
}

# Removed production UI must not re-enter a release through stale checkout
# files. Its unchanged compatibility material lives only below tests/fixtures.
RETIRED_WEB_ASSETS = frozenset(
    "web/" + name
    for name in (
        "collaboration.css",
        "collaboration-relay.css",
        "collaboration-workspace.css",
        "collaboration-runtime.js",
        "collaboration-goals.js",
        "collaboration-delegation.js",
        "collaboration-channels.css",
        "collaboration-channels.js",
        "collaboration-dots.js",
        "collaboration-relay.js",
        "collaboration-workspace.js",
        "collaboration.js",
    )
)

EVIDENCE_FILES = {
    "full-regression-final.xml",
    "focused-verified.xml",
    "worker-real-results.json",
    "windows-controller-contract.xml",
    "native-finish-focused.xml",
    "boot-recovery-fixed.xml",
    "browser-final.xml",
    "ACCEPTANCE_LOCAL_1.8.0.md",
    "COMPLETION_2026-09-14.md",
    "desktop-terminal.png",
    "mobile-native-hardened.png",
    "artifact-bundle.json",
}


# The generated inventory is reviewed with source changes, instead of manually
# repeating hundreds of runtime paths here. Bootstrap files remain mandatory.
BASE_REQUIRED = {
    "Dockerfile",
    "RELEASE.json",
    "LICENSE",
    "compose.yml",
    "requirements.txt",
    "requirements-agent.txt",
    "hub/app.py",
    "agent/__main__.py",
    "shared/util.py",
    "web/index.html",
    "web/assets-manifest.json",
    "shared/source_inventory.json",
    "scripts/build_source_bundle.py",
    "scripts/update_source_inventory.py",
    "scripts/install_agent.py",
    "scripts/agent_lifecycle.py",
    "deploy/install-from-hub.sh",
    "deploy/install-from-hub.ps1",
}
INVENTORY_PATH = ROOT / "shared/source_inventory.json"
REQUIRED_FILES = BASE_REQUIRED | (
    set(json.loads(INVENTORY_PATH.read_text(encoding="utf-8"))["files"])
    if INVENTORY_PATH.is_file()
    else set()
)

PUBLIC_DOCS = {
    "docs/UI_UX_SYSTEM_REDESIGN_2026-11-14.md",
    "docs/UI_UX_ACTION_LANGUAGE.md",
    "docs/VERIFICATION_TOOLS.md",
    "docs/examples/subscription_lifetime.py",
    "docs/examples/dot_outbox.py",
    "docs/archive/README.md",
    "docs/REVIEW_STORAGE.md",
    "docs/COLLABORATION_CENTER_REBUILD_DESIGN_2026-11-02.md",
    "docs/OPERATION_HISTORY_PRIVACY.md",
    "docs/CONCURRENCY_OPTIMIZATION.md",
    "docs/HUB_OUTPUT_STORAGE.md",
    "docs/QUEUE_CONTENTION_IMPLEMENTATION.md",
    "docs/COLLABORATION_CENTER.md",
    "docs/COLLABORATION_CENTER_OPERATIONS.md",
    "docs/MCP_EVENTS_MULTI_DOT.md",
    "docs/PROJECT_RUNTIMES.md",
    "docs/PROJECT_KNOWLEDGE.md",
    "docs/KNOWLEDGE_AUTO_REFRESH.md",
    "docs/UNIFIED_TOOLS.md",
    "docs/OWNER_TASK_CONTEXT.md",
    "docs/TEST_CLEANUP.md",
    "docs/COLLABORATION_FLUID_UX_2026-10-12.md",
    "docs/COLLABORATION_RECOVERY.md",
    "docs/COLLABORATION_WORKSPACE_UX_2026-10-11.md",
    "docs/DOT_BIDIRECTIONAL_CHAT.md",
    "docs/DOT_SEAMLESS_CONVERSATION.md",
    "docs/DOT_RELAY_EXPERIENCE.md",
    "docs/TELEGRAM_ROOM_SYNC.md",
    "docs/WEIXIN_QR_LOGIN.md",
    "docs/WEIXIN_OWNER_TASKS.md",
    "docs/CONNECTION_ACCEPTANCE.md",
    "docs/CONCURRENCY_ACCEPTANCE.md",
    "docs/EXECUTION_CAPABILITIES.md",
    "docs/GATEWAY_CONCURRENCY.md",
    "docs/OPERATION_EVENTS.md",
    "docs/HORIZONTAL_SCALING.md",
    "docs/PERFORMANCE_BENCHMARKS.md",
    "docs/README.md",
    "docs/DEPENDENCIES.md",
    "docs/SETTINGS_CENTER.md",
    "docs/ADAPTIVE_SCHEDULER.md",
    "docs/mcp-token-usage.md",
    "docs/hub-file-import-settings.md",
    "docs/COLLABORATION.md",
    "docs/COLLABORATION_CHATROOM.md",
    "docs/DELEGATION_CONSUMER_RECOVERY.md",
    "docs/DOT_COLLABORATION.md",
    "docs/DOT_COLLABORATION_VERIFICATION_20261010.md",
    "docs/designs/COLLABORATION_V0_2.md",
    "docs/MCP_GATEWAY.md",
    "docs/MULTIUSER_OIDC.md",
    "docs/DYNAMIC_ROLES.md",
    "docs/ACCESS_PROFILES.md",
    "docs/archive/UPSTREAM_INTEGRATION.md",
    "docs/FILE_IMPORT.md",
    "docs/FILE_IMPORT_INGRESS.md",
    "docs/CORE_TOOLS.md",
    "docs/AGENT_INSTALL.md",
    "docs/AGENT_LIFECYCLE.md",
    "docs/AGENT_PATHS_AND_SMB.md",
    "docs/ARCHITECTURE.md",
    "docs/CHATGPT.md",
    "docs/OAUTH_LIFETIME.md",
    "docs/CALL_LOG.md",
    "docs/CLAUDE_CLI.md",
    "docs/CLI-GLOBAL-FLOW-20260918.md",
    "docs/CLI_SESSIONS.md",
    "docs/CODEPIER-MIGRATION.md",
    "docs/COMPUTER_USE.md",
    "docs/DEVELOPMENT.md",
    "docs/DEVTOOLS-FLOW-20260918.md",
    "docs/FAQ.md",
    "docs/INTEGRATIONS-20260917.md",
    "docs/LONG_OPERATIONS.md",
    "docs/MCP_RELIABILITY.md",
    "docs/MCP-WORKSPACE-DASHBOARD-20260917.md",
    "docs/PANEL_UPDATE.md",
    "docs/RELEASING.md",
    "docs/SECURITY.md",
    "docs/START-HERE.md",
    "docs/VPS.md",
    "docs/WEB_SSH_OPERATIONS.md",
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def include(relative, *, public=False):
    if relative.is_absolute() or ".." in relative.parts:
        return False
    if relative.suffix.lower() == ".jsonl":
        return (
            relative.parts[:3] == ("tests", "fixtures", "native")
            and relative.parts[3:-1]
            in {
                ("claude", "v1", "stream_and_block_repair"),
                ("codex", "v1", "approval_and_next_turn_settings"),
                ("pi", "v1", "basic_turn"),
            }
            and relative.name
            in {
                "events.expected.jsonl",
                "wire.in.jsonl",
                "wire.out.expected.jsonl",
            }
        )
    if relative.as_posix() in RETIRED_WEB_ASSETS:
        return False
    if public and (
        relative.name == "LOCAL_RELEASE.json"
        or relative.parts[:1] == ("docs",)
        and relative.as_posix() not in PUBLIC_DOCS
    ):
        return False
    if relative.as_posix() == "web/browser-extension.zip":
        return True
    parts = relative.parts
    if any(part in EXCLUDED_NAMES or part.startswith("._") for part in parts):
        return False
    name = relative.name.lower()
    if name in PRIVATE_NAMES or any(
        fnmatch.fnmatchcase(name, pattern)
        for pattern in (
            "token*.txt",
            "pairing*.json",
            "*.sqlite3*",
            "*.sqlite-*",
            "*.db-*",
            "*.key",
            "*.pem",
        )
    ):
        return False
    if name.startswith(".env") and name != ".env.example":
        return False
    # Never include installed font files, any credential key, or runtime stores.
    if relative.suffix.lower() in {
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".ttc",
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".sqlite",
        ".sqlite3",
        ".db",
        ".log",
        ".zip",
        ".pyc",
    }:
        return False
    if len(parts) == 1:
        return relative.name in ROOT_FILES
    if parts[0] not in DIRECTORIES:
        return False
    if parts[0] == "requirements":
        return len(parts) == 2 and relative.name in DEPENDENCY_INPUTS
    if parts[:2] == ("docs", "evidence"):
        # Only reviewed, credential-free closeout evidence is distributable.
        # Never recursively include logs, descriptors, profiles or backup archives.
        if len(parts) >= 4 and parts[2] == "codepier-rename-20260918":
            return (
                len(parts) == 4
                and relative.name
                in {
                    "ACCEPTANCE.md",
                    "verification.json",
                    "name-audit.json",
                    "delivery.json",
                    "macos-services.json",
                    "docker-migration.json",
                }
                or len(parts) == 5
                and parts[3] == "screenshots"
                and relative.suffix == ".png"
            )
        if len(parts) >= 4 and parts[2] == "devtools-flow-20260918":
            return (
                len(parts) == 4
                and relative.name
                in {"ACCEPTANCE.md", "verification.json", "controls-coverage.md", "delivery.json"}
                or len(parts) == 5
                and parts[3] == "screenshots"
                and relative.name
                in {
                    "overview-1440-light.png",
                    "overview-320-dark.png",
                    "validation-1440-light.png",
                    "navigation-390-light.png",
                    "setup-390-light.png",
                }
            )
        if len(parts) >= 4 and parts[2] == "cli-global-flow-20260918":
            return (
                len(parts) == 4
                and relative.name
                in {
                    "ACCEPTANCE.md",
                    "verification.json",
                    "controls-coverage.md",
                    "source-delivery.json",
                }
                or len(parts) == 5
                and parts[3] == "screenshots"
                and relative.name
                in {
                    "conversation-light-1440.png",
                    "conversation-dark-390.png",
                    "history-dark-390.png",
                    "project-light-1440.png",
                    "project-dark-390.png",
                    "manifest.json",
                }
            )
        if len(parts) >= 4 and parts[2] == "workspace-dashboard-20260917":
            return (
                len(parts) == 4
                and relative.name
                in {"ACCEPTANCE.md", "verification-summary.json", "source-comparison.json"}
                or len(parts) == 5
                and parts[3] == "screenshots"
                and relative.name
                in {
                    "dashboard-1100-light.png",
                    "dashboard-390-dark.png",
                    "apps-review-1100.png",
                    "apps-review-390.png",
                }
            )
        if len(parts) == 4 and parts[2] == "integration-closeout-20260917":
            return relative.name in INTEGRATION_EVIDENCE_FILES
        return (
            len(parts) >= 4
            and parts[2] == "native-cli-20260914"
            and (
                relative.name in EVIDENCE_FILES
                or len(parts) == 5
                and parts[3] == "official-sdk-final"
                and relative.suffix == ".json"
            )
        )
    return relative.suffix.lower() in EXTENSIONS or relative.name in {
        "LICENSE",
        "Dockerfile",
        "Caddyfile",
    }


def build(destination, *, public=False, panel_update=False):
    if panel_update and not public:
        raise ValueError("Panel update bundles require the public profile")
    destination = destination.resolve()
    if (
        ROOT not in destination.parents
        or destination.suffix.lower() != ".zip"
        or destination.relative_to(ROOT).parts[0] not in {"dist", ".work"}
    ):
        raise ValueError(
            "Bundle destination must be a ZIP inside dist/ or .work/, never a runtime source asset"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    files, skipped, total = [], [], 0
    for root, dirs, names in os.walk(ROOT, followlinks=False):
        current = Path(root)
        kept = []
        for name in sorted(dirs):
            if name in EXCLUDED_NAMES or name.startswith(".venv"):
                continue
            if current == ROOT and name not in DIRECTORIES:
                continue
            relative_directory = (current / name).relative_to(ROOT).as_posix()
            if (
                public
                and relative_directory.startswith("docs/")
                and not any(
                    document.startswith(relative_directory + "/") for document in PUBLIC_DOCS
                )
            ):
                continue
            if (current / name).is_symlink():
                raise RuntimeError("Selected source directory is a symlink: " + relative_directory)
            kept.append(name)
        dirs[:] = kept
        for name in sorted(names):
            source = current / name
            relative = source.relative_to(ROOT)
            if not include(relative, public=public) or (
                panel_update and relative.as_posix() in PANEL_UPDATE_EXCLUDES
            ):
                continue
            before = source.lstat()
            if not stat.S_ISREG(before.st_mode) or source.is_symlink():
                raise RuntimeError("Selected source is not a regular file: " + relative.as_posix())
            if before.st_size > 8 * 1024 * 1024:
                raise RuntimeError("Selected source exceeds 8 MiB: " + relative.as_posix())
            if public and relative.as_posix() not in REQUIRED_FILES:
                raise RuntimeError(
                    "Public source inventory is outdated; run scripts/update_source_inventory.py: "
                    + relative.as_posix()
                )
            with source.open("rb") as stream:
                pinned = os.fstat(stream.fileno())
                if (before.st_dev, before.st_ino) != (pinned.st_dev, pinned.st_ino):
                    raise RuntimeError("Selected source was replaced: " + relative.as_posix())
                raw = stream.read(8 * 1024 * 1024 + 1)
                after = os.fstat(stream.fileno())
            if (before.st_mtime_ns, before.st_size, before.st_ino) != (
                after.st_mtime_ns,
                after.st_size,
                after.st_ino,
            ):
                raise RuntimeError("Source changed during packaging: " + relative.as_posix())
            total += len(raw)
            if total > 128 * 1024 * 1024:
                raise RuntimeError("Source bundle exceeds 128 MiB uncompressed")
            files.append((relative.as_posix(), raw, before.st_mode & 0o777))
    required = REQUIRED_FILES - ({"LOCAL_RELEASE.json"} if public else set())
    if panel_update:
        required -= PANEL_UPDATE_EXCLUDES
    missing = required - {name for name, _, _ in files}
    if missing:
        raise RuntimeError("Bundle is missing runtime files: " + ", ".join(sorted(missing)))
    inventory = {
        name: {"sha256": digest(raw), "bytes": len(raw), "mode": oct(mode)}
        for name, raw, mode in files
    }
    manifest = "".join(
        item["sha256"] + "  " + name + "\n" for name, item in sorted(inventory.items())
    ).encode()
    fd, temporary = tempfile.mkstemp(
        prefix=".codepier-source-", suffix=".zip", dir=destination.parent
    )
    os.close(fd)
    try:
        with zipfile.ZipFile(
            temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=7
        ) as archive:
            for name, raw, mode in files:
                info = zipfile.ZipInfo(name, date_time=(2026, 9, 14, 0, 0, 0))
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | mode) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, raw)
            info = zipfile.ZipInfo("MANIFEST.sha256", date_time=(2026, 9, 14, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, manifest)
        with zipfile.ZipFile(temporary) as archive:
            for name, item in inventory.items():
                checksum = hashlib.sha256()
                with archive.open(name) as stream:
                    # Reading to EOF checks the member CRC in ZipExtFile.
                    for chunk in iter(lambda: stream.read(128 * 1024), b""):
                        checksum.update(chunk)
                if checksum.hexdigest() != item["sha256"]:
                    raise RuntimeError("ZIP content SHA mismatch: " + name)
            if archive.read("MANIFEST.sha256") != manifest:
                raise RuntimeError("ZIP manifest mismatch")
        archive_checksum = hashlib.sha256()
        with open(temporary, "rb") as stream:
            for chunk in iter(lambda: stream.read(128 * 1024), b""):
                archive_checksum.update(chunk)
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)
    result = {
        "path": str(destination.relative_to(ROOT)),
        "bytes": destination.stat().st_size,
        "sha256": archive_checksum.hexdigest(),
        "files": len(files) + 1,
        "source_bytes": total,
        "verified": True,
        "source_only": True,
        "public_profile": public,
        "panel_update_profile": panel_update,
        "excluded": "credentials, runtime DBs/state, environments, caches, old operation logs, font files, previous archives",
        "skipped_selected_files": skipped,
        "inventory": inventory,
    }
    metadata = destination.with_suffix(".manifest.json")
    metadata.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {key: value for key, value in result.items() if key != "inventory"}


def source_version():
    import ast

    tree = ast.parse((ROOT / "shared/util.py").read_text(encoding="utf-8"))
    values = [
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets)
    ]
    if (
        len(values) != 1
        or not isinstance(values[0], str)
        or not re.fullmatch(r"\d+\.\d+\.\d+", values[0])
    ):
        raise ValueError("Invalid source VERSION")
    return values[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--panel-update",
        action="store_true",
        help="Build the update archive compatible with installed 1.13 updaters; requires --public",
    )
    parser.add_argument(
        "--public",
        action="store_true",
        help="Omit local release records and historical evidence; use this profile for GitHub",
    )
    args = parser.parse_args()
    if args.panel_update and not args.public:
        parser.error("--panel-update requires --public")
    suffix = "-source.zip" if args.panel_update else "-source-full.zip"
    destination = args.output or ROOT / "dist" / ("codepier-" + source_version() + suffix)
    print(
        json.dumps(
            build(destination, public=args.public, panel_update=args.panel_update),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
