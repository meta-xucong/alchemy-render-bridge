"""Isolated Chromium acceptance with the existing Alchemy SSO handlers."""
import ast
import asyncio
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import socket
import sqlite3
import subprocess
import sys
import time
from types import ModuleType, SimpleNamespace

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
import httpx
import pytest
import uvicorn

from render_bridge.account_binding import AlchemyNodeAccountStatusClient
from render_bridge.agent.pool_node import _load_enrollment
from render_bridge.domain import BridgeStore
from render_bridge.provider_binding_aiself import (
    AISELF_LOGIN, SESSION_COOKIE, AiselfClaimOwners, BindingDevice, install_aiself_provider_binding_ui,
)
from render_bridge.provider_binding_ui import PAIR
from render_bridge.provider_pool import PROFILE, ProviderPoolStore, SponsoredNode
from render_bridge.provider_pool_api import create_provider_pool_app

from test_provider_pool import alchemy_routes, local_client


OWNERS = {"a": 2101, "b": 2102}


def install_veyra_fixture(alchemy, alchemy_v2, portal):
    settings = SimpleNamespace(veyra_auth_enabled=True, veyra_sub2api_base_url="https://aiself.invalid",
        veyra_session_cookie_name=SESSION_COOKIE, veyra_session_cookie_secure=False,
        veyra_session_ttl_seconds=1800, veyra_request_retry_attempts=1, veyra_request_timeout_seconds=1,
        veyra_internal_token=token_urlsafe(32), veyra_session_secret="isolated-restart-veyra-session-secret")
    name = "app"
    package = ModuleType(name)
    package.__path__ = []
    config = ModuleType(name + ".config")
    config.settings = settings
    sys.modules.update({name: package, config.__name__: config})
    path = alchemy_v2 / "services" / "veyra_auth.py"
    spec = importlib.util.spec_from_file_location(name + ".services.veyra_auth", path)
    veyra = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = veyra
    spec.loader.exec_module(veyra)
    veyra._bridge_transport_for_attempt = lambda attempt: httpx.ASGITransport(app=portal)

    # Load the real route bodies without booting image, database or wallet services.
    path = alchemy_v2 / "main.py"
    names = {"veyra_login", "veyra_me", "_set_veyra_session_cookie",
             "_veyra_session_token_from_request", "_veyra_user_id_from_request"}
    module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    routes = [node for node in module.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
              and node.name in names]
    assert {node.name for node in routes} == names
    namespace = vars(veyra).copy()
    namespace.update(app=alchemy, Request=Request, Response=Response, Header=Header, HTTPException=HTTPException)
    exec(compile(ast.Module(body=routes, type_ignores=[]), str(path), "exec"), namespace)
    return namespace["_veyra_user_id_from_request"], veyra


def fixture_process(root, port, interruption):
    origin = f"http://127.0.0.1:{port}"
    parent = BridgeStore(root / "alchemy-pool.sqlite3", root / "alchemy-objects",
                         enabled_profiles=(PROFILE,), dispatch_mode="node_pull", shared_pool_enabled=True)
    pool = ProviderPoolStore(root / "provider-pool.sqlite3", root / "provider-objects")
    alchemy, portal = FastAPI(), FastAPI()
    claim_owners, tickets, devices, sponsors = AiselfClaimOwners(), {}, {}, {}
    secret = "isolated-provider-restart-signing-secret"
    reader = AlchemyNodeAccountStatusClient(signing_secret=secret, transport=httpx.ASGITransport(app=alchemy))
    session_user, veyra = install_veyra_fixture(alchemy, Path(os.environ["ALCHEMY_VEYRA_V2_SOURCE"]), portal)

    @portal.post("/api/veyra/internal/login-ticket/exchange")
    async def exchange_ticket(body: dict):
        owner = tickets.pop(body["ticket"], None)
        if owner is None:
            raise HTTPException(401)
        return {"data": {"user_id": owner, "intent": "alchemy"}}

    @portal.get("/api/veyra/internal/users/{owner}/account")
    async def load_user(owner: int):
        suffix = next((key for key, account in OWNERS.items() if owner == account), None)
        if suffix is None:
            raise HTTPException(404)
        return {"data": {"user_id": owner, "email": f"aiself-{suffix}@example.test", "status": "active"}}

    async def rewards():
        return {"available": True,
                "nodes": parent.shared_node_reward_metrics()["nodes"] + pool.shared_node_reward_metrics()["nodes"]}

    async def approval(digest):
        result = pool.shared_reward_claim_approval(digest) or parent.shared_reward_claim_approval(digest)
        return {"available": True, **result} if result else None

    with pytest.MonkeyPatch.context() as patch:
        install_rewards = alchemy_routes.__wrapped__(patch)
        install_rewards(alchemy, session_user=session_user, account_loader=veyra.VeyraSub2APIClient().account,
                        auth_enabled=lambda: True, reward_metrics_loader=rewards, reward_claim_approval_loader=approval,
                        node_binding_status_secret=secret, database_path=root / "aiself-rewards.sqlite3")

    config_path = root / "fixture-devices.json"
    if config_path.exists():
        state = json.loads(config_path.read_text(encoding="utf-8"))
    else:
        parent_pool = parent.create_shared_pool("Isolated Alchemy nodes")["pool_id"]
        state = {}
        for suffix, owner in OWNERS.items():
            invite = parent.create_shared_invite(parent_pool, "node", profiles=[PROFILE])["invite_code"]
            node = parent.enroll_shared_node(invite, "alchemy-" + suffix, "parent-" + suffix,
                                             [PROFILE], accept_shared_data=True)
            identity = parent.shared_node_from_token(node["node_token"])
            state[suffix] = {"parent_token": node["node_token"], "secret": os.urandom(32).hex(),
                             "code": pool.issue_node_invite(SponsoredNode(identity, owner))["invite_code"]}
        config_path.write_text(json.dumps(state), encoding="utf-8")
    for suffix, owner in OWNERS.items():
        data = state[suffix]
        token = data["parent_token"]
        identity = parent.shared_node_from_token(token)
        sponsors[token] = SponsoredNode(identity, owner)
        devices[owner] = BindingDevice(identity, token, "provider-" + suffix, "worker-" + suffix,
                                        root / ("worker-" + suffix), bytes.fromhex(data["secret"]))

    async def device_for(owner):
        return devices.get(owner)

    async def resolve_sponsor(token):
        sponsor = sponsors.get(token)
        if sponsor is None or parent.shared_node_from_token(token) != sponsor.identity:
            return None
        status = await reader.status_for(sponsor.identity)
        return sponsor if status["bound"] and status["account_user_id"] == sponsor.owner else None

    async def confirm_parent(device, challenge):
        parent.confirm_shared_reward_claim(device.parent, challenge)

    app = create_provider_pool_app(pool, provider_token="fixture-restart-provider", control_token="fixture-restart-control",
        reward_read_token="fixture-restart-rewards", resolve_sponsor=resolve_sponsor,
        resolve_claim_owner=claim_owners.owner, account_binding_loader=reader.status_for)
    install_aiself_provider_binding_ui(app, provider=local_client(app, origin), device_for=device_for,
        parent_status=reader.status_for, confirm_parent=confirm_parent, claim_owners=claim_owners,
        browser_origin=origin, alchemy_transport=httpx.ASGITransport(app=alchemy))

    @app.get("/fixture/alchemy")
    async def portal_callback(account: str):
        ticket = token_urlsafe(32)
        tickets[ticket] = OWNERS[account]
        return RedirectResponse("/?ticket=" + ticket)

    @app.get("/")
    async def alchemy_entry(ticket: str):
        return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><p>交换登录票据</p>
            <script>fetch('/api/v2/veyra/login', {{method:'POST', headers:{{'Content-Type':'application/json'}},
              body:JSON.stringify({{ticket:{json.dumps(ticket)}}})}}).then(r => {{
              if (r.ok) history.replaceState(null, '', '/fixture/signed-in');
              document.querySelector('p').textContent = r.ok ? 'Alchemy 测试工作台' : '登录失败';
            }})</script>""")

    @app.post("/api/v2/veyra/login")
    async def exchange_as_browser(request: Request):
        async with local_client(alchemy, "https://alchemy.aiself.vip") as upstream:
            result = await upstream.post("/api/v2/veyra/login", json=await request.json())
        return Response(result.content, status_code=result.status_code, headers=dict(result.headers))

    @app.get("/fixture/ready")
    async def ready():
        return {"ready": True}

    @app.middleware("http")
    async def lose_response(request: Request, call_next):
        if interruption == "response" and request.url.path == PAIR + "/enroll":
            response = await call_next(request)
            if response.status_code == 200:
                (root / "response-interrupted").touch()
                await asyncio.Event().wait()
            return response
        if interruption == "enable" and request.url.path == PAIR + "/binding/enable":
            if any(row["node_id"] == "provider-b" for row in alchemy.state.node_reward_account_store.list_all_bindings()):
                (root / "enable-interrupted").touch()
                await asyncio.Event().wait()
        return await call_next(request)

    uvicorn.run(app, host="127.0.0.1", port=port, lifespan="off", access_log=False, log_level="error")


@contextmanager
def isolated_process(root, port, interruption="none"):
    with (root / ("server-" + interruption + ".log")).open("a", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, __file__, str(root), str(port), interruption],
                                   stdout=log, stderr=log)
        try:
            def ready():
                assert process.poll() is None, f"Fixture exited, see {log.name}"
                try:
                    return httpx.get(f"http://127.0.0.1:{port}/fixture/ready", timeout=0.2, trust_env=False).is_success
                except httpx.HTTPError:
                    return False

            wait_until(ready)
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(10)


def wait_until(condition, seconds=12, pause=None):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "Timed out waiting for isolated fixture"
        if pause is None:
            time.sleep(0.04)
        else:
            pause(40)


def counts(root):
    with sqlite3.connect(root / "provider-pool.sqlite3") as con:
        paired = con.execute("SELECT COUNT(*) FROM shared_invites WHERE consumed IS NOT NULL").fetchone()[0]
        nodes = con.execute("SELECT COUNT(*) FROM shared_nodes").fetchone()[0]
        active = con.execute("SELECT COUNT(*) FROM provider_pool_bindings").fetchone()[0]
        jobs = con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    with sqlite3.connect(root / "aiself-rewards.sqlite3") as con:
        bindings = dict(con.execute("SELECT node_id,user_id FROM node_reward_node_bindings"))
    return paired, nodes, active, jobs, bindings


def test_aiself_sign_in_and_resume_across_process_death(tmp_path):
    chrome = os.getenv("RENDERBRIDGE_UI_TEST_CHROME")
    if not (chrome and os.getenv("ALCHEMY_NODE_REWARD_SOURCE") and os.getenv("ALCHEMY_VEYRA_V2_SOURCE")):
        pytest.skip("Set the Chromium and Alchemy source paths for isolated SSO and restart acceptance")
    playwright = pytest.importorskip("playwright.sync_api")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    artifacts = os.getenv("RENDERBRIDGE_UI_TEST_ARTIFACTS")

    def sign_in(browser, account):
        context = browser.new_context()
        context.route(re.compile(re.escape(AISELF_LOGIN) + "$"), lambda route: route.fulfill(
            status=302, headers={"Location": origin + "/fixture/alchemy?account=" + account}))
        page = context.new_page()
        page.set_default_timeout(7000)
        page.goto(origin + "/binding/")
        page.get_by_role("link", name="使用 aiself 登录").click()
        with context.expect_page() as login:
            page.get_by_role("link", name="打开 aiself 登录").click()
        playwright.expect(login.value.get_by_text("Alchemy 测试工作台")).to_be_visible()
        login.value.close()
        assert any(cookie["httpOnly"] and cookie["name"] == SESSION_COOKIE for cookie in context.cookies())
        page.get_by_role("link", name="登录后继续").click()
        playwright.expect(page.get_by_text(f"aiself-{account}@example.test")).to_be_visible()
        return context, page

    with playwright.sync_playwright() as driver:
        with driver.chromium.launch(executable_path=chrome, headless=True, args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"]) as browser:
            for suffix, failpoint in (("a", "response"), ("b", "enable")):
                with isolated_process(tmp_path, port, failpoint) as process:
                    context, page = sign_in(browser, suffix)
                    page.get_by_role("button", name="绑定 Alchemy 节点").click()
                    state = json.loads((tmp_path / "fixture-devices.json").read_text(encoding="utf-8"))
                    if suffix == "b":
                        other = _load_enrollment(tmp_path / "worker-a")
                        with httpx.Client(base_url=origin, trust_env=False) as client:
                            wrong_owner = client.get(PAIR + "/binding/enrollment", headers={
                                "X-Alchemy-Node-Token": state["b"]["parent_token"],
                                "Authorization": "Bearer " + other["node_token"],
                            })
                        assert wrong_owner.status_code == 403
                    page.get_by_label("404token 节点码").fill(state[suffix]["code"])
                    page.get_by_role("checkbox").check()
                    with page.expect_request(lambda req: req.method == "POST" and req.url == origin + "/binding/provider"):
                        page.get_by_role("button", name="绑定节点", exact=True).click(no_wait_after=True)
                    wait_until((tmp_path / (failpoint + "-interrupted")).exists, pause=page.wait_for_timeout)
                    process.kill()
                    process.wait(10)
                    if suffix == "b":
                        context.close()
                paired, nodes, active, jobs, bindings = counts(tmp_path)
                assert (paired, nodes, active, jobs) == ((1, 1, 0, 0) if suffix == "a" else (2, 2, 1, 0))
                assert (("provider-" + suffix) in bindings) == (suffix == "b")
                assert (tmp_path / ("worker-" + suffix) / "shared-node.json").exists() == (suffix == "b")

                with isolated_process(tmp_path, port):
                    if suffix == "a":
                        other, wrong_page = sign_in(browser, "b")
                        playwright.expect(wrong_page.get_by_role("button", name="继续绑定")).to_have_count(0)
                        other.close()
                    if suffix == "a":
                        page.goto(origin + "/binding/")
                        playwright.expect(page.get_by_text("aiself-a@example.test")).to_be_visible()
                    else:
                        context, page = sign_in(browser, suffix)
                    continue_button = page.get_by_role("button", name="继续绑定")
                    playwright.expect(continue_button).to_be_visible()
                    playwright.expect(page.get_by_label("404token 节点码")).to_have_count(0)
                    if artifacts:
                        page.screenshot(path=str(Path(artifacts) / f"aiself-resume-{suffix}.png"))
                    stale_tab = context.new_page()
                    stale_tab.goto(origin + "/binding/")
                    continue_button.click()
                    playwright.expect(page.get_by_role("status")).to_have_text("已绑定")
                    stale_tab.get_by_role("button", name="继续绑定").click()
                    playwright.expect(stale_tab.get_by_role("status")).to_have_text("已绑定")
                    stale_tab.close()
                    page.reload()
                    playwright.expect(page.get_by_role("status")).to_have_text("已绑定")
                    assert "brg_node_" not in page.content()
                    if artifacts:
                        page.screenshot(path=str(Path(artifacts) / f"aiself-bound-{suffix}.png"))
                    context.close()
                    worker = _load_enrollment(tmp_path / ("worker-" + suffix))
                    with httpx.Client(base_url=origin, trust_env=False) as client:
                        node = client.get("/bridge/node/v2/status", headers={"Authorization": "Bearer " + worker["node_token"]})
                    assert node.json()["account_binding"]["account_user_id"] == OWNERS[suffix]
            with isolated_process(tmp_path, port):
                context, page = sign_in(browser, "b")
                playwright.expect(page.get_by_role("status")).to_have_text("已绑定")
                context.close()
    assert counts(tmp_path) == (2, 2, 2, 0, {
        "alchemy-a": 2101, "provider-a": 2101, "alchemy-b": 2102, "provider-b": 2102})
    with sqlite3.connect(tmp_path / "aiself-rewards.sqlite3") as con:
        assert con.execute("""SELECT user_id,COUNT(*) FROM node_reward_binding_challenges
                              GROUP BY user_id ORDER BY user_id""").fetchall() == [(2101, 2), (2102, 2)]


if __name__ == "__main__":
    fixture_process(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
