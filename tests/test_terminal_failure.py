"""Bound terminal account failure recovery; synthetic events, no real CLI/account."""
import json
from datetime import date
import unittest
from unittest.mock import patch

import test_agent_profiles
from fastapi.testclient import TestClient
from render_bridge.runtime import create_runtime_app
from render_bridge.node_api import NodeScope
from render_bridge.agent import NodeAgent
from render_bridge.agent.registry import ExecutorRegistry
from render_bridge.agent.health import ProfileHealthReporter
from render_bridge.agent.journal import InstanceLock
from render_bridge.domain import BridgeStore, DomainError, SourceScope
from render_bridge.executors.codex import CodexExecutor, CodexConfig
from render_bridge.executors.fake import FakeExecutor
from render_bridge.executors.base import ExecutionRequest, ExecutionResult, AttemptFiles
from render_bridge.fake import fixture_png


def events(info='unauthorized'):
    return [{'method': 'turn/completed', 'params': {'threadId': 'thread',
        'turn': {'id': 'turn', 'status': 'failed', 'items': [],
                 'error': {'codexErrorInfo': info, 'message': 'PRIVATE ERROR'}}}}]


def failed_image_events():
    image = {'type': 'imageGeneration', 'id': 'failed-image', 'status': 'failed',
             'result': '', 'failure': None}
    return [
        {'method': 'item/completed', 'params': {
            'threadId': 'thread', 'turnId': 'turn', 'item': image}},
        {'method': 'turn/completed', 'params': {
            'threadId': 'thread', 'turn': {'id': 'turn', 'status': 'completed'}}},
    ]


def rejected_argument_rollout(executor, request, home, *, extra_code="", result_call_id="call",
                              history=None, available=0, reported=None, prefix=""):
    thread, turn = "thread-arguments", "turn-arguments"
    files = AttemptFiles(executor.root, request, "codex-cli")
    files.begin()
    for name, proof in [
        ("codex-thread.json", {"thread_id": thread}),
        ("codex-turn.json", {"thread_id": thread, "turn_id": turn}),
        ("codex-completion.json", {"thread_id": thread, "turn_id": turn, "events": [
            {"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": turn, "status": "completed"}}}
        ]}),
    ]:
        (files.path / name).write_text(json.dumps(proof), encoding="utf-8")
    today = date.today()
    directory = home / "sessions" / str(today.year) / f"{today.month:02}" / f"{today.day:02}"
    directory.mkdir(parents=True, exist_ok=True)
    rows = [
        ("session_meta", {"id": thread, "cwd": str(files.path)}),
        ("event_msg", {"type": "task_started", "turn_id": turn}),
        ("turn_context", {"turn_id": turn, "cwd": str(files.path)}),
        ("response_item", {"type": "custom_tool_call", "name": "exec", "call_id": "call", "input":
            'const result = await tools.image_gen__imagegen({size:"1024x1536", n:1, prompt:"A 2:3 study"});\n'
            + extra_code + 'generatedImage(result);'}),
        ("response_item", {"type": "custom_tool_call_output", "call_id": result_call_id, "output": [
            {"type": "input_text", "text": "Script failed\nWall time 0.0 seconds\nOutput:\n"},
            {"type": "input_text", "text": "Script error:\nunknown field `size`, expected one of "
             "`prompt`, `transparent_background`, `referenced_image_paths`, `num_last_images_to_include` at line 1 column 7"},
        ]}),
        ("event_msg", {"type": "task_complete", "turn_id": turn}),
    ]
    if history is not None:
        rows[3][1]["input"] = (
            prefix + 'const result = await tools.image_gen__imagegen({prompt: "Independent scene", '
            f'num_last_images_to_include: {history}' + '});' + extra_code + ' generatedImage(result);'
        )
        output = rows[4][1]["output"]
        output[0]["text"] = "Script failed\nWall time 0.1 seconds\nOutput:\n"
        output[1]["text"] = (
            f"Script error:\nrequested the last {history if reported is None else reported} "
            f"conversation images, but only {available} were available"
        )
    (directory / f"rollout-fixture-{thread}.jsonl").write_text("".join(
        json.dumps({"type": kind, "payload": payload}) + "\n" for kind, payload in rows), encoding="utf-8")


class TerminalFailureTests(unittest.TestCase):
    setUp = test_agent_profiles.AgentProfilesTests.setUp
    tearDown = test_agent_profiles.AgentProfilesTests.tearDown
    create = test_agent_profiles.AgentProfilesTests.create

    def configured(self):
        executor = CodexExecutor(self.state/'executors', CodexConfig(enabled=True, model='fixture',
            accepted_cli_version='codex-cli 0.163.0',
            approval_policy='on-request', image_capability_verified=True, tool_policy_verified=True))
        registry = ExecutorRegistry({'codex-image': executor, 'fake-image': FakeExecutor(self.state/'executors')},
            health_reporting_enabled=True)
        agent = NodeAgent(self.client, self.state, registry=registry)
        agent.health_reporter = ProfileHealthReporter(agent.journal, registry, clock=lambda:self.now,
            codex_probe=lambda _:dict(cli_version='codex-cli 0.163.0', schema_version_matches=True, stdio_advertised=True),
            account_probe=lambda *_:True)
        return agent, executor

    def execute_failure(self, agent, executor, task, value=None):
        def execute(request):
            return executor.collect_completed(request, thread_id='thread', turn_id='turn',
                                              events=events() if value is None else value)
        with patch.object(executor, 'preflight', return_value=None), patch.object(executor, 'execute', side_effect=execute) as called:
            result = agent.execute_task(task)
        self.assertEqual(1, called.call_count)
        return result

    def assert_preserved(self, task):
        with self.store._connection() as con:
            attempt = con.execute('SELECT * FROM attempts WHERE task_id=?',(task,)).fetchone()
            self.assertTrue(attempt['start_grant_id'])
            self.assertEqual(('node','instance'), (attempt['original_node'],attempt['original_executor']))
        self.assertIsNone(self.store.get_task(self.scope,task)['receipt_id'])
        with self.assertRaises(DomainError):
            self.store.claim_task(self.scope,task,node_id='node',executor_instance='instance')
        task_value=self.store.get_task(self.scope,task)
        with self.assertRaises(DomainError):
            self.store.withdraw_before_start(self.scope,task,dict(schema_version='1',withdrawal_key='no',
                origin_key=task_value['origin_key'],attempt_id=task_value['attempt_id'],task_digest=task_value['task_digest']))

    def test_failed_image_event_reconciles_same_task_without_retry_or_artifact(self):
        agent,executor=self.configured();task=self.create('codex-image')
        with patch.object(executor,'_has_codex_thread_output',return_value=False):
            result=self.execute_failure(agent,executor,task,failed_image_events())
        self.assertEqual('terminal_failed',result['outcome'])
        remote=self.store.get_task(self.scope,task)
        self.assertEqual('failed',remote['state'])
        self.assertIsNone(remote['receipt_id'])
        self.assertFalse(agent.journal.occupied_by_other('next'))
        record=agent.journal.get(task)
        self.assertEqual('terminal_failed',record['state'])
        self.assertEqual('codex_image_generation_failed',record['terminal_failure']['reason_code'])
        with self.store._connection() as con:
            failure=con.execute('SELECT payload FROM terminal_failures WHERE task_id=?',(task,)).fetchone()
        self.assertEqual('codex_image_generation_failed',
                         json.loads(failure['payload'])['evidence']['reason_code'])
        self.assertFalse((agent.journal.root/'attempts'/task/record['attempt_id']/'result.original').exists())
        self.assertIsNone(agent.journal.health_fault('codex-image'))
        with patch.object(executor,'execute',side_effect=AssertionError('failed attempt must not rerun')):
            self.assertEqual('terminal_failed',agent.execute_task(task)['outcome'])

    def test_failed_image_event_recovers_after_agent_restart_from_same_completion(self):
        agent,executor=self.configured();task=self.create('codex-image')
        with patch.object(agent,'_save_terminal_failure',side_effect=SystemExit('crash')):
            with patch.object(executor,'_has_codex_thread_output',return_value=False):
                with self.assertRaises(SystemExit):
                    self.execute_failure(agent,executor,task,failed_image_events())
        self.assertEqual('start_requested',agent.journal.get(task)['state'])
        resumed,resumed_executor=self.configured()
        with patch.object(resumed_executor,'_has_codex_thread_output',return_value=False), \
             patch('subprocess.Popen',side_effect=AssertionError('must not relaunch Codex')):
            resumed.heartbeat()
        self.assertEqual('terminal_failed',resumed.journal.get(task)['state'])
        self.assertEqual('failed',self.store.get_task(self.scope,task)['state'])
        self.assertFalse(resumed.journal.occupied_by_other('next'))

    def test_confirmed_image_tool_argument_rejection_closes_original_attempt_after_restart(self):
        self._assert_rejected_recovery()

    def test_unavailable_history_releases_only_the_proven_attempt_after_restart(self):
        self._assert_rejected_recovery(history=1)

    def test_rejection_requires_one_bound_call_and_matching_unavailable_count(self):
        _, executor = self.configured()
        for i, (options, valid) in enumerate([
            (dict(history=3, available=1, prefix='// @exec: {"yield_time_ms": 120000}\n'), True),
            (dict(history=1, available=1), False),
            (dict(history=2, reported=1), False),
            (dict(history=1, result_call_id="elsewhere"), False),
            (dict(history=1, extra_code="throw Error();"), False),
            (dict(history=1, prefix="await tools.image_gen__imagegen({});"), False),
        ]):
            with self.subTest(i=i):
                req = ExecutionRequest(f"case-{i}", "attempt", "Scene", {"width": 32, "height": 32}, ())
                home = self.root / f"home-{i}"
                rejected_argument_rollout(executor, req, home, **options)
                with patch.object(CodexExecutor, "_codex_home", return_value=home):
                    self.assertEqual(executor.recover_terminal_failure(req) is not None, valid)

    def _assert_rejected_recovery(self, **options):
        agent, executor = self.configured()
        task = self.create("codex-image")
        home = self.root / "codex-home"

        def old_executor(request):
            rejected_argument_rollout(executor, request, home, **options)
            return ExecutionResult("needs_attention", "codex_single_image_event_required")

        with patch.object(executor, "preflight", return_value=None), patch.object(executor, "execute", side_effect=old_executor):
            agent.execute_task(task)
        before = agent.journal.get(task)
        self.assertEqual(before["state"], "execution_unknown")
        resumed, resumed_executor = self.configured()
        with (
            patch.object(CodexExecutor, "_codex_home", return_value=home),
            patch("subprocess.Popen", side_effect=AssertionError("must not open another Codex turn")),
        ):
            resumed.heartbeat()
        after = resumed.journal.get(task)
        self.assertEqual(after["state"], "terminal_failed")
        self.assertEqual(after["attempt_id"], before["attempt_id"])
        remote = self.store.get_task(self.scope, task)
        self.assertEqual(remote["state"], "failed")
        self.assertEqual(remote["action_required_detail"]["code"], "codex_image_tool_arguments_rejected")
        self.assertIsNone(remote["receipt_id"])
        self.assertFalse(resumed.journal.occupied_by_other("next"))
        self.assert_preserved(task)

    def test_ambiguous_tool_outputs_and_existing_original_stay_unknown(self):
        _, executor = self.configured()
        for index, options in enumerate([
            {"extra_code": 'await tools.image_gen__imagegen({prompt:"another call"});'},
            {"result_call_id": "another-call"},
            {},
        ]):
            with self.subTest(index=index):
                home = self.root / f"codex-home-{index}"
                req = ExecutionRequest(f"task-{index}", "attempt", "A 2:3 study", {"width": 32, "height": 32}, ())
                rejected_argument_rollout(executor, req, home, **options)
                if not options:
                    original = home / "generated_images/thread-arguments/image.png"
                    original.parent.mkdir(parents=True)
                    original.write_bytes(fixture_png())
                with patch.object(CodexExecutor, "_codex_home", return_value=home):
                    self.assertIsNone(executor.recover_terminal_failure(req))

    def test_terminal_failure_recovery_then_new_local_execution_and_old_no_replay(self):
        agent, executor=self.configured(); task=self.create('codex-image')
        self.assertEqual('terminal_failed',self.execute_failure(agent,executor,task)['outcome'])
        self.assertEqual('failed',self.store.get_task(self.scope,task)['state'])
        self.assertFalse(agent.journal.occupied_by_other('next'))
        self.assert_preserved(task)
        agent.registry.account_health_probe_enabled=True;self.now+=31;agent.heartbeat()
        fact=self.store.routing_availability(self.scope)['profiles'][1]
        self.assertEqual(('available','idle'),(fact['health'],fact['capacity']))
        with patch.object(executor,'execute',side_effect=AssertionError('must not regenerate')):
            self.assertEqual('terminal_failed',agent.execute_task(task)['outcome'])
        request=ExecutionRequest(**agent.journal.get(task)['request'])
        with patch('subprocess.Popen',side_effect=AssertionError('must not launch')):
            self.assertEqual('terminal_failure',executor.execute(request).status)
        def succeed(request):
            files=AttemptFiles(executor.root,request,'codex-cli')
            original=files.path/'image.png';original.write_bytes(fixture_png(32,24))
            return executor.collect_completed(request,thread_id='new-thread',turn_id='new-turn',events=[
                {'method':'item/completed','params':{'threadId':'new-thread','turnId':'new-turn',
                 'item':{'id':'image','type':'imageGeneration','status':'completed','savedPath':str(original.resolve())}}},
                {'method':'turn/completed','params':{'threadId':'new-thread','turn':{'id':'new-turn','status':'completed'}}}])
        with patch.object(executor,'preflight',return_value=None),patch.object(executor,'execute',side_effect=succeed) as called:
            self.assertEqual('artifact_committed',agent.execute_task(self.create('codex-image','next'))['outcome'])
            self.assertEqual(1,called.call_count)

    def test_lost_report_response_restart_and_heartbeat_reconcile_without_old_task_redelivery(self):
        agent,executor=self.configured();task=self.create('codex-image');real=self.client.terminal_failure
        def lost(*args):
            real(*args)
            raise TimeoutError('response lost')
        with patch.object(self.client,'terminal_failure',side_effect=lost):
            self.assertEqual('failure_report_pending',self.execute_failure(agent,executor,task)['outcome'])
        self.assertTrue(agent.journal.occupied_by_other('next'))
        self.assertEqual('failed',self.store.get_task(self.scope,task)['state'])
        self.store.close()
        self.store=BridgeStore(self.root/'ledger.db',self.root/'blobs',clock=lambda:self.now,
            enabled_profiles=['fake-image','codex-image','midjourney-manual'])
        app=create_runtime_app(store=self.store,source_tokens={'source':self.scope},
            node_tokens={'node':NodeScope('source','workspace','node','instance')},
            dispatch_tokens={'dispatch':self.scope})
        self.client.http.close()
        self.client.http=TestClient(app,base_url='http://127.0.0.1:8787',headers={'Authorization':'Bearer node'})
        # Both server instance and Agent now reload their independent durable state.
        resumed,_=self.configured()
        with patch('subprocess.Popen',side_effect=AssertionError('must not launch')):
            resumed.heartbeat()
        self.assertEqual('terminal_failed',resumed.journal.get(task)['state'])
        self.assertFalse(resumed.journal.occupied_by_other('next'))
        self.assertEqual('artifact_committed',resumed.execute_task(self.create('fake-image','next'))['outcome'])
        self.assert_preserved(task)

    def test_pre_report_failure_stays_occupied_until_new_task_edge_reconciles(self):
        agent,executor=self.configured();task=self.create('codex-image')
        with patch.object(self.client,'terminal_failure',side_effect=TimeoutError('not sent')):
            self.assertEqual('failure_report_pending',self.execute_failure(agent,executor,task)['outcome'])
            agent.heartbeat()
            self.assertTrue(agent.journal.occupied_by_other('next'))
        self.assertEqual('artifact_committed',agent.execute_task(self.create('fake-image','next'))['outcome'])
        self.assertEqual('failed',self.store.get_task(self.scope,task)['state'])

    def test_confirmed_codex_timeout_is_terminal_and_releases_server_and_local_slots(self):
        agent,executor=self.configured();task=self.create('codex-image')
        def timed_out(request):
            files=AttemptFiles(executor.root,request,'codex-cli')
            result=executor._terminal_timeout_failure(request,files,None,None,
                600,{'process_exit_code':143,'event_counts':{'turn/completed':0},
                     'captured_lifecycle_events':0})
            self.assertEqual('terminal_failure',result.status)
            return result
        with patch.object(executor,'preflight',return_value=None),patch.object(executor,'execute',side_effect=timed_out):
            self.assertEqual('terminal_failed',agent.execute_task(task)['outcome'])
        self.assertEqual('failed',self.store.get_task(self.scope,task)['state'])
        projected=self.store.get_task(self.scope,task)
        self.assertEqual('codex_turn_timed_out',projected['action_required_detail']['code'])
        self.assertIn('upstream',projected['action_required_detail']['message'])
        with self.store._connection() as con:
            evidence=con.execute('SELECT payload FROM terminal_failures WHERE task_id=?',(task,)).fetchone()
        self.assertEqual('codex_turn_timed_out',__import__('json').loads(evidence['payload'])['evidence']['reason_code'])
        self.assertFalse(agent.journal.occupied_by_other('next'))
        self.assertEqual('artifact_committed',agent.execute_task(self.create('fake-image','next'))['outcome'])

    def test_cancel_requested_completed_artifact_terminalizes_without_upload_or_reexecution(self):
        agent,executor=self.configured();task=self.create('codex-image')
        claim=self.client.claim(task);self.client.start(task,claim['claim_id'])
        self.store.cancel_task(self.scope,task)
        record={'task_id':task,'attempt_id':claim['attempt_id'],'state':'artifact_ready',
                'artifact':'attempts/'+task+'/'+claim['attempt_id']+'/result.original',
                'sha256':'a'*64,'size':1,'mime_type':'image/png'}
        artifact=agent.journal.root/record['artifact'];artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b'complete-local-artifact')
        agent.journal.save(record)
        with patch.object(self.client,'create_upload',side_effect=AssertionError('canceled task must not upload')), \
             patch.object(executor,'execute',side_effect=AssertionError('completed task must not execute again')):
            result=agent.execute_task(task)
        self.assertEqual('cancel_completed',result['outcome'])
        self.assertEqual('canceled',self.store.get_task(self.scope,task)['state'])
        self.assertEqual('canceled',agent.journal.get(task)['state'])
        self.assertIsNone(self.store.get_task(self.scope,task)['receipt_id'])
        self.assertFalse(agent.journal.occupied_by_other('next'))

    def test_cancel_requested_without_durable_artifact_remains_latched(self):
        agent,executor=self.configured();task=self.create('codex-image')
        claim=self.client.claim(task);grant=self.client.start(task,claim['claim_id'])
        agent.journal.save({'task_id':task,'attempt_id':claim['attempt_id'],
                            'start_grant_id':grant['start_grant_id'],'state':'execution_unknown'})
        self.store.cancel_task(self.scope,task)
        with patch.object(self.client,'cancel_completed',side_effect=AssertionError('no artifact evidence')):
            result=agent.execute_task(task)
        self.assertEqual('cancel_pending',result['outcome'])
        self.assertEqual('cancel_requested',self.store.get_task(self.scope,task)['state'])
        self.assertTrue(agent.journal.occupied_by_other('next'))

    def test_lost_cancel_confirmation_reconciles_same_attempt_without_upload(self):
        agent,executor=self.configured();task=self.create('codex-image')
        claim=self.client.claim(task);self.client.start(task,claim['claim_id'])
        self.store.cancel_task(self.scope,task)
        record={'task_id':task,'attempt_id':claim['attempt_id'],'state':'artifact_ready',
                'artifact':'attempts/'+task+'/'+claim['attempt_id']+'/result.original',
                'sha256':'a'*64,'size':1,'mime_type':'image/png'}
        artifact=agent.journal.root/record['artifact'];artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b'complete-local-artifact')
        agent.journal.save(record)
        confirm=self.client.cancel_completed
        def commit_then_lose_response(*args):
            confirm(*args)
            raise TimeoutError('confirmation response lost')
        with patch.object(self.client,'cancel_completed',side_effect=commit_then_lose_response), \
             patch.object(self.client,'create_upload',side_effect=AssertionError('canceled task must not upload')):
            self.assertEqual('cancel_pending',agent.execute_task(task)['outcome'])
        self.assertEqual('canceled',self.store.get_task(self.scope,task)['state'])
        with patch.object(self.client,'create_upload',side_effect=AssertionError('must not replay upload')), \
             patch.object(executor,'execute',side_effect=AssertionError('must not regenerate')):
            self.assertEqual('not_executable',agent.execute_task(task)['outcome'])
        self.assertEqual('canceled',agent.journal.get(task)['state'])

    def test_timeout_without_confirmed_local_exit_stays_unknown_and_occupied(self):
        agent,executor=self.configured();task=self.create('codex-image')
        def not_reaped(request):
            files=AttemptFiles(executor.root,request,'codex-cli')
            result=executor._terminal_timeout_failure(request,files,'thread','turn',600,
                {'process_exit_code':None,'event_counts':{},'captured_lifecycle_events':0})
            self.assertIsNone(result)
            from render_bridge.executors.base import ExecutionResult
            return ExecutionResult('execution_unknown','codex_turn_timeout_unconfirmed')
        with patch.object(executor,'preflight',return_value=None),patch.object(executor,'execute',side_effect=not_reaped):
            self.assertEqual('execution_unknown',agent.execute_task(task)['outcome'])
        self.assertEqual('execution_unknown',self.store.get_task(self.scope,task)['state'])
        self.assertTrue(agent.journal.occupied_by_other('next'))

    def test_reaped_timeout_evidence_survives_crash_before_server_report(self):
        agent,executor=self.configured();task=self.create('codex-image')
        def timed_out(request):
            files=AttemptFiles(executor.root,request,'codex-cli')
            return executor._terminal_timeout_failure(request,files,'thread','turn',600,
                {'process_exit_code':143,'event_counts':{},'captured_lifecycle_events':0})
        with patch.object(executor,'preflight',return_value=None),patch.object(executor,'execute',side_effect=timed_out), \
                patch.object(agent,'_save_terminal_failure',side_effect=SystemExit('crash after local timeout evidence')):
            with self.assertRaises(SystemExit):agent.execute_task(task)
        self.assertTrue(agent.journal.occupied_by_other('next'))
        resumed,_=self.configured()
        with patch('subprocess.Popen',side_effect=AssertionError('must not launch a new turn')):
            resumed.heartbeat()
        self.assertEqual('terminal_failed',resumed.journal.get(task)['state'])
        self.assertEqual('failed',self.store.get_task(self.scope,task)['state'])
        self.assertEqual('codex_turn_timed_out',self.store.get_task(self.scope,task)['action_required_detail']['code'])
        self.assertFalse(resumed.journal.occupied_by_other('next'))

    def test_timeout_report_failure_releases_local_slot_until_server_confirms(self):
        agent,executor=self.configured();task=self.create('codex-image')
        def timed_out(request):
            files=AttemptFiles(executor.root,request,'codex-cli')
            return executor._terminal_timeout_failure(request,files,'thread','turn',600,
                {'process_exit_code':0,'event_counts':{},'captured_lifecycle_events':0})
        with patch.object(executor,'preflight',return_value=None),patch.object(executor,'execute',side_effect=timed_out), \
                patch.object(self.client,'terminal_failure',side_effect=TimeoutError('confirmation unavailable')):
            self.assertEqual('failure_report_pending',agent.execute_task(task)['outcome'])
        self.assertEqual('running',self.store.get_task(self.scope,task)['state'])
        self.assertEqual('timeout_report_pending',agent.journal.get(task)['state'])
        self.assertFalse(agent.journal.occupied_by_other('next'))
        with patch.object(self.client,'terminal_failure',side_effect=TimeoutError('confirmation unavailable')):
            self.assertEqual('physical_slot_busy',agent.execute_task(self.create('fake-image','next'))['outcome'])
            self.assertFalse(agent.journal.occupied_by_other('another'))
        agent.heartbeat()
        self.assertEqual('terminal_failed',agent.journal.get(task)['state'])
        self.assertFalse(agent.journal.occupied_by_other('next'))

    def test_crash_after_completion_before_journal_projection_is_recovered_from_same_evidence(self):
        agent,executor=self.configured();task=self.create('codex-image')
        # Inject process death after durable Codex completion, before Agent's
        # failure_report_pending projection. BaseException bypasses error handling.
        with patch.object(agent,'_save_terminal_failure',side_effect=SystemExit('crash')):
            with self.assertRaises(SystemExit):self.execute_failure(agent,executor,task)
        self.assertEqual('start_requested',agent.journal.get(task)['state'])
        resumed,_=self.configured()
        with patch('subprocess.Popen',side_effect=AssertionError('must not launch')):resumed.heartbeat()
        self.assertEqual('terminal_failed',resumed.journal.get(task)['state'])
        self.assertEqual('failed',self.store.get_task(self.scope,task)['state'])

    def test_genuine_unknown_and_image_activity_are_never_released_by_health(self):
        cases=[events('internalServerError'),events(),events()]
        del cases[1][0]['params']['turn']['items']
        cases[2].insert(0,{'method':'item/started','params':{'threadId':'thread','turnId':'turn',
            'item':{'type':'imageGeneration','id':'image','status':'inProgress'}}})
        for i,value in enumerate(cases):
            with self.subTest(i=i):
                # Isolated trusted-node fixture per case, never reset occupancy.
                if i:self.tearDown();self.setUp()
                agent,executor=self.configured();task=self.create('codex-image')
                self.assertEqual('execution_unknown',self.execute_failure(agent,executor,task,value)['outcome'])
                agent.registry.account_health_probe_enabled=True;self.now+=31;agent.heartbeat()
                self.assertTrue(agent.journal.occupied_by_other('next'))
                self.assertEqual('physical_slot_busy',agent.execute_task(self.create('fake-image','next'))['outcome'])
                self.assertEqual('execution_unknown',self.store.get_task(self.scope,task)['state'])

    def test_node_report_binding_replay_scope_and_strict_shape(self):
        agent,executor=self.configured();task=self.create('codex-image')
        self.execute_failure(agent,executor,task)
        record=agent.journal.get(task); evidence=record['terminal_failure']
        one=self.client.terminal_failure(task,record['attempt_id'],evidence)
        two=self.client.terminal_failure(task,record['attempt_id'],evidence)
        self.assertEqual(one,two);self.assertNotIn('PRIVATE',str(one))
        body={'attempt_id':record['attempt_id'],'evidence':evidence}
        for changed in ({**body,'attempt_id':'wrong'}, {**body,'evidence':{**evidence,'turn_id':'other'}}):
            response=self.client.http.post('/bridge/node/v1/tasks/'+task+'/terminal-failure',json=changed)
            self.assertEqual(409,response.status_code)
        response=self.client.http.post('/bridge/node/v1/tasks/'+task+'/terminal-failure',json={**body,'unexpected':True})
        self.assertEqual(422,response.status_code)
        with self.assertRaises(DomainError):self.store.confirm_terminal_failure(self.scope,task,'other','instance',body)
        with self.assertRaises(DomainError):self.store.confirm_terminal_failure(SourceScope('other','workspace'),task,'node','instance',body)

    def test_heartbeat_cannot_reconcile_while_execution_instance_lock_is_held(self):
        agent,executor=self.configured();task=self.create('codex-image')
        with patch.object(self.client,'terminal_failure',side_effect=TimeoutError('not sent')):
            self.execute_failure(agent,executor,task)
        with InstanceLock(agent.journal.root/'agent.lock'):
            agent.heartbeat()
        self.assertEqual('failure_report_pending',agent.journal.get(task)['state'])
        agent.heartbeat()
        self.assertEqual('terminal_failed',agent.journal.get(task)['state'])
