"""Opt-in binding UI on the Alchemy origin, using its existing aiself session."""
import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import json
from pathlib import Path
import re
from time import monotonic
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import HTMLResponse
import httpx

from .account_binding import ALCHEMY_ACCOUNT_API
from .agent.pool_node import _load_enrollment, ensure_provider_enrollment
from .provider_binding_ui import BindingSession, PAGE, REWARDS, install_provider_binding_ui
from .provider_pool import PROFILE
from .shared_pool import SharedNodeIdentity


AISELF_LOGIN = "https://aiself.vip/_veyra/return?target=alchemy"
SESSION_COOKIE = "alchemy_veyra_session"
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")


@dataclass(frozen=True)
class BindingDevice:
    parent: SharedNodeIdentity
    parent_token: str = field(repr=False)
    node_id: str
    executor_instance: str
    state_dir: Path
    recovery_secret: bytes = field(repr=False)

    def __post_init__(self):
        if (not self.parent_token or not isinstance(self.recovery_secret, bytes) or len(self.recovery_secret) < 32
                or not _IDENTIFIER.fullmatch(self.node_id) or not _IDENTIFIER.fullmatch(self.executor_instance)):
            raise ValueError("Use a stable device identity and a private device recovery secret")


@dataclass
class _AiselfBindingSession(BindingSession):
    device: BindingDevice | None = field(default=None, repr=False)


class AiselfClaimOwners:
    """Short-lived, server-only owner attestations for Alchemy-issued binding challenges."""

    def __init__(self):
        self._claims = {}

    async def register(self, session, challenge):
        if type(session.account_id) is not int or not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge):
            raise ValueError("Invalid Alchemy challenge")
        now = monotonic()
        self._claims = {key: item for key, item in self._claims.items() if item[1] > now}
        self._claims[hashlib.sha256(challenge.encode("ascii")).digest()] = (session.account_id, now + 600)

    async def owner(self, challenge):
        item = self._claims.get(hashlib.sha256(challenge.encode("ascii")).digest())
        return item[0] if item is not None and item[1] > monotonic() else None


class _AiselfAccount:
    def __init__(self, token, transport):
        self._token = token
        self._transport = transport

    async def _send(self, method, path, **kwargs):
        # The browser session is forwarded to the fixed Alchemy HTTPS origin only.
        async with httpx.AsyncClient(base_url=ALCHEMY_ACCOUNT_API, trust_env=False,
                                     timeout=8, follow_redirects=False, transport=self._transport) as client:
            return await client.request(method, path, headers={
                "Authorization": "Bearer " + self._token,
                "X-Alchemy-UI": "node-rewards",
            }, **kwargs)

    async def whoami(self):
        return await self._send("GET", "/api/v2/veyra/me")

    async def post(self, path, **kwargs):
        if path not in (REWARDS + "/claims", REWARDS + "/bindings"):
            raise ValueError("Only binding endpoints can use this session")
        return await self._send("POST", path, **kwargs)


def _key(secret, purpose, values):
    payload = json.dumps([purpose, *values], separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(hmac.digest(secret, payload, "sha256")).decode("ascii").rstrip("=")


def install_aiself_provider_binding_ui(app, *, provider, device_for, parent_status, confirm_parent,
                                       claim_owners, browser_origin=ALCHEMY_ACCOUNT_API, alchemy_transport=None,
                                       sign_in_label="使用 aiself 登录",
                                       sign_in_help="先登录 aiself，再把 404token 节点关联到该账号。"):
    """Mount only /binding/ on the verified Alchemy origin alongside its existing login."""
    origin = urlsplit(browser_origin)
    if browser_origin != ALCHEMY_ACCOUNT_API and (
            alchemy_transport is None or origin.scheme != "http" or origin.hostname != "127.0.0.1"
            or origin.port is None or browser_origin != f"http://127.0.0.1:{origin.port}"):
        raise ValueError("The binding UI must use the Alchemy origin")
    locks = {}

    def on_origin(request):
        return str(request.base_url).rstrip("/") == browser_origin

    async def session_for(request):
        if not on_origin(request):
            return None
        token = request.cookies.get(SESSION_COOKIE, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token) or len(token) > 4096:
            return None
        account = _AiselfAccount(token, alchemy_transport)
        response = await account.whoami()
        if response.status_code in (401, 403):
            return None
        response.raise_for_status()
        user = response.json()["user"]
        owner = user["user_id"]
        if type(owner) is not int or owner <= 0 or user.get("status") != "active":
            return None
        label = str(user.get("email") or f"账号 {owner}")[:254]
        device = await device_for(owner)
        if device is None:
            return BindingSession(label, account, "", "", "", account_id=owner)
        identity = (owner, device.parent.pool_id, device.parent.node_id, device.parent.executor_instance,
                    device.node_id, device.executor_instance, str(provider.base_url))
        lock = locks.setdefault(identity, asyncio.Lock())
        recovery_token = "brg_node_" + _key(device.recovery_secret, "node-v1", identity)
        state_path = device.state_dir / "shared-node.json"
        if state_path.exists() or state_path.is_symlink():
            stored = await asyncio.to_thread(_load_enrollment, device.state_dir)
            if (stored["node_id"], stored["executor_instance"], stored["url"].rstrip("/")) != (
                    device.node_id, device.executor_instance, str(provider.base_url).rstrip("/")):
                raise ValueError("Existing worker enrollment does not match this device")
            # Pool still checks the account and parent ownership of an existing credential.
            recovery_token = stored["node_token"]
        return _AiselfBindingSession(
            label, account, device.parent_token, device.node_id, device.executor_instance,
            account_id=owner, lock=lock, device=device,
            csrf=_key(device.recovery_secret, "csrf-v1", [*identity, token]), recovery_token=recovery_token)

    async def is_alchemy_bound(session):
        status = await parent_status(session.device.parent)
        if status["available"] is not True:
            return None
        if status["bound"] is True and status["account_user_id"] != session.account_id:
            raise ValueError("Parent node belongs to another aiself account")
        return status["bound"] is True

    async def bind_alchemy(session):
        issued = await session.alchemy.post(REWARDS + "/claims", json={})
        issued.raise_for_status()
        challenge = issued.json()["challenge"]
        await confirm_parent(session.device, challenge)
        result = await session.alchemy.post(REWARDS + "/bindings", json={"challenge": challenge})
        result.raise_for_status()

    async def save_enrollment(session):
        await asyncio.to_thread(ensure_provider_enrollment, session.device.state_dir, {
            "url": str(provider.base_url).rstrip("/"), "pool_id": session.enrolled_pool,
            "node_id": session.node_id, "executor_instance": session.executor_instance,
            "profiles": [PROFILE], "node_token": session.enrolled_token,
        })

    @app.get(PAGE + "sign-in")
    async def sign_in(request: Request):
        if not on_origin(request):
            return HTMLResponse("请从 Alchemy 打开绑定页面。", status_code=403)
        return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
            <title>使用 aiself 登录</title></head><body><main><h1>使用 aiself 登录</h1>
            <p>在新标签页完成 aiself 登录。看到 Alchemy 工作台后回到这里继续。</p>
            <p><a href="{AISELF_LOGIN}" target="_blank" rel="noopener noreferrer">打开 aiself 登录</a></p>
            <p><a href="{PAGE}">登录后继续</a></p></main></body></html>""", headers={
                "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
                "X-Content-Type-Options": "nosniff",
            })

    install_provider_binding_ui(
        app, provider=provider, session_for=session_for, is_alchemy_bound=is_alchemy_bound,
        bind_alchemy=bind_alchemy, register_claim=claim_owners.register, save_enrollment=save_enrollment,
        sign_in_path=PAGE + "sign-in", expected_origin=browser_origin,
        sign_in_label=sign_in_label, sign_in_help=sign_in_help)
