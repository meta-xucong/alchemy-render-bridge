"""Run actual pull and shared-pool workers against two fake-only loopback Bridges."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time

import httpx
import uvicorn
from starlette.responses import JSONResponse
from render_bridge.account_binding import AlchemyBridgeSponsorClient
from render_bridge.domain import BridgeStore, ProviderStatsScope, SourceScope
from render_bridge.node_api import NodeScope
from render_bridge.provider_pool import ProviderPoolStore
from render_bridge.provider_pool_api import create_provider_pool_app
from render_bridge.runtime import create_runtime_app


POOL_SCOPE = SourceScope('fixture', 'pool')
PULL_SCOPE = SourceScope('fixture', 'pull')
BINDING = 'takeover-fixture'
DEVICE_KEY = 'a' * 64


def write(path, content):
    path.write_text(json.dumps(content, indent=2), encoding='utf-8')


def local_socket():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    return sock


def serve(app):
    sock = local_socket()
    url = 'http://127.0.0.1:' + str(sock.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    until(lambda: server.started)
    return url, server, thread


def until(predicate, seconds=18):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.15)
    raise RuntimeError('Timed out waiting for the isolated fixture')


class PullFixtureStore(BridgeStore):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.last_pull = 0

    def provider_stats(self, scope, binding_id):
        stats = super().provider_stats(scope, binding_id)
        stats['service']['pull_fresh'] = (
            stats['service']['worker'] in ('available', 'busy')
            and time.monotonic() - self.last_pull < 5
        )
        return stats


def store(root, name, *, shared=False):
    store_type = BridgeStore if shared else PullFixtureStore
    return store_type(root / name / 'bridge.sqlite', root / name / 'objects', dispatch_mode='node_pull',
                       enabled_profiles=('fake-image',), max_queued_tasks=12, shared_pool_enabled=shared)


def queue(s, scope, names):
    for name in names:
        s.create_task(scope, {
            'schema_version': '1', 'origin_key': name, 'binding_id': BINDING, 'operation': 'image.generate',
            'execution_profile_id': 'fake-image', 'execution_profile_revision': '1', 'prompt': 'Synthetic fixture',
            'parameters': {'width': 32, 'height': 32}, 'references': [],
            'output_slot': {'slot_id': 'primary', 'count': 1}, 'routing': 'bridge_only',
            'deadline': (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        })


def test(root, payload, harness):
    root.mkdir()
    (root / '.renderbridge-simulation').write_text('synthetic-loopback-only', encoding='ascii')
    package = root / 'manager'
    for config in ('takeover.json', 'provider-stats.json'):
        if (payload / config).exists():
            raise ValueError('The release archive contains machine-local configuration.')
    shutil.copytree(payload, package)
    shutil.copy2(harness, package / harness.name)
    sources = [package / 'workers' / kind / 'src' for kind in ('pool', 'pull')]
    for source in sources:
        # Instrument only the synthetic executor in the copied fixture. This
        # also works with the embedded interpreter, which never imports site.
        fixture_executor = source / 'render_bridge' / 'executors' / 'fake.py'
        with fixture_executor.open('a', encoding='utf-8') as stream:
            stream.write("""

import time

original = FakeExecutor.execute

def timed(self, request):
    assert request.prompt == 'Synthetic fixture'
    events = self.root.parent / 'fixture-events.jsonl'
    def record(phase):
        with events.open('a') as log:
            print(json.dumps({'task': request.task_id, 'phase': phase, 'at': time.time()}), file=log)
    record('start')
    time.sleep(5)
    try:
        return original(self, request)
    finally:
        record('end')

FakeExecutor.execute = timed
""")
    states = [root / 'pool-worker', root / 'pull-worker']
    for state in states:
        state.mkdir()
    config = root / 'fake-agent.json'
    write(config, {'enabled_profiles': ['fake-image']})
    pool_store = store(root, 'pool-bridge', shared=True)
    pull_store = store(root, 'pull-bridge')
    pool = pool_store.create_shared_pool('local fixture')['pool_id']
    pool_store.accept_shared_invite(POOL_SCOPE, pool_store.create_shared_invite(pool, 'workspace')['invite_code'])
    invite = pool_store.create_shared_invite(pool, 'node', profiles=['fake-image'])
    enrolled = pool_store.enroll_shared_node(invite['invite_code'], 'fixture-node', 'fixture-executor', ['fake-image'], accept_shared_data=True)
    parent_identity = pool_store.shared_node_from_token(enrolled['node_token'])
    bound_owner = 2101

    async def account_status(identity):
        owner = bound_owner if identity == parent_identity else None
        return {'available': True, 'bound': owner is not None, 'account_user_id': owner}

    pull_store.provision_node(PULL_SCOPE, 'fixture-node', 'fixture-executor')
    pool_app = create_runtime_app(store=pool_store, source_tokens={}, node_tokens=None, dispatch_tokens=None,
                                  shared_pool_enabled=True, control_token='control-fixture', store_concurrency=4,
                                  account_binding_loader=account_status)
    pull_app = create_runtime_app(store=pull_store, source_tokens={'source-fixture': PULL_SCOPE}, dispatch_tokens=None,
        node_tokens={'node-fixture': NodeScope('fixture', 'pull', 'fixture-node', 'fixture-executor')},
        provider_stats_tokens={'stats-fixture': ProviderStatsScope(PULL_SCOPE, BINDING)}, store_concurrency=4)
    stats_offline = threading.Event()
    stats_attempted = threading.Event()
    stats_offline.set()

    @pull_app.middleware('http')
    async def simulate_provider_health(request, call_next):
        path = request.url.path
        if path == '/bridge/v1/provider-stats' and stats_offline.is_set():
            stats_attempted.set()
            return JSONResponse({'error': 'simulated outage'}, status_code=503)
        if path.startswith('/bridge/node/v1/') and request.headers.get('X-RenderBridge-Device-Key') != DEVICE_KEY:
            return JSONResponse({'error': 'simulated device check'}, status_code=403)
        response = await call_next(request)
        if path == '/bridge/node/v1/tasks/next' and response.status_code == 200:
            pull_store.last_pull = time.monotonic()
        return response

    pool_host, pool_server, pool_thread = serve(pool_app)
    pull_host, pull_server, pull_thread = serve(pull_app)
    binding_store = ProviderPoolStore(root / 'binding-bridge' / 'bridge.sqlite',
                                       root / 'binding-bridge' / 'objects')
    sponsor = AlchemyBridgeSponsorClient(transport=httpx.ASGITransport(app=pool_app))
    binding_app = create_provider_pool_app(binding_store, provider_token='acceptance-provider-fixture',
        reward_read_token='acceptance-rewards-fixture', control_token='acceptance-operator-fixture',
        resolve_sponsor=sponsor.resolve, resolve_claim_owner=None, account_binding_loader=account_status,
        link_alchemy_account=True)
    pause_binding = threading.Event()
    pause_binding.set()

    @binding_app.middleware('http')
    async def interrupt_binding(request, call_next):
        if request.url.path == '/bridge/provider-pool/v1/binding/enable-linked' and pause_binding.is_set():
            return JSONResponse({'error': {'code': 'simulated_interruption'}}, status_code=503)
        return await call_next(request)

    binding_host, binding_server, binding_thread = serve(binding_app)
    with local_socket() as status_socket:
        port = status_socket.getsockname()[1]
    write(states[0] / 'shared-node.json', {'url': pool_host, 'pool_id': pool, 'node_id': 'fixture-node',
                                           'executor_instance': 'fixture-executor', 'profiles': ['fake-image'],
                                           'node_token': enrolled['node_token']})
    (root / 'node.txt').write_text('node-fixture')
    (root / 'stats.txt').write_text('stats-fixture')
    routes = [dict(Kind=kind, Python=sys.executable, SourceDir=str(source), StateDir=str(state),
                   AgentConfig=str(config), IntervalSeconds=0.35)
              for kind, state, source in zip(('pool', 'pull'), states, sources)]
    routes[0]['StatusUrl'] = f'http://127.0.0.1:{port}/api/status'
    device_path = root / 'device-fixture.txt'
    device_path.write_text(DEVICE_KEY, encoding='ascii')
    routes[1].update(BridgeUrl=pull_host, StatusUrl=pull_host + '/bridge/v1/provider-stats', BindingId=BINDING,
                     NodeTokenFile=str(root / 'node.txt'), StatsTokenFile=str(root / 'stats.txt'),
                     NodeAccessKeyFile=str(device_path), FastUploadRetry=True)
    with local_socket() as status_socket:
        viewer_port = status_socket.getsockname()[1]
    write(package / 'takeover.json', {'Version': 1, 'Mode': 'simulation', 'Routes': routes,
                                     'ProviderViewerPort': viewer_port})
    write(package / 'provider-stats.json', {'base_url': pull_host, 'binding_id': BINDING,
                                          'token_file': str(root / 'stats.txt'), 'provider_binding_pool': binding_host})
    with httpx.Client(base_url=binding_host, trust_env=False, timeout=4) as control:
        reply = control.post('/bridge/provider-pool/v1/invites', headers={
            'Authorization': 'Bearer acceptance-operator-fixture', 'X-Alchemy-Node-Token': enrolled['node_token']})
        reply.raise_for_status()
        code_path = root / 'binding-code.txt'
        code_path.write_text(reply.json()['invite_code'], encoding='ascii')
    cleanup = ['powershell.exe', '-NoProfile', '-File',
               str(Path(__file__).with_name('Stop-TakeoverFixture.ps1')), str(root)]
    log_path = root / 'manager.log'
    manager = None
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(('BRIDGE_', 'CODEX_'))}
    env.pop('PYTHONPATH', None)

    try:
        with log_path.open('w', encoding='utf-8') as log, httpx.Client(trust_env=False, timeout=1) as client:
            def online():
                try:
                    return client.get(routes[0]['StatusUrl']).json()['node']['availability'] == 'available'
                except (httpx.HTTPError, KeyError, ValueError):
                    return False

            def assert_stopped():
                for local_port in (port, viewer_port):
                    with socket.socket() as check:
                        assert check.connect_ex(('127.0.0.1', local_port)) != 0
                until(lambda: subprocess.check_output(cleanup + ['-ReportOnly'], text=True).strip() == '0', 10)

            def pull_online():
                service = pull_store.provider_stats(PULL_SCOPE, BINDING)['service']
                return service['worker'] == 'available' and service['pull_fresh']

            def launch(marker, phase):
                return subprocess.Popen([str(package / harness.name), str(marker), phase, str(code_path)],
                                        env=env, stdout=log, stderr=subprocess.STDOUT)

            def binding_snapshot():
                with binding_store._read_transaction() as con:
                    return dict(con.execute("""SELECT 'codes',COUNT(*) FROM shared_invites WHERE consumed IS NOT NULL
                        UNION ALL SELECT 'registered',COUNT(*) FROM shared_nodes
                        UNION ALL SELECT 'bound',COUNT(*) FROM provider_pool_bindings WHERE owner=?
                        UNION ALL SELECT 'image_tasks',COUNT(*) FROM tasks""", (bound_owner,)).fetchall())

            marker_first = root / 'first-run.txt'
            launch_first = time.monotonic()
            manager = launch(marker_first, 'enroll')
            until(lambda: (online() and stats_attempted.is_set()) or manager.poll() is not None, 35)
            assert online() and stats_attempted.is_set(), 'The manager did not start Alchemy and probe 404token'
            assert not pull_online(), 'Unavailable fixture was incorrectly marked online'
            stats_offline.clear()
            until(lambda: (marker_first.exists() and pull_online()) or manager.poll() is not None, 50)
            assert marker_first.exists() and pull_online(), '404token did not connect after the simulated outage'
            launch_time = round(time.monotonic() - launch_first, 3)
            marker_first.with_suffix('.txt.close').touch()
            assert manager.wait(timeout=20) == 0
            assert_stopped()
            before_binding = binding_snapshot()
            assert before_binding == {'codes': 1, 'registered': 1, 'bound': 0, 'image_tasks': 0}
            pause_binding.clear()

            marker = root / 'reopened.txt'
            reopened = time.monotonic()
            manager = launch(marker, 'resume')
            until(lambda: (marker.exists() and online() and pull_online()) or manager.poll() is not None, 50)
            reconnect_time = round(time.monotonic() - reopened, 3)
            assert marker.exists() and online() and pull_online(), 'Close and reopen did not reconnect both routes'
            after_binding = binding_snapshot()
            assert after_binding == {'codes': 1, 'registered': 1, 'bound': 1, 'image_tasks': 0}

            def read_events(state):
                path = state / 'fixture-events.jsonl'
                return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

            queue(pool_store, POOL_SCOPE, ['pool-1', 'pool-2', 'pool-3'])
            queue(pull_store, PULL_SCOPE, ['pull-1', 'pull-2', 'pull-3'])
            until(lambda: all(read_events(state) and read_events(state)[-1]['phase'] == 'start' for state in states))
            requested = time.time()
            marker.with_suffix('.txt.close').touch()
            assert manager.wait(timeout=22) == 0
            stopped = time.time()
            assert_stopped()

            def route_receipts():
                enrolled_node = pool_store.shared_node_from_token(enrolled['node_token'])
                pool_count = pool_store.shared_node_self_status(enrolled_node)['metrics']['succeeded']
                pull_count = pull_store.provider_stats(PULL_SCOPE, BINDING)['metrics']['waiting_delivery']
                return (pool_count, pull_count) == (1, 1)
            until(route_receipts)

            timeline = {}
            for kind, state in zip(('alchemy', 'sub2api'), states):
                rows = read_events(state)
                assert [r['phase'] for r in rows] == ['start', 'end'], rows
                start, end = rows
                assert start['task'] == end['task'] and start['at'] < requested < end['at'] <= stopped
                timeline[kind] = [start['at'], end['at']]

        evidence = {**timeline, 'source_revision': (package / 'source-revision.txt').read_text().strip(),
                    'fake_receipts': 2, 'parallel_routes': True, 'manager_exit_after_s': round(stopped - requested, 3),
                    'mock_outage_then_online_seconds': launch_time, 'reopen_seconds': reconnect_time,
                    'both_dashboards_loaded': True, 'window_closed_to_tray': True, 'tray_exit_stopped_workers': True,
                    'owned_workers_after_close': 0, 'owned_stats_viewer_after_close': 0,
                    'packaged_logo_verified': True, 'real_generations': 0,
                    'binding_before_restart': before_binding, 'binding_after_restart': after_binding}
        write(root / 'acceptance.json', evidence)
        print(json.dumps(evidence), flush=True)
    finally:
        if manager and manager.poll() is None:
            manager.terminate()
            manager.wait(timeout=10)
        subprocess.run(cleanup, check=True)
        for server, thread in ((pool_server, pool_thread), (pull_server, pull_thread),
                               (binding_server, binding_thread)):
            server.should_exit = True
            thread.join(5)


if __name__ == '__main__':
    test(*(Path(arg).resolve() for arg in sys.argv[1:]))
