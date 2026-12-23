"""Structured server pages are atomic, including Geo Grapher evidence graphs."""
import json
from types import SimpleNamespace
import pytest
from resource_librarian.mcp_client import McpManager,MAX_EXTERNAL_RESULT,_result_text
from resource_librarian.mcp_server import as_result


def call(tmp_path,result):
    # An accepted server (the admission check of 2026-11-2x), as tests/test_external_result_limit.py.
    manager=McpManager(tmp_path)
    manager.set_server('fixture',{'command':'fixture','args':[]})
    manager.accept('fixture')
    manager._clients['fixture']=SimpleNamespace(call_tool=lambda *args:result)
    manager._portal=SimpleNamespace(call=lambda fn,*args:fn(*args))
    return manager.call_tool('fixture','architecture',{})


@pytest.mark.parametrize('field',['structured_content','structuredContent'])
def test_both_sdk_spellings_deliver_complete_json(tmp_path,field):
    graph=dict(nodes=[dict(id='a'),dict(id='b')],relationships=[dict(source='a',target='b')])
    result=SimpleNamespace(**{field:graph},content=[],isError=True)
    response=call(tmp_path,result)
    assert json.loads(response['content'])==graph and response['is_error']
    assert response['untrusted'] and not response.get('truncated',False)


@pytest.mark.parametrize('field',['structured_content','structuredContent','text'])
def test_oversize_graph_is_withheld_not_sliced(tmp_path,field):
    graph=dict(nodes=[dict(id='a',text='x'*MAX_EXTERNAL_RESULT),dict(id='b')],relationships=[dict(source='a',target='b')])
    result=SimpleNamespace(content=[SimpleNamespace(text=json.dumps(graph))]) if field=='text' else SimpleNamespace(**{field:graph},content=[])
    response=call(tmp_path,result);error=json.loads(response['content'])['error']
    assert error['code']=='EXTERNAL_RESULT_TOO_LARGE' and error['retryable']
    assert response['is_error'] and response['structured_result_withheld']
    assert len(response['content'])<MAX_EXTERNAL_RESULT and 'nodes' not in json.loads(response['content'])


def test_plain_text_still_obeys_existing_bound_with_explicit_truncation(tmp_path):
    response=call(tmp_path,SimpleNamespace(content=[SimpleNamespace(text='a'*(MAX_EXTERNAL_RESULT+50))]))
    assert response['truncated'] and not response['is_error']
    assert len(response['content'])<=MAX_EXTERNAL_RESULT+100


def test_empty_structured_result_is_not_lost_to_text_fallback():
    assert _result_text(SimpleNamespace(structuredContent={},content=[SimpleNamespace(text='wrong')]))=='{}'


def test_an_empty_result_is_empty_not_the_sdk_repr(tmp_path):
    from types import SimpleNamespace as NS
    response = call(tmp_path, NS(content=[], isError=False))
    assert response['content'] == '' and response['empty'] and not response['is_error']


@pytest.mark.parametrize('value', [{}, []])
def test_empty_structured_values_are_delivered(tmp_path, value):
    from types import SimpleNamespace as NS
    response = call(tmp_path, NS(structuredContent=value, content=[]))
    assert json.loads(response['content']) == value and not response.get('empty')


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_mcp_server_rejects_nested_nonfinite_result_as_strict_json(value):
    result = as_result({'rows': [{'value': value}]})
    text = result.content[0].text

    def reject(constant):
        raise AssertionError(f'nonfinite JSON literal reached MCP transport: {constant}')

    decoded = json.loads(text, parse_constant=reject)
    assert decoded['error'] == 'invalid_tool_result'
    assert result.structured_content == decoded
    assert result.is_error
