"""Opt-in Bridge node executor for the certified native 9:16 Images API."""
from __future__ import annotations

import base64
import binascii
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from render_bridge.image_options import validate_image_request
from .base import AttemptFiles, ExecutionRequest, ExecutionResult, MAX_ARTIFACT_BYTES, inspect_image

PROFILE = 'alchemy-exact-image'
MODEL = 'gpt-image-2'
NATIVE_SIZE = '864x1536'
_MAX_RESPONSE = ((MAX_ARTIFACT_BYTES + 2) // 3) * 4 + 65_536


class ExactImageExecutor:
    def __init__(self, root: Path, base_url: str, api_key: str, *, transport=None):
        url = urlsplit(base_url)
        if (url.scheme != 'https' or not url.hostname or url.username is not None
                or url.password is not None or url.query or url.fragment or not base_url.strip()
                or url.path.rstrip('/') != '/v1'):
            raise ValueError('Exact image executor requires an HTTPS Images API base ending in /v1')
        if not api_key or any(c.isspace() for c in api_key):
            raise ValueError('Exact image executor requires a configured API key')
        self.root, self.base_url, self._key = Path(root), base_url.rstrip('/'), api_key
        self._transport = transport

    @classmethod
    def from_environment(cls, root):
        return cls(root, os.environ.get('RENDER_BRIDGE_EXACT_IMAGE_BASE_URL', ''),
                   os.environ.get('RENDER_BRIDGE_EXACT_IMAGE_API_KEY', ''))

    def preflight(self, request: ExecutionRequest):
        try:
            validate_image_request(request.parameters, request.references, PROFILE)
            if request.references:
                self._reference(request.references[0])
        except (KeyError, OSError, TypeError, ValueError):
            return ExecutionResult('needs_attention', 'exact_image_input_not_supported')
        return None

    @staticmethod
    def _reference(reference):
        path = Path(reference['path'])
        if (reference.get('role') != 'reference' or path.is_symlink()
                or not path.is_file() or not 0 < path.stat().st_size <= MAX_ARTIFACT_BYTES):
            raise ValueError('Invalid exact image reference')
        data = path.read_bytes()
        artifact = inspect_image(data, provenance='exact_image_reference', path=path)
        return ('reference.png' if artifact.mime_type == 'image/png' else 'reference.jpg',
                data, artifact.mime_type)

    def recover_terminal_failure(self, request: ExecutionRequest):
        files = AttemptFiles(self.root, request, PROFILE)
        failure = files.path / 'exact-image-failure.json'
        if failure.is_file():
            return ExecutionResult('terminal_failure', 'exact_image_output_invalid',
                details={'terminal_failure': json.loads(failure.read_text(encoding='utf-8'))})
        return None

    def recover_completed(self, request: ExecutionRequest):
        failure = self.recover_terminal_failure(request)
        if failure is not None:
            return failure
        result = AttemptFiles(self.root, request, PROFILE).cached()
        if result is not None and result.artifact is not None and (
                result.artifact.width, result.artifact.height) != (864, 1536):
            return ExecutionResult('execution_unknown', 'exact_image_cached_canvas_mismatch')
        return result

    def execute(self, request: ExecutionRequest):
        blocked = self.preflight(request)
        if blocked is not None:
            return blocked
        try:
            ref = self._reference(request.references[0]) if request.references else None
        except (KeyError, OSError, TypeError, ValueError):
            return ExecutionResult('needs_attention', 'exact_image_input_not_supported')
        files = AttemptFiles(self.root, request, PROFILE)
        cached = self.recover_completed(request)
        if cached is not None:
            return cached
        if not files.begin():
            return ExecutionResult('execution_unknown', 'exact_image_already_started')
        payload = {'model': MODEL, 'size': NATIVE_SIZE, 'n': 1, 'prompt': request.prompt,
                   'output_format': 'png'}
        endpoint = '/images/edits' if ref else '/images/generations'
        kwargs = ({'data': {**payload, 'n': '1'}, 'files': {'image': ref}}
                  if ref else {'json': payload})
        try:
            with httpx.Client(transport=self._transport, follow_redirects=False, trust_env=False,
                              timeout=httpx.Timeout(240.0, connect=15.0),
                              headers={'Authorization': 'Bearer ' + self._key}) as client:
                with client.stream('POST', self.base_url + endpoint, **kwargs) as response:
                    response.raise_for_status()
                    result = bytearray()
                    for chunk in response.iter_bytes(chunk_size=65_536):
                        if len(result) + len(chunk) > _MAX_RESPONSE:
                            return ExecutionResult('execution_unknown', 'exact_image_response_too_large')
                        result.extend(chunk)
            data = json.loads(result)['data']
            if not isinstance(data, list) or len(data) != 1:
                raise ValueError('Expected exactly one image')
            image = base64.b64decode(data[0]['b64_json'], validate=True)
            artifact = inspect_image(image, provenance='openai_images_api_native_size',
                                     path=files.path / 'artifact.original')
        except (httpx.HTTPError, KeyError, OSError, TypeError, ValueError, binascii.Error):
            # After dispatch nothing authorizes another call, including a local timeout.
            return ExecutionResult('execution_unknown', 'exact_image_result_unconfirmed')
        if (artifact.width, artifact.height) != (864, 1536) or artifact.mime_type != 'image/png':
            evidence = {'schema_version': '1', 'reason_code': 'exact_image_output_invalid',
                        'width': artifact.width, 'height': artifact.height, 'mime_type': artifact.mime_type}
            files.write_exclusive(files.path / 'exact-image-failure.json', json.dumps(evidence).encode())
            return ExecutionResult('terminal_failure', evidence['reason_code'], details={'terminal_failure': evidence})
        return files.save(image, 'openai_images_api_native_size')
