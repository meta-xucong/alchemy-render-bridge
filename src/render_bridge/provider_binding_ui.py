"""Server-rendered 404token pairing for an authenticated, device-bound browser."""
import asyncio
from dataclasses import dataclass, field
from hmac import compare_digest
from html import escape
import re
from secrets import token_urlsafe
from urllib.parse import parse_qs

import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse


PAIR = "/bridge/provider-pool/v1"
REWARDS = "/api/account/node-rewards"
PAGE = "/binding/"
MESSAGES = {
    "invite_invalid": "找不到这个节点码，请核对后重试。",
    "invite_expired": "节点码已过期，请向管理员申请新码。",
    "invite_consumed": "这个节点码已使用，请核对是否为本机申请的节点码。",
    "alchemy_binding_mismatch": "这个节点码与当前 aiself 账号或电脑不匹配。",
    "required": "请粘贴节点码，并确认开启共享执行。",
    "unavailable": "绑定服务暂时不可用，请重试。",
    "continue": "节点已登记。确认账号时连接中断，点「继续绑定」即可。",
    "bind_alchemy": "Alchemy 绑定暂未确认，请重试。",
}


@dataclass
class BindingSession:
    """Private state provided by the trusted device and aiself session adapter."""

    account_label: str
    alchemy: httpx.AsyncClient
    parent_token: str = field(repr=False)
    node_id: str
    executor_instance: str
    csrf: str = field(default_factory=lambda: token_urlsafe(24), repr=False)
    enrolled_token: str | None = field(default=None, repr=False)
    enrolled_pool: str | None = None
    enrollment_saved: bool = False
    linked: bool = False
    notice: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


def render_binding(session, alchemy_bound, sign_in_path):
    if session is None:
        content = f'<p>先登录 aiself，再把 404token 节点关联到该账号。</p><a class="action" href="{escape(sign_in_path)}">使用 aiself 登录</a>'
    else:
        csrf = f'<input type="hidden" name="csrf" value="{escape(session.csrf)}">'
        content = f'<dl><dt>aiself 账号</dt><dd>{escape(session.account_label)}</dd></dl>'
        notice = MESSAGES.get(session.notice)
        if notice:
            content += f'<p class="notice" role="alert">{notice}</p>'
        if alchemy_bound is None:
            content += f'<p role="alert">暂时无法核对 Alchemy 绑定。</p><a class="action" href="{PAGE}">重新检查</a>'
        elif not alchemy_bound:
            content += f'''<p>先把这台电脑的 Alchemy 节点绑定到当前账号。</p>
                <form method="post" action="{PAGE}alchemy">{csrf}<button>绑定 Alchemy 节点</button></form>'''
        elif session.linked:
            content += f'''<p class="success" role="status">已绑定</p><p>节点 {escape(session.node_id)} 已关联到当前账号。
                Worker 连接且 Codex 就绪后可以接单。</p><p>切回「404token / Sub2API」可查看 Worker 状态。</p>'''
        elif session.enrolled_token:
            content += f'''<p>节点已登记，继续确认 aiself 归属。</p>
                <form method="post" action="{PAGE}provider">{csrf}<button>继续绑定</button></form>'''
        else:
            content += f'''<p>Alchemy 节点已绑定。粘贴管理员给这台电脑的一次性节点码。</p>
                <form method="post" action="{PAGE}provider">{csrf}
                    <label for="node-code">404token 节点码</label>
                    <input id="node-code" name="code" autocomplete="off" spellcheck="false" maxlength="256" required>
                    <label class="check"><input type="checkbox" name="consent" value="yes" required>
                    我同意本节点接收 404token 任务。</label>
                    <button>绑定节点</button>
                </form>'''
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>404token 节点绑定</title>
<style>
*{{box-sizing:border-box}} body{{margin:0;background:#edf4f9;color:#182536;font:16px/1.55 system-ui,sans-serif}}
main{{max-width:560px;margin:clamp(20px,8vh,84px) auto;padding:clamp(18px,5vw,34px);background:#fff;
border:1px solid #d1e0e9;border-radius:18px;box-shadow:0 12px 36px #24405c12}}
h1{{margin:0;font-size:27px}}p{{margin:14px 0}}dl{{display:flex;gap:10px;align-items:baseline;margin:18px 0}}
dt{{color:#445c70}}dd{{margin:0;font-weight:650;overflow-wrap:anywhere}}
.notice,.success{{padding:10px 12px;border-radius:8px;background:#fff2df;color:#64390e}}
.success{{background:#e5f6ec;color:#174d32;font-weight:650}}
form{{display:grid;gap:11px}}input:not([type=checkbox]){{width:100%;min-height:44px;border:1px solid #829aaf;
border-radius:8px;padding:8px 11px;font:inherit}}.check{{display:flex;gap:8px;align-items:center}}
button,.action{{display:inline-block;justify-self:start;min-height:44px;border:0;border-radius:8px;
background:#174977;color:#fff;padding:10px 17px;font:inherit;text-decoration:none;cursor:pointer}}
:focus-visible{{outline:3px solid #0168b4;outline-offset:3px}}@media(max-width:600px){{main{{margin-left:12px;margin-right:12px}}}}
</style></head><body><main><h1>404token 节点绑定</h1>{content}</main></body></html>'''


def install_provider_binding_ui(app, *, provider, session_for, is_alchemy_bound,
                                bind_alchemy, register_claim, save_enrollment, sign_in_path):
    """Mount only where the server supplies device and aiself session adapters."""
    if not re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9/_-]*", sign_in_path):
        raise ValueError("Use a same-origin aiself sign-in path")
    background = set()

    @app.get(PAGE)
    async def page(request: Request):
        session = await session_for(request)
        try:
            alchemy_bound = session is not None and await is_alchemy_bound(session)
        except httpx.HTTPError:
            alchemy_bound = None
        return HTMLResponse(render_binding(session, alchemy_bound, sign_in_path), headers={
            "Cache-Control": "no-store", "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                       "base-uri 'none'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff",
        })

    async def form(request):
        session = await session_for(request)
        expected_origin = f"{request.url.scheme}://{request.url.netloc}"
        if session is None or request.headers.getlist("origin") != [expected_origin]:
            return None, {}
        if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/x-www-form-urlencoded":
            return None, {}
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 4096:
                return None, {}
        try:
            fields = parse_qs(raw.decode("ascii"), keep_blank_values=True, max_num_fields=4)
        except (UnicodeError, ValueError):
            return None, {}
        csrf = fields.get("csrf", [])
        if len(csrf) != 1 or not csrf[0].isascii() or not compare_digest(csrf[0], session.csrf):
            return None, {}
        return session, fields

    @app.post(PAGE + "alchemy")
    async def original(request: Request):
        session, _ = await form(request)
        if session is None:
            return HTMLResponse("请从绑定页面重试。", status_code=403)
        async with session.lock:
            try:
                if not await is_alchemy_bound(session):
                    await bind_alchemy(session)
                session.notice = ""
            except httpx.HTTPError:
                session.notice = "bind_alchemy"
        return RedirectResponse(PAGE, status_code=303)

    @app.post(PAGE + "provider")
    async def pair(request: Request):
        session, fields = await form(request)
        if session is None:
            return HTMLResponse("请从绑定页面重试。", status_code=403)
        task = asyncio.create_task(complete_pairing(session, fields))
        background.add(task)
        task.add_done_callback(background.discard)
        return await asyncio.shield(task)

    async def complete_pairing(session, fields):
        async with session.lock:
            if session.linked:
                return RedirectResponse(PAGE, status_code=303)
            try:
                if not await is_alchemy_bound(session):
                    session.notice = "bind_alchemy"
                    return RedirectResponse(PAGE, status_code=303)
                parent = {"X-Alchemy-Node-Token": session.parent_token}
                if session.enrolled_token is None:
                    code = fields.get("code", [])
                    if len(code) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", code[0].strip()) or fields.get("consent") != ["yes"]:
                        session.notice = "required"
                        return RedirectResponse(PAGE, status_code=303)
                    result = await provider.post(PAIR + "/enroll", headers=parent, json={
                        "code": code[0].strip(), "node_id": session.node_id,
                        "executor_instance": session.executor_instance, "consent": True})
                    if not result.is_success:
                        error = result.json().get("error", {})
                        code = error.get("code")
                        session.notice = code if isinstance(code, str) and code in MESSAGES else "unavailable"
                        return RedirectResponse(PAGE, status_code=303)
                    enrolled = result.json()
                    session.enrolled_token, session.enrolled_pool = enrolled["node_token"], enrolled["pool_id"]
                if not session.enrollment_saved:
                    await save_enrollment(session)
                    session.enrollment_saved = True
                token = {**parent, "Authorization": "Bearer " + session.enrolled_token}
                checked = await provider.post(PAIR + "/binding/enable", headers=token)
                if checked.status_code == 409:
                    claim = await session.alchemy.post(REWARDS + "/claims", json={})
                    claim.raise_for_status()
                    challenge = claim.json()["challenge"]
                    await register_claim(session, challenge)
                    confirmation = await provider.post(PAIR + "/binding/confirm", headers=token,
                                                       json={"challenge": challenge})
                    confirmation.raise_for_status()
                    binding = await session.alchemy.post(REWARDS + "/bindings", json={"challenge": challenge})
                    binding.raise_for_status()
                    checked = await provider.post(PAIR + "/binding/enable", headers=token)
                checked.raise_for_status()
                if checked.json().get("bound") is not True:
                    raise ValueError("Binding was not confirmed")
                session.linked, session.notice = True, ""
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
                session.notice = "continue" if session.enrolled_token else "unavailable"
        return RedirectResponse(PAGE, status_code=303)
