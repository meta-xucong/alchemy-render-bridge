"""Managed, binding-only node pool for a single RenderBridge installation."""
import argparse
import asyncio
from concurrent.futures import TimeoutError
from contextvars import ContextVar
from hmac import compare_digest
import os
from pathlib import Path
from secrets import token_urlsafe
from threading import Thread

import httpx

from .account_binding import ALCHEMY_BRIDGE_API, AlchemyBridgeSponsorClient
from .agent.pool_node import _load_enrollment
from .provider_binding_ui import PAIR
from .provider_pool import ProviderPoolStore
from .provider_pool_api import create_provider_pool_app
from .shared_pool import SharedNodeIdentity


LOCAL_ORIGIN = "https://binding-pool.renderbridge.invalid"
DESKTOP_ROUTES = {
    ("GET", PAIR + "/binding/sponsor"), ("GET", PAIR + "/binding/enrollment"),
    ("POST", PAIR + "/enroll"), ("POST", PAIR + "/binding/enable-linked"),
}


class LocalProviderBindingPool(httpx.BaseTransport):
    def __init__(self, root, alchemy_state, *, authority=None):
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        self.store = ProviderPoolStore(root / "pool.sqlite3", root / "objects")
        self.alchemy_state = Path(alchemy_state)
        self.authority = authority if authority is not None else AlchemyBridgeSponsorClient()
        self.operator = token_urlsafe(32)
        self.proof = ContextVar("local_provider_binding_proof", default=None)
        app = create_provider_pool_app(
            self.store, provider_token=token_urlsafe(32), control_token=self.operator,
            reward_read_token=token_urlsafe(32), resolve_sponsor=self._resolve,
            resolve_claim_owner=None, account_binding_loader=self._account_status, link_alchemy_account=True)
        self.client = httpx.AsyncClient(base_url=LOCAL_ORIGIN, trust_env=False,
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False))
        self.loop = asyncio.new_event_loop()
        self.runner = Thread(target=self.loop.run_forever, name="local-provider-pool", daemon=True)
        self.runner.start()

    def _parent(self):
        parent = _load_enrollment(self.alchemy_state)
        if parent["url"].rstrip("/") != ALCHEMY_BRIDGE_API:
            raise ValueError("The local binding pool requires a node enrolled with the official Alchemy Bridge")
        return parent

    async def _resolve(self, token):
        try:
            parent = self._parent()
            if not token.isascii() or not compare_digest(parent["node_token"], token):
                return None
            expected = SharedNodeIdentity(parent["pool_id"], parent["node_id"], parent["executor_instance"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        verified = await self.authority.resolve(token)
        if verified is None or verified.identity != expected:
            return None
        self.proof.set(verified)
        return verified

    async def _account_status(self, identity):
        current = self.proof.get()
        if current is None:
            try:
                current = await self._resolve(self._parent()["node_token"])
            except (OSError, ValueError):
                current = None
        if current is None:
            return {"available": False, "bound": False, "account_user_id": None}
        match = current.identity == identity
        return {"available": True, "bound": match, "account_user_id": current.owner if match else None}

    async def _send(self, method, path, headers, content):
        reset = self.proof.set(None)
        try:
            response = await self.client.request(method, path, headers=headers, content=content)
            return httpx.Response(response.status_code, headers=response.headers, content=response.content,
                                  request=response.request)
        finally:
            self.proof.reset(reset)

    def _request(self, method, path, headers, content=b""):
        future = asyncio.run_coroutine_threadsafe(self._send(method, path, headers, content), self.loop)
        try:
            return future.result(timeout=15)
        except TimeoutError:
            future.cancel()
            raise httpx.ReadTimeout("The local binding pool did not respond") from None

    def handle_request(self, request):
        path = request.url.path
        if (str(request.url.copy_with(path="/", query=None, fragment=None)).rstrip("/") != LOCAL_ORIGIN
                or request.url.query or (request.method, path) not in DESKTOP_ROUTES):
            return httpx.Response(403, json={"error": {"code": "binding_only"}})
        return self._request(request.method, path, request.headers, request.read())

    def issue_code(self):
        token = self._parent()["node_token"]
        result = self._request("POST", PAIR + "/invites", {
            "Authorization": "Bearer " + self.operator, "X-Alchemy-Node-Token": token})
        if result.status_code == 403:
            raise ValueError("The official Alchemy Bridge has not verified the existing aiself binding")
        result.raise_for_status()
        return result.json()["invite_code"]

    def shutdown(self):
        async def close_clients():
            await self.client.aclose()
            await self.authority.close()

        try:
            asyncio.run_coroutine_threadsafe(close_clients(), self.loop).result(8)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.runner.join(2)
            if not self.runner.is_alive():
                self.loop.close()
            self.store.close()


def main():
    parser = argparse.ArgumentParser(description="Issue an invite for an existing Alchemy node in the local binding pool")
    parser.add_argument("--pool-state", type=Path, required=True)
    parser.add_argument("--alchemy-state", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        pool = LocalProviderBindingPool(args.pool_state, args.alchemy_state)
        try:
            with os.fdopen(descriptor, "w", encoding="ascii", closefd=False) as stream:
                stream.write(pool.issue_code())
        finally:
            pool.shutdown()
    except BaseException:
        os.close(descriptor)
        args.output.unlink(missing_ok=True)
        raise
    else:
        os.close(descriptor)


if __name__ == "__main__":
    main()
