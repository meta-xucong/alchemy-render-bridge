"""Browser acceptance with real local views, two device states and temporary stores."""
import asyncio
from contextlib import ExitStack, contextmanager
import importlib.util
import json
import os
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
import httpx
import pytest
import uvicorn

from render_bridge.account_binding import AlchemyNodeAccountStatusClient
from render_bridge.agent.pool_client import PoolNodeHTTPClient
from render_bridge.agent.pool_node import _load_enrollment, _save_enrollment
from render_bridge.domain import BridgeStore
from render_bridge.provider_binding_ui import BindingSession, install_provider_binding_ui
from render_bridge.provider_pool import PROFILE, ProviderPoolStore, SponsoredNode
from render_bridge.provider_pool_api import create_provider_pool_app

from test_provider_pool import alchemy_routes, auth, local_client


@contextmanager
def serve(app):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    url = "http://127.0.0.1:" + str(listener.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", lifespan="off"))
    runner = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    runner.start()
    try:
        deadline = time.monotonic() + 8
        while not server.started:
            assert runner.is_alive() and time.monotonic() < deadline, "Fixture did not listen"
            time.sleep(0.01)
        yield url
    finally:
        server.should_exit = True
        runner.join(10)
        listener.close()
        assert not runner.is_alive()


def dashboard_module():
    path = Path(__file__).resolve().parents[1] / "launcher" / "provider_stats.py"
    spec = importlib.util.spec_from_file_location("provider_stats_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dashboard_only_links_to_opt_in_binding_origins():
    module = dashboard_module()
    assert ">绑定节点</a>" not in module.render_page()
    assert ">绑定节点</a>" not in module.render_page("https://example.invalid/binding/")
    assert ">绑定节点</a>" not in module.render_page("https://alchemy.aiself.vip/binding/?unexpected=1")
    assert 'href="https://alchemy.aiself.vip/binding/"' in module.render_page("https://alchemy.aiself.vip/binding/")
    assert ">绑定节点</a>" not in module.render_page("http://127.0.0.1:3001/binding/?unexpected=1")
    assert 'href="http://127.0.0.1:3001/binding/"' in module.render_page("http://127.0.0.1:3001/binding/")
    header, main = module.render_page(local_binding=True).split("</header>", 1)
    assert 'id="node-binding-link"' in header
    assert 'href="/binding/"' in header
    assert 'id="node-binding-link"' not in main


def setup(app_stack, tmp_path, alchemy_routes):
    parent = BridgeStore(tmp_path / "alchemy-pool.sqlite3", tmp_path / "alchemy-objects",
                         enabled_profiles=(PROFILE,), dispatch_mode="node_pull", shared_pool_enabled=True)
    pool = ProviderPoolStore(tmp_path / "404-pool.sqlite3", tmp_path / "404-objects")
    app_stack.callback(parent.close)
    app_stack.callback(pool.close)
    parent_id = parent.create_shared_pool("Alchemy test nodes")["pool_id"]
    aiself = FastAPI()
    users = {"a": 2101, "b": 2102}
    sessions, claims, sponsors, invite_codes = {}, {}, {}, {}
    fail_enable = {"once": False}
    secret = "ui-fixture-node-binding-secret"
    reader = AlchemyNodeAccountStatusClient(signing_secret=secret, transport=httpx.ASGITransport(app=aiself))

    async def rewards():
        return {"available": True, "nodes": parent.shared_node_reward_metrics()["nodes"]
                + pool.shared_node_reward_metrics()["nodes"]}

    async def reward_approval(digest):
        approved = pool.shared_reward_claim_approval(digest)
        if approved is None:
            approved = parent.shared_reward_claim_approval(digest)
            if approved is not None:
                approved["rewardable_images"] = 0
        return {"available": True, **approved} if approved else None

    alchemy_routes(aiself, session_user=lambda request, authorization: users.get((authorization or "").removeprefix("Bearer fixture-")),
        account_loader=lambda user_id: SimpleNamespace(user_id=user_id, status="active"), auth_enabled=lambda: True,
        reward_metrics_loader=rewards, reward_claim_approval_loader=reward_approval,
        node_binding_status_secret=secret, database_path=tmp_path / "aiself.sqlite3")

    async def resolve_sponsor(token):
        expected = sponsors.get(token)
        if expected is None or parent.shared_node_from_token(token) != expected.identity:
            return None
        status = await reader.status_for(expected.identity)
        return expected if status["bound"] and status["account_user_id"] == expected.owner else None

    async def claim_owner(challenge):
        return claims.get(challenge)

    app = create_provider_pool_app(pool, provider_token="fixture-provider-secret", control_token="fixture-control-secret",
        reward_read_token="fixture-reward-secret", resolve_sponsor=resolve_sponsor,
        resolve_claim_owner=claim_owner, account_binding_loader=reader.status_for)
    provider = local_client(app)

    for suffix, owner in users.items():
        invite = parent.create_shared_invite(parent_id, "node", profiles=[PROFILE])["invite_code"]
        node = parent.enroll_shared_node(invite, f"alchemy-{suffix}", f"exe-{suffix}", [PROFILE], accept_shared_data=True)
        token = node["node_token"]
        sponsors[token] = SponsoredNode(parent.shared_node_from_token(token), owner)
        invite_codes[suffix] = pool.issue_node_invite(sponsors[token])["invite_code"]
        client = local_client(aiself, "https://alchemy.aiself.vip")
        client.headers.update({**auth("fixture-" + suffix), "X-Alchemy-UI": "node-rewards"})
        sessions[suffix] = BindingSession("aiself 测试账号 " + suffix.upper(), client, token,
                                          f"404token-{suffix}", f"worker-{suffix}")

    async def session_for(request):
        return sessions.get(request.cookies.get("isolated-binding-session"))

    async def is_alchemy_bound(session):
        return await resolve_sponsor(session.parent_token) is not None

    async def bind_alchemy(session):
        result = await session.alchemy.post("/api/account/node-rewards/claims", json={})
        result.raise_for_status()
        code = result.json()["challenge"]
        parent.confirm_shared_reward_claim(sponsors[session.parent_token].identity, code)
        result = await session.alchemy.post("/api/account/node-rewards/bindings", json={"challenge": code})
        result.raise_for_status()

    async def register_claim(session, challenge):
        claims[challenge] = sponsors[session.parent_token].owner

    async def save_enrollment(session):
        await asyncio.to_thread(_save_enrollment, tmp_path / session.node_id, {
            "url": address, "pool_id": session.enrolled_pool, "node_id": session.node_id,
            "executor_instance": session.executor_instance, "profiles": [PROFILE],
            "node_token": session.enrolled_token,
        })

    install_provider_binding_ui(app, provider=provider, session_for=session_for, is_alchemy_bound=is_alchemy_bound,
                                bind_alchemy=bind_alchemy, register_claim=register_claim,
                                save_enrollment=save_enrollment, sign_in_path="/fixture-sign-in")

    @app.get("/fixture-sign-in")
    async def choose_test_account():
        return HTMLResponse('<h1>隔离 aiself 登录</h1><form method="post" action="/fixture-sign-in/a"><button>测试账号 A</button></form>'
                            '<form method="post" action="/fixture-sign-in/b"><button>测试账号 B</button></form>')

    @app.post("/fixture-sign-in/{name}")
    async def sign_in(name: str):
        if name not in sessions:
            return HTMLResponse("Unknown fixture", status_code=404)
        response = RedirectResponse("/binding/", status_code=303)
        response.set_cookie("isolated-binding-session", name, httponly=True, samesite="strict")
        return response

    @app.middleware("http")
    async def fail_next_enable(request: Request, call_next):
        if fail_enable["once"] and request.url.path == "/bridge/provider-pool/v1/binding/enable":
            fail_enable["once"] = False
            return JSONResponse({"error": {"code": "fixture_interruption"}}, status_code=503)
        return await call_next(request)

    address = app_stack.enter_context(serve(app))
    module = dashboard_module()
    config = tmp_path / "provider-stats.json"
    config.write_text(json.dumps({"binding_page": address + "/binding/"}), encoding="utf-8")
    client = module.ProviderStatsClient(config)
    client.fetch = lambda: {"binding_id": "isolated", "metrics": {}, "service": {"worker": "unknown"}}
    server, thread, dashboard = module.start_provider_stats_server(client, 0)

    def stop_dashboard():
        server.shutdown()
        server.server_close()
        thread.join(5)

    app_stack.callback(stop_dashboard)
    return dashboard, pool, aiself, invite_codes, fail_enable


def test_two_new_users_finish_binding_in_real_browser(tmp_path, alchemy_routes):
    playwright = pytest.importorskip("playwright.sync_api")
    chrome = os.getenv("RENDERBRIDGE_UI_TEST_CHROME")
    if not chrome:
        pytest.skip("Set RENDERBRIDGE_UI_TEST_CHROME to a Chromium browser executable")
    with ExitStack() as stack:
        dashboard, pool, aiself, codes, interruption = setup(stack, tmp_path, alchemy_routes)
        with playwright.sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=chrome, headless=True, args=["--disable-background-networking"])
            try:
                for suffix in ("a", "b"):
                    size = {"width": 1280, "height": 820} if suffix == "a" else {"width": 390, "height": 844}
                    context = browser.new_context(viewport=size)
                    page = context.new_page()
                    page.set_default_timeout(5000)
                    page.on("pageerror", lambda error: pytest.fail(str(error)))
                    page.goto(dashboard)
                    page.get_by_role("link", name="绑定节点", exact=True).click()
                    page.get_by_role("link", name="使用 aiself 登录").click()
                    page.get_by_role("button", name=f"测试账号 {suffix.upper()}").click()
                    playwright.expect(page.get_by_text(f"aiself 测试账号 {suffix.upper()}")).to_be_visible()
                    page.get_by_role("button", name="绑定 Alchemy 节点").click()
                    field = page.get_by_label("404token 节点码")
                    playwright.expect(field, page.locator("body").inner_text()).to_be_visible()
                    field.fill(codes["b" if suffix == "a" else "a"])
                    page.get_by_role("checkbox").check()
                    page.get_by_role("button", name="绑定节点", exact=True).click()
                    playwright.expect(page.get_by_role("alert")).to_contain_text("不匹配" if suffix == "a" else "已使用")
                    field.fill(codes[suffix])
                    page.get_by_role("checkbox").check()
                    if suffix == "b":
                        interruption["once"] = True
                    page.get_by_role("button", name="绑定节点", exact=True).click()
                    if suffix == "b":
                        playwright.expect(page.get_by_role("alert")).to_contain_text("连接中断")
                        page.reload()
                        playwright.expect(field).to_have_count(0)
                        page.get_by_role("button", name="继续绑定").click()
                    playwright.expect(page.get_by_role("status")).to_have_text("已绑定")
                    page.reload()
                    playwright.expect(page.get_by_role("status")).to_have_text("已绑定")
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                    assert "brg_node_" not in page.content()
                    artifacts = os.getenv("RENDERBRIDGE_UI_TEST_ARTIFACTS")
                    if artifacts:
                        page.screenshot(path=str(Path(artifacts) / f"binding-success-{suffix}.png"))
                    context.close()
            finally:
                browser.close()
        nodes = pool.shared_node_reward_metrics()["nodes"]
        assert {item["node_id"] for item in nodes} == {"404token-a", "404token-b"}
        bindings = aiself.state.node_reward_account_store.list_all_bindings()
        assert {item["node_id"]: item["user_id"] for item in bindings} == {
            "alchemy-a": 2101, "404token-a": 2101, "alchemy-b": 2102, "404token-b": 2102}
        for suffix, owner in (("a", 2101), ("b", 2102)):
            state = _load_enrollment(tmp_path / ("404token-" + suffix))
            worker = PoolNodeHTTPClient(state["url"], state["node_token"])
            try:
                status = worker.status()
                assert status["node"]["node_id"] == state["node_id"]
                assert status["account_binding"]["account_user_id"] == owner
                worker.heartbeat("available", [PROFILE], profile_health=[{
                    "profile_id": PROFILE, "profile_revision": "1", "report_revision": 1,
                    "health": "available", "reason_code": "ready", "evidence_kind": "account_status"}])
                assert worker.next_task() is None
                assert worker.status()["node"]["availability"] == "available"
            finally:
                worker.close()
