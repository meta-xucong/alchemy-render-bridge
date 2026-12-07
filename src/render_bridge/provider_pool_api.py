"""Opt-in OpenAI Images facade for the dedicated RenderBridge node pool."""
import asyncio
import base64
import binascii
from hashlib import sha256
import hmac
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import Query, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from .api import _declared_length, _json_request, create_app
from .domain import DomainError, MAX_INPUT_BYTES
from .profiles import get_profile
from .provider_images_api import IMAGE_FORMATS, ImagesAPI, image_delivery, validate_api_delivery
from .provider_pool import PROFILE, PROVIDER_BINDING, PROVIDER_SCOPE, ProviderPoolStore, SponsoredNode
from .provider_reward_wallet import ProviderRewardWallet, RewardWalletUnavailable


MODEL = "gpt-image-2"
LOG = logging.getLogger(__name__)


def configured_app():
    """Run with uvicorn's factory mode behind a dedicated HTTPS origin."""
    from .account_binding import AlchemyBridgeSponsorClient, AlchemyNodeAccountStatusClient

    settings = {}
    for name in ("STATE_DIR", "API_TOKEN", "CONTROL_TOKEN", "REWARD_READ_TOKEN"):
        value = os.environ.get("RENDERBRIDGE_PROVIDER_" + name)
        if not value:
            raise ValueError("Missing provider service setting: " + name)
        settings[name] = value
    signing_secret = os.environ.get("RENDERBRIDGE_PROVIDER_ALCHEMY_STATUS_SECRET")
    wallet_token = os.environ.get("RENDERBRIDGE_PROVIDER_404TOKEN_WALLET_TOKEN")
    automatic = os.environ.get("RENDERBRIDGE_PROVIDER_AUTO_BINDING") == "1"
    if not signing_secret and not automatic:
        raise ValueError("Manual binding requires the Alchemy status signing secret")
    if signing_secret and signing_secret in (settings["API_TOKEN"], settings["CONTROL_TOKEN"], settings["REWARD_READ_TOKEN"]):
        raise ValueError("Provider service credentials must be distinct")
    if wallet_token and wallet_token in (settings["API_TOKEN"], settings["CONTROL_TOKEN"],
                                         settings["REWARD_READ_TOKEN"], signing_secret):
        raise ValueError("The wallet reward credential must be distinct")
    root = Path(settings["STATE_DIR"])
    if not root.is_absolute():
        raise ValueError("Provider STATE_DIR must be an absolute path")
    image_api_url = os.environ.get("RENDERBRIDGE_PROVIDER_IMAGES_API_BASE_URL")
    image_api_key = os.environ.get("RENDERBRIDGE_PROVIDER_IMAGES_API_KEY")
    if bool(image_api_url) != bool(image_api_key):
        raise ValueError("Configure both the independent Images API base URL and key")
    if image_api_key and image_api_key in (*settings.values(), signing_secret, wallet_token):
        raise ValueError("The independent Images API credential must be distinct")
    completion_timeout = float(os.environ.get("RENDERBRIDGE_PROVIDER_COMPLETION_TIMEOUT", "180"))
    if not 0 < completion_timeout <= 600:
        raise ValueError("Invalid provider completion timeout")
    image_api = ImagesAPI(image_api_url, image_api_key, completion_timeout) if image_api_url else None
    confirmation_seconds = float(os.environ.get("RENDERBRIDGE_PROVIDER_CONFIRMATION_SECONDS", "1.5"))
    store = ProviderPoolStore(root / "pool.sqlite3", root / "objects", confirmation_seconds=confirmation_seconds,
                              edit_node=os.environ.get("RENDERBRIDGE_PROVIDER_EDIT_NODE"))
    sponsor = AlchemyBridgeSponsorClient()
    status = AlchemyNodeAccountStatusClient(signing_secret=signing_secret) if signing_secret else None
    wallet = ProviderRewardWallet(wallet_token) if wallet_token else None
    async def unavailable(_):
        return {"available": False, "bound": False, "account_user_id": None}

    app = create_provider_pool_app(
        store, provider_token=settings["API_TOKEN"], control_token=settings["CONTROL_TOKEN"],
        reward_read_token=settings["REWARD_READ_TOKEN"], resolve_sponsor=sponsor.resolve,
        resolve_claim_owner=None, account_binding_loader=status.status_for if status else unavailable,
        link_alchemy_account=True, allow_automatic_binding=automatic, automatic_only=not status,
        completion_timeout=completion_timeout, reward_wallet=wallet, image_api=image_api)
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def service_lifespan(application):
        try:
            async with lifespan(application):
                yield
        finally:
            try:
                await sponsor.close()
                if status:
                    await status.close()
                if wallet:
                    await wallet.close()
            finally:
                try:
                    if image_api:
                        await image_api.close()
                finally:
                    store.close()

    app.router.lifespan_context = service_lifespan
    return app


class Pairing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: str = Field(min_length=32, max_length=256)
    node_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    executor_instance: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    consent: bool
    node_token: str | None = Field(default=None, pattern=r"^brg_node_[A-Za-z0-9_-]{43}$")


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class AutomaticPairing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    consent: bool


class ImageRequest(BaseModel):
    # Additional options go to the independent API, which owns its model schema.
    model_config = ConfigDict(extra="allow", strict=True)
    model: str
    prompt: str = Field(min_length=1, max_length=32000)
    n: int | None = None
    size: str | None = None
    quality: str | None = None
    response_format: str | None = None
    output_format: str | None = None
    output_compression: int | None = None
    stream: bool | None = None


class EditReference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    image_url: str | None = None
    file_id: str | None = None


MAX_EDIT_REFERENCES = 5
MAX_API_EDIT_REFERENCES = 16
EDIT_FORM_LIMIT = 65536 + MAX_EDIT_REFERENCES * MAX_INPUT_BYTES
JPEG_PNG_WEBP = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}


class ImageEditRequest(ImageRequest):
    images: list[EditReference] = Field(min_length=1, max_length=MAX_API_EDIT_REFERENCES)


async def _edit_form_stream(request):
    length = _declared_length(request)
    if length is not None and length > EDIT_FORM_LIMIT:
        raise DomainError("payload_too_large", 413)
    used = 0
    async for chunk in request.stream():
        used += len(chunk)
        if used > EDIT_FORM_LIMIT:
            raise DomainError("payload_too_large", 413)
        yield chunk
    if length is not None and length != used:
        raise DomainError("invalid_content_length", 400)


async def _multipart_edit(request):
    parser = MultiPartParser(request.headers, _edit_form_stream(request),
                             max_files=MAX_API_EDIT_REFERENCES + 1, max_fields=24, max_part_size=65536)
    try:
        form = await parser.parse()
    except MultiPartException:
        raise DomainError("invalid_multipart_edit", 422) from None
    fields, files = {}, []
    try:
        for name, value in form.multi_items():
            if isinstance(value, UploadFile):
                if not re.fullmatch(r"image(?:\[[0-9]*\])?|mask", name):
                    raise DomainError("invalid_multipart_edit", 422)
                mime = value.content_type
                if mime not in JPEG_PNG_WEBP:
                    raise DomainError("unsupported_media_type", 415)
                if value.size is None or value.size > MAX_INPUT_BYTES:
                    raise DomainError("file_too_large", 413)
                files.append((name, (value.filename or "reference", await value.read(MAX_INPUT_BYTES + 1), mime)))
            elif name in fields:
                raise DomainError("invalid_multipart_edit", 422)
            else:
                if name in {"n", "output_compression", "partial_images"} and re.fullmatch(r"[0-9]{1,3}", value):
                    value = int(value)
                elif name == "stream" and value in {"true", "false"}:
                    value = value == "true"
                fields[name] = value
        if not any(name != "mask" for name, _ in files) or sum(name == "mask" for name, _ in files) > 1:
            raise DomainError("invalid_multipart_edit", 422)
        body = ImageRequest.model_validate(fields).model_dump(exclude_unset=True)
    except ValidationError:
        raise DomainError("invalid_request", 422) from None
    finally:
        await form.close()
    return body, files


def _decode_edit_references(images):
    decoded = []
    for image in images:
        header, separator, encoded = image["image_url"].partition(",")
        if not separator or not re.fullmatch(r"data:image/(png|jpeg|webp);base64", header):
            raise DomainError("inline_reference_image_required", 422)
        if len(encoded) > 4 * ((MAX_INPUT_BYTES + 2) // 3):
            raise DomainError("file_too_large", 413)
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise DomainError("invalid_reference_encoding", 422) from None
        decoded.append((header[5:-7], content))
    return decoded


def _convert_edit_image(content, source, target):
    profile = get_profile(PROFILE)
    try:
        with Image.open(BytesIO(content), formats=[source]) as image:
            if (getattr(image, "n_frames", 1) != 1 or max(image.size) > profile.max_dimension
                    or image.width * image.height > profile.max_pixels):
                raise DomainError("unsupported_reference_image", 422)
            out = BytesIO()
            if target == "JPEG":
                image.convert("RGB").save(out, format=target, quality=95)
            elif target == "WEBP":
                image.save(out, format=target, lossless=True)
            else:
                image.save(out, format=target)
            return out.getvalue()
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        raise DomainError("unsupported_reference_image", 422) from None


def store_edit_references(store, origin, images):
    references = []
    for index, (mime, content) in enumerate(images):
        if mime == "image/webp":
            mime, content = "image/png", _convert_edit_image(content, "WEBP", "PNG")
        # Include the bytes so a retry with a changed source conflicts at task admission.
        key = sha256(origin.encode() + b":" + str(index).encode() + b":" + sha256(content).digest()).hexdigest()
        item = store.create_input(PROVIDER_SCOPE, {"input_key": key, "size": len(content), "mime_type": mime})
        store.put_input_content(PROVIDER_SCOPE, item["input_id"], content)
        references.append({"input_ref": item["input_id"], "role": "reference"})
    return references


class DeliveryResponse(JSONResponse):
    def __init__(self, content, acknowledge):
        super().__init__(content, headers={"Cache-Control": "no-store"})
        self.acknowledge = acknowledge

    async def __call__(self, scope, receive, send):
        if await Request(scope, receive).is_disconnected():
            return
        await super().__call__(scope, receive, send)
        try:
            await self.acknowledge()
        except (DomainError, OSError, sqlite3.Error):
            LOG.warning("A dedicated-provider image response was sent without a confirmed receipt")


def create_provider_pool_app(store, *, provider_token, control_token, reward_read_token,
                             resolve_sponsor, resolve_claim_owner, account_binding_loader,
                             completion_timeout=180, poll_interval=0.05, link_alchemy_account=False,
                              allow_automatic_binding=False, automatic_only=False, reward_wallet=None, image_api=None):
    """Attach isolated provider routes; identity and claim verification are server adapters."""
    secrets = (provider_token, control_token, reward_read_token)
    if any(type(secret) is not str or not secret.isascii() or len(secret) < 16 for secret in secrets) or len(set(secrets)) != 3:
        raise ValueError("Provider, control, and reward-read credentials must be distinct")
    if not 0 < completion_timeout <= 600 or not 0 < poll_interval <= 1:
        raise ValueError("Invalid provider time budgets")
    if allow_automatic_binding and not link_alchemy_account:
        raise ValueError("Automatic enrollment requires Alchemy account verification")
    if automatic_only and not allow_automatic_binding:
        raise ValueError("Automatic-only mode requires automatic enrollment")
    async def account_status(identity):
        if automatic_only:
            verified = await asyncio.to_thread(store.automatic_account_status, identity)
            if verified is not None:
                return verified
        linked = await asyncio.to_thread(store.linked_account, identity) if link_alchemy_account else None
        if linked is None:
            return await account_binding_loader(identity)
        status = await account_binding_loader(linked.identity)
        if not isinstance(status, dict) or status.get("available") is not True:
            return {"available": False, "bound": False, "account_user_id": None}
        if status.get("bound") is True and status.get("account_user_id") == linked.owner:
            return status
        return {"available": True, "bound": False, "account_user_id": None}

    app = create_app(store=store, source_tokens={}, shared_pool_enabled=True,
                     control_token=control_token, reward_read_token=reward_read_token,
                     account_binding_loader=account_status, store_concurrency=16)

    def authenticated(request, secret):
        values = request.headers.getlist("authorization")
        return len(values) == 1 and values[0].isascii() and hmac.compare_digest(values[0], "Bearer " + secret)

    def response(code, status, *, retryable=False):
        error_type = "invalid_request_error" if status < 500 else "server_error"
        return JSONResponse({"error": {"code": code, "message": code, "type": error_type, "retryable": retryable}},
                            status_code=status, headers={"Cache-Control": "no-store"})

    def before_admission():
        return response("bridge_busy_before_admission", 503, retryable=True)

    async def sponsor(request):
        keys = request.headers.getlist("x-alchemy-node-token")
        if len(keys) != 1 or not keys[0] or len(keys[0]) > 4096:
            return None
        verified = await resolve_sponsor(keys[0])
        return verified if isinstance(verified, SponsoredNode) else None

    async def child(request):
        authorization = request.headers.getlist("authorization")
        if len(authorization) != 1 or not authorization[0].startswith("Bearer "):
            return None
        return await asyncio.to_thread(store.shared_node_from_token, authorization[0][7:])

    if allow_automatic_binding:
        @app.post("/bridge/node/v2/provider-offers/next")
        async def ready_offer(request: Request):
            identity = await child(request)
            if identity is None:
                return response("provider_node_credential_required", 401)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 1.5
            while not await request.is_disconnected():
                offer = await asyncio.to_thread(store.next_ready_assignment, identity)
                if offer["assignment"] is not None or loop.time() >= deadline:
                    return JSONResponse(offer, headers={"Cache-Control": "no-store"})
                await asyncio.sleep(0.15)
            return response("provider_poll_closed", 409)

        @app.post("/bridge/provider-pool/v1/binding/auto-enroll")
        async def auto_enroll(request: Request):
            data = await _json_request(request, AutomaticPairing, 1024)
            authorization = request.headers.getlist("authorization")
            if (len(authorization) != 1 or
                    not re.fullmatch(r"Bearer brg_node_[A-Za-z0-9_-]{43}", authorization[0])):
                return response("provider_node_credential_required", 401)
            owner = await sponsor(request)
            if owner is None or not data["consent"]:
                return response("alchemy_binding_and_consent_required", 403)
            token = authorization[0][7:]
            if token == request.headers["X-Alchemy-Node-Token"]:
                return response("provider_node_credential_required", 401)
            # The production automatic-only adapter verifies the node and live
            # account through the official Alchemy Bridge on every renewal.
            if not automatic_only:
                status = await account_binding_loader(owner.identity)
                if not isinstance(status, dict) or status.get("available") is not True:
                    return response("alchemy_binding_unavailable", 503, retryable=True)
                if status.get("bound") is not True or status.get("account_user_id") != owner.owner:
                    return response("alchemy_binding_mismatch", 403)
            result = await asyncio.to_thread(store.auto_pair, owner, token)
            return JSONResponse(result, headers={"Cache-Control": "no-store"})

    if link_alchemy_account:
        @app.get("/bridge/provider-pool/v1/rewards")
        @app.post("/bridge/provider-pool/v1/rewards/claim")
        async def account_rewards(request: Request, before: int | None = Query(None, gt=0, lt=2**53)):
            claim = request.method == "POST"
            if claim and (request.url.query or request.headers.getlist("content-length") not in ([], ["0"])
                          or request.headers.get("transfer-encoding")):
                return response("invalid_provider_reward_request", 400)
            if reward_wallet is None:
                return response("provider_reward_wallet_disabled", 503)
            owner = await sponsor(request)
            if owner is None:
                return response("alchemy_binding_required", 403)
            # Automatic-only pools already use the live official Alchemy sponsor verifier.
            if not automatic_only:
                status = await account_binding_loader(owner.identity)
                if not isinstance(status, dict) or status.get("available") is not True:
                    return response("alchemy_binding_unavailable", 503)
                if status.get("bound") is not True or status.get("account_user_id") != owner.owner:
                    return response("alchemy_binding_mismatch", 403)
            try:
                pending, receipts = await asyncio.to_thread(store.pending_reward_deliveries, owner.owner)
                if claim:
                    value = {"added_images": 0, "amount": "0.00", "has_more": pending > len(receipts)}
                    if receipts:
                        value.update(await reward_wallet.credit(owner.owner, receipts))
                        await asyncio.to_thread(store.confirm_reward_wallet_receipts, receipts)
                else:
                    value = await reward_wallet.history(owner.owner, before)
                    value["pending_images"] = pending
            except (RewardWalletUnavailable, sqlite3.Error):
                return response("provider_reward_wallet_unavailable", 503, retryable=True)
            return JSONResponse(value, headers={"Cache-Control": "no-store", "Vary": "X-Alchemy-Node-Token"})

        @app.get("/bridge/provider-pool/v1/binding/sponsor")
        async def linked_sponsor(request: Request):
            owner = await sponsor(request)
            if owner is None:
                return response("alchemy_binding_required", 403)
            parent = owner.identity
            return JSONResponse({"account_user_id": owner.owner, "pool_id": parent.pool_id,
                                 "node_id": parent.node_id, "executor_instance": parent.executor_instance},
                                headers={"Cache-Control": "no-store"})

        @app.post("/bridge/provider-pool/v1/binding/enable-linked")
        async def enable_linked(request: Request):
            identity, owner = await child(request), await sponsor(request)
            if identity is None or owner is None:
                return response("alchemy_binding_mismatch", 403)
            status = await account_binding_loader(owner.identity)
            if not isinstance(status, dict) or status.get("available") is not True:
                return response("alchemy_binding_unavailable", 503)
            if status.get("bound") is not True or status.get("account_user_id") != owner.owner:
                return response("alchemy_binding_mismatch", 403)
            await asyncio.to_thread(store.enable_bound_node, identity, owner,
                                    status["account_user_id"], linked_account=True)
            return JSONResponse({"bound": True}, headers={"Cache-Control": "no-store"})

    @app.post("/bridge/provider-pool/v1/invites")
    async def issue(request: Request):
        if automatic_only:
            return response("manual_binding_unavailable", 404)
        if not authenticated(request, control_token):
            return response("operator_required", 401)
        owner = await sponsor(request)
        if owner is None:
            return response("alchemy_binding_required", 403)
        return await asyncio.to_thread(store.issue_node_invite, owner)

    @app.post("/bridge/provider-pool/v1/enroll")
    async def enroll(request: Request):
        if automatic_only:
            return response("manual_binding_unavailable", 404)
        owner = await sponsor(request)
        if owner is None:
            return response("alchemy_binding_and_consent_required", 403)
        data = await _json_request(request, Pairing, 4096)
        if not data["consent"]:
            return response("alchemy_binding_and_consent_required", 403)
        enrolled = await asyncio.to_thread(
            store.pair, data["code"], data["node_id"], data["executor_instance"], owner,
            node_token=data.get("node_token"))
        return JSONResponse(enrolled, headers={"Cache-Control": "no-store"})

    @app.get("/bridge/provider-pool/v1/binding/enrollment")
    async def enrollment(request: Request):
        identity, owner = await child(request), await sponsor(request)
        if owner is None:
            return response("alchemy_binding_mismatch", 403)
        if identity is None:
            return response("node_enrollment_missing", 404)
        result = await asyncio.to_thread(store.binding_enrollment, identity, owner)
        if result["enabled"]:
            bound = await account_status(identity)
            if not isinstance(bound, dict) or bound.get("available") is not True:
                return response("alchemy_binding_unavailable", 503)
            if bound.get("bound") and bound.get("account_user_id") != owner.owner:
                return response("alchemy_binding_mismatch", 403)
            result["enabled"] = bound.get("bound") is True
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/bridge/provider-pool/v1/binding/confirm")
    async def confirm(request: Request):
        if resolve_claim_owner is None:
            return response("browser_binding_unavailable", 404)
        identity, owner = await child(request), await sponsor(request)
        if identity is None or owner is None:
            return response("alchemy_binding_mismatch", 403)
        data = await _json_request(request, Claim, 4096)
        if await resolve_claim_owner(data["challenge"]) != owner.owner:
            return response("alchemy_binding_mismatch", 403)
        return await asyncio.to_thread(store.confirm_sponsored_claim, identity, owner, data["challenge"])

    @app.post("/bridge/provider-pool/v1/binding/enable")
    async def enable(request: Request):
        identity, owner = await child(request), await sponsor(request)
        if identity is None or owner is None:
            return response("alchemy_binding_mismatch", 403)
        bound = await account_binding_loader(identity)
        if not isinstance(bound, dict) or bound.get("available") is not True or bound.get("bound") is not True:
            return response("alchemy_binding_unconfirmed", 409)
        await asyncio.to_thread(store.enable_bound_node, identity, owner, bound.get("account_user_id"))
        return {"bound": True}

    @app.get("/v1/models")
    async def models(request: Request):
        if not authenticated(request, provider_token):
            return response("provider_auth_required", 401)
        return {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "renderbridge"}]}

    @app.post("/v1/images/generations")
    async def generate(request: Request):
        if not authenticated(request, provider_token):
            return response("provider_auth_required", 401)
        body = await _json_request(request, ImageRequest, 65536)
        return await submit_image(request, "generations", body)

    @app.post("/v1/images/edits")
    async def edit(request: Request):
        if not authenticated(request, provider_token):
            return response("provider_auth_required", 401)
        types = request.headers.getlist("content-type")
        if len(types) == 1 and types[0].split(";", 1)[0].strip().lower() == "multipart/form-data":
            body, files = await _multipart_edit(request)
        else:
            limit = 65536 + MAX_EDIT_REFERENCES * 4 * ((MAX_INPUT_BYTES + 2) // 3)
            body = await _json_request(request, ImageEditRequest, limit)
            files = ()
            if any(bool(item.get("image_url")) == bool(item.get("file_id")) for item in body["images"]):
                return response("invalid_reference_image", 422)
        return await submit_image(request, "edits", body, files)

    async def submit_image(request, operation, body, files=()):
        size, quality, output_format = (body[key] if body.get(key) is not None else default
                                        for key, default in (("size", "auto"), ("quality", "auto"),
                                                             ("output_format", "png")))
        count = body["n"] if body.get("n") is not None else 1
        compression = body.get("output_compression")
        if (body["model"] != MODEL or not 1 <= count <= 10
                or body.get("response_format") not in {None, "b64_json"}
                or quality not in {"auto", "low", "medium", "high"} or output_format not in IMAGE_FORMATS
                or (compression is not None and (output_format == "png" or not 0 <= compression <= 100))
                or (body.get("background") == "transparent" and output_format == "jpeg")):
            return response("unsupported_image_request", 400)
        if body.get("stream"):
            return response("image_stream_unsupported", 400)
        if size != "auto" and not re.fullmatch(r"[1-9][0-9]{0,3}x[1-9][0-9]{0,3}", size):
            return response("unsupported_image_request", 400)
        keys = request.headers.getlist("idempotency-key")
        if keys and (len(keys) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", keys[0])):
            return response("invalid_idempotency_key", 400)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + completion_timeout
        origin = "provider-" + (keys[0] if keys else uuid4().hex)
        if keys:
            fingerprint = [(name, filename, mime, sha256(content).hexdigest())
                           for name, (filename, content, mime) in files]
            digest = sha256(json.dumps([operation, body, fingerprint], sort_keys=True,
                                       separators=(",", ":")).encode()).hexdigest()
            try:
                existing = await asyncio.to_thread(store.api_execution, origin, digest)
            except DomainError as exc:
                return response(exc.code, exc.status)
            except (sqlite3.Error, OSError):
                return response("image_task_unknown", 409)
            if existing is not None:
                return api_replay(existing)

        async def use_api(reason, withdrawn_task_id=None):
            if image_api is None or loop.time() >= deadline:
                return before_admission()
            LOG.info("Provider Images route=api operation=%s reason=%s", operation, reason)
            try:
                if keys:
                    existing = await asyncio.to_thread(store.api_execution, origin, digest,
                                                       claim=True, withdrawn_task_id=withdrawn_task_id)
                    if existing is not None:
                        return api_replay(existing)
                status, payload = await asyncio.wait_for(image_api(operation, body, files), deadline - loop.time())
                if status == 200:
                    try:
                        payload = await asyncio.to_thread(validate_api_delivery, payload, body)
                    except DomainError as exc:
                        reply = response(exc.code, exc.status)
                    else:
                        reply = JSONResponse(payload, headers={"Cache-Control": "no-store"})
                elif not (400 <= status < 500 and status not in {408, 409}):
                    return response("image_task_unknown", 409)
                elif not isinstance(payload, dict) or not isinstance(payload.get("error"), dict):
                    reply = response("image_api_rejected", status)
                else:
                    reply = JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})
                if keys:
                    await asyncio.to_thread(store.finish_api_execution, origin, reply.status_code, reply.body)
                return reply
            except DomainError as exc:
                if exc.code == "idempotency_conflict":
                    return response(exc.code, 409)
                return response("image_task_unknown", 409)
            except (TimeoutError, httpx.HTTPError, ValueError, sqlite3.Error, OSError):
                return response("image_task_unknown", 409)

        inline = body.get("images", []) if operation == "edits" else []
        node_options = {"model", "prompt", "size", "quality", "output_format", "n", "response_format",
                        "output_compression", "stream"}
        if operation == "edits":
            node_options.add("images")
        extra_options = body.keys() - node_options
        if extra_options and image_api is None:
            return response("invalid_request", 422)
        if (quality != "auto" or size != "auto" or count != 1 or compression is not None
                or extra_options or len(body["prompt"]) > 16000
                or len(files) > MAX_EDIT_REFERENCES or any(name == "mask" for name, _ in files)
                or len(inline) > MAX_EDIT_REFERENCES
                or any(not (item.get("image_url") or "").startswith("data:") for item in inline)):
            return await use_api("required_capability")
        images = [(mime, content) for _, (_, content, mime) in files]
        if inline:
            images = await asyncio.to_thread(_decode_edit_references, inline)
        parameters = {"width": 32, "height": 32, "codex_adapter": "codex_cli_imagegen_v1"}
        if body.get("output_format") is not None:
            parameters["image_options"] = {"schema_version": "1", "quality": "auto", "output_format": output_format}
        try:
            if images and not await asyncio.to_thread(store.can_stage_edit, origin):
                return await use_api("edit_node_unavailable")
            references = await asyncio.to_thread(store_edit_references, store, origin, images) if images else []
        except DomainError as exc:
            if exc.code == "storage_capacity":
                return await use_api("storage_capacity")
            raise
        except (OSError, sqlite3.Error):
            return response("image_task_unknown", 409)
        task_payload = {
            "schema_version": "1", "origin_key": origin, "binding_id": PROVIDER_BINDING,
            "operation": "image.generate", "execution_profile_id": PROFILE, "execution_profile_revision": "1",
            "prompt": body["prompt"], "parameters": parameters,
            "references": references, "output_slot": {"slot_id": "primary", "count": 1}, "routing": "bridge_only",
            "deadline": (datetime.fromtimestamp(store.clock(), timezone.utc) + timedelta(minutes=12)).isoformat(),
        }
        try:
            task = await asyncio.to_thread(store.create_task, PROVIDER_SCOPE, task_payload)
        except DomainError as exc:
            if exc.code in {"node_unavailable", "queue_capacity", "bridge_draining", "provider_api_request_owned"}:
                return await use_api(exc.code)
            raise
        except (OSError, sqlite3.Error):
            return response("image_task_unknown", 409)

        task_id = task["remote_task_id"]
        accepted = False
        try:
            while not accepted:
                accepted, state, expiry = await asyncio.to_thread(store.admission, task_id)
                if accepted:
                    break
                response_expired = loop.time() >= deadline
                if store.clock() >= expiry or response_expired or state == "canceled":
                    try:
                        proof = await asyncio.to_thread(store.withdraw_reservation, task,
                                                        expired_only=not response_expired)
                        if proof["status"] == "withdrawn_before_start":
                            return await use_api("withdrawn_before_start", task_id)
                    except DomainError as exc:
                        if exc.code == "provider_reservation_active":
                            continue
                        if exc.code != "withdrawal_not_safe":
                            raise
                    accepted, _, _ = await asyncio.to_thread(store.admission, task_id)
                    if not accepted:
                        return response("image_task_unknown", 409)
                    break
                await asyncio.sleep(poll_interval)

            while True:
                task = await asyncio.to_thread(store.get_task, PROVIDER_SCOPE, task_id)
                if task["state"] == "artifacts_ready":
                    break
                if task["state"] in {"failed", "canceled", "expired"}:
                    return response("image_task_failed_after_admission", 409)
                if loop.time() >= deadline:
                    return response("image_task_unknown", 409)
                await asyncio.sleep(poll_interval)

            receipt_id = task["receipt_id"]
            receipt = await asyncio.to_thread(store.get_receipt, PROVIDER_SCOPE, receipt_id)
            if (receipt["task_id"] != task_id or receipt["attempt_id"] != task["attempt_id"]
                    or receipt["delivery_ack"] not in {"pending", "accepted"} or receipt["execution_profile_id"] != PROFILE):
                return response("provider_receipt_mismatch", 409)
            image, media_type = await asyncio.to_thread(store.get_artifact_content, PROVIDER_SCOPE, receipt["artifact_id"])
            if len(image) != receipt["size"] or media_type != receipt["mime_type"] or not media_type.startswith("image/"):
                return response("provider_artifact_mismatch", 409)
            image, delivered_size = await asyncio.to_thread(image_delivery, image, output_format, encode_format=True)
        except DomainError as exc:
            if exc.code == "image_output_mismatch":
                return response(exc.code, 409)
            return response("image_task_unknown", 409)
        except (OSError, sqlite3.Error):
            # Preserve the existing facade's post-admission status class so
            # an upstream 5xx policy cannot start another paid generation.
            return response("image_task_unknown", 409)

        async def ack():
            await asyncio.to_thread(store.ack_receipt, PROVIDER_SCOPE, receipt_id, {
                "client_receipt_id": "facade-" + task_id, "decision": "accepted",
                "reason_code": "sub2api_image_response_sent",
            })

        return DeliveryResponse({"created": int(time.time()), "output_format": output_format,
                                 "size": delivered_size,
                                 "data": [{"b64_json": base64.b64encode(image).decode("ascii")}]}, ack)

    def api_replay(execution):
        status, body = execution
        if body is None:
            return response("image_task_unknown" if status is None else "image_response_expired", 409)
        return Response(body, status_code=status, media_type="application/json", headers={"Cache-Control": "no-store"})

    return app
