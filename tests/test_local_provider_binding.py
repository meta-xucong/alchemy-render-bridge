"""The managed pool accepts no generation requests and reuses only verified ownership."""
import re
import sqlite3
from urllib.parse import urlencode

import httpx
import pytest

from render_bridge.account_binding import ALCHEMY_BRIDGE_API
from render_bridge.agent.pool_node import ensure_provider_enrollment
from render_bridge.provider_binding_desktop import DesktopProviderBinding
from render_bridge.provider_binding_local import LOCAL_ORIGIN, LocalProviderBindingPool
from render_bridge.provider_pool import SponsoredNode
from render_bridge.shared_pool import SharedNodeIdentity


class Authority:
    proof = None

    async def resolve(self, token):
        return self.proof if token == "brg_node_" + "A" * 43 else None

    async def close(self):
        pass


def test_managed_local_pool_uses_proof_and_resumes_once(tmp_path):
    parent, child, database = (tmp_path / name for name in ("parent", "installed-node", "pool"))
    identity = SharedNodeIdentity("original-pool", "original-node", "test-executor")
    ensure_provider_enrollment(parent, {
        "url": ALCHEMY_BRIDGE_API, "pool_id": identity.pool_id, "node_id": identity.node_id,
        "executor_instance": identity.executor_instance, "profiles": ["codex-image"],
        "node_token": "brg_node_" + "A" * 43,
    })
    authority = Authority()
    pool = LocalProviderBindingPool(database, parent, authority=authority)
    try:
        with pytest.raises(ValueError, match="has not verified"):
            pool.issue_code()
        authority.proof = SponsoredNode(identity, 201)
        code = pool.issue_code()
        with httpx.Client(base_url=LOCAL_ORIGIN, transport=pool) as client:
            denied = client.post("/v1/images/generations", json={"prompt": "simulation"})
            assert denied.status_code == 403
        desktop = DesktopProviderBinding(LOCAL_ORIGIN, parent, child, transport=pool)
        assert desktop.status() == "unbound"
        assert not child.exists()
        page = desktop.page("")
        assert "账号 201" in page and 'name="code"' in page
        with sqlite3.connect(database / "pool.sqlite3") as db:
            db.execute("""CREATE TRIGGER binding_test_pause BEFORE INSERT ON provider_pool_bindings
                          BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END;""")
        fields = urlencode({"csrf": desktop.csrf, "code": code, "consent": "yes"}).encode()
        assert desktop.submit(fields) == "continue"
        assert desktop.status() == "pending"
        assert "继续绑定" in desktop.page("")
    finally:
        pool.shutdown()
    with sqlite3.connect(database / "pool.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM shared_invites WHERE consumed IS NOT NULL").fetchone()[0] == 1
        db.execute("DROP TRIGGER binding_test_pause")

    reopened = LocalProviderBindingPool(database, parent, authority=authority)
    try:
        desktop = DesktopProviderBinding(LOCAL_ORIGIN, parent, child, transport=reopened)
        page = desktop.page("")
        assert "继续绑定" in page and 'name="code"' not in page
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        form = urlencode({"csrf": csrf}).encode()
        assert desktop.submit(form) == desktop.submit(form) == ""
        assert desktop.status() == "bound"
        assert "已绑定" in desktop.page("")
        with sqlite3.connect(database / "pool.sqlite3") as db:
            assert db.execute("SELECT owner FROM provider_pool_bindings").fetchall() == [(201,)]
            assert db.execute("SELECT COUNT(*) FROM shared_nodes").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    finally:
        reopened.shutdown()
