"""Deterministic, exhaustive pytest grouping and evidence aggregation.

A shard is not a full-suite verification. Only a merge with every shard,
identical source/collection fingerprints, and exactly-once passing outcomes is.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path


def fingerprint(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def available_workers() -> int:
    return max(1, (getattr(os, "process_cpu_count", os.cpu_count)() or 1))


RESOURCE_LAYOUT = "four-plus-resource-and-long-v1"
RELEASE_SHARDS = 6
LONG_NODEIDS = frozenset(
    {
        "tests/test_dot_bounded_execution_process.py::test_real_silent_process_keeps_budget_and_replays_only_receipt",
        "tests/test_dot_bounded_execution_process.py::test_real_process_explicit_cancel_does_not_reexecute",
        "tests/test_dot_bounded_execution_process.py::test_ten_and_thirty_minute_silent_commands",
    }
)
RESOURCE_NODEIDS = frozenset(
    {
        "tests/test_hub_adaptive_admission_stack.py::test_real_128_waiting_burst_other_project_cancel_restart_and_exact_drain",
        "tests/test_ssh_terminal_parallel.py::test_sixteen_real_sessions_keep_slow_consumer_isolated",
    }
)


def plan_jobs(nodeids, markers=None, *, shard_index=0, shard_count=1, resource_shard=False):
    """Keep module fixtures together, except explicitly independent matrix cases."""
    if not 1 <= shard_count <= 64 or not 0 <= shard_index < shard_count:
        raise ValueError("Require 1 <= shard_count <= 64 and 0 <= shard_index < shard_count")
    if len(set(nodeids)) != len(nodeids):
        raise ValueError("Collection contains duplicate node IDs")
    markers = markers or {}
    if resource_shard:
        if shard_count != RELEASE_SHARDS:
            raise ValueError(
                "Release layout requires four ordinary, one resource and one long wall-clock shard"
            )
        marked = {node for node in nodeids if "resource_regression" in markers.get(node, [])}
        if marked != RESOURCE_NODEIDS or not RESOURCE_NODEIDS <= set(nodeids):
            raise ValueError(
                "Resource test collection/markers differ from the explicit release contract"
            )
        if not LONG_NODEIDS <= set(nodeids):
            raise ValueError("Long wall-clock tests are absent from the release collection")
    grouped: dict[str, list[str]] = {}
    by_module: dict[str, list[str]] = {}
    for nodeid in nodeids:
        module = nodeid.split("::", 1)[0]
        if not module.startswith("tests/") or ".." in Path(module).parts:
            raise ValueError("Unexpected test path")
        by_module.setdefault(module, []).append(nodeid)
        key = nodeid if "isolated_case" in markers.get(nodeid, []) else module
        grouped.setdefault(key, []).append(nodeid)
    jobs = []
    ordinary_ordinal = 0
    for ordinal, (key, selected) in enumerate(sorted(grouped.items())):
        if resource_shard:
            resource = bool(set(selected) & RESOURCE_NODEIDS)
            if resource and not set(selected) <= RESOURCE_NODEIDS:
                raise ValueError("Resource tests must own their complete isolated job")
            long_running = bool(set(selected) & LONG_NODEIDS)
            if long_running and not set(selected) <= LONG_NODEIDS:
                raise ValueError("Long wall-clock tests must own their complete isolated job")
            assigned = 4 if resource else 5 if long_running else ordinary_ordinal % 4
            if not resource and not long_running:
                ordinary_ordinal += 1
        else:
            assigned = ordinal % shard_count
        if assigned != shard_index:
            continue
        module = selected[0].split("::", 1)[0]
        name = Path(module).with_suffix("").as_posix().removeprefix("tests/").replace("/", "__")
        if key != module:
            name += "--" + fingerprint(key)[:16]
        # A module containing isolated cases must select the remaining node IDs,
        # not run the complete module again and duplicate those cases.
        full_module = by_module[module]
        selectors = [module] if selected == full_module else selected
        marker_names = {marker for nodeid in selected for marker in markers.get(nodeid, [])}
        # A dedicated runner is still shared by multiple resource processes.
        # Never let them overlap in the integration pool, even if a test drops
        # its redundant serial marker.
        exclusive = "serial_regression" in marker_names or (
            resource_shard and "resource_regression" in marker_names
        )
        limited = not exclusive and bool(marker_names & {"browser", "integration"})
        jobs.append(
            {
                "name": name,
                "module": module,
                "nodeids": selected,
                "selectors": selectors,
                "exclusive": exclusive,
                "limited": limited,
            }
        )
    return jobs


def batch_jobs(jobs, markers, width=16):
    """Combine complete ordinary modules after shard assignment, retaining every node ID."""
    from itertools import batched

    ordinary = []
    planned = []
    for job in jobs:
        tags = [set(markers.get(node, ())) for node in job["nodeids"]]
        if (
            not job["limited"]
            and not job["exclusive"]
            and job["selectors"] == [job["module"]]
            and not any(tag & {"slow", "isolated_case", "resource_regression"} for tag in tags)
        ):
            ordinary.append(job)
        else:
            if tags and all("sync_browser_reuse" in tag for tag in tags):
                job = {**job, "browser_reuse": True}
            planned.append(job)
    for group in batched(ordinary, width):
        if len(group) == 1:
            planned.append(group[0])
            continue
        modules = [job["module"] for job in group]
        planned.append(
            {
                "name": "unit-batch-" + fingerprint(modules)[:16],
                "module": modules[0],
                "selectors": modules,
                "nodeids": [node for job in group for node in job["nodeids"]],
                "limited": False,
                "exclusive": False,
            }
        )
    return planned


def pytest_command(prefix, directory, selectors, *, coverage=False, scratch=None):
    directory = Path(directory)
    basetemp = Path(scratch) / "pytest" if scratch is not None else directory / "tmp"
    scratch = Path(scratch) if scratch is not None else directory
    command = [
        *prefix,
        "-v",
        "--tb=short",
        "-o",
        "cache_dir=" + str(scratch / "cache"),
        "--junitxml=" + str(directory / "results.xml"),
        "--basetemp=" + str(basetemp),
    ]
    if coverage:
        command += ["--cov=agent", "--cov=hub", "--cov=shared", "--cov=scripts", "--cov-report="]
    return command + list(selectors)


def classify_events(expected, records):
    outcomes, duplicate_phases = {}, []
    for nodeid in expected:
        events = records.get(nodeid, [])
        phases = Counter(event["when"] for event in events)
        if any(count != 1 for count in phases.values()):
            duplicate_phases.append(nodeid)
        if any(event["outcome"] == "failed" for event in events):
            state = "failed"
        elif any(event["outcome"] == "skipped" or event.get("xfail") for event in events):
            state = "skipped"
        elif all(
            any(event["when"] == phase and event["outcome"] == "passed" for event in events)
            for phase in ("setup", "call", "teardown")
        ):
            state = "passed"
        else:
            state = "missing"
        outcomes[nodeid] = state
    return outcomes, duplicate_phases


def merge_summaries(summaries):
    """Reject missing/duplicate shards, stale sources, omissions and extra tests."""
    if not summaries:
        raise ValueError("No shard reports supplied")
    first = summaries[0]
    count = first["shard"]["count"]
    if len(summaries) != count or {s["shard"]["index"] for s in summaries} != set(range(count)):
        raise ValueError("Missing or duplicate shard reports")
    layout = first.get("layout", "ordinary")
    if layout not in {"ordinary", RESOURCE_LAYOUT} or (
        layout == RESOURCE_LAYOUT and count != RELEASE_SHARDS
    ):
        raise ValueError("Unknown or incomplete regression layout")
    expected = first["full_collection"]
    if layout == RESOURCE_LAYOUT and not (RESOURCE_NODEIDS | LONG_NODEIDS) <= set(expected):
        raise ValueError("Required resource or long wall-clock tests are absent from collection")
    if len(expected) != len(set(expected)) or not expected:
        raise ValueError("Invalid full collection")
    outcomes: dict[str, str] = {}
    for summary in summaries:
        if (
            summary.get("layout", "ordinary") != layout
            or summary["shard"]["count"] != count
            or summary["full_collection"] != expected
            or summary["collection_sha256"] != fingerprint(expected)
            or summary["source_inventory_sha256"] != first["source_inventory_sha256"]
        ):
            raise ValueError("Shard source or collection fingerprints differ")
        if layout == RESOURCE_LAYOUT:
            for dedicated_index, required_nodes in ((4, RESOURCE_NODEIDS), (5, LONG_NODEIDS)):
                dedicated_outcomes = set(summary["outcomes"]) & required_nodes
                if (
                    summary["shard"]["index"] == dedicated_index
                    and set(summary["outcomes"]) != required_nodes
                ) or (summary["shard"]["index"] != dedicated_index and dedicated_outcomes):
                    raise ValueError("Dedicated tests must execute exactly once in their own shard")
        if not summary.get("verified") or summary.get("source_changed_during_run"):
            raise ValueError("A shard is failed, skipped, incomplete or stale")
        if (
            summary.get("unexpected_tests")
            or summary.get("duplicate_phases")
            or summary.get("module_failures")
        ):
            raise ValueError("A shard has unexpected execution evidence")
        if set(outcomes) & summary["outcomes"].keys():
            raise ValueError("A test was executed in more than one shard")
        outcomes.update(summary["outcomes"])
    if set(outcomes) != set(expected) or any(value != "passed" for value in outcomes.values()):
        raise ValueError("Merged test outcomes are missing, unexpected or not passing")
    return {
        "verified": True,
        "scope": "complete",
        "layout": layout,
        "shards": count,
        "collected": len(expected),
        "counts": {"passed": len(expected), "failed": 0, "skipped": 0, "missing": 0},
        "collection_sha256": fingerprint(expected),
        "source_inventory_sha256": first["source_inventory_sha256"],
    }
