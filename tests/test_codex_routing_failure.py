"""Only a fully bound, pre-tool routing error may release a failed turn."""
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from render_bridge.executors.base import AttemptFiles, ExecutionRequest
from render_bridge.executors.codex import CodexExecutor
from render_bridge.schemas import TerminalFailureEvidence
from test_shared_pool import SharedPoolStoreTests, task_payload
from test_terminal_failure import TerminalFailureTests


ERROR = "workspace routing discovery timed out"
REASON = "codex_workspace_routing_failed"


def write_turn(home, executor, request):
    files = AttemptFiles(executor.root, request, "codex-cli")
    files.begin()
    path = files.path
    thread, turn = "routing-thread", "routing-turn"
    event = {"method": "turn/completed", "params": {"threadId": thread, "turn": {
        "id": turn, "rootTurnId": turn, "status": "failed", "items": [], "itemsView": "notLoaded",
        "startedAt": 100, "completedAt": 210, "error": {"codexErrorInfo": "other", "message": ERROR}}}}
    binding = dict(thread_id=thread, turn_id=turn)
    for name, obj in [("thread", dict(thread_id=thread)), ("turn", binding),
                      ("completion", dict(**binding, events=[event]))]:
        (path / ("codex-" + name + ".json")).write_text(json.dumps(obj), encoding="utf-8")
    rows = [
        ("session_meta", dict(id=thread, cwd=str(path))),
        ("event_msg", dict(type="task_started", turn_id=turn, started_at=100)),
        ("turn_context", dict(turn_id=turn, cwd=str(path))),
        ("response_item", dict(type="message", role="user", content=[])),
        ("event_msg", dict(type="item_completed", thread_id=thread, turn_id=turn, item=dict(type="UserMessage"))),
        ("event_msg", dict(type="task_complete", turn_id=turn, started_at=100, completed_at=210,
                           last_agent_message=None, error=dict(codex_error_info="other", message=ERROR))),
    ]
    trace = home / "sessions" / date.today().strftime("%Y/%m/%d") / f"rollout-test-{thread}.jsonl"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_bytes(b"".join(json.dumps(dict(type=k, payload=v)).encode()+b"\n" for k, v in rows))
    return path, trace, event


class RoutingFailureTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        context = patch.dict(os.environ, CODEX_HOME=str(self.home))
        context.start()
        self.addCleanup(context.stop)
        self.executor = CodexExecutor(self.home / "executors")
        self.req = ExecutionRequest("task", "attempt", "portrait")
        self.path, self.trace, self.event = write_turn(self.home, self.executor, self.req)

    def test_live_and_recovered_evidence_match(self):
        result = self.executor.collect_completed(self.req, thread_id="routing-thread",
            turn_id="routing-turn", events=[self.event])
        self.assertEqual((result.status, result.code), ("terminal_failure", REASON))
        with patch.object(self.executor, "execute", side_effect=AssertionError("never execute")):
            replay = self.executor.recover_completed(self.req)
        self.assertEqual(result.details, replay.details)
        proof = TerminalFailureEvidence.model_validate(result.details["terminal_failure"])
        self.assertEqual(proof.reason_code, REASON)
        self.assertNotIn("profile_health_reason", result.details)
        self.assertNotIn(ERROR, str(proof))

    def test_missing_changed_or_ambiguous_evidence_keeps_latch(self):
        trace = self.trace.read_bytes()
        parts = trace.splitlines(keepends=True)
        for data in (b"", trace[:-1], trace+parts[-1], trace.replace(b"routing-turn",b"different"),
                     trace.replace(b"task_complete", b"turn_aborted"), trace.replace(b"210",b"211"),
                     trace.replace(b"UserMessage",b"AgentMessage"), trace.replace(b"other",b"unknown"),
                     trace.replace(ERROR.encode(), b"connection timed out"),
                     trace.replace(b'"role": "user"', b'"role": "assistant"'),
                     trace.replace(b'"type": "message"',b'"type": "custom_tool_call"'),
                     trace.replace(b'"type": "message"',b'"type": "image_generation_call"')):
            with self.subTest(size=len(data)):
                self.trace.write_bytes(data)
                self.assertIsNone(self.executor.recover_terminal_failure(self.req))
        self.trace.write_bytes(trace)
        saved = self.path / "codex-completion.json"
        original = saved.read_bytes()
        for data in (original.replace(b"failed",b"interrupted"), original.replace(b"other",b"unauthorized!"),
                     original.replace(b"timed out",b"timeout"), original.replace(b'[]',b'[{"type":"imageGeneration"}]')):
            saved.write_bytes(data)
            self.assertIsNone(self.executor.recover_terminal_failure(self.req))
        saved.write_bytes(original)
        for path in (self.path / "unclassified", self.trace.with_name("rollout-second-routing-thread.jsonl"),
                     self.home / "generated_images" / "routing-thread" / "a.png"):
            path.parent.mkdir(exist_ok=True,parents=True)
            path.write_bytes(b"untrusted")
            self.assertIsNone(self.executor.recover_terminal_failure(self.req))
            path.unlink()
        self.assertIsNotNone(self.executor.recover_terminal_failure(self.req))


class RecoveryTests(unittest.TestCase):
    setUp = TerminalFailureTests.setUp
    tearDown = TerminalFailureTests.tearDown
    create = TerminalFailureTests.create
    configured = TerminalFailureTests.configured

    def test_late_proof_only_reconciles_original_attempt(self):
        agent, executor = self.configured()
        task = self.create("codex-image")
        def delayed(request):
            _, trace, event = write_turn(self.state, executor, request)
            self.trace = trace
            self.content = trace.read_bytes()
            trace.write_bytes(b"")
            return executor.collect_completed(request, thread_id="routing-thread",
                turn_id="routing-turn", events=[event])
        with patch.dict(os.environ, CODEX_HOME=str(self.state)), patch.object(executor,"preflight",return_value=None), \
                patch.object(executor,"execute",side_effect=delayed) as execute:
            self.assertEqual(agent.execute_task(task)["outcome"], "execution_unknown")
            self.assertTrue(agent.journal.occupied_by_other("new"))
            self.trace.write_bytes(self.content)
            agent._retry_terminal_reports()
            agent._retry_terminal_reports()
            self.assertEqual(execute.call_count,1)
            self.assertEqual(agent.journal.get(task)["state"], "terminal_failed")
            self.assertFalse(agent.journal.occupied_by_other("new"))
            remote=self.store.get_task(self.scope,task)
            self.assertEqual(remote["action_required_detail"]["code"],REASON)
            self.assertIsNone(remote["receipt_id"])


class SharedRecoveryTests(unittest.TestCase):
    setUp = SharedPoolStoreTests.setUp
    tearDown = SharedPoolStoreTests.tearDown
    add_workspace = SharedPoolStoreTests.add_workspace
    add_node = SharedPoolStoreTests.add_node

    def test_release_reports_bound_no_dispatch_once(self):
        node,_ = self.add_node(1,profiles=("codex-image",))
        scope,_ = self.add_workspace(1)
        task = self.store.create_task(scope,task_payload("routing",self.now,profile_id="codex-image"))["remote_task_id"]
        assignment = self.store.next_shared_assignment(node)["assignment"]["assignment_id"]
        claim = self.store.claim_shared_assignment(node,assignment)
        grant = self.store.start_shared_execution(node,assignment,claim["claim_id"])
        body = dict(attempt_id=grant["attempt_id"], evidence=dict(schema_version="1",thread_id="t",turn_id="turn",
                                                                 reason_code=REASON,completion_sha256="a"*64))
        result = self.store.confirm_shared_terminal_failure(node,assignment,body)
        self.assertEqual(result,self.store.confirm_shared_terminal_failure(node,assignment,body))
        remote=self.store.get_task(scope,task)
        self.assertEqual(remote["state"],"failed")
        self.assertEqual(remote["action_required_detail"]["code"],REASON)
        self.assertIsNone(remote["receipt_id"])
        self.assertEqual(self.store.shared_node_self_status(node)["metrics"]["rewardable_images"],0)
