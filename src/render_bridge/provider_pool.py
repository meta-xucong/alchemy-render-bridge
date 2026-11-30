"""Dedicated image provider admission and reward accounting on a private Bridge store."""
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from .domain import BridgeStore, DomainError, SourceScope, _digest, _fail, _id, _text
from .shared_pool import SharedNodeIdentity


PROVIDER_SCOPE = SourceScope("404token", "dedicated-images")
PROVIDER_BINDING = "404token-dedicated"
PROFILE = "codex-image"
SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_pool_sponsors (
    reference TEXT PRIMARY KEY, owner INTEGER NOT NULL, pool TEXT NOT NULL,
    node TEXT NOT NULL, executor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS provider_pool_bindings (
    node TEXT NOT NULL, executor TEXT NOT NULL, owner INTEGER NOT NULL,
    PRIMARY KEY(node, executor));
CREATE TABLE IF NOT EXISTS provider_pool_linked_accounts (
    node TEXT NOT NULL, executor TEXT NOT NULL, PRIMARY KEY(node,executor));
CREATE TABLE IF NOT EXISTS provider_pool_polls (
    node TEXT NOT NULL, executor TEXT NOT NULL, seen REAL NOT NULL,
    PRIMARY KEY(node, executor));
CREATE TABLE IF NOT EXISTS provider_pool_admissions (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id), expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS provider_pool_qualified_receipts (
    receipt_id TEXT PRIMARY KEY REFERENCES receipts(id), proof_id TEXT NOT NULL UNIQUE,
    node TEXT NOT NULL, executor TEXT NOT NULL, images INTEGER NOT NULL);
"""


@dataclass(frozen=True)
class SponsoredNode:
    """Existing Alchemy node and owner established by a trusted binding reader."""

    identity: SharedNodeIdentity
    owner: int


class ProviderPoolStore(BridgeStore):
    def __init__(self, database: Path, objects: Path, *, confirmation_seconds=1.5, **kwargs):
        if not 0 < confirmation_seconds <= 2:
            raise ValueError("A provider reservation must confirm within two seconds")
        database = Path(database)
        if database.is_file() and database.stat().st_size:
            con = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                existing_tables = {name for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if existing_tables and "provider_pool_config" not in existing_tables:
                    raise ValueError("Use a dedicated provider database")
            finally:
                con.close()
        database.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(database)
        try:
            con.execute("""CREATE TABLE IF NOT EXISTS provider_pool_config (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1), pool_id TEXT NOT NULL)""")
            con.commit()
        finally:
            con.close()
        super().__init__(database, objects, enabled_profiles=(PROFILE,), dispatch_mode="node_pull",
                         shared_pool_enabled=True, max_queued_tasks=1, **kwargs)
        self.confirmation_seconds = confirmation_seconds
        with self._connection() as con:
            con.executescript(SCHEMA)
        with self._transaction() as con:
            existing = con.execute("SELECT pool_id FROM provider_pool_config WHERE singleton=1").fetchone()
            if existing is None:
                pool_id = self._insert_shared_pool(con, "404token dedicated nodes")
                source, workspace = self._scope(PROVIDER_SCOPE)
                now = self.clock()
                con.execute("INSERT INTO shared_workspaces VALUES(?,?,?,?,?,?,NULL)",
                            (pool_id, source, workspace, "active", now, now))
                self._pool_event(con, pool_id, "workspace_joined", source=source, workspace=workspace)
                con.execute("INSERT INTO provider_pool_config VALUES(1,?)", (pool_id,))
            else:
                pool_id = existing["pool_id"]
        self.provider_pool_id = pool_id

    def issue_node_invite(self, sponsor, *, ttl_seconds=600):
        if not isinstance(sponsor, SponsoredNode) or type(sponsor.owner) is not int or sponsor.owner <= 0:
            _fail("alchemy_binding_required", 403)
        reference = _id("sponsor")
        with self._transaction() as con:
            con.execute("INSERT INTO provider_pool_sponsors VALUES(?,?,?,?,?)",
                        (reference, sponsor.owner, sponsor.identity.pool_id, sponsor.identity.node_id,
                         sponsor.identity.executor_instance))
        return self.create_shared_invite(self.provider_pool_id, "node", profiles=[PROFILE],
                                         ttl_seconds=ttl_seconds, provider_ref=reference)

    def enroll_shared_node(self, *args, **kwargs):
        _fail("provider_pairing_required", 403)

    def pair(self, code, node_id, executor, sponsor, *, node_token=None):
        if not isinstance(sponsor, SponsoredNode):
            _fail("alchemy_binding_required", 403)
        supplied = (sponsor.owner, sponsor.identity.pool_id, sponsor.identity.node_id,
                    sponsor.identity.executor_instance)
        with self._read_transaction() as con:
            invite = con.execute("""SELECT i.consumed, i.expires, s.owner,s.pool,s.node,s.executor
                FROM shared_invites i
                LEFT JOIN shared_invite_metadata m ON m.code_hash=i.code_hash
                LEFT JOIN provider_pool_sponsors s ON s.reference=m.provider_ref
                WHERE i.code_hash=? AND i.pool_id=? AND i.kind='node'""",
                                 (self._shared_hash(code), self.provider_pool_id)).fetchone()
            if invite is None:
                _fail("invite_invalid", 404)
            if invite["consumed"] is not None:
                _fail("invite_consumed", 409)
            if invite["expires"] <= self.clock():
                _fail("invite_expired", 410)
            if tuple(invite[key] for key in ("owner", "pool", "node", "executor")) != supplied:
                _fail("alchemy_binding_mismatch", 403)
        return super().enroll_shared_node(code, node_id, executor, [PROFILE],
                                           accept_shared_data=True, node_token=node_token)

    def binding_enrollment(self, identity, sponsor):
        with self._read_transaction() as con:
            self._require_sponsor(con, identity, sponsor)
            enabled = con.execute("SELECT 1 FROM provider_pool_bindings WHERE node=? AND executor=? AND owner=?",
                                  (identity.node_id, identity.executor_instance, sponsor.owner)).fetchone()
            return {"pool_id": identity.pool_id, "node_id": identity.node_id,
                    "executor_instance": identity.executor_instance, "enabled": enabled is not None}

    def linked_account(self, identity):
        if identity.pool_id != self.provider_pool_id:
            return None
        with self._read_transaction() as con:
            row = con.execute("""SELECT s.owner,s.pool,s.node,s.executor
                FROM provider_pool_linked_accounts l JOIN provider_pool_bindings b USING(node,executor)
                JOIN shared_node_metadata m ON m.pool_id=? AND m.node_id=l.node AND m.executor=l.executor
                JOIN provider_pool_sponsors s ON s.reference=m.provider_ref AND s.owner=b.owner
                JOIN shared_nodes n ON (n.pool_id,n.node_id,n.executor)=(m.pool_id,m.node_id,m.executor)
                WHERE l.node=? AND l.executor=? AND n.state='active'""",
                              (identity.pool_id, identity.node_id, identity.executor_instance)).fetchone()
        return SponsoredNode(SharedNodeIdentity(row["pool"], row["node"], row["executor"]), row["owner"]) if row else None

    def _require_sponsor(self, con, identity, sponsor):
        if identity.pool_id != self.provider_pool_id or not isinstance(sponsor, SponsoredNode):
            _fail("alchemy_binding_required", 403)
        row = con.execute("""SELECT s.owner,s.pool,s.node,s.executor
            FROM shared_node_metadata m JOIN provider_pool_sponsors s ON s.reference=m.provider_ref
            JOIN shared_nodes n ON (n.pool_id,n.node_id,n.executor)=(m.pool_id,m.node_id,m.executor)
            WHERE m.pool_id=? AND m.node_id=? AND m.executor=? AND n.state='active'""",
                          (identity.pool_id, identity.node_id, identity.executor_instance)).fetchone()
        if row is None or tuple(row) != (sponsor.owner, sponsor.identity.pool_id,
                                        sponsor.identity.node_id, sponsor.identity.executor_instance):
            _fail("alchemy_binding_mismatch", 403)

    def confirm_shared_reward_claim(self, identity, challenge):
        _fail("provider_pairing_required", 403)

    def confirm_sponsored_claim(self, identity, sponsor, challenge):
        with self._read_transaction() as con:
            self._require_sponsor(con, identity, sponsor)
        return super().confirm_shared_reward_claim(identity, challenge)

    def shared_reward_claim_approval(self, challenge_digest):
        approved = super().shared_reward_claim_approval(challenge_digest)
        if approved is not None:
            with self._read_transaction() as con:
                approved["rewardable_images"] = self._node_execution_counts(
                    con, approved["pool_id"], approved["node_id"], approved["executor_instance"])["rewardable_images"]
        return approved

    def enable_bound_node(self, identity, sponsor, confirmed_owner, *, linked_account=False):
        with self._transaction() as con:
            self._require_sponsor(con, identity, sponsor)
            if type(confirmed_owner) is not int or confirmed_owner != sponsor.owner:
                _fail("alchemy_binding_mismatch", 403)
            con.execute("INSERT OR IGNORE INTO provider_pool_bindings VALUES(?,?,?)",
                        (identity.node_id, identity.executor_instance, sponsor.owner))
            if linked_account:
                con.execute("INSERT OR IGNORE INTO provider_pool_linked_accounts VALUES(?,?)",
                            (identity.node_id, identity.executor_instance))

    def next_shared_assignment(self, identity):
        if identity.pool_id != self.provider_pool_id:
            _fail("provider_pool_mismatch", 403)
        self.reap_unconfirmed()
        with self._transaction() as con:
            con.execute("INSERT OR REPLACE INTO provider_pool_polls VALUES(?,?,?)",
                        (identity.node_id, identity.executor_instance, self.clock()))
        return super().next_shared_assignment(identity)

    def _shared_free_nodes_for_pools(self, con, pool_ids, profile_id, now):
        slots = super()._shared_free_nodes_for_pools(con, pool_ids, profile_id, now)
        return [slot for slot in slots if slot[0] == self.provider_pool_id and con.execute("""
            SELECT 1 FROM provider_pool_polls p JOIN provider_pool_bindings b USING(node,executor)
            JOIN profile_health h ON h.source='_shared_pool' AND h.workspace=? AND
                h.node=p.node AND h.executor=p.executor AND h.profile=?
            WHERE p.node=? AND p.executor=? AND p.seen>? AND h.evidence='account_status'
            """, (slot[0], profile_id, slot[1], slot[2], now - 2)).fetchone() is not None]

    def _shared_pool_has_healthy_node(self, con, scope, profile_id, now):
        # Admission and one-request capacity are checked in the task creation
        # transaction, before a reservation can become visible to a node.
        return bool(self._shared_free_nodes(con, *self._scope(scope), profile_id, now))

    def _task_digest(self, payload):
        # Deadline belongs to the first accepted submission. Retries compare the
        # same input even when received at a different wall-clock time.
        return _digest({key: value for key, value in payload.items() if key != "deadline"})

    def create_task(self, scope, payload):
        if scope != PROVIDER_SCOPE or not isinstance(payload, dict) or payload.get("binding_id") != PROVIDER_BINDING:
            _fail("provider_scope_mismatch", 403)
        self.reap_unconfirmed()
        return super().create_task(scope, payload)

    def _record_task_admission(self, con, scope, task_id):
        con.execute("INSERT INTO provider_pool_admissions VALUES(?,?)",
                    (task_id, self.clock() + self.confirmation_seconds))

    def _before_shared_start(self, con, scope, task_id):
        row = con.execute("SELECT expires FROM provider_pool_admissions WHERE task_id=?",
                          (task_id,)).fetchone()
        if scope != PROVIDER_SCOPE or row is None or self.clock() >= row["expires"]:
            _fail("provider_admission_expired", 409)

    def admission(self, task_id):
        with self._read_transaction() as con:
            row = con.execute("""SELECT a.expires, t.state, p.start_grant_id
                FROM provider_pool_admissions a JOIN tasks t ON t.id=a.task_id
                JOIN attempts p ON p.task_id=t.id WHERE t.id=?""", (task_id,)).fetchone()
            if row is None:
                _fail("provider_admission_missing", 404)
            return bool(row["start_grant_id"]), row["state"], row["expires"]

    def withdraw_reservation(self, task):
        task_id = task["remote_task_id"]
        return self.withdraw_before_start(PROVIDER_SCOPE, task_id, {
            "schema_version": "1", "withdrawal_key": "admission-" + task_id,
            "origin_key": task["origin_key"], "attempt_id": task["attempt_id"],
            "task_digest": task["task_digest"],
        })

    def reap_unconfirmed(self):
        with self._read_transaction() as con:
            rows = con.execute("""SELECT t.* FROM provider_pool_admissions p
                JOIN tasks t ON t.id=p.task_id JOIN attempts a ON a.task_id=t.id
                WHERE p.expires<=? AND a.start_grant_id IS NULL AND t.state='queued'
                """, (self.clock(),)).fetchall()
            expired = [self._task_view(con, row) for row in rows]
        for task in expired:
            try:
                self.withdraw_reservation(task)
            except DomainError as exc:
                if exc.code != "withdrawal_not_safe":
                    raise

    def confirm_reward_eligibility(self, receipt_id, proof_id):
        """Called only by the trusted settlement adapter after verifying eligibility."""
        _text(proof_id)
        with self._transaction() as con:
            receipt = self._receipt_row(con, receipt_id, PROVIDER_SCOPE)
            payload = self._receipt_view(con, receipt)
            if payload["delivery_ack"] != "accepted" or payload["execution_profile_id"] != PROFILE:
                _fail("reward_delivery_unconfirmed", 409)
            row = con.execute("""SELECT e.node_id,e.executor,e.artifact_count
                FROM node_execution_ledger e JOIN provider_pool_bindings b ON b.node=e.node_id AND b.executor=e.executor
                WHERE e.attempt_key=? AND e.pool_id=? AND e.delivery_ack='accepted'""",
                              (self._shared_hash(payload["attempt_id"]), self.provider_pool_id)).fetchone()
            if row is None or row["artifact_count"] != 1:
                _fail("reward_node_unconfirmed", 409)
            old = con.execute("""SELECT receipt_id,proof_id FROM provider_pool_qualified_receipts
                WHERE receipt_id=? OR proof_id=?""", (receipt_id, proof_id)).fetchone()
            if old is not None:
                if tuple(old) != (receipt_id, proof_id):
                    _fail("reward_proof_conflict", 409)
                return False
            con.execute("INSERT INTO provider_pool_qualified_receipts VALUES(?,?,?,?,1)",
                        (receipt_id, proof_id, row["node_id"], row["executor"]))
            return True

    def _node_execution_counts(self, con, pool_id, node_id, executor):
        counts = super()._node_execution_counts(con, pool_id, node_id, executor)
        counts["rewardable_images"] = con.execute("""SELECT COALESCE(SUM(images),0)
            FROM provider_pool_qualified_receipts WHERE node=? AND executor=?""",
                                                 (node_id, executor)).fetchone()[0] if pool_id == self.provider_pool_id else 0
        return counts
