"""Codex account readiness for workers owned by the desktop manager."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from render_bridge.executors.codex import StdioSession


def check_account(executable, *, session_factory=StdioSession):
    try:
        # A neutral working directory keeps the probe out of any task workspace.
        with TemporaryDirectory(prefix='renderbridge-account-') as directory:
            with session_factory([executable, 'app-server', '--stdio'], Path(directory), timeout=8) as session:
                session.request('initialize', {'clientInfo': {'name': 'alchemy-render-bridge-health', 'version': '1'}})
                session.send({'method': 'initialized'})
                details = session.request('account/read', {'refreshToken': False})
                if not isinstance(details, dict) or 'account' not in details or details.get('requiresOpenaiAuth') is not True:
                    return 'unverified'
                account = details['account']
                if account is None:
                    return 'login_required'
                if not isinstance(account, dict):
                    return 'unverified'
                limits = session.request('account/rateLimits/read',
                                         {'supportsLunaReserve': False, 'excludeResetCreditDetails': True})
                allowed = limits.get('ordinaryUsageAllowed') if isinstance(limits, dict) else None
                return 'ready' if allowed is True else 'usage_unavailable' if allowed is False else 'unverified'
    except TimeoutError:
        return 'timed_out'
    except Exception:
        return 'unverified'


class ManagedAccountGate:
    def __init__(self, reporter, status_file, owner, *, check=check_account):
        self.reporter = reporter
        self.status_file = status_file
        self.owner = owner
        self.check = check
        self.status = 'checking'
        self.last_revision = None
        self.connected = False
        reporter.registry.account_health_probe_enabled = True
        reporter.account_probe = self.probe
        self.publish('checking')

    def probe(self, executable, _cwd):
        self.status = self.check(executable)
        if self.status == 'timed_out':
            raise TimeoutError
        journal = self.reporter.journal
        fault = journal.health_fault('codex-image')
        account_fault = fault is not None and fault['reason'] in ('auth_unavailable', 'quota_exhausted')
        if self.status in ('unverified', 'login_required'):
            # Older Bridges can route around auth_unavailable but may accept an
            # unknown account. Keep either missing or unverifiable auth fenced.
            if not account_fault:
                journal.record_health_fault('codex-image', 'auth_unavailable', 'managed-codex-account',
                                            self.reporter.registry.health_revalidation_generation)
            return None
        if self.status == 'usage_unavailable' and account_fault:
            return None
        return self.status == 'ready'

    def observe_heartbeat(self, connected):
        self.connected = connected
        report = self._ready_report()
        if report is not None and report['report_revision'] != self.last_revision:
            self.last_revision = report['report_revision']
            status = self.status
            if status == 'timed_out':
                status = 'ready' if self._verified(report) else 'checking'
            self.publish('unverified' if not self._verified(report) and status == 'ready' else status)

    def can_poll(self):
        report = self._ready_report()
        return self.connected and report is not None and self.reporter.verified_account_report() is report

    def _ready_report(self):
        checked = self.reporter.last_probe
        if checked is None or not 0 <= self.reporter.clock() - checked < 60:
            return None
        return next((value for value in self.reporter.cached if value['profile_id'] == 'codex-image'), None)

    @staticmethod
    def _verified(report):
        return report['health'] == 'available' and report['evidence_kind'] == 'account_status'

    def publish(self, status):
        temp = self.status_file.with_suffix(f'.{os.getpid()}.tmp')
        try:
            temp.write_text(json.dumps({'owner': self.owner, 'status': status}), encoding='utf-8')
            temp.replace(self.status_file)
        except OSError:
            # The status file is display-only. Account readiness is still
            # enforced in the worker even if the GUI cannot read the snapshot.
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
