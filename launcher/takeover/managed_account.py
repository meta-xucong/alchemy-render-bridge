"""Share read-only Codex readiness between the desktop manager's Workers."""
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock, Thread
import time

from render_bridge.agent.journal import AgentBusy, InstanceLock
from render_bridge.executors.codex import StdioSession, probe_codex


PROOF_AGE = 60
READY_INTERVAL = 20
RETRY_INTERVAL = 5
TRACKED_SESSION_AGE = 5 * 60
UNTRACKED_SESSION_AGE = 60
INITIALIZE_TIMEOUT = 12
ACCOUNT_TIMEOUT = 24
QUOTA_TIMEOUT = 18
ACCOUNT_FAULTS = {'login_required': 'auth_unavailable', 'usage_unavailable': 'quota_exhausted'}
TASK_FAULTS = {*ACCOUNT_FAULTS.values(), 'probe_failed', 'tool_missing'}


@dataclass(frozen=True)
class ProbeResult:
    status: str
    stage: str
    error: str = ''
    account: str = 'unknown'
    quota: str = 'unknown'


def _credential_stamp():
    """Notice a replaced credential file without opening it."""
    home = os.environ.get('CODEX_HOME')
    if not home:
        return ''
    try:
        entry = (Path(home) / 'auth.json').stat()
        return f'{entry.st_ino}:{entry.st_mtime_ns}:{entry.st_size}'
    except FileNotFoundError:
        return ''
    except OSError:
        return None


class AccountProbeSession:
    """A short-lived, read-only app-server reused across background checks."""
    def __init__(self, *, session_factory=StdioSession, clock=time.monotonic, stopping=None):
        self.session_factory, self.clock = session_factory, clock
        self.stopping = stopping if stopping is not None else Event()
        self.lock = RLock()
        self.stack = ExitStack()
        self.session = None
        self.opened = None
        self.credential = None
        self.metrics = {}

    def close(self):
        with self.lock:
            self.session = None
            self.stack.close()

    def interrupt(self):
        # Wake a pending RPC during Worker shutdown. This process never owns a turn.
        with self.lock:
            if self.session is not None and self.session.process.poll() is None:
                try:
                    self.session.process.terminate()
                except OSError:
                    pass

    def _request(self, stage, method, params, timeout):
        self.session.timeout = timeout
        start = self.clock()
        try:
            return self.session.request(method, params)
        finally:
            self.metrics[stage + '_seconds'] = round(self.clock() - start, 3)

    def __call__(self, executable):
        stage, account = 'initialize', 'unknown'
        self.metrics = {'reused_session': False}
        credential = _credential_stamp()
        # The full proof still expires after 60 seconds. A visible credential file
        # permits longer process reuse because replacing the file invalidates the proof immediately.
        session_age = TRACKED_SESSION_AGE if credential else UNTRACKED_SESSION_AGE
        try:
            if self.session is None or self.credential != credential or self.clock() - self.opened >= session_age:
                self.close()
                directory = self.stack.enter_context(
                    TemporaryDirectory(prefix='renderbridge-account-', ignore_cleanup_errors=True))
                with self.lock:
                    if self.stopping.is_set():
                        raise InterruptedError
                    self.session = self.stack.enter_context(self.session_factory(
                        [executable, 'app-server', '--stdio'], Path(directory), timeout=INITIALIZE_TIMEOUT))
                self._request(stage, 'initialize', {
                    'clientInfo': {'name': 'alchemy-render-bridge-health', 'version': '2'}}, INITIALIZE_TIMEOUT)
                self.session.send({'method': 'initialized'})
                self.opened, self.credential = self.clock(), credential
            else:
                self.metrics['reused_session'] = True
            stage = 'account'
            details = self._request(stage, 'account/read', {'refreshToken': False}, ACCOUNT_TIMEOUT)
            if not isinstance(details, dict) or 'account' not in details or details.get('requiresOpenaiAuth') is not True:
                return ProbeResult('retrying', stage, 'unexpected_reply')
            identity = details['account']
            if identity is None:
                self.close()
                return ProbeResult('login_required', stage, account='signed_out')
            if not isinstance(identity, dict):
                return ProbeResult('retrying', stage, 'unexpected_reply')
            stage, account = 'quota', 'signed_in'
            limits = self._request(stage, 'account/rateLimits/read', {
                'supportsLunaReserve': False, 'excludeResetCreditDetails': True}, QUOTA_TIMEOUT)
            allowed = limits.get('ordinaryUsageAllowed') if isinstance(limits, dict) else None
            if allowed is True:
                return ProbeResult('ready', stage, account=account, quota='available')
            if allowed is False:
                return ProbeResult('usage_unavailable', stage, account=account, quota='restricted')
            return ProbeResult('retrying', stage, 'unexpected_reply', account)
        except TimeoutError:
            error = 'timeout'
        except (OSError, EOFError, RuntimeError):
            error = 'transport'
        except (TypeError, ValueError):
            error = 'unexpected_reply'
        # Discard a transport with an outstanding reply before sending any new RPC.
        self.close()
        return ProbeResult('retrying', stage, error, account)


def check_account(executable, *, session_factory=StdioSession):
    probe = AccountProbeSession(session_factory=session_factory)
    try:
        return probe(executable)
    finally:
        probe.close()


def _write_snapshot(path, snapshot):
    temporary = path.with_suffix(f'.{os.getpid()}.tmp')
    try:
        temporary.write_text(json.dumps(snapshot, allow_nan=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class SharedAccountProbe:
    """Only the Worker holding the OS lock can launch a probe for this installation."""
    def __init__(self, directory, executable, session, *, expected_version='codex-cli 0.163.0',
                 check=None, tool_probe=probe_codex,
                 clock=time.monotonic, wall_clock=time.time):
        self.executable, self.session = executable, session
        self.expected_version = expected_version
        self.check, self.tool_probe = check, tool_probe
        self.clock, self.wall_clock = clock, wall_clock
        key = f'{os.path.normcase(executable)}\0{expected_version}\0{os.path.normcase(os.environ.get("CODEX_HOME", ""))}'
        name = 'codex-probe-' + sha256(key.encode()).hexdigest()[:16]
        self.path = directory / (name + '.json')
        self.lock_path = directory / (name + '.lock')
        self.stopping = Event()
        self.probe = AccountProbeSession(clock=clock, stopping=self.stopping)
        self.thread = Thread(target=self._run, name='codex-background-health', daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stopping.set()
        self.probe.interrupt()
        self.thread.join(timeout=3)

    def _read_persisted(self):
        try:
            snapshot = json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(snapshot.get('result'), dict) and type(snapshot.get('checked_at')) in (int, float):
                return snapshot
        except (OSError, ValueError, AttributeError, KeyError):
            pass
        return {}

    def read(self):
        snapshot = self._read_persisted()
        return snapshot if snapshot.get('session') == self.session else {}

    def _run(self):
        while not self.stopping.is_set():
            try:
                with InstanceLock(self.lock_path):
                    # One Worker owns the short-lived app-server sessions. The other can
                    # take over if this Worker exits and releases its OS lock.
                    while not self.stopping.is_set():
                        try:
                            self._tick(self.check or self.probe)
                        except OSError:
                            pass  # Windows can briefly deny replacing a file another process is reading.
                        self.stopping.wait(1)
            except (OSError, AgentBusy):
                pass
            finally:
                self.probe.close()
            self.stopping.wait(1)

    def tick(self):
        with InstanceLock(self.lock_path):
            self._tick(self.check or check_account)

    def _tick(self, check):
        persisted = self._read_persisted()
        previous = persisted if persisted.get('session') == self.session else {}
        started = self.clock()
        checked = previous.get('checked_at')
        old_result = previous.get('result', {})
        delay = RETRY_INTERVAL if old_result.get('status') == 'retrying' else READY_INTERVAL
        credential = _credential_stamp()
        same_credentials = credential is not None and credential == previous.get('credential')
        if credential == previous.get('credential') and checked is not None and 0 <= started - checked < delay:
            return

        try:
            stat = Path(self.executable).stat()
            version_key = f'{stat.st_mtime_ns}:{stat.st_size}'
        except OSError:
            version_key = ''
        tool = previous.get('tool', {})
        same_binary = bool(version_key and version_key == previous.get('version_key'))
        tool_timed_out = False
        if not same_binary or not tool.get('schema_version_matches') or not tool.get('stdio_advertised'):
            measured = self.tool_probe(self.executable)
            tool = {key: measured.get(key) for key in (
                'code', 'health_reason', 'cli_version', 'schema_version_matches', 'stdio_advertised')}
            tool_timed_out = bool(measured.get('timed_out'))
        metrics = {}
        if credential is None:
            result = ProbeResult('retrying', 'account', 'credential_changed')
        elif tool_timed_out:
            result = ProbeResult('retrying', 'cli', 'timeout')
        elif tool.get('cli_version') != self.expected_version:
            result = ProbeResult('tool_unavailable', 'cli', 'version_unsupported' if tool.get('cli_version')
                                 else tool.get('health_reason') or 'unexpected_reply')
        elif not (tool.get('schema_version_matches') and tool.get('stdio_advertised')):
            result = ProbeResult('tool_unavailable', 'cli', tool.get('health_reason') or 'unexpected_reply')
        else:
            if not same_binary:
                self.probe.close()
            result = check(self.executable)
            if isinstance(check, AccountProbeSession):
                metrics = check.metrics

        if self.stopping.is_set():
            return
        if credential is None or credential != _credential_stamp():
            result = ProbeResult('retrying', 'account', 'credential_changed')
        finished, wall = self.clock(), int(self.wall_clock())
        good = previous.get('ready_at') if same_binary and same_credentials and result.status == 'retrying' else None
        last_success = persisted.get('last_success_at')
        if result.status == 'ready':
            good, last_success = finished, wall
        detail = asdict(result)
        events = persisted.get('events', [])
        # Compact local history keeps phase and error class without RPC responses.
        if detail != old_result:
            events = [*events[-23:], {'at': wall, 'seconds': round(finished - started, 2), **detail}]
        attempts = persisted.get('attempts', [])
        attempts = [*attempts[-23:], {'at': wall, **detail, **metrics}]
        _write_snapshot(self.path, {
            'session': self.session, 'version_key': version_key, 'tool': tool, 'credential': credential,
            'checked_at': finished, 'ready_at': good, 'last_success_at': last_success,
            'result': detail, 'events': events, 'attempts': attempts,
        })


class ManagedAccountGate:
    def __init__(self, reporter, status_file, owner, probe):
        self.reporter, self.status_file, self.owner, self.shared = reporter, status_file, owner, probe
        self.lock = RLock()
        self.connected = None
        self.heartbeat_at = None
        self.task_fault_at = None
        self.assessed = None
        self.last_early_heartbeat = None
        self.accepted_proof = None
        self.built_proof = None
        self.verified_report = None
        self.revoked_proof = None
        self.last_payload = None
        self.input_snapshot = {}
        self.input_proof = None
        self.core_reports, self.core_record_result = reporter.reports, reporter.record_result
        reporter.registry.account_health_probe_enabled = True
        reporter.codex_probe = self._tool_status
        reporter.account_probe = self._account_status
        reporter.reports = self.reports
        reporter.record_result = self.record_result
        self._publish({})

    def _fresh(self, stamp):
        return type(stamp) in (int, float) and 0 <= self.shared.clock() - stamp < PROOF_AGE

    def _proof(self, snapshot):
        stamp = snapshot.get('ready_at')
        credential = _credential_stamp()
        if (self._fresh(stamp) and credential is not None and credential == snapshot.get('credential')
                and stamp != self.revoked_proof
                and (self.task_fault_at is None or stamp > self.task_fault_at)):
            return stamp
        return None

    def _assessment(self, snapshot, proof):
        outcome = snapshot.get('result', {}).get('status')
        return (proof, outcome if proof is None else 'ready', snapshot.get('version_key'))

    def heartbeat_due(self):
        """Publish a real readiness transition promptly without accelerating healthy heartbeats."""
        with self.lock:
            snapshot = self.shared.read()
            if not snapshot:
                return False
            proof = self._proof(snapshot)
            assessment = self._assessment(snapshot, proof)
            disconnected_with_proof = self.connected is False and proof is not None
            if assessment == self.assessed and not disconnected_with_proof:
                return False
            now = self.shared.clock()
            if (proof is not None and self.connected is True and self.accepted_proof is not None
                    and 0 <= now - self.accepted_proof < PROOF_AGE - RETRY_INTERVAL):
                return False
            if self.last_early_heartbeat is not None and now - self.last_early_heartbeat < RETRY_INTERVAL:
                return False
            self.last_early_heartbeat = now
            return True

    def _tool_status(self, _executable):
        return self.input_snapshot.get('tool') or {
            'schema_version_matches': False, 'stdio_advertised': False, 'health_reason': 'probe_failed'}

    def _account_status(self, _executable, _cwd):
        if self.input_proof is not None:
            return True
        return None

    def record_result(self, profile, result, evidence):
        with self.lock:
            if profile == 'codex-image' and isinstance(result.details, dict):
                if result.details.get('profile_health_reason') in TASK_FAULTS:
                    self.task_fault_at = self.shared.clock()
            self.core_record_result(profile, result, evidence)

    def reports(self):
        with self.lock:
            snapshot = self.shared.read()
            proof = self._proof(snapshot)
            outcome = snapshot.get('result', {}).get('status')
            assessment = self._assessment(snapshot, proof)
            if assessment != self.assessed:
                self.reporter.last_probe = None
                if outcome in ACCOUNT_FAULTS:
                    self.reporter.journal.record_health_fault(
                        'codex-image', ACCOUNT_FAULTS[outcome], f'codex-probe-{snapshot["checked_at"]}',
                        self.reporter.registry.health_revalidation_generation)
                self.assessed = assessment
            self.input_snapshot, self.input_proof = snapshot, proof
            reports = self.core_reports()
            self.built_proof = None
            for index, report in enumerate(reports):
                if report['profile_id'] != 'codex-image':
                    continue
                if proof is not None and report['health'] == 'available' and report['evidence_kind'] == 'account_status':
                    # A repeated heartbeat must not make the same successful check look new to the server.
                    if self.verified_report is not None and proof == self.verified_report[0]:
                        report = reports[index] = self.verified_report[1]
                    else:
                        self.verified_report = (proof, report)
                    self.built_proof = proof
                elif proof is not None:
                    self.revoked_proof = proof
                break
            return reports

    def _may_poll(self, snapshot):
        return (self.connected is True and self._proof(snapshot) is not None
                and self._fresh(self.accepted_proof)
                and self.accepted_proof <= snapshot['ready_at'])

    def can_poll(self):
        with self.lock:
            snapshot = self.shared.read()
            return self._publish(snapshot)

    def observe_heartbeat(self, connected):
        with self.lock:
            self.connected = connected
            self.heartbeat_at = int(self.shared.wall_clock())
            self.accepted_proof = self.built_proof if connected else None
            self._publish(self.shared.read())

    def _publish(self, snapshot):
        ready = self._may_poll(snapshot)
        result = snapshot.get('result', {})
        status = result.get('status', 'checking')
        if status == 'ready' and not ready:
            status = 'waiting_heartbeat' if self._proof(snapshot) is not None else 'retrying'
        payload = {
            'owner': self.owner, 'session': self.shared.session, 'status': status, 'can_poll': ready,
            'connected': self.connected, 'heartbeat_at': self.heartbeat_at,
            'account': result.get('account', 'unknown'),
            'quota': result.get('quota', 'unknown'), 'stage': result.get('stage', ''),
            'error': result.get('error', ''), 'last_success_at': snapshot.get('last_success_at'),
        }
        if payload != self.last_payload or not self.status_file.exists():
            try:
                _write_snapshot(self.status_file, payload)
            except OSError:
                pass
            else:
                self.last_payload = payload
        return ready
