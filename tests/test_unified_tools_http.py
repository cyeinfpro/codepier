"""End-to-end: the default catalog is query/act/get_profile and calls reach the same handlers."""
import json
import re

import pytest

from tests.test_audit_api import api  # noqa: F401  (fixture)
from tests.test_mcp_catalog_modes import call


def stable(value):
    """Drop live observation timestamps; everything else must match exactly."""
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k != 'observed_at'}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


def structured(response):
    body = response.json()
    assert 'result' in body, body
    return body['result']


@pytest.mark.parametrize('modern', [False, True])
def test_default_catalog_is_unified_and_small(api, modern):  # noqa: F811
    _, client, credential = api
    result = structured(call(client, credential, 'tools/list', modern=modern))
    names = [tool['name'] for tool in result['tools']]
    assert {'query', 'get_profile'} <= set(names) <= {'query', 'act', 'get_profile'}
    assert len(json.dumps(result['tools'], ensure_ascii=False)) <= 12_000
    legacy = structured(call(client, credential, 'tools/list', query='?profile=core', modern=modern))
    assert {'workspace', 'read', 'process', 'project_query'} <= {tool['name'] for tool in legacy['tools']}


@pytest.mark.parametrize('modern', [False, True])
def test_act_scope_metadata_follows_the_requesting_connection(api, modern):  # noqa: F811
    _, client, read_pat = api
    examples = [('write', 'edit'), ('execute', 'exec'), ('computer', 'gui')]
    for capability, action in examples:
        response = client.post('/api/grants', json={
            'label': 'catalog-' + capability, 'scopes': ['read', capability],
            'projects': ['project'],
        })
        assert response.status_code == 200, response.text
        token = response.json()['token']
        listed = structured(call(client, token, 'tools/list', modern=modern))['tools']
        act = next(item for item in listed if item['name'] == 'act')
        assert act['securitySchemes'] == act['_meta']['securitySchemes']
        choices = [entry['scopes'] for entry in act['securitySchemes']]
        assert ['read', capability] in choices
        assert all(set(choice) <= {'read', capability} for choice in choices)
        assert act['_meta']['codepier/actionScopes']['byAction'][action] == capability
        offered = act['inputSchema']['properties']['action']['enum']
        assert {name for _, name in examples if name in offered} == {action}
    # Listing as a privileged caller must not pollute subsequent read-only lists.
    listed = structured(call(client, read_pat, 'tools/list', modern=modern))['tools']
    limited = next((item for item in listed if item['name'] == 'act'), None)
    if limited:  # Collaboration may expose read-scoped, resource-guarded actions.
        assert limited['securitySchemes'] == [{'type': 'oauth2', 'scopes': ['read']}]
        assert not ({name for _, name in examples}
                    & set(limited['inputSchema']['properties']['action']['enum']))
    # Step-up on a stale catalog requests just the capability of the original call.
    for scope, raw in [
        ('execute', {'action': 'exec', 'command': 'pwd'}),
        ('computer', {'action': 'gui', 'view': 'app_open', 'args': {'app': 'Fixture App'}}),
    ]:
        result = structured(call(client, read_pat, 'tools/call', {'name': 'act', 'arguments': {
            'project': 'fixture', 'idempotency_key': 'scope-test-' + scope, **raw,
        }}, modern=modern))
        assert result['isError']
        challenge = result['_meta']['mcp/www_authenticate'][0]
        assert set(re.search(r'scope="([^"]+)"', challenge).group(1).split()) == {'read', scope}


@pytest.mark.parametrize('modern', [False, True])
def test_unified_call_matches_legacy_call(api, modern):  # noqa: F811
    _, client, credential = api
    unified = structured(call(client, credential, 'tools/call',
                              {'name': 'query', 'arguments': {'action': 'project', 'view': 'list'}},
                              query='?verbosity=full', modern=modern))
    legacy = structured(call(client, credential, 'tools/call',
                             {'name': 'workspace', 'arguments': {'operation': 'list'}}, modern=modern))
    assert not unified.get('isError'), unified
    assert stable(unified['structuredContent']) == stable(legacy['structuredContent'])
    who = structured(call(client, credential, 'tools/call',
                          {'name': 'query', 'arguments': {'action': 'whoami'}}, modern=modern))
    assert not who.get('isError'), who
    legacy_who = structured(call(client, credential, 'tools/call',
                                 {'name': 'get_access_context', 'arguments': {}}, modern=modern))
    assert who['structuredContent'].keys() == legacy_who['structuredContent'].keys()


def test_help_and_guards(api):  # noqa: F811
    _, client, credential = api
    catalog = structured(call(client, credential, 'tools/call',
                              {'name': 'query', 'arguments': {'action': 'help'}}))
    assert not catalog.get('isError'), catalog
    assert 'file' in catalog['structuredContent']['tools']['query']
    schema = structured(call(client, credential, 'tools/call',
                             {'name': 'query', 'arguments': {'action': 'help', 'args': {'action': 'job', 'view': 'wait'}}}))
    assert not schema.get('isError'), schema
    assert schema['structuredContent']['view'] == 'wait'
    assert schema['structuredContent']['required'] == ['ids']
    assert 'inputSchema' not in schema['structuredContent']
    blocked = structured(call(client, credential, 'tools/call', {'name': 'query', 'arguments': {
        'action': 'project', 'project': 'x', 'args': {'capture_baseline': True}}}))
    assert blocked['isError']
    assert json.loads(blocked['content'][0]['text'])['recovery']['execution_started'] is False
    assert blocked['structuredContent']['error_code'] == 'INVALID_ARGUMENTS'
    assert blocked['structuredContent']['next_call']['arguments']['action'] == 'help'
    blocked_v2 = structured(call(client, credential, 'tools/call', {'name': 'query', 'arguments': {
        'action': 'project', 'project': 'x', 'args': {'capture_baseline': True}}}, query='?view=2'))
    assert blocked_v2['structuredContent']['recovery']['execution_started'] is False
    wrong = structured(call(client, credential, 'tools/call', {'name': 'query', 'arguments': {'action': 'exec'}}))
    assert wrong['isError']
    assert json.loads(wrong['content'][0]['text'])['error']['code'] == 'UNKNOWN_OPERATION'


@pytest.mark.parametrize('modern', [False, True])
def test_native_attachment_catalog_and_source_check(api, modern):  # noqa: F811
    _, client, credential = api
    tools = structured(call(client, credential, 'tools/list', modern=modern))['tools']
    query = next(tool for tool in tools if tool['name'] == 'query')
    assert query['_meta']['openai/fileParams'] == ['file']
    assert {'download_url', 'file_id'} <= set(query['inputSchema']['properties']['file']['required'])
    file = {'file_id': 'synthetic-id', 'download_url': 'https://files.oaiusercontent.com/fixture'}
    unified = structured(call(client, credential, 'tools/call', {'name': 'query', 'arguments': {
        'action': 'source_check', 'project': 'fixture', 'file': file,
        'args': {'idempotency_key': 'synthetic-source-check'}}}, modern=modern))
    legacy = structured(call(client, credential, 'tools/call', {'name': 'write', 'arguments': {
        'operation': 'source_check', 'project': 'fixture', 'file': file,
        'idempotency_key': 'synthetic-source-check'}}, modern=modern))
    assert not unified.get('isError'), unified
    assert stable(unified['structuredContent']) == stable(legacy['structuredContent'])
    blocked = structured(call(client, credential, 'tools/call', {'name': 'act', 'arguments': {
        'action': 'import', 'project': 'fixture', 'file': file, 'idempotency_key': 'synthetic-import',
        'path': 'fixture.txt', 'expected_sha256': 'a' * 64}}, modern=modern))
    assert blocked['isError']
    assert json.loads(blocked['content'][0]['text'])['error']['code'] == 'INSUFFICIENT_SCOPE'
    challenge = blocked['_meta']['mcp/www_authenticate'][0]
    assert set(re.search(r'scope="([^"]+)"', challenge).group(1).split()) == {'read', 'write'}


@pytest.mark.parametrize('modern', [False, True])
def test_open_capability_help_round_trip(api, monkeypatch, modern):  # noqa: F811
    from hub.runtime import Runtime
    from shared.runtime_results import capability_index
    original = Runtime.invoke

    async def synthetic_open(self, name, args, principal):
        if name == 'workspace' and args.get('operation') == 'open':
            return {'capability_index': capability_index(args['project'])}
        return await original(self, name, args, principal)

    # Only the absent Agent's project-open response is synthetic. HTTP rendering,
    # discovery filtering, help translation, schema lookup and authorization are real.
    monkeypatch.setattr(Runtime, 'invoke', synthetic_open)
    _, client, credential = api
    opened = structured(call(client, credential, 'tools/call', {'name': 'query', 'arguments': {
        'action': 'project', 'project': 'fixture'}}, modern=modern))
    assert not opened.get('isError'), opened
    index = opened['structuredContent']['capability_index']
    assert 'search' in index
    for hint in index.values():
        helped = structured(call(client, credential, 'tools/call', hint, modern=modern))
        assert not helped.get('isError'), (hint, helped)
        assert helped['structuredContent']['action'] in {'search', 'changes', 'tasks', 'artifacts', 'validate'}


@pytest.mark.parametrize('modern', [False, True])
def test_knowledge_discovery_help_and_read_token_guards(api, modern):  # noqa: F811
    _, client, credential = api
    tools = structured(call(client, credential, 'tools/list', modern=modern))['tools']
    query = next(item for item in tools if item['name'] == 'query')
    assert 'knowledge' in query['inputSchema']['properties']['action']['enum']
    for profile in ('core', 'full', 'coding'):
        legacy = structured(call(client, credential, 'tools/list',
            query='?profile=' + profile, modern=modern))['tools']
        assert 'project_knowledge_query' in {item['name'] for item in legacy}
        assert 'project_knowledge_build' not in {item['name'] for item in legacy}
    helped = structured(call(client, credential, 'tools/call', {'name': 'query',
        'arguments': {'action': 'help', 'args': {'action': 'knowledge'}}}, modern=modern))
    assert not helped.get('isError'), helped
    assert helped['structuredContent']['view'] == 'query'
    assert 'paths' in helped['structuredContent']['args']
    assert 'outputSchema' not in helped['structuredContent']
    detailed = structured(call(client, credential, 'tools/call', {'name': 'query',
        'arguments': {'action': 'help', 'args': {'action': 'knowledge', 'detail': 'schema'}}}, modern=modern))
    assert 'paths' in detailed['structuredContent']['inputSchema']['properties']['args']['properties']
    assert 'outputSchema' in detailed['structuredContent']
    for name, arguments in (
        ('act', {'action': 'knowledge', 'project': 'fixture', 'idempotency_key': 'http-denied-build'}),
        ('project_knowledge_build', {'project': 'fixture', 'idempotency_key': 'http-denied-build'}),
    ):
        result = structured(call(client, credential, 'tools/call',
            {'name': name, 'arguments': arguments}, modern=modern))
        assert result['isError']
        assert json.loads(result['content'][0]['text'])['error']['code'] == 'INSUFFICIENT_SCOPE'


def test_modern_v3_read_body_survives_the_protocol_envelope(api, monkeypatch):  # noqa: F811
    from hub.runtime import Runtime
    from shared.core_contracts import READ_BATCH_PAYLOAD_BYTES

    original = Runtime.invoke
    content = ('文 = "' + 'a' * 66 + '"\n') * 550

    async def read_fixture(self, name, args, principal):
        if name == 'read':
            return {'content': content, 'sha256': 'a' * 64, 'path': 'source.py',
                    'operation_id': 'b' * 32, 'offset': 1, 'end_line': 550, 'total_lines': 550,
                    'bytes': len(content.encode()), 'truncated': False}
        return await original(self, name, args, principal)

    monkeypatch.setattr(Runtime, 'invoke', read_fixture)
    _, client, credential = api
    response = call(client, credential, 'tools/call',
        {'name': 'query', 'arguments': {'action': 'file', 'project': 'fixture', 'path': 'source.py'}},
        query='?view=3', modern=True)
    result = structured(response)
    assert result['structuredContent']['content_in'] == 'text'
    assert result['content'][0]['text'].split('\n', 1)[1] == content
    assert len(response.content) <= READ_BATCH_PAYLOAD_BYTES
