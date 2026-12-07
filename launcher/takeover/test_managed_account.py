"""The desktop Worker gates pulls on a verified account, independently of heartbeat."""
import json
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from render_bridge.agent.health import ProfileHealthReporter
from render_bridge.agent.journal import AgentJournal
from render_bridge.executors.base import ExecutionResult

from managed_account import (
    ACCOUNT_TIMEOUT, INITIALIZE_TIMEOUT, TRACKED_SESSION_AGE, UNTRACKED_SESSION_AGE,
    AccountProbeSession, ManagedAccountGate, ProbeResult, SharedAccountProbe, check_account,
)
from managed_worker import maintain_provider_binding, poll_while_open
from render_bridge.agent.journal import AgentBusy


@pytest.mark.parametrize('identity,usage,expected', [
    (None, True, 'login_required'),
    ({'type': 'chatgpt'}, True, 'ready'),
    ({'type': 'chatgpt'}, False, 'usage_unavailable'),
    ({'type': 'chatgpt'}, None, 'retrying'),
    ([], True, 'retrying'),
])
def test_account_probe_does_not_start_a_turn(identity, usage, expected):
    calls = []

    class Session:
        def __init__(self, argv, cwd, timeout):
            assert argv == ['codex', 'app-server', '--stdio']
            assert isinstance(cwd, Path) and cwd.is_dir()
            assert timeout == INITIALIZE_TIMEOUT

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send(self, message):
            assert message == {'method': 'initialized'}

        def request(self, method, params):
            calls.append(method)
            if method == 'account/read':
                assert params == {'refreshToken': False}
                assert self.timeout == ACCOUNT_TIMEOUT
                return {'account': identity, 'requiresOpenaiAuth': True}
            if method == 'account/rateLimits/read':
                assert params == {'supportsLunaReserve': False, 'excludeResetCreditDetails': True}
                return {'ordinaryUsageAllowed': usage}
            assert method == 'initialize'
            return {}

    assert check_account('codex', session_factory=Session).status == expected
    assert calls == ['initialize', 'account/read'] + (['account/rateLimits/read'] if isinstance(identity, dict) else [])


@pytest.mark.parametrize('error', [TimeoutError, RuntimeError])
def test_account_probe_transport_failure_retries(error):
    class Session:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send(self, message):
            pass

        def request(self, method, params):
            if method == 'account/read':
                return {'account': {'type': 'chatgpt'}, 'requiresOpenaiAuth': True}
            if method == 'account/rateLimits/read':
                raise error('temporary endpoint error')

    assert check_account('codex', session_factory=Session) == ProbeResult(
        'retrying', 'quota', 'timeout' if error is TimeoutError else 'transport', 'signed_in')


def test_slow_account_response_completes_and_probes_reuse_the_same_process(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    clock, stalled = 0, False
    sessions, closed = [], []

    class Session:
        def __init__(self, _argv, _cwd, timeout):
            self.timeout = timeout
            self.calls = []
            sessions.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed.append(self)

        def send(self, notification):
            assert notification == {'method': 'initialized'}

        def request(self, method, _params):
            nonlocal clock
            self.calls.append(method)
            if method == 'account/read':
                # A real reply after eleven seconds could never pass the old eight-second deadline.
                duration = 25 if stalled else 11
                clock += min(duration, self.timeout)
                if duration > self.timeout:
                    raise TimeoutError
                return {'account': {'type': 'chatgpt'}, 'requiresOpenaiAuth': True}
            if method == 'account/rateLimits/read':
                return {'ordinaryUsageAllowed': True}
            assert method == 'initialize'
            return {}

    probe = AccountProbeSession(session_factory=Session, clock=lambda: clock)
    try:
        assert probe('codex').status == 'ready'
        assert probe.metrics == {'reused_session': False, 'initialize_seconds': 0,
                                 'account_seconds': 11, 'quota_seconds': 0}
        assert probe('codex').status == 'ready'
        assert probe.metrics['reused_session']
        assert len(sessions) == 1 and sessions[0].calls.count('initialize') == 1
        clock += UNTRACKED_SESSION_AGE
        assert probe('codex').status == 'ready'
        assert len(sessions) == 2 and closed == sessions[:1]
        (tmp_path / 'auth.json').write_text('{}')
        assert probe('codex').status == 'ready'
        assert len(sessions) == 3 and closed == sessions[:2]
        clock += UNTRACKED_SESSION_AGE
        assert probe('codex').status == 'ready'
        assert probe.metrics['reused_session'] and len(sessions) == 3
        clock += TRACKED_SESSION_AGE
        assert probe('codex').status == 'ready'
        assert len(sessions) == 4 and closed == sessions[:3]
        stalled = True
        assert probe('codex') == ProbeResult('retrying', 'account', 'timeout')
        assert closed == sessions
        stalled = False
        assert probe('codex').status == 'ready'
        assert len(sessions) == 5
    finally:
        probe.close()


def test_background_probe_ownership_passes_to_the_other_worker(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    executable = tmp_path / 'codex.exe'
    executable.touch()
    clock = 0
    started = Event()
    took_over = Event()

    def make_worker(signal):
        def check(_):
            signal.set()
            return ProbeResult('ready', 'quota', account='signed_in', quota='available')

        return SharedAccountProbe(tmp_path, str(executable), 'manager',
                                  clock=lambda: clock, check=check,
                                  tool_probe=lambda _: {'schema_version_matches': True,
                                      'stdio_advertised': True, 'cli_version': 'codex-cli 0.163.0'})

    first, follower = make_worker(started), make_worker(took_over)
    first.start()
    follower_started = False
    try:
        assert started.wait(2)
        follower.start()
        follower_started = True
        assert not took_over.wait(0.1)
        first.close()
        clock = 21
        assert took_over.wait(3)
    finally:
        first.close()
        if follower_started:
            follower.close()


def test_shared_probe_keeps_heartbeats_running_and_resumes_both_routes(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    config = SimpleNamespace(executable='codex', enabled=True, model='image',
                             approval_policy='on-request', accepted_cli_version='codex-cli 0.163.0',
                             image_capability_verified=True, tool_policy_verified=True)
    time = 0
    status = ProbeResult('ready', 'quota', account='signed_in', quota='available')
    cli_calls, account_calls, heartbeats = [], [], []
    started, finish = Event(), Event()
    executable = tmp_path / 'codex.exe'
    executable.touch()

    def account_probe(_):
        account_calls.append(time)
        if time == 0:
            started.set()
            assert finish.wait(2)
        return status

    def tool_probe(_):
        cli_calls.append(time)
        return {'cli_version': config.accepted_cli_version,
                'schema_version_matches': True, 'stdio_advertised': True}

    def make_worker(kind, session='same-manager'):
        registry = SimpleNamespace(executors={'codex-image': SimpleNamespace(config=config)},
                                   account_health_probe_enabled=False, health_revalidation_generation=0)
        reporter = ProfileHealthReporter(AgentJournal(tmp_path / kind), registry, clock=lambda: time)
        display = tmp_path / f'codex-account-{kind}.json'
        shared = SharedAccountProbe(tmp_path, str(executable), session, check=account_probe,
                                    tool_probe=tool_probe, clock=lambda: time, wall_clock=lambda: 10_000 + time)
        return shared, ManagedAccountGate(reporter, display, 123, shared)

    pool, alchemy = make_worker('pool')
    provider, pull = make_worker('pull')

    def heartbeat(gate, connected=True):
        report, = gate.reporter.reports()
        gate.observe_heartbeat(connected)
        heartbeats.append((time, connected))
        return report

    thread = Thread(target=pool.tick)
    thread.start()
    try:
        assert started.wait(2)
        with pytest.raises(AgentBusy):
            provider.tick()
        assert heartbeat(alchemy)['health'] != 'available'
        assert heartbeat(pull)['health'] != 'available'
        assert not alchemy.can_poll() and not pull.can_poll()
    finally:
        finish.set()
        thread.join(timeout=2)
    provider.tick()
    assert cli_calls == account_calls == [0]
    assert not alchemy.can_poll()
    assert json.loads(alchemy.status_file.read_text())['status'] == 'waiting_heartbeat'
    assert alchemy.heartbeat_due()
    assert not alchemy.heartbeat_due()
    initial = [heartbeat(gate) for gate in (alchemy, pull)]
    assert all(report['evidence_kind'] == 'account_status' for report in initial)
    assert alchemy.can_poll() and pull.can_poll()

    status, time = ProbeResult('retrying', 'quota', 'timeout', 'signed_in'), 21
    provider.tick()
    for gate, original in zip((alchemy, pull), initial):
        assert heartbeat(gate) is original
        assert gate.can_poll()
        display = json.loads(gate.status_file.read_text())
        assert display['status'] == 'retrying' and display['can_poll'] and display['connected']
        assert display['stage'] == 'quota' and display['last_success_at'] == 10_000

    time = 49
    pool.tick()
    assert [heartbeat(gate) for gate in (alchemy, pull)] == initial

    time = 60
    assert not alchemy.can_poll() and not pull.can_poll()
    for gate in (alchemy, pull):
        assert heartbeat(gate)['health'] != 'available'
        assert json.loads(gate.status_file.read_text())['connected']
    renewals = Queue()
    last_renewal = None
    offers = []

    def enroll():
        nonlocal last_renewal
        last_renewal = 0 if last_renewal is None else last_renewal + 20
        renewals.put(last_renewal)

    def next_provider_task():
        offers.append('provider-offer')
        return offers[-1]

    client = SimpleNamespace(managed_account_gate=pull, next_provider_task=next_provider_task)
    with maintain_provider_binding(enroll, (OSError,), renew_interval=0.01) as binding_current:
        # Model 80 seconds of outage with the normal 20-second renewals. Without
        # background renewals the server's 60-second binding would have expired.
        for seconds in (0, 20, 40, 60, 80):
            assert renewals.get(timeout=2) == seconds
            assert poll_while_open(client, None, lambda: False, binding_current) is None
        assert not offers
        assert binding_current()
        status, time = ProbeResult('ready', 'quota', account='signed_in', quota='available'), 93
        pool.tick()
        assert heartbeat(alchemy)['health'] == heartbeat(pull)['health'] == 'available'
        assert alchemy.can_poll()
        assert poll_while_open(client, None, lambda: False, binding_current) == 'provider-offer'
        assert offers == ['provider-offer']

    time = 94
    pull.reporter.record_result('codex-image', ExecutionResult('terminal_failure', 'x',
        details={'profile_health_reason': 'auth_unavailable'}), 'attempt')
    assert not pull.can_poll()
    assert heartbeat(pull)['reason_code'] == 'auth_unavailable'

    time, status = 118, ProbeResult('usage_unavailable', 'quota', account='signed_in', quota='restricted')
    pool.tick()
    assert not alchemy.can_poll() and not pull.can_poll()
    assert heartbeat(alchemy)['reason_code'] == heartbeat(pull)['reason_code'] == 'quota_exhausted'
    assert json.loads(pull.status_file.read_text())['status'] == 'usage_unavailable'

    time, status = 140, ProbeResult('login_required', 'account', account='signed_out')
    provider.tick()
    assert heartbeat(alchemy)['reason_code'] == heartbeat(pull)['reason_code'] == 'auth_unavailable'
    assert not alchemy.can_poll() and not pull.can_poll()
    assert [event['status'] for event in pool.read()['events']] == [
        'ready', 'retrying', 'ready', 'usage_unavailable', 'login_required']
    next_session, next_worker = make_worker('new', 'new-manager')
    assert not next_session.read() and not next_worker.can_poll()

    time, status = 163, ProbeResult('ready', 'quota', account='signed_in', quota='available')
    pool.tick()
    assert poll_while_open(client, None, lambda: False, lambda: True,
                           refresh_heartbeat=lambda: heartbeat(pull)) == 'provider-offer'
    assert heartbeat(alchemy)['health'] == 'available' and alchemy.can_poll()
    (tmp_path / 'auth.json').write_text('{}')
    assert not pull.can_poll() and not alchemy.can_poll()
