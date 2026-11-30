"""Bound the original Worker to this launcher without interrupting a task."""
import ctypes
from ctypes import wintypes
from contextlib import contextmanager
import importlib
import importlib.util
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace


def main():
    _, owner, event, job_name, flag, module_name, *worker_args = sys.argv
    routes = {'render_bridge.agent.pool_node': 'PoolNodeHTTPClient',
              'render_bridge.agent.hatchet_sidecar': 'HttpNodeClient'}
    if flag != '--viewer' and (flag != '-m' or module_name not in routes):
        raise ValueError('Invalid managed Worker entry point')

    win = ctypes.WinDLL('kernel32', use_last_error=True)
    win.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    win.OpenProcess.restype = wintypes.HANDLE
    win.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    win.OpenEventW.restype = wintypes.HANDLE
    win.OpenJobObjectW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    win.OpenJobObjectW.restype = wintypes.HANDLE
    win.GetCurrentProcess.restype = wintypes.HANDLE
    win.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    win.AssignProcessToJobObject.restype = wintypes.BOOL
    win.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    win.IsProcessInJob.restype = wintypes.BOOL
    win.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    win.WaitForSingleObject.restype = wintypes.DWORD
    win.WaitForMultipleObjects.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD)
    win.WaitForMultipleObjects.restype = wintypes.DWORD
    win.CloseHandle.argtypes = (wintypes.HANDLE,)
    sync = 0x00100000
    owner_handle = win.OpenProcess(sync, False, int(owner))
    stop_handle = win.OpenEventW(sync, False, event)
    wait_timeout = 258

    def closing():
        return any(not handle or win.WaitForSingleObject(handle, 0) != wait_timeout
                   for handle in (owner_handle, stop_handle))

    try:
        if closing():
            return 0
        job = win.OpenJobObjectW(1, False, job_name)  # JOB_OBJECT_ASSIGN_PROCESS
        if not job:
            if closing():
                return 0
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            process = win.GetCurrentProcess()
            if not win.AssignProcessToJobObject(job, process):
                error = ctypes.get_last_error()
                inherited = wintypes.BOOL()
                # Some launchers put us in a job that forbids nesting. In that
                # case the manager's stop event still drains and joins us.
                if error != 5 or not win.IsProcessInJob(process, None, ctypes.byref(inherited)) or not inherited.value:
                    raise ctypes.WinError(error)
        finally:
            win.CloseHandle(job)
        handles = (wintypes.HANDLE * 2)(owner_handle, stop_handle)

        def stop_wait(milliseconds):
            return win.WaitForMultipleObjects(len(handles), handles, False, milliseconds) != wait_timeout

        if closing():
            return 0
        if flag == '--viewer':
            spec = importlib.util.spec_from_file_location('managed_provider_stats', module_name)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            @contextmanager
            def managed_wait(_owner):
                yield stop_wait

            module._owner_wait = managed_wait
            return module.main(worker_args)

        module = importlib.import_module(module_name)
        client = getattr(module, routes[module_name])
        next_task = client.next_task
        access_key = os.environ.pop('BRIDGE_NODE_ACCESS_KEY', None)
        if flag == '-m' and module_name == 'render_bridge.agent.hatchet_sidecar' and access_key:
            initialize = client.__init__

            def initialize_with_device(self, *args, **kwargs):
                initialize(self, *args, **kwargs)
                self.http.headers['X-RenderBridge-Device-Key'] = access_key

            client.__init__ = initialize_with_device

        def poll_sleep(seconds):
            # Only the Worker poll loop uses this clock. Backend execution and
            # upload continue to use ordinary, uninterrupted waits.
            if stop_wait(int(seconds * 1000)):
                raise KeyboardInterrupt

        def next_while_open(self):
            if closing():
                raise KeyboardInterrupt
            gate = getattr(self, 'managed_account_gate', None)
            if gate is not None and not gate.can_poll():
                return None
            if closing():
                raise KeyboardInterrupt
            offer = next_task(self)
            if closing():
                raise KeyboardInterrupt
            return offer

        client.next_task = next_while_open
        module.time = SimpleNamespace(monotonic=time.monotonic, time=time.time, sleep=poll_sleep)
        node_type = module.NodeAgent

        class ManagedNode(node_type):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                if self.registry.get('codex-image') is None:
                    return
                from managed_account import ManagedAccountGate
                from render_bridge.agent.health import ProfileHealthReporter
                if self.health_reporter is None:
                    self.health_reporter = ProfileHealthReporter(self.journal, self.registry)
                kind = 'pool' if module_name == 'render_bridge.agent.pool_node' else 'pull'
                path = Path(__file__).with_name('codex-account-' + kind + '.json')
                self.client.managed_account_gate = ManagedAccountGate(self.health_reporter, path, int(owner))

            def heartbeat(self):
                if not self._worker_running and closing():
                    # Publish the final state without starting a new Codex health probe.
                    self.health_reporter = None
                    return super().heartbeat()
                connected = super().heartbeat()
                gate = getattr(self.client, 'managed_account_gate', None)
                if gate is not None:
                    gate.observe_heartbeat(connected)
                return connected

        module.NodeAgent = ManagedNode
        # Existing run loops close their own HTTP clients and status server.
        return module.main(worker_args)
    finally:
        for handle in (stop_handle, owner_handle):
            if handle:
                win.CloseHandle(handle)


if __name__ == '__main__':
    raise SystemExit(main())
