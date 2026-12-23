"""No network clients or real executors. Optional Alchemy source is loaded read-only."""
import asyncio
import base64
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone
import importlib.util
from io import BytesIO
import json
import os
import sys
import time
from types import ModuleType, SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest
from PIL import Image

from render_bridge.account_binding import AlchemyNodeAccountStatusClient
from render_bridge.domain import BridgeStore, DomainError
from render_bridge.fake import fixture_png
from render_bridge.agent.pool_node import _load_enrollment
from render_bridge.agent.pool_client import PoolNodeHTTPClient
from render_bridge.provider_binding_desktop import BindingUnavailable, DesktopProviderBinding
from render_bridge.provider_pool import AUTO_BINDING_TTL, PROFILE, PROVIDER_BINDING, PROVIDER_SCOPE, ProviderPoolStore, SponsoredNode
from render_bridge.provider_pool_api import create_provider_pool_app
from render_bridge.provider_images_api import ImagesAPI
from render_bridge.shared_pool import SharedNodeIdentity


IMAGE = {"model": "gpt-image-2", "prompt": "Synthetic 404token image"}
PAIR = "/bridge/provider-pool/v1"
NODE = "/bridge/node/v2"
REWARDS = "/api/account/node-rewards"
CONTROL = "isolated-provider-operator"
REWARD_READ = "isolated-provider-rewards"
PROVIDER = "isolated-provider-client"


def auth(token):
    return {"Authorization": "Bearer " + token}


@pytest.fixture
def alchemy_routes(monkeypatch):
    source = os.environ.get("ALCHEMY_NODE_REWARD_SOURCE")
    if not source:
        pytest.skip("Set ALCHEMY_NODE_REWARD_SOURCE to verify against the existing Alchemy routes")
    namespace = "_aiself_provider_pool_fixture"
    for name in (namespace, namespace + ".integrations", namespace + ".integrations.render_bridge",
                 namespace + ".services"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    veyra = ModuleType(namespace + ".services.veyra_auth")
    veyra.VeyraAuthError = type("FixtureWalletError", (Exception,), {})
    monkeypatch.setitem(sys.modules, veyra.__name__, veyra)
    spec = importlib.util.spec_from_file_location(namespace + ".integrations.render_bridge.node_rewards", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.install_node_reward_account_routes


class FixtureGateway:
    """Existing 404token behavior under test, with a simulated backup."""
    def __init__(self, provider):
        self.provider = provider
        self.fallbacks = 0

    async def request(self, key, body=None):
        result = await self.provider.post("/v1/images/generations",
                                         headers={**auth(PROVIDER), "Idempotency-Key": key}, json=body or IMAGE)
        if result.status_code >= 500:
            self.fallbacks += 1
            return "backup", result
        return "renderbridge", result


def local_client(app, base_url="http://127.0.0.1"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


@pytest.mark.parametrize(("options", "status", "code"), [
    ({"quality": "high", "output_format": "png"}, 503, "bridge_busy_before_admission"),
    ({"size": "1024x1536"}, 503, "bridge_busy_before_admission"),
    ({"quality": "invalid", "output_format": "png"}, 400, "unsupported_image_request"),
    ({"size": "invalid"}, 400, "unsupported_image_request"),
    ({"output_format": []}, 422, "invalid_request"),
    ({"unknown_option": True}, 422, "invalid_request"),
])
def test_generation_options_only_allow_fallback_for_valid_unsupported_controls(tmp_path, monkeypatch, options, status, code):
    async def scenario(pool):
        def unexpected(*args, **kwargs):
            pytest.fail("Request classification must happen before task admission")

        monkeypatch.setattr(pool, "create_task", unexpected)
        app = create_provider_pool_app(pool, provider_token=PROVIDER, control_token=CONTROL,
            reward_read_token=REWARD_READ, resolve_sponsor=unexpected, resolve_claim_owner=unexpected,
            account_binding_loader=unexpected)
        async with local_client(app) as client:
            reply = await client.post("/v1/images/generations", headers=auth(PROVIDER), json={**IMAGE, **options})
        assert reply.status_code == status
        assert reply.json()["error"]["code"] == code

    pool = ProviderPoolStore(tmp_path / "pool.sqlite3", tmp_path / "objects")
    try:
        asyncio.run(scenario(pool))
    finally:
        pool.close()


async def wait_for_offer(bridge, node, result, *, ready_poll=False):
    for _ in range(100):
        if ready_poll:
            reply = await bridge.post(NODE + "/provider-offers/next", headers=auth(node))
        else:
            reply = await bridge.get(NODE + "/tasks/next", headers=auth(node))
        reply.raise_for_status()
        if reply.json()["assignment"]:
            return reply.json()["assignment"]
        assert not result.done(), result.result() if result.done() else None
        await asyncio.sleep(0.01)
    raise AssertionError("Fixture node did not receive the reservation")


async def heartbeat(client, node, revision, state="available"):
    reply = await client.post(NODE + "/heartbeat", headers=auth(node), json={
        "state": state, "profiles": [PROFILE], "profile_health": [{
            "profile_id": PROFILE, "profile_revision": "1", "report_revision": revision,
            "health": "available", "reason_code": "ready", "evidence_kind": "account_status",
        }],
    })
    reply.raise_for_status()
    reply = await client.get(NODE + "/tasks/next", headers=auth(node))
    reply.raise_for_status()


def test_provider_executes_explicit_options_and_offline_failover_internally(tmp_path):
    async def scenario():
        calls = []

        async def image_api(operation, body, files):
            calls.append((operation, body, files))
            if len(calls) == 1:
                assert operation == "generations"
                assert body["quality"] == "high" and body["output_format"] == "png"
            if operation == "edits":
                assert files[0][1][2] == "image/png"
            size = (1024, 1536) if operation == "edits" else (32, 32)
            out = BytesIO()
            Image.new("RGB", size).save(out, format="PNG")
            return 200, {"created": 1, "data": [{"b64_json": base64.b64encode(out.getvalue()).decode("ascii")}]}

        async def no_sponsor(_):
            return None

        pool = ProviderPoolStore(tmp_path / "pool.sqlite3", tmp_path / "objects")
        try:
            app = create_provider_pool_app(
                pool, provider_token=PROVIDER, control_token=CONTROL, reward_read_token=REWARD_READ,
                resolve_sponsor=no_sponsor, resolve_claim_owner=None, account_binding_loader=None,
                image_api=image_api)
            async with local_client(app) as client:
                url = "/v1/images/generations"
                headers = {**auth(PROVIDER), "Idempotency-Key": "v2-structured-template"}
                body = {**IMAGE, "quality": "high", "output_format": "png"}
                original = await client.post(url, headers=headers, json=body)
                assert original.status_code == 200
                assert original.json()["output_format"] == "png"
                assert (await client.post(url, headers=headers, json=body)).json() == original.json()
                assert (await client.post(url, headers=headers, json={**body, "quality": "low"})).status_code == 409
                assert len(calls) == 1
                offline = await client.post(url, headers=auth(PROVIDER), json=IMAGE)
                assert offline.status_code == 200
                png = fixture_png(32, 32)
                edited = await client.post("/v1/images/edits", headers=auth(PROVIDER),
                    data={**IMAGE, "size": "1024x1536"},
                    files=[("image[]", ("reference.png", png, "image/png"))])
                assert edited.status_code == 200
                assert edited.json()["size"] == "1024x1536"
                assert [entry[0] for entry in calls] == ["generations", "generations", "edits"]
                wrong = await client.post("/v1/images/edits", headers=auth(PROVIDER),
                    data={**IMAGE, "size": "1536x1024"},
                    files=[("image[]", ("reference.png", png, "image/png"))])
                assert wrong.status_code == 409
                assert wrong.json()["error"]["code"] == "image_output_mismatch"
                with pool._read_transaction() as con:
                    assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        finally:
            pool.close()

    asyncio.run(scenario())


def test_independent_images_api_uses_standard_routes_headers_and_preserves_edit_parts():
    async def scenario():
        seen = []

        async def upstream(req):
            seen.append(req)
            assert req.headers["authorization"] == "Bearer independent-api-credential"
            raw = await req.aread()
            if req.url.path.endswith("/generations"):
                assert json.loads(raw) == {**IMAGE, "quality": "high", "output_format": "png"}
            else:
                assert req.headers["content-type"].startswith("multipart/form-data;")
                assert raw.index(b'filename="first.png"') < raw.index(b'filename="second.png"')
                assert b'filename="mask.png"' in raw and b"mask bytes" in raw
                assert b'name="size"\r\n\r\n1024x1536' in raw
            return httpx.Response(200, json={"data": []})

        api = ImagesAPI("https://images.example/v1", "independent-api-credential", 5,
                        transport=httpx.MockTransport(upstream))
        try:
            await api("generations", {**IMAGE, "quality": "high", "output_format": "png",
                                      "response_format": "b64_json"}, ())
            await api("edits", {**IMAGE, "size": "1024x1536"}, [
                ("image[]", ("first.png", b"first bytes", "image/png")),
                ("image[]", ("second.png", b"second bytes", "image/png")),
                ("mask", ("mask.png", b"mask bytes", "image/png")),
            ])
            assert [req.url.path for req in seen] == ["/v1/images/generations", "/v1/images/edits"]
        finally:
            await api.close()

    asyncio.run(scenario())


def test_internal_api_switch_requires_withdrawal_and_respects_started_tasks(tmp_path):
    async def scenario():
        calls = []

        async def image_api(operation, body, files):
            calls.append(operation)
            return 200, {"created": 1, "data": [
                {"b64_json": base64.b64encode(fixture_png()).decode("ascii")}]}

        pool = ProviderPoolStore(tmp_path / "pool.sqlite3", tmp_path / "objects",
                                 confirmation_seconds=0.2, edit_node="pinned-edit-node")
        try:
            sponsor = SponsoredNode(SharedNodeIdentity("alchemy", "parent", "executor"), 41)
            invitation = pool.issue_node_invite(sponsor)["invite_code"]
            token = pool.pair(invitation, "generation-node", "worker", sponsor)["node_token"]
            pool.enable_bound_node(pool.shared_node_from_token(token), sponsor, 41)

            async def sponsor_for(_):
                return sponsor

            app = create_provider_pool_app(
                pool, provider_token=PROVIDER, control_token=CONTROL, reward_read_token=REWARD_READ,
                resolve_sponsor=sponsor_for, resolve_claim_owner=None, account_binding_loader=None,
                image_api=image_api, completion_timeout=1)
            async with local_client(app) as client:
                gateway = FixtureGateway(client)
                await heartbeat(client, token, 1)
                edit = await client.post("/v1/images/edits", headers=auth(PROVIDER), data=IMAGE,
                    files=[("image[]", ("reference.png", fixture_png(), "image/png"))])
                assert edit.status_code == 200
                with pool._read_transaction() as con:
                    assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
                    assert con.execute("SELECT COUNT(*) FROM inputs").fetchone()[0] == 0

                _, following = await gateway.request("withdrew-before-start")
                assert following.status_code == 200
                task = pool.get_task_by_origin(PROVIDER_SCOPE, "provider-withdrew-before-start")
                assert pool.withdraw_reservation(task)["status"] == "withdrawn_before_start"
                await heartbeat(client, token, 2)
                assert (await gateway.request("withdrew-before-start"))[1].json() == following.json()

                local = asyncio.create_task(gateway.request("encode-local-jpeg", {**IMAGE, "output_format": "jpeg"}))
                offer = await wait_for_offer(client, token, local)
                execution = await start(client, token, offer)
                png = fixture_png()
                await deliver(client, token, offer, execution, png)
                _, converted = await local
                assert converted.status_code == 200 and converted.json()["output_format"] == "jpeg"
                with Image.open(BytesIO(base64.b64decode(converted.json()["data"][0]["b64_json"]))) as jpeg:
                    assert jpeg.format == "JPEG" and jpeg.size == (32, 32)
                task = pool.get_task_by_origin(PROVIDER_SCOPE, "provider-encode-local-jpeg")
                receipt = pool.get_receipt(PROVIDER_SCOPE, task["receipt_id"])
                assert pool.get_artifact_content(PROVIDER_SCOPE, receipt["artifact_id"]) == (png, "image/png")

                await heartbeat(client, token, 3)
                pending = asyncio.create_task(gateway.request("started-node"))
                offer = await wait_for_offer(client, token, pending)
                await start(client, token, offer)
                channel, response = await pending
                assert channel == "renderbridge" and response.status_code == 409
                assert response.json()["error"]["code"] == "image_task_unknown"
                assert calls == ["edits", "generations"]
        finally:
            pool.close()

    asyncio.run(scenario())


def test_independent_api_timeout_and_concurrent_replay_do_not_submit_twice(tmp_path):
    async def scenario():
        started = asyncio.Event()
        calls = 0

        async def image_api(operation, body, files):
            nonlocal calls
            calls += 1
            started.set()
            await asyncio.Future()

        db, objects = tmp_path / "pool.sqlite3", tmp_path / "objects"
        options = dict(provider_token=PROVIDER, control_token=CONTROL, reward_read_token=REWARD_READ,
                       resolve_sponsor=None, resolve_claim_owner=None, account_binding_loader=None,
                       image_api=image_api, completion_timeout=0.4)
        for restart in (False, True):
            pool = ProviderPoolStore(db, objects)
            try:
                async with local_client(create_provider_pool_app(pool, **options)) as client:
                    gateway = FixtureGateway(client)
                    if not restart:
                        pending = asyncio.create_task(gateway.request("unknown-api"))
                        await asyncio.wait_for(started.wait(), timeout=2)
                    _, replay = await gateway.request("unknown-api")
                    assert replay.status_code == 409
                    if not restart:
                        _, original = await pending
                        assert original.status_code == 409
                    assert calls == 1
            finally:
                pool.close()

    asyncio.run(scenario())


async def start(bridge, node, offer):
    target = NODE + "/assignments/" + offer["assignment_id"]
    reply = await bridge.post(target + "/claim", headers=auth(node), json={"mode": "execute"})
    reply.raise_for_status()
    claim = reply.json()["claim_id"]
    reply = await bridge.post(target + "/start", headers=auth(node), json={"claim_id": claim})
    reply.raise_for_status()
    assert reply.json()["may_execute"] is True
    return target, claim, reply.json()["attempt_id"]


async def deliver(bridge, node, offer, execution, content):
    target, claim, attempt = execution
    reply = await bridge.post(target + "/tasks/" + offer["task_id"] + "/uploads",
        headers=auth(node), json={"claim_id": claim, "payload": {
            "attempt_id": attempt, "slot_id": "primary", "size": len(content), "mime_type": "image/png"}})
    reply.raise_for_status()
    upload = target + "/uploads/" + reply.json()["upload_id"]
    reply = await bridge.put(upload + "/content", content=content,
        headers={**auth(node), "X-Bridge-Claim": claim, "Content-Type": "image/png"})
    reply.raise_for_status()
    reply = await bridge.post(upload + "/commit", headers=auth(node), json={"claim_id": claim})
    reply.raise_for_status()
    return reply.json()["receipt_id"]


@pytest.mark.parametrize("automatic_only", [False, True])
def test_automatic_pairing_uses_existing_alchemy_binding_and_one_provider(tmp_path, automatic_only):
    async def scenario(pool):
        clock_offset = 0
        pool.clock = lambda: time.time() + clock_offset
        parents = {
            "brg_node_" + "a" * 43: SharedNodeIdentity("alchemy", "parent-a", "executor-a"),
            "brg_node_" + "b" * 43: SharedNodeIdentity("alchemy", "parent-b", "executor-b"),
        }
        owners = {identity: 2100 + i for i, identity in enumerate(parents.values())}
        authorized = set()

        async def sponsor(token):
            identity = parents.get(token)
            return SponsoredNode(identity, owners[identity]) if identity in authorized else None

        async def status(identity):
            bound = identity in authorized
            return {"available": True, "bound": bound, "account_user_id": owners.get(identity) if bound else None}

        options = dict(provider_token=PROVIDER, control_token=CONTROL, reward_read_token=REWARD_READ,
                       resolve_sponsor=sponsor, resolve_claim_owner=None, account_binding_loader=status,
                       link_alchemy_account=True, completion_timeout=5, poll_interval=0.02)
        path = PAIR + "/binding/auto-enroll"
        async with local_client(create_provider_pool_app(pool, **options)) as disabled:
            assert (await disabled.post(path, json={"consent": True})).status_code == 404
        app = create_provider_pool_app(pool, allow_automatic_binding=True, automatic_only=automatic_only, **options)
        async with local_client(app) as bridge:
            loop = asyncio.get_running_loop()
            dropped = True

            def transport(request):
                nonlocal dropped
                assert request.url.path.startswith("/renderbridge-pool/")
                headers = [(key, value) for key, value in request.headers.multi_items() if key != "host"]
                future = asyncio.run_coroutine_threadsafe(
                    bridge.request(request.method, request.url.path.removeprefix("/renderbridge-pool"),
                                   headers=headers, content=request.read()), loop)
                response = future.result(5)
                if response.status_code == 200 and dropped:
                    dropped = False
                    raise httpx.ReadTimeout("fixture lost the first enrollment response")
                return httpx.Response(response.status_code, headers=response.headers, content=response.content)

            async def enroll_device(parent_token, identity, state):
                parent_dir = tmp_path / identity.node_id
                parent_dir.mkdir()
                (parent_dir / "shared-node.json").write_text(json.dumps({
                    "url": "https://bridge.aiself.vip", "pool_id": identity.pool_id, "node_id": identity.node_id,
                    "executor_instance": identity.executor_instance, "profiles": [PROFILE], "node_token": parent_token,
                }), encoding="utf-8")

                def desktop():
                    return DesktopProviderBinding("https://provider.test/renderbridge-pool", parent_dir, state,
                                                  transport=httpx.MockTransport(transport))

                with pytest.raises(BindingUnavailable):
                    await asyncio.to_thread(desktop().automatic_enroll)
                assert not (state / "shared-node.json").exists()
                authorized.add(identity)
                headers = {**auth("brg_node_" + "c" * 43), "X-Alchemy-Node-Token": parent_token}
                assert (await bridge.post(path, headers=headers, json={"consent": False})).status_code == 403
                try:
                    await asyncio.to_thread(desktop().automatic_enroll)
                except httpx.ReadTimeout:
                    # The server persisted before the response was lost.
                    assert not (state / "shared-node.json").exists()
                await asyncio.to_thread(desktop().automatic_enroll)
                enrolled = _load_enrollment(state)
                assert enrolled["node_token"] != parent_token
                assert (await bridge.post(path, headers=headers, json={"consent": True})).status_code == 403
                return enrolled

            nodes = [await enroll_device(token, identity, tmp_path / ("worker-" + str(i)))
                     for i, (token, identity) in enumerate(parents.items())]
            assert nodes[0]["pool_id"] == nodes[1]["pool_id"] == pool.provider_pool_id
            assert nodes[0]["node_id"] != nodes[1]["node_id"]
            with pool._read_transaction() as con:
                assert con.execute("SELECT count(*) FROM shared_nodes").fetchone()[0] == 2
                assert con.execute("SELECT count(*) FROM shared_invites").fetchone()[0] == 0

            gateway = FixtureGateway(bridge)
            for i, node in enumerate(nodes):
                token = node["node_token"]
                await heartbeat(bridge, token, 1)
                request = asyncio.create_task(gateway.request("auto-node-" + str(i)))
                offer = await wait_for_offer(bridge, token, request, ready_poll=automatic_only)
                if automatic_only:
                    task = pool.get_task(PROVIDER_SCOPE, offer["task_id"])
                    _, _, expiry = pool.admission(offer["task_id"])
                    clock_offset += 4  # Beyond the unassigned reservation.
                    replay = await bridge.post(NODE + "/provider-offers/next", headers=auth(token))
                    assert replay.json()["assignment"] == offer
                    assert pool.admission(offer["task_id"])[2] == expiry
                    with pytest.raises(DomainError) as guarded:
                        pool.withdraw_reservation(task, expired_only=True)
                    assert guarded.value.code == "provider_reservation_active"
                execution = await start(bridge, token, offer)
                await deliver(bridge, token, offer, execution, fixture_png(32, 32))
                result, reply = await request
                assert result == "renderbridge" and reply.status_code == 200
                await heartbeat(bridge, token, 2, state="attention")

            authorized.clear()
            pool.clock = lambda: time.time() + AUTO_BINDING_TTL + 1
            token = nodes[0]["node_token"]
            await heartbeat(bridge, token, 3)
            assert (await bridge.get(NODE + "/tasks/next", headers=auth(token))).json() == {"assignment": None}
            result, reply = await gateway.request("expired-auto-binding")
            assert result == "backup" and reply.status_code == 503

    pool = ProviderPoolStore(tmp_path / "pool.sqlite3", tmp_path / "objects", confirmation_seconds=1.5)
    try:
        asyncio.run(scenario(pool))
    finally:
        pool.close()


def test_shared_pool_worker_keeps_the_https_route_prefix():
    def transport(request):
        assert request.url.path == "/renderbridge-pool/bridge/node/v2/status"
        return httpx.Response(200, json={"node": {"state": "active"}})

    client = PoolNodeHTTPClient("https://provider.test/renderbridge-pool", "isolated-node-token",
                                transport=httpx.MockTransport(transport))
    try:
        assert client.status()["node"]["state"] == "active"
    finally:
        client.close()


def test_isolated_404token_two_nodes_two_aiself_accounts(tmp_path, alchemy_routes):
    async def scenario(stack, pool):
        aiself = FastAPI()
        alchemy_client = await stack.enter_async_context(local_client(aiself, "https://alchemy.aiself.vip"))
        alchemy_client.headers["X-Alchemy-UI"] = "node-rewards"
        identities = {
            "test-alchemy-parent-a": SharedNodeIdentity("alchemy-fixture", "node-a", "executor-a"),
            "test-alchemy-parent-b": SharedNodeIdentity("alchemy-fixture", "node-b", "executor-b"),
        }
        alice = 2101
        bob = 2102
        account_users = {"Bearer aiself-fixture-a": alice, "Bearer aiself-fixture-b": bob}
        claims, balances, wallet_calls = {}, {}, []
        bridge = None

        async def metrics():
            reply = await bridge.get("/bridge/rewards/v1/nodes", headers=auth(REWARD_READ))
            reply.raise_for_status()
            result = reply.json()
            result["nodes"].extend({"pool_id": node.pool_id, "node_id": node.node_id,
                "executor_instance": node.executor_instance, "node_state": "active",
                "metrics": {"rewardable_images": 0}} for node in identities.values())
            return {"available": True, **result}

        async def approval(digest):
            response = await bridge.get("/bridge/rewards/v1/claim-approval",
                headers={**auth(REWARD_READ), "X-Reward-Claim-Digest": digest})
            response.raise_for_status()
            return {"available": True, **response.json()}

        async def wallet(user_id, *, eligible_images=None):
            previous = balances.get(user_id, 0)
            if eligible_images is None:
                return {"redeemed_images": previous, "credited_images": 0}
            wallet_calls.append((user_id, eligible_images))
            balance = balances[user_id] = max(previous, eligible_images)
            return {"redeemed_images": balance, "credited_images": balance - previous}

        alchemy_routes(aiself, session_user=lambda request, authorization: account_users.get(authorization),
            account_loader=lambda user_id: SimpleNamespace(user_id=user_id, status="active"),
            auth_enabled=lambda: True, reward_metrics_loader=metrics, reward_claim_approval_loader=approval,
            node_binding_status_secret="isolated-node-status-secret",
            wallet_rewards=wallet, database_path=tmp_path / "aiself-rewards.sqlite3")
        for parent, owner in zip(identities.values(), (alice, bob)):
            aiself.state.node_reward_account_store.bind_node(owner, pool_id=parent.pool_id,
                node_id=parent.node_id, executor_instance=parent.executor_instance, baseline_images=0)

        reader = AlchemyNodeAccountStatusClient(signing_secret="isolated-node-status-secret",
                                               transport=httpx.ASGITransport(app=aiself))
        stack.push_async_callback(reader.close)

        async def resolve_sponsor(token):
            if token not in identities:
                return None
            parent = identities[token]
            status = await reader.status_for(parent)
            return SponsoredNode(parent, status["account_user_id"]) if status["bound"] else None

        async def resolve_claim_owner(challenge):
            return claims.get(challenge)

        bridge = await stack.enter_async_context(local_client(create_provider_pool_app(pool,
            provider_token=PROVIDER, control_token=CONTROL, reward_read_token=REWARD_READ,
            resolve_sponsor=resolve_sponsor, resolve_claim_owner=resolve_claim_owner,
            account_binding_loader=reader.status_for, completion_timeout=0.8, poll_interval=0.02)))
        gateway = FixtureGateway(bridge)

        async def claim_for(account, owner):
            response = await alchemy_client.post(REWARDS + "/claims", headers=auth(account), json={})
            response.raise_for_status()
            challenge = response.json()["challenge"]
            claims[challenge] = owner
            return challenge

        async def bind(index, parent_token, account, owner, wrong_account, wrong_owner):
            verify = {"X-Alchemy-Node-Token": parent_token}
            issued = await bridge.post(PAIR + "/invites", headers={**auth(CONTROL), **verify})
            issued.raise_for_status()
            body = {"code": issued.json()["invite_code"], "node_id": f"404-fixture-{index}",
                    "executor_instance": f"worker-{index}", "consent": True}
            other = next(token for token in identities if token != parent_token)
            wrong = await bridge.post(PAIR + "/enroll", headers={"X-Alchemy-Node-Token": other}, json=body)
            assert wrong.status_code == 403
            enrolled = await bridge.post(PAIR + "/enroll", headers=verify, json=body)
            enrolled.raise_for_status()
            assert (await bridge.post(PAIR + "/enroll", headers=verify, json=body)).status_code == 409
            token = enrolled.json()["node_token"]
            prove = {**auth(token), **verify}
            assert (await bridge.post(PAIR + "/binding/enable", headers=prove)).status_code == 409
            wrong_challenge = await claim_for(wrong_account, wrong_owner)
            mismatch = await bridge.post(PAIR + "/binding/confirm", headers=prove, json={"challenge": wrong_challenge})
            assert mismatch.status_code == 403
            challenge = await claim_for(account, owner)
            confirmation = await bridge.post(PAIR + "/binding/confirm", headers=prove, json={"challenge": challenge})
            confirmation.raise_for_status()
            binding = await alchemy_client.post(REWARDS + "/bindings", headers=auth(account), json={"challenge": challenge})
            binding.raise_for_status()
            assert binding.json()["node_id"] == body["node_id"]
            enabled = await bridge.post(PAIR + "/binding/enable", headers=prove)
            enabled.raise_for_status()
            return token

        node_a = await bind("a", "test-alchemy-parent-a", "aiself-fixture-a", alice, "aiself-fixture-b", bob)
        node_b = await bind("b", "test-alchemy-parent-b", "aiself-fixture-b", bob, "aiself-fixture-a", alice)
        await heartbeat(bridge, node_a, 1, "busy")
        await heartbeat(bridge, node_b, 1, "busy")
        started = time.monotonic()
        channel, busy = await gateway.request("all-busy")
        assert channel == "backup" and busy.json()["error"]["retryable"] is True
        fallback_elapsed = time.monotonic() - started
        assert fallback_elapsed < 0.5
        with pytest.raises(DomainError, match="not_found"):
            pool.get_task_by_origin(PROVIDER_SCOPE, "provider-all-busy")

        await heartbeat(bridge, node_a, 2)
        channel, unconfirmed = await gateway.request("node-disconnected-before-confirmation")
        assert channel == "backup" and unconfirmed.status_code == 503
        withdrawn = pool.get_task_by_origin(PROVIDER_SCOPE, "provider-node-disconnected-before-confirmation")
        assert withdrawn["state"] == "canceled"
        assert pool.withdraw_reservation(withdrawn)["status"] == "withdrawn_before_start"

        await heartbeat(bridge, node_a, 3)
        await heartbeat(bridge, node_b, 2, "busy")
        pending = asyncio.create_task(gateway.request("accepted-retry"))
        offer = await wait_for_offer(bridge, node_a, pending)
        execution = await start(bridge, node_a, offer)
        await heartbeat(bridge, node_b, 3)
        assert (await gateway.request("while-capacity-used"))[0] == "backup"
        channel, timed_out = await pending
        assert channel == "renderbridge" and timed_out.status_code == 409
        assert timed_out.json()["error"]["code"] == "image_task_unknown"
        assert timed_out.json()["error"]["retryable"] is False
        again = await bridge.post(execution[0] + "/start", headers=auth(node_a), json={"claim_id": execution[1]})
        assert again.json()["may_execute"] is False
        before_result = await gateway.request("accepted-retry")
        assert before_result[0] == "renderbridge" and before_result[1].status_code == 409
        png = fixture_png(32, 32)
        receipt_a = await deliver(bridge, node_a, offer, execution, png)
        with pytest.raises(DomainError, match="reward_delivery_unconfirmed"):
            pool.confirm_reward_eligibility(receipt_a, "trusted-fixture-transaction-a")
        recovered = await gateway.request("accepted-retry")
        assert recovered[0] == "renderbridge" and recovered[1].status_code == 200
        assert base64.b64decode(recovered[1].json()["data"][0]["b64_json"]) == png
        assert (await gateway.request("accepted-retry"))[1].status_code == 200
        assert gateway.fallbacks == 3
        assert pool.confirm_reward_eligibility(receipt_a, "trusted-fixture-transaction-a") is True
        assert pool.confirm_reward_eligibility(receipt_a, "trusted-fixture-transaction-a") is False
        for account, expected in (("aiself-fixture-a", 1), ("aiself-fixture-b", 0)):
            summary = (await alchemy_client.get(REWARDS, headers=auth(account))).json()
            assert summary["totals"]["successful_images"] == expected
        conflict = await gateway.request("accepted-retry", {**IMAGE, "prompt": "Different input"})
        assert conflict[1].status_code == 409

        await heartbeat(bridge, node_a, 4, "attention")
        await heartbeat(bridge, node_b, 4)
        pending = asyncio.create_task(gateway.request("second-account"))
        offer_b = await wait_for_offer(bridge, node_b, pending)
        receipt_b = await deliver(bridge, node_b, offer_b, await start(bridge, node_b, offer_b), png)
        assert (await pending)[1].status_code == 200
        with pytest.raises(DomainError, match="reward_proof_conflict"):
            pool.confirm_reward_eligibility(receipt_b, "trusted-fixture-transaction-a")
        assert pool.confirm_reward_eligibility(receipt_b, "trusted-fixture-transaction-b") is True

        await heartbeat(bridge, node_b, 5)
        pending = asyncio.create_task(gateway.request("qualification-not-proven"))
        probe_offer = await wait_for_offer(bridge, node_b, pending)
        await deliver(bridge, node_b, probe_offer, await start(bridge, node_b, probe_offer), png)
        assert (await pending)[1].status_code == 200

        # Read both accounts through the original Alchemy API. Include the
        # original two Alchemy binding rows without inventing historical points.
        for suffix, user in (("a", alice), ("b", bob)):
            account = auth("aiself-fixture-" + suffix)
            summary = (await alchemy_client.get(REWARDS, headers=account)).json()
            assert summary["totals"]["successful_images"] == 1
            payment = await alchemy_client.post(REWARDS + "/redeem", headers=account, json={})
            payment.raise_for_status()
            assert payment.json()["credited_points"] == "0.02"
            repeat = await alchemy_client.post(REWARDS + "/redeem", headers=account, json={})
            repeat.raise_for_status()
            assert repeat.json()["credited_points"] == "0.00"
            assert balances[user] == 1
        assert set(wallet_calls) == {(alice, 1), (bob, 1)}
        print(f"both busy -> backup in {fallback_elapsed * 1000:.1f} ms; balances: A 0.02, B 0.02")

    async def run():
        pool = ProviderPoolStore(tmp_path / "pool.sqlite3", tmp_path / "objects")
        try:
            async with AsyncExitStack() as stack:
                await scenario(stack, pool)
        finally:
            pool.close()

    asyncio.run(run())


def test_expired_offer_cannot_start_after_reopen(tmp_path):
    now = 1_800_000_000.0
    database = tmp_path / "pool.sqlite3"
    objects = tmp_path / "objects"
    origin = "admission-not-confirmed"
    pool = ProviderPoolStore(database, objects, clock=lambda: now)
    sponsor = SponsoredNode(SharedNodeIdentity("fixture-parent", "node", "executor"), 41)
    try:
        code = pool.issue_node_invite(sponsor)["invite_code"]
        node = pool.pair(code, "node", "worker", sponsor)
        identity = pool.shared_node_from_token(node["node_token"])
        pool.enable_bound_node(identity, sponsor, 41)
        pool.report_shared_heartbeat(identity, "available", [PROFILE], profile_health=[{
            "profile_id": PROFILE, "profile_revision": "1", "report_revision": 1,
            "health": "available", "reason_code": "ready", "evidence_kind": "account_status"}])
        assert pool.next_shared_assignment(identity)["assignment"] is None
        payload = {"schema_version": "1", "origin_key": origin, "binding_id": PROVIDER_BINDING,
            "operation": "image.generate", "execution_profile_id": PROFILE, "execution_profile_revision": "1",
            "prompt": "Synthetic reservation", "parameters": {"width": 32, "height": 32}, "references": [],
            "output_slot": {"slot_id": "primary", "count": 1}, "routing": "bridge_only",
            "deadline": (datetime.fromtimestamp(now, timezone.utc) + timedelta(minutes=10)).isoformat()}
        task = pool.create_task(PROVIDER_SCOPE, payload)
        offer = pool.next_shared_assignment(identity)["assignment"]
        claim = pool.claim_shared_assignment(identity, offer["assignment_id"])["claim_id"]
        now += 2
        with pytest.raises(DomainError, match="provider_admission_expired"):
            pool.start_shared_execution(identity, offer["assignment_id"], claim)
    finally:
        pool.close()

    reopened = ProviderPoolStore(database, objects, clock=lambda: now)
    try:
        assert reopened.provider_pool_id == node["pool_id"]
        replay = reopened.create_task(PROVIDER_SCOPE, payload)
        assert replay["state"] == "canceled" and replay["remote_task_id"] == task["remote_task_id"]
        assert reopened.withdraw_reservation(replay)["status"] == "withdrawn_before_start"
        with pytest.raises(DomainError):
            reopened.start_shared_execution(identity, offer["assignment_id"], claim)
        assert reopened.next_shared_assignment(identity)["assignment"] is None
        assert not reopened.admission(task["remote_task_id"])[0]
    finally:
        reopened.close()


def test_pool_requires_own_database(tmp_path):
    database = tmp_path / "alchemy.sqlite3"
    store = BridgeStore(database, tmp_path / "objects")
    store.close()
    with pytest.raises(ValueError, match="dedicated provider database"):
        ProviderPoolStore(database, tmp_path / "provider-objects")



@pytest.mark.parametrize("transport", ["json", "sdk-multipart", "single-multipart"])
def test_uploaded_edit_uses_existing_reference_and_delivery_contract(tmp_path, transport):
    async def scenario():
        pool = ProviderPoolStore(tmp_path / "pool.sqlite3", tmp_path / "objects", edit_node="fixture-edit")
        try:
            sponsor = SponsoredNode(SharedNodeIdentity("alchemy", "parent", "executor"), 41)
            invitation = pool.issue_node_invite(sponsor)["invite_code"]
            node = pool.pair(invitation, "fixture-edit", "worker", sponsor)
            identity = pool.shared_node_from_token(node["node_token"])
            pool.enable_bound_node(identity, sponsor, 41)
            async def sponsor_for(_):
                return sponsor
            app = create_provider_pool_app(pool, provider_token=PROVIDER, control_token=CONTROL,
                reward_read_token=REWARD_READ, resolve_sponsor=sponsor_for, resolve_claim_owner=None,
                account_binding_loader=None, completion_timeout=5)
            async with local_client(app) as client:
                token = node["node_token"]
                await heartbeat(client, token, 1)
                src = fixture_png(32, 32)
                second = fixture_png(32, 48)
                images = [src, second] if transport == "sdk-multipart" else [src]
                headers = {**auth(PROVIDER), "Idempotency-Key": "isolated-edit-key"}
                endpoint = "/v1/images/edits"
                if transport == "json":
                    kwargs = {"json": {**IMAGE, "images": [
                        {"image_url": "data:image/png;base64," + base64.b64encode(src).decode()}]}}
                else:
                    data = {**IMAGE, "n": "1", "quality": "auto", "output_format": "png"}
                    field = "image[]" if transport == "sdk-multipart" else "image"
                    kwargs = {"data": data, "files": [(field, ("reference.png", b, "image/png")) for b in images]}
                result = asyncio.create_task(client.post(endpoint, headers=headers, **kwargs))
                offer = await wait_for_offer(client, token, result)
                with pool._read_transaction() as con:
                    row = con.execute("SELECT payload FROM tasks WHERE id=?", (offer["task_id"],)).fetchone()
                    frozen = json.loads(row["payload"])
                assert frozen["operation"] == "image.generate"
                assert len(frozen["references"]) == len(images)
                for ref, expected in zip(frozen["references"], images):
                    assert len(ref["input_ref"]) > 6 and ref["role"] == "reference"
                    with pool._read_transaction() as con:
                        row = con.execute("SELECT file_name,payload FROM inputs WHERE id=?", (ref["input_ref"],)).fetchone()
                        assert pool._read_bytes(row["file_name"], json.loads(row["payload"])) == expected
                assert frozen["prompt"] == IMAGE["prompt"]
                if transport != "json":
                    assert frozen["parameters"]["image_options"]["quality"] == "auto"
                execution = await start(client, token, offer)
                await deliver(client, token, offer, execution, src)
                response = await result
                assert response.status_code == 200, response.text
                assert base64.b64decode(response.json()["data"][0]["b64_json"]) == src
                repeated = await client.post(endpoint, headers=headers, **kwargs)
                assert repeated.status_code == 200
                assert repeated.json()["data"] == response.json()["data"]
                with pool._read_transaction() as con:
                    assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
                    assert con.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 1
        finally:
            pool.close()

    asyncio.run(scenario())


def test_multipart_edit_rejects_bad_upload_and_unavailable_node_before_execution(tmp_path):
    async def scenario():
        pool = ProviderPoolStore(tmp_path / "pool.sqlite3", tmp_path / "objects", edit_node="fixture-edit")
        try:
            async def no_sponsor(_):
                return None
            app = create_provider_pool_app(pool, provider_token=PROVIDER, control_token=CONTROL,
                reward_read_token=REWARD_READ, resolve_sponsor=no_sponsor, resolve_claim_owner=None,
                account_binding_loader=None, completion_timeout=1)
            png = fixture_png(32, 32)
            async with local_client(app) as client:
                valid = [("image[]", ("reference.png", png, "image/png"))]
                unauthorized = await client.post("/v1/images/edits", data=IMAGE, files=valid)
                assert unauthorized.status_code == 401
                wrong = await client.post("/v1/images/edits", headers=auth(PROVIDER), data=IMAGE,
                    files=[("image[]", ("reference.txt", b"not an image", "text/plain"))])
                assert wrong.status_code == 415
                missing = await client.post("/v1/images/edits", headers=auth(PROVIDER), data=IMAGE,
                    files=[("unsupported", (None, "text"))])
                assert missing.status_code == 422
                unavailable = await client.post("/v1/images/edits", headers=auth(PROVIDER), data=IMAGE, files=valid)
                assert unavailable.status_code == 503
                assert unavailable.json()["error"]["code"] == "bridge_busy_before_admission"
                with pool._read_transaction() as con:
                    assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        finally:
            pool.close()

    asyncio.run(scenario())
