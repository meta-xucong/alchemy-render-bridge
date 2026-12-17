import base64
import io
import json

import httpx
from PIL import Image
import pytest

from render_bridge.executors.base import ExecutionRequest
from render_bridge.executors.exact_image import ExactImageExecutor, PROFILE
from render_bridge.image_options import validate_image_request
from render_bridge.schemas import TerminalFailureRequest, terminal_failure_profile


def png(size):
    buf = io.BytesIO()
    Image.new('RGB', size).save(buf, format='PNG')
    return buf.getvalue()


def response(content):
    return httpx.Response(200, json={'data': [{'b64_json': base64.b64encode(content).decode()}]})


def request(references=()):
    return ExecutionRequest('task', 'attempt', 'Synthetic 9:16 image',
                            {'width': 864, 'height': 1536}, references)


@pytest.mark.parametrize('edit', [False, True])
def test_native_dimensions_original_and_single_call(tmp_path, edit):
    content = png((864, 1536))
    calls = []
    def handle(req):
        calls.append(req)
        assert req.headers['authorization'] == 'Bearer test-key'
        if edit:
            assert req.url.path.endswith('/images/edits')
            assert b'name="size"\r\n\r\n864x1536' in req.read()
            assert b'name="image"; filename="reference.png"' in req.read()
        else:
            assert req.url.path.endswith('/images/generations')
            assert json.loads(req.read())['size'] == '864x1536'
        return response(content)
    executor = ExactImageExecutor(tmp_path / 'attempts', 'https://example.test/v1',
                                  'test-key', transport=httpx.MockTransport(handle))
    src = tmp_path / 'reference.png'
    src.write_bytes(png((32, 32)))
    rq = request(({'role': 'reference', 'path': str(src)},) if edit else ())
    result = executor.execute(rq)
    assert result.status == 'ready'
    assert result.artifact.path.read_bytes() == content
    assert executor.execute(rq).artifact == result.artifact
    assert len(calls) == 1


@pytest.mark.parametrize('kind', ['mismatch','timeout','redirect'])
def test_no_repeat_for_mismatch_or_unknown(tmp_path, kind):
    calls = []
    def handle(req):
        calls.append(req)
        if kind == 'mismatch':
            return response(png((887, 1774)))
        if kind == 'redirect':
            return httpx.Response(307, headers={'location': 'https://other.test/v1/images/generations'})
        raise httpx.ReadTimeout('fixture', request=req)
    executor = ExactImageExecutor(tmp_path, 'https://example.test/v1',
                                  'test-key', transport=httpx.MockTransport(handle))
    result = executor.execute(request())
    again = executor.execute(request())
    assert len(calls) == 1
    if kind != 'mismatch':
        assert result.status == again.status == 'execution_unknown'
        return
    assert result == again
    assert result.status == 'terminal_failure'
    evidence = result.details['terminal_failure']
    assert (evidence['width'], evidence['height']) == (887, 1774)
    parsed = TerminalFailureRequest.model_validate({'attempt_id': 'attempt', 'evidence': evidence})
    assert terminal_failure_profile(parsed.model_dump()['evidence']) == PROFILE


def test_strict_admission_and_no_accidental_credential_usage(tmp_path):
    def fail(_):
        pytest.fail('Preflight must not call the provider')
    executor = ExactImageExecutor(tmp_path, 'https://example.test/v1',
                                  'test-key', transport=httpx.MockTransport(fail))
    with pytest.raises(ValueError):
        validate_image_request({'width': 1536, 'height': 864}, (), PROFILE)
    with pytest.raises(ValueError):
        validate_image_request({'width': 864, 'height': 1536}, ({}, {}), PROFILE)
    assert executor.execute(request(({'role': 'reference', 'path': 'missing.png'},))).status == 'needs_attention'
    with pytest.raises(ValueError):
        ExactImageExecutor(tmp_path, 'http://example.test/v1', 'test-key')
