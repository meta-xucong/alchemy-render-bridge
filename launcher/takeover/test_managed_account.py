"""The desktop Worker gates pulls on a verified account, independently of heartbeat."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from render_bridge.agent.health import ProfileHealthReporter
from render_bridge.agent.journal import AgentJournal
from render_bridge.executors.base import ExecutionResult

from managed_account import ManagedAccountGate, check_account


@pytest.mark.parametrize('identity,usage,expected', [
    (None, True, 'login_required'),
    ({'type': 'chatgpt'}, True, 'ready'),
    ({'type': 'chatgpt'}, False, 'usage_unavailable'),
    ({'type': 'chatgpt'}, None, 'unverified'),
    ([], True, 'unverified'),
])
def test_account_probe_does_not_start_a_turn(identity, usage, expected):
    calls = []

    class Session:
        def __init__(self, argv, cwd, timeout):
            assert argv == ['codex', 'app-server', '--stdio']
            assert isinstance(cwd, Path) and cwd.is_dir()
            assert timeout <= 8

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
                return {'account': identity, 'requiresOpenaiAuth': True}
            if method == 'account/rateLimits/read':
                assert params == {'supportsLunaReserve': False, 'excludeResetCreditDetails': True}
                return {'ordinaryUsageAllowed': usage}
            assert method == 'initialize'
            return {}

    assert check_account('codex', session_factory=Session) == expected
    assert calls == ['initialize', 'account/read'] + (['account/rateLimits/read'] if isinstance(identity, dict) else [])


def test_withhold_first_pull_and_recover_after_login(tmp_path):
    config = SimpleNamespace(executable='codex', enabled=True, model='image',
                             approval_policy='on-request', accepted_cli_version='codex-cli 0.163.0',
                             image_capability_verified=True, tool_policy_verified=True)
    registry = SimpleNamespace(executors={'codex-image': SimpleNamespace(config=config)},
                               account_health_probe_enabled=False, health_revalidation_generation=0)
    time = 0
    status = 'login_required'
    reporter = ProfileHealthReporter(AgentJournal(tmp_path), registry, clock=lambda: time,
        codex_probe=lambda _: {'cli_version': config.accepted_cli_version,
                               'schema_version_matches': True, 'stdio_advertised': True})
    display = tmp_path / 'codex-account-pull.json'
    gate = ManagedAccountGate(reporter, display, 123, check=lambda _: status)
    assert gate.can_poll() is False

    def assert_state(ready, health, reason, badge):
        profile = reporter.reports()[0]
        gate.observe_heartbeat(True)
        assert gate.can_poll() is ready
        assert (profile['health'], profile['reason_code']) == (health, reason)
        assert json.loads(display.read_text()) == {'owner': 123, 'status': badge}

    assert_state(False, 'unavailable', 'auth_unavailable', 'login_required')
    status, time = 'ready', 31
    assert_state(True, 'available', 'ready', 'ready')
    assert reporter.journal.health_fault('codex-image') is None

    reporter.record_result('codex-image', ExecutionResult('terminal_failure', 'x',
        details={'profile_health_reason': 'auth_unavailable'}), 'attempt')
    status, time = 'unverified', 32
    assert_state(False, 'unavailable', 'auth_unavailable', 'unverified')
    status, time = 'usage_unavailable', 63
    assert_state(False, 'unavailable', 'auth_unavailable', 'usage_unavailable')
    assert reporter.journal.health_fault('codex-image')['reason'] == 'auth_unavailable'
    status, time = 'ready', 94
    assert_state(True, 'available', 'ready', 'ready')
    gate.observe_heartbeat(False)
    assert gate.can_poll() is False
    gate.observe_heartbeat(True)
    time = 154
    assert gate.can_poll() is False
