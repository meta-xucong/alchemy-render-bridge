"""One independent OpenAI-compatible Images API for the provider pool."""

import base64
import json
from io import BytesIO
from urllib.parse import urlsplit

import httpx
from PIL import Image

from .domain import DomainError


IMAGE_FORMATS = {"png": "PNG", "jpeg": "JPEG", "webp": "WEBP"}
MAX_RESPONSE_BYTES = 64 * 1024 * 1024


class ImagesAPI:
    def __init__(self, base_url, api_key, timeout, *, transport=None):
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment or not parsed.path.rstrip("/").endswith("/v1")):
            raise ValueError("The independent Images API base URL must be HTTPS and end in /v1")
        if not api_key or not api_key.isascii() or any(char.isspace() for char in api_key):
            raise ValueError("The independent Images API requires an API key")
        self.client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers={"Authorization": "Bearer " + api_key, "Accept": "application/json"},
            timeout=httpx.Timeout(timeout, connect=min(timeout, 5)),
            follow_redirects=False, trust_env=False, transport=transport,
        )

    async def __call__(self, operation, body, files):
        # The GPT Image API always returns base64. Older clients can still send this hint to the pool.
        body = {key: value for key, value in body.items() if key != "response_format"}
        if files:
            encoded = {key: value if isinstance(value, str) else json.dumps(value)
                       for key, value in body.items() if value is not None}
            kwargs = {"data": encoded, "files": files}
        else:
            kwargs = {"json": body}
        async with self.client.stream("POST", "images/" + operation, **kwargs) as response:
            content = bytearray()
            limit = MAX_RESPONSE_BYTES if response.is_success else 65536
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > limit:
                    raise ValueError("Independent Images API response exceeded the permitted size")
                content.extend(chunk)
            return response.status_code, json.loads(content)

    async def close(self):
        await self.client.aclose()


def image_delivery(content, output_format, *, encode_format):
    """Check the bytes and optionally encode a delivery copy at the same dimensions."""
    try:
        with Image.open(BytesIO(content), formats=list(IMAGE_FORMATS.values())) as image:
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("Multiple frames")
            image.load()
            expected = IMAGE_FORMATS[output_format]
            if image.format != expected:
                if not encode_format:
                    raise ValueError("Output format differs from the request")
                if expected == "JPEG":
                    image = image.convert("RGB")
                options = {"quality": 95} if expected == "JPEG" else {}
                if expected == "WEBP":
                    options = {"lossless": True}
                out = BytesIO()
                image.save(out, format=expected, **options)
                content = out.getvalue()
            return content, f"{image.width}x{image.height}"
    except (KeyError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise DomainError("image_output_mismatch", 409) from exc


def validate_api_delivery(payload, request):
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise DomainError("image_output_mismatch", 409)
    images = payload["data"]
    if len(images) != (request.get("n") or 1):
        raise DomainError("image_output_mismatch", 409)
    requested_quality = request.get("quality") or "auto"
    if requested_quality != "auto" and payload.get("quality") not in (None, requested_quality):
        raise DomainError("image_output_mismatch", 409)
    output_format = request.get("output_format") or "png"
    requested_size = request.get("size") or "auto"
    sizes = set()
    for item in images:
        try:
            content = base64.b64decode(item["b64_json"], validate=True)
        except (TypeError, KeyError, ValueError) as exc:
            raise DomainError("image_output_mismatch", 409) from exc
        _, size = image_delivery(content, output_format, encode_format=False)
        if requested_size != "auto" and size != requested_size:
            raise DomainError("image_output_mismatch", 409)
        sizes.add(size)
        if "output_format" in item:
            item["output_format"] = output_format
        if "size" in item:
            item["size"] = size
    payload["output_format"] = output_format
    if len(sizes) == 1:
        payload["size"] = sizes.pop()
    else:
        payload.pop("size", None)
    return payload
