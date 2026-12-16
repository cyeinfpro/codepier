"""Exhaustiveness and failure semantics are executable contracts, not source greps."""
from __future__ import annotations
import copy
from pathlib import Path
import pytest
from scripts.regression_plan import available_workers, classify_events, fingerprint, merge_summaries, plan_jobs, pytest_command

NODES = ['tests/test_a.py::test_one', 'tests/test_a.py::test_matrix[light]',
         'tests/test_a.py::test_matrix[dark]', 'tests/test_b.py::test_two']
MARKERS = {node: ['isolated_case'] for node in NODES if 'matrix' in node}


def summaries(count=3):
    result = []
    for index in range(count):
        jobs = plan_jobs(NODES, MARKERS, shard_index=index, shard_count=count)
        result.append({'shard': {'index': index, 'count': count}, 'full_collection': NODES,
                       'collection_sha256': fingerprint(NODES), 'source_inventory_sha256': 'source-fixture',
                       'verified': True, 'outcomes': {n: 'passed' for job in jobs for n in job['nodeids']}})
    return result


@pytest.mark.parametrize('count', [1, 2, 3, 4])
def test_shards_partition_every_case_exactly_once(count):
    jobs = [job for index in range(count) for job in plan_jobs(NODES, MARKERS, shard_index=index, shard_count=count)]
    actual = [node for job in jobs for node in job['nodeids']]
    assert sorted(actual) == sorted(NODES)
    assert len(actual) == len(set(actual))
    assert len({job['name'] for job in jobs}) == len(jobs)
    leftover = next(job for job in jobs if job['nodeids'] == [NODES[0]])
    assert leftover['selectors'] == [NODES[0]]  # Must not rerun both isolated matrix cases.
    assert merge_summaries(summaries(count))['collected'] == len(NODES)


@pytest.mark.parametrize('problem', ['missing_shard', 'duplicate_shard', 'source', 'collection', 'unverified', 'skipped', 'missing_case', 'duplicate_case', 'unexpected', 'phases', 'process', 'stale'])
def test_merge_rejects_incomplete_or_misleading_evidence(problem):
    reports = copy.deepcopy(summaries())
    first, last = reports[0], reports[-1]
    if problem == 'missing_shard': reports.pop()
    elif problem == 'duplicate_shard': last['shard']['index'] = 0
    elif problem == 'source': last['source_inventory_sha256'] = 'other-source'
    elif problem == 'collection': last['collection_sha256'] = 'bad'
    elif problem == 'unverified': last['verified'] = False
    elif problem == 'skipped': last['outcomes'][next(iter(last['outcomes']))] = 'skipped'
    elif problem == 'missing_case': first['outcomes'].pop(next(iter(first['outcomes'])))
    elif problem == 'duplicate_case': last['outcomes'].update(first['outcomes'])
    elif problem == 'unexpected': last['unexpected_tests'] = ['tests/extra.py::case']
    elif problem == 'phases': last['duplicate_phases'] = ['tests/test_a.py::test_one']
    elif problem == 'process': last['module_failures'] = [{'exit_code': 1}]
    elif problem == 'stale': last['source_changed_during_run'] = ['hub/store.py']
    with pytest.raises(ValueError): merge_summaries(reports)


@pytest.mark.parametrize('count,index', [(0, 0), (65, 0), (1, -1), (2, 2)])
def test_invalid_shard_selection_is_not_silently_empty(count, index):
    with pytest.raises(ValueError): plan_jobs(NODES, shard_index=index, shard_count=count)


def test_bad_collection_and_duplicate_cases_are_rejected():
    with pytest.raises(ValueError): plan_jobs(NODES + [NODES[0]])
    with pytest.raises(ValueError): plan_jobs(['tests/../outside.py::case'])
    assert available_workers() >= 1


def test_serial_regression_marker_marks_only_its_job_exclusive():
    markers = {NODES[3]: ['serial_regression']}
    jobs = plan_jobs(NODES, markers)
    flagged = {node: job['exclusive'] for job in jobs for node in job['nodeids']}
    assert flagged[NODES[3]] is True
    assert all(flagged[node] is False for node in NODES[:3])


def test_computer_timeout_collection_runs_in_exclusive_job():
    from types import SimpleNamespace
    from tests.conftest import pytest_collection_modifyitems

    module = 'tests/test_computer_timeout_diagnostics.py'
    node = module + '::test_human_wait_does_not_consume_native_timeout[0.35]'
    marker_names = []
    item = SimpleNamespace(path=Path(__file__).with_name(Path(module).name), fixturenames=[],
                           add_marker=lambda marker: marker_names.append(marker.name))
    config = SimpleNamespace(getoption=lambda option: False)
    pytest_collection_modifyitems(config, [item])

    jobs = plan_jobs([node], {node: marker_names})
    assert 'serial_regression' in marker_names
    assert len(jobs) == 1
    assert jobs[0]['exclusive'] is True and jobs[0]['limited'] is False
    assert jobs[0]['nodeids'] == [node]


def test_browser_and_integration_markers_use_limited_pool_without_exclusive_mode():
    markers = {NODES[0]: ['browser'], NODES[3]: ['integration']}
    jobs = plan_jobs(NODES, markers)
    by_node = {node: job for job in jobs for node in job['nodeids']}
    assert by_node[NODES[0]]['limited'] and not by_node[NODES[0]]['exclusive']
    assert by_node[NODES[3]]['limited'] and not by_node[NODES[3]]['exclusive']


def test_each_job_owns_tmp_cache_xml_and_optional_coverage():
    directory = Path('isolated evidence') / 'case'
    command = pytest_command(['python', '-m', 'pytest'], directory, [NODES[0]], coverage=True)
    assert '--basetemp=' + str(directory / 'tmp') in command
    assert '--junitxml=' + str(directory / 'results.xml') in command
    assert 'cache_dir=' + str(directory / 'cache') in command
    assert '--cov=hub' in command and command[-1] == NODES[0]


@pytest.mark.parametrize('mode,expected', [('passed','passed'),('teardown_failed','failed'),('setup_skipped','skipped'),('xfail','skipped'),('missing','missing')])
def test_no_teardown_skip_or_missing_phase_can_make_a_green_receipt(mode, expected):
    events = [{'when': phase, 'outcome': 'passed'} for phase in ('setup', 'call', 'teardown')]
    if mode == 'teardown_failed': events[-1]['outcome'] = 'failed'
    elif mode == 'setup_skipped': events = [{'when': 'setup', 'outcome': 'skipped'}]
    elif mode == 'xfail': events[1]['xfail'] = True
    elif mode == 'missing': events.pop()
    outcome, duplicates = classify_events([NODES[0]], {NODES[0]: events})
    assert outcome[NODES[0]] == expected and not duplicates
    _, duplicates = classify_events([NODES[0]], {NODES[0]: events + [events[0]]})
    assert duplicates == [NODES[0]]


def test_unit_batches_preserve_shard_ownership_and_exclude_mixed_and_isolated_cases():
    from scripts.regression_plan import batch_jobs
    nodes = [f"tests/test_pure_{i:02d}.py::test_case" for i in range(38)] + NODES
    markers = {**MARKERS, nodes[0]: ["browser", "sync_browser_reuse"], nodes[1]: ["slow"]}
    original = plan_jobs(nodes, markers)
    batched = batch_jobs(original, markers)
    assert sorted(n for job in batched for n in job["nodeids"]) == sorted(nodes)
    assert len({job["name"] for job in batched}) == len(batched)
    assert max(len(job["selectors"]) for job in batched) == 16
    assert next(job for job in batched if nodes[0] in job["nodeids"])["browser_reuse"]
    for node in [nodes[0], nodes[1], *MARKERS]:
        assert next(job for job in batched if node in job["nodeids"])["nodeids"] == [node]


def test_large_collection_has_linear_node_parsing_budget():
    class CountedNode(str):
        splits = 0

        def split(self, *args, **kwargs):
            type(self).splits += 1
            return super().split(*args, **kwargs)

    nodes = [CountedNode(f'tests/test_module_{module:04d}.py::test_case_{case}')
             for module in range(1000) for case in range(10)]
    jobs = plan_jobs(nodes)
    assert len(jobs) == 1000
    assert sum(len(job['nodeids']) for job in jobs) == len(nodes)
    assert all(job['selectors'] == [job['module']] for job in jobs)
    assert CountedNode.splits <= 3 * len(nodes)


# Independent of the planner's allowlist: a missing real case must break this fixture.
RESOURCE_CASES = (
    'tests/test_hub_adaptive_admission_stack.py::test_real_128_waiting_burst_other_project_cancel_restart_and_exact_drain',
    'tests/test_ssh_terminal_parallel.py::test_sixteen_real_sessions_keep_slow_consumer_isolated',
)


def resource_collection():
    from scripts.regression_plan import LONG_NODEIDS
    nodes = NODES + list(RESOURCE_CASES) + sorted(LONG_NODEIDS)
    markers = MARKERS | {node: ['resource_regression', 'serial_regression', 'integration']
                         for node in RESOURCE_CASES}
    return nodes, markers


def resource_reports():
    from scripts.regression_plan import RELEASE_SHARDS, RESOURCE_LAYOUT, batch_jobs
    nodes, markers = resource_collection()
    result = []
    for index in range(RELEASE_SHARDS):
        jobs = plan_jobs(nodes, markers, shard_index=index, shard_count=RELEASE_SHARDS, resource_shard=True)
        jobs = batch_jobs(jobs, markers)
        result.append({'layout': RESOURCE_LAYOUT, 'shard': {'index': index, 'count': RELEASE_SHARDS},
                       'full_collection': nodes, 'collection_sha256': fingerprint(nodes),
                       'source_inventory_sha256': 'source-fixture', 'verified': True,
                       'outcomes': {node: 'passed' for job in jobs for node in job['nodeids']}})
    return result


def test_resource_shard_is_exactly_once_and_has_no_preceding_jobs():
    from scripts.regression_plan import LONG_NODEIDS, RESOURCE_NODEIDS
    reports = resource_reports()
    assert RESOURCE_NODEIDS == set(RESOURCE_CASES)
    assert sorted(node for report in reports[:4] for node in report['outcomes']) == sorted(NODES)
    assert set(reports[4]['outcomes']) == RESOURCE_NODEIDS
    assert all(not set(report['outcomes']) & RESOURCE_NODEIDS for report in reports[:4])
    assert set(reports[5]['outcomes']) == LONG_NODEIDS
    assert merge_summaries(reports)['collected'] == len(NODES) + len(RESOURCE_NODEIDS) + len(LONG_NODEIDS)


@pytest.mark.parametrize('serial_marker', [True, False])
def test_release_resource_processes_are_separate_and_exclusive(serial_marker):
    from scripts.regression_plan import RELEASE_SHARDS, batch_jobs
    nodes, markers = resource_collection()
    if not serial_marker:
        for resource in RESOURCE_CASES:
            markers[resource].remove('serial_regression')
    jobs = batch_jobs(plan_jobs(nodes, markers, shard_index=4, shard_count=RELEASE_SHARDS,
                                resource_shard=True), markers)
    assert [job['nodeids'] for job in jobs] == [[node] for node in RESOURCE_CASES]
    assert len({job['name'] for job in jobs}) == len(RESOURCE_CASES)
    for job in jobs:
        assert job['exclusive'] and not job['limited']
        assert job['selectors'] == [job['nodeids'][0].split('::')[0]]


@pytest.mark.parametrize('resource', RESOURCE_CASES, ids=['hub-128', 'terminal-16'])
@pytest.mark.parametrize('problem', ['missing_marker', 'missing_test', 'extra_in_module'])
def test_resource_layout_rejects_silent_collection_drift(problem, resource):
    from scripts.regression_plan import RELEASE_SHARDS
    nodes, markers = resource_collection()
    if problem == 'missing_marker':
        markers[resource].remove('resource_regression')
    elif problem == 'missing_test':
        nodes.remove(resource)
    else:
        nodes.append(resource.split('::')[0] + '::test_unregistered')
    with pytest.raises(ValueError, match='Resource test'):
        plan_jobs(nodes, markers, shard_count=RELEASE_SHARDS, resource_shard=True)


@pytest.mark.parametrize('problem', ['extra_marked', 'wrong_count'])
def test_resource_layout_rejects_unknown_workload_or_shard_count(problem):
    from scripts.regression_plan import RELEASE_SHARDS
    nodes, markers = resource_collection()
    count = RELEASE_SHARDS
    if problem == 'extra_marked':
        markers[NODES[0]] = ['resource_regression']
    else:
        count = 4
    with pytest.raises(ValueError):
        plan_jobs(nodes, markers, shard_count=count, resource_shard=True)


@pytest.mark.parametrize('node', RESOURCE_CASES, ids=['hub-128', 'terminal-16'])
@pytest.mark.parametrize('problem', ['missing_case', 'duplicate_case', 'misplaced_resource',
                                     'skipped_case', 'missing_from_collection'])
def test_resource_merge_requires_each_passing_case_in_its_own_shard(problem, node):
    reports = resource_reports()
    if problem == 'missing_case':
        reports[4]['outcomes'].pop(node)
    elif problem == 'duplicate_case':
        reports[0]['outcomes'][node] = 'passed'
    elif problem == 'misplaced_resource':
        reports[0]['outcomes'][node] = reports[4]['outcomes'].pop(node)
    elif problem == 'skipped_case':
        reports[4]['outcomes'][node] = 'skipped'
    else:
        reports[4]['outcomes'].pop(node)
        for report in reports:
            report['full_collection'] = [case for case in report['full_collection'] if case != node]
            report['collection_sha256'] = fingerprint(report['full_collection'])
    with pytest.raises(ValueError):
        merge_summaries(reports)


@pytest.mark.parametrize('problem', ['missing_shard', 'duplicate_shard', 'empty_resource', 'layout_mixed',
                                     'different_source', 'failed_resource'])
def test_resource_merge_rejects_incomplete_or_misplaced_evidence(problem):
    reports = resource_reports()
    if problem == 'missing_shard':
        reports.pop()
    elif problem == 'duplicate_shard':
        reports[4]['shard']['index'] = 0
    elif problem == 'empty_resource':
        reports[4]['outcomes'].clear()
    elif problem == 'layout_mixed':
        reports[4]['layout'] = 'ordinary'
    elif problem == 'different_source':
        reports[4]['source_inventory_sha256'] = 'another-source'
    else:
        reports[4]['verified'] = False
    with pytest.raises(ValueError):
        merge_summaries(reports)

@pytest.mark.parametrize('problem', ['missing_long', 'extra_in_module', 'wrong_count'])
def test_long_layout_rejects_missing_or_unregistered_tests(problem):
    from scripts.regression_plan import LONG_NODEIDS, RELEASE_SHARDS, RESOURCE_NODEIDS
    nodes = NODES + sorted(RESOURCE_NODEIDS) + sorted(LONG_NODEIDS)
    markers = MARKERS | {node: ['resource_regression'] for node in RESOURCE_NODEIDS}
    count = RELEASE_SHARDS
    if problem == 'missing_long':
        nodes.remove(sorted(LONG_NODEIDS)[0])
    elif problem == 'extra_in_module':
        nodes.append('tests/test_dot_bounded_execution_process.py::test_unregistered')
    else:
        count = 5
    with pytest.raises(ValueError):
        plan_jobs(nodes, markers, shard_count=count, resource_shard=True)


@pytest.mark.parametrize('problem', ['missing', 'duplicate', 'misplaced', 'failed', 'skipped', 'old_layout'])
def test_long_merge_never_omits_or_falsely_promotes_long_tests(problem):
    from scripts.regression_plan import LONG_NODEIDS
    reports = resource_reports()
    node = sorted(LONG_NODEIDS)[0]
    if problem == 'missing':
        reports[5]['outcomes'].pop(node)
    elif problem == 'duplicate':
        reports[0]['outcomes'][node] = 'passed'
    elif problem == 'misplaced':
        reports[0]['outcomes'][node] = reports[5]['outcomes'].pop(node)
    elif problem == 'failed':
        reports[5]['verified'] = False
    elif problem == 'skipped':
        reports[5]['outcomes'][node] = 'skipped'
    else:
        reports[5]['layout'] = 'four-plus-resource-v1'
    with pytest.raises(ValueError):
        merge_summaries(reports)
