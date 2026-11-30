"""Independent loopback viewer for aggregate Sub2API Provider statistics."""
from __future__ import annotations

import argparse
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx


def _is_count(value):
    return type(value) is int and value >= 0


def _valid_details(value):
    if "activity" in value:
        activity = value["activity"]
        if not isinstance(activity, dict):
            return False
        for field in ("oldest_queued_seconds", "oldest_in_progress_seconds"):
            if field not in activity or (activity[field] is not None and not _is_count(activity[field])):
                return False
    if "history" not in value:
        return True
    history = value["history"]
    if (not isinstance(history, dict) or history.get("time_zone") != "Asia/Shanghai"
            or history.get("basis") != "received_date"):
        return False
    days = history.get("days")
    if not isinstance(days, list) or len(days) > 30:
        return False
    for day in days:
        if (not isinstance(day, dict) or not isinstance(day.get("date"), str)
                or any(not _is_count(day.get(key)) for key in ("received", "returned", "failed"))):
            return False
        reasons = day.get("failure_reasons")
        if not isinstance(reasons, dict) or any(not _is_count(count) for count in reasons.values()):
            return False
    return True


class ProviderStatsClient:
    def __init__(self, config_path):
        self.config_path = Path(config_path)

    def binding_page(self):
        try:
            address = json.loads(self.config_path.read_text(encoding="utf-8")).get("binding_page")
        except (OSError, ValueError, AttributeError):
            return None
        return _binding_page(address)

    def binding_settings(self):
        try:
            config = json.loads(self.config_path.read_text(encoding="utf-8"))
            value = config.get("provider_binding_pool")
            local = config.get("local_provider_binding_pool") is True
        except (OSError, ValueError, AttributeError):
            return None, False
        return (value if isinstance(value, str) and value else None), local

    def fetch(self):
        try:
            config = json.loads(self.config_path.read_text(encoding="utf-8"))
            base_url = config["base_url"]
            binding_id = config["binding_id"]
            token_file = Path(config["token_file"])
            token = token_file.read_text(encoding="utf-8").strip()
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError("Provider statistics are not configured.") from None

        if not isinstance(base_url, str):
            raise ValueError("Provider statistics are not configured.")
        parts = urlsplit(base_url)
        if (parts.scheme != "https" or not parts.hostname
                or parts.username or parts.password or parts.query or parts.fragment
                or not isinstance(binding_id, str) or not binding_id or not token):
            raise ValueError("Provider statistics are not configured.")

        url = base_url.rstrip("/") + "/bridge/v1/provider-stats"
        try:
            with httpx.Client(timeout=8.0, follow_redirects=False, trust_env=False) as client:
                response = client.get(url, headers={"Authorization": "Bearer " + token})
        except httpx.HTTPError:
            raise ValueError("Provider statistics are unavailable.") from None
        if response.status_code != 200:
            raise ValueError("Provider statistics are unavailable.")
        try:
            value = response.json()
        except ValueError:
            raise ValueError("Provider statistics are unavailable.") from None
        if (not isinstance(value, dict) or value.get("schema_version") != "1"
                or value.get("binding_id") != binding_id):
            raise ValueError("Provider statistics are unavailable.")
        metrics = value.get("metrics")
        if (not isinstance(metrics, dict) or "total_requests" not in metrics
                or any(not _is_count(count) for count in metrics.values())
                or not _valid_details(value)):
            raise ValueError("Provider statistics are unavailable.")
        return value


class _ProviderStatsSnapshot:
    def __init__(self, client):
        self.client = client
        self.lock = threading.Lock()
        self.pending = None
        self.snapshot = None
        self.last_success_at = None

    def read(self):
        with self.lock:
            pending = self.pending
            own_request = pending if pending is not None else Future()
            self.pending = own_request
        if pending is not None:
            return pending.result()

        try:
            try:
                self.snapshot = self.client.fetch()
                self.last_success_at = datetime.now(timezone.utc).isoformat()
                status = "fresh"
            except ValueError:
                status = "stale" if self.snapshot is not None else "unavailable"
            result = {"status": status, "last_success_at": self.last_success_at,
                      "snapshot": self.snapshot}
            own_request.set_result(result)
            return result
        except Exception as exc:
            own_request.set_exception(exc)
            raise
        finally:
            with self.lock:
                self.pending = None


def _binding_page(value):
    if not isinstance(value, str):
        return None
    if value == "https://alchemy.aiself.vip/binding/":
        return value
    try:
        parts = urlsplit(value)
        if (parts.scheme == "http" and parts.hostname == "127.0.0.1" and parts.port
                and not parts.username and not parts.password and parts.path == "/binding/"
                and not parts.query and not parts.fragment
                and value == f"http://127.0.0.1:{parts.port}/binding/"):
            return value
    except ValueError:
        pass
    return None


def render_page(binding_url=None, *, local_binding=False):
    page = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sub2API Provider 生图统计</title>
<style>
:root{color-scheme:light;--ink:#17212b;--muted:#516275;--line:#dce4ec;
--blue:#2459b4;--green:#177352;--red:#a92d36;--amber:#82560b}
*{box-sizing:border-box}body{font:15px/1.5 "Segoe UI","Microsoft YaHei UI",system-ui,sans-serif;
max-width:1160px;margin:18px auto;padding:0 20px;color:var(--ink);background:#f4f7fa}
header,.card{background:#fff;border:1px solid var(--line);border-radius:14px;padding:16px 20px;margin:12px 0}
.top{display:flex;justify-content:space-between;gap:10px 18px;align-items:center;flex-wrap:wrap}
h1{font-size:24px;margin:1px 0 5px}h2{font-size:18px;margin:0 0 10px}h3{font-size:15px;margin:12px 0 6px}
.muted{color:var(--muted);font-size:13px}.source{color:var(--blue);font-weight:650}
.status{font-weight:650}.status[data-state=fresh]{color:var(--green)}
.status[data-state=stale],.status[data-state=unavailable]{color:var(--amber)}
.refresh{border:1px solid var(--line);border-radius:8px;padding:6px 12px;background:#fff;color:var(--blue);
font:inherit;cursor:pointer}.refresh[aria-busy=true]{opacity:.65}
.header-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.node-binding-link{display:inline-flex;align-items:center;min-height:32px;padding:5px 11px;
border:1px solid var(--line);border-radius:9px;background:rgb(255 255 255 / .7);color:var(--blue);
font-size:13px;font-weight:650;line-height:1.35;text-decoration:none}
.node-binding-link:hover{background:#fff;text-decoration:underline}
.node-binding-link:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.node-binding-link[data-state=bound]{color:var(--green);background:#e6f5ef;border-color:#b2d7c6}
.node-binding-link:is([data-state=pending],[data-state=unavailable]){color:var(--amber)}
.metrics{display:grid;gap:10px;grid-template-columns:repeat(4,minmax(0,1fr))}.totals{grid-template-columns:repeat(3,minmax(0,1fr))}
.metric{background:#f7f9fc;border:1px solid #e5ebf1;border-radius:10px;padding:10px 13px;overflow-wrap:anywhere}
.metric span,.metric small{display:block;color:var(--muted);font-size:13px}
.metric strong{display:block;font-size:27px;line-height:1.24;font-variant-numeric:tabular-nums}
.success strong{color:var(--green)}.failure strong{color:var(--red)}
.active strong{color:var(--blue)}.pending strong{color:var(--amber)}
.subline{margin:8px 0 0}.note{margin:10px 0 0;color:var(--muted);font-size:12px}
.history-controls label{font-size:13px;color:var(--muted)}
select{margin-left:6px;border:1px solid var(--line);border-radius:6px;background:#fff;color:var(--ink);
font:inherit;padding:4px 7px}
.chart{max-height:305px;overflow:auto;margin:8px 0}
.chart table{border-collapse:collapse;width:100%;min-width:450px;text-align:left;font-size:13px}
.chart th,.chart td{padding:6px 8px;border-bottom:1px solid var(--line)}
.chart thead th{background:#f4f7fa;position:sticky;top:0}.chart tbody th{font-weight:600;white-space:nowrap}
.chart td{min-width:94px;font-variant-numeric:tabular-nums}
.bar{display:flex;align-items:center;gap:6px}.bar span{min-width:2ch;flex:none}
meter{flex:1;width:100%;height:.9em;min-width:0}
meter::-webkit-meter-optimum-value{background:var(--blue)}
.success meter::-webkit-meter-optimum-value{background:var(--green)}
.failure meter::-webkit-meter-optimum-value{background:var(--red)}
.reasons{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 16px;margin:6px 0;max-width:380px}
.reasons dd{margin:0;font-variant-numeric:tabular-nums}
@media(max-width:1000px){.metrics:not(.totals){grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:660px){body{margin:8px auto;padding:0 9px}header,.card{padding:12px}
.metric{padding:8px}.metric strong{font-size:23px}}
</style></head><body>
<header>
  <div class="top"><div><div class="source">404token · gpt-image-2</div><h1>Sub2API 生图服务统计</h1></div>
    <div class="header-actions"><!-- binding-entry -->
      <button type="button" id="refresh" class="refresh">立即刷新</button></div></div>
  <div class="top"><div><span id="status" class="status" role="status">正在读取</span>
    <span class="muted"> · 最后成功刷新 <time id="last-success">—</time></span><span id="provider-worker" class="muted"> · Worker 状态待读取</span></div>
    <span id="binding" class="muted"></span></div>
</header>
<main>
  <section class="card" aria-labelledby="current-title">
    <div class="top"><h2 id="current-title">当前任务</h2><span id="current-summary" class="muted">待完成 —</span></div>
    <div class="metrics">
      <div class="metric"><span>排队中</span><strong id="queued">—</strong><small id="queued-age">最久 —</small></div>
      <div class="metric active"><span>执行中</span><strong id="in_progress">—</strong><small id="running-age">最久 —</small></div>
      <div class="metric pending"><span>等待回传</span><strong id="waiting_delivery">—</strong></div>
      <div class="metric pending"><span>结果待确认</span><strong id="needs_reconciliation">—</strong></div>
    </div>
    <p id="activity-note" class="note" hidden>时长等待统计服务更新。</p>
  </section>
  <section class="card" aria-labelledby="total-title">
    <h2 id="total-title">累计服务</h2>
    <div class="metrics totals">
      <div class="metric"><span>已接收请求</span><strong id="total_requests">—</strong></div>
      <div class="metric success"><span>已返回图片</span><strong id="returned_to_sub2api">—</strong></div>
      <div class="metric failure"><span>确认失败</span><strong id="failed">—</strong></div>
    </div>
    <p class="muted subline">已取消 <span id="canceled">—</span><span id="other" hidden></span>
      · 首次记录 <time id="tracking-since">—</time></p>
    <p class="note">统计此 Provider 在 RenderBridge 建单的请求。已返回按完整图片响应的持久化回执计数，每次一张。确认失败包含过期及回执拒绝。</p>
  </section>
  <section class="card" aria-labelledby="history-title">
    <div class="top history-controls"><h2 id="history-title">按接收日看处理结果</h2>
      <label for="range">范围<select id="range"><option value="1">今天</option>
        <option value="7" selected>近 7 天</option><option value="30">近 30 天</option></select></label></div>
    <p id="coverage" class="note">按北京时间接收日归组，结果会随任务完成更新。</p>
    <p id="history-message" class="muted">正在读取历史统计。</p>
    <div id="chart" class="chart" tabindex="0" aria-label="按天统计" hidden>
      <table><thead><tr><th scope="col">接收日期</th><th scope="col">接收</th>
        <th scope="col">这些请求已返回</th><th scope="col">这些请求已失败</th></tr></thead>
        <tbody id="days"></tbody></table>
    </div>
    <div id="failures" hidden><h3>失败原因</h3><p id="failure-message" class="muted"></p>
      <dl id="reasons" class="reasons"></dl></div>
  </section>
</main>
<script src="/provider-stats.js" defer></script>
</body></html>"""
    address = _binding_page(binding_url)
    if local_binding:
        entry = ('<a id="node-binding-link" class="node-binding-link" href="/binding/" data-state="loading">'
                 '<span id="node-binding-status" role="status">核验节点绑定…</span></a>')
    else:
        entry = f'<a class="node-binding-link" href="{address}">绑定节点</a>' if address else ""
    return page.replace("<!-- binding-entry -->", entry)


class _ProviderStatsServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def start_provider_stats_server(client, port=8767, *, alchemy_state=None, binding_state=None,
                                binding_simulation=False):
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("Provider statistics port must be between 0 and 65535")
    script = Path(__file__).with_name("provider_stats.js").read_bytes()
    binding_page = client.binding_page() if isinstance(client, ProviderStatsClient) else None
    binding = None
    local_pool = None
    binding_error = "专用节点池尚未配置。"
    missing_binding_status = "unconfigured"
    if alchemy_state is not None and binding_state is not None:
        from render_bridge.provider_binding_desktop import BindingUnavailable, DesktopProviderBinding

        endpoint, local = client.binding_settings()
        if endpoint or local:
            missing_binding_status = "unavailable"
        if local and not endpoint and not binding_simulation:
            from render_bridge.provider_binding_local import LOCAL_ORIGIN, LocalProviderBindingPool

            local_state = client.config_path.parent / "provider-binding"
            try:
                local_pool = LocalProviderBindingPool(local_state / "pool", alchemy_state)
                binding = DesktopProviderBinding(LOCAL_ORIGIN, alchemy_state, local_state / "node", transport=local_pool)
            except (OSError, ValueError):
                binding_error = "本机专用节点池暂不可用。"
        elif endpoint and not local:
            try:
                binding = DesktopProviderBinding(endpoint, alchemy_state, binding_state, simulation=binding_simulation)
            except (TypeError, ValueError):
                binding_error = "专用节点池地址无效。"
    has_binding_page = alchemy_state is not None and binding_state is not None
    page = render_page(binding_page, local_binding=has_binding_page).encode("utf-8")
    snapshots = _ProviderStatsSnapshot(client)

    class Handler(BaseHTTPRequestHandler):
        server_version = ""
        sys_version = ""

        def log_message(self, format, *args):
            return

        def _local_host(self):
            return self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"]

        def _write(self, body, content_type, status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; connect-src 'self'; "
                             "style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(body)

        def _binding_error(self, message, status=503):
            body = ('<!doctype html><meta charset="utf-8"><title>404token 节点绑定</title>'
                    f'<main><h1>404token 节点绑定</h1><p role="alert">{escape(message)}</p>'
                    '<p><a href="/binding/">重新检查</a> · <a href="/">返回 404token 状态页</a></p></main>')
            self._write(body.encode("utf-8"), "text/html; charset=utf-8", status)

        def _redirect_binding(self, notice=""):
            target = "/binding/"
            if notice:
                target += "?" + urlencode({"notice": notice})
            self.send_response(303)
            self.send_header("Location", target)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            if not self._local_host():
                self.send_error(403)
                return
            path = urlsplit(self.path)
            if has_binding_page and path.path == "/binding/" and not path.fragment:
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    self.send_error(403)
                    return
                if binding is None:
                    self._binding_error(binding_error)
                    return
                try:
                    notice = parse_qs(path.query, max_num_fields=2).get("notice", [""])[0]
                    body = binding.page(notice).encode("utf-8")
                except BindingUnavailable as exc:
                    self._binding_error(str(exc))
                    return
                except (httpx.HTTPError, OSError, KeyError, TypeError, ValueError):
                    self._binding_error("暂时无法核验节点绑定。请检查 Alchemy 绑定或专用节点池连接。")
                    return
                self._write(body, "text/html; charset=utf-8")
                return
            if path.query or path.fragment:
                self.send_error(404)
                return
            if path.path in {"/", "/index.html"}:
                body = page
                content_type = "text/html; charset=utf-8"
            elif path.path == "/provider-stats.js":
                body = script
                content_type = "text/javascript; charset=utf-8"
            elif path.path == "/api/provider-stats":
                body = json.dumps(snapshots.read()).encode("utf-8")
                content_type = "application/json; charset=utf-8"
            elif has_binding_page and path.path == "/api/node-binding-status":
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    self.send_error(403)
                    return
                state = missing_binding_status
                if binding is not None:
                    try:
                        state = binding.status()
                    except (BindingUnavailable, httpx.HTTPError, OSError, KeyError, TypeError, ValueError):
                        state = "unavailable"
                body = json.dumps({"state": state}).encode("utf-8")
                content_type = "application/json; charset=utf-8"
            else:
                self.send_error(404)
                return
            self._write(body, content_type)

        def do_POST(self):
            if not self._local_host() or self.headers.get_all("Origin") != [f"http://127.0.0.1:{self.server.server_port}"]:
                self.send_error(403)
                return
            if binding is None or self.path != "/binding/provider":
                self.send_error(404)
                return
            lengths = self.headers.get_all("Content-Length") or []
            if (self.headers.get("Content-Type", "").split(";", 1)[0].lower() != "application/x-www-form-urlencoded"
                    or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
                    or len(lengths[0]) > 4 or not 0 < int(lengths[0]) <= 4096):
                self.send_error(400)
                return
            self.connection.settimeout(5)
            try:
                notice = binding.submit(self.rfile.read(int(lengths[0])))
            except PermissionError:
                self.send_error(403)
                return
            except BindingUnavailable as exc:
                self._binding_error(str(exc))
                return
            except (httpx.HTTPError, OSError, KeyError, TypeError, ValueError):
                notice = "unavailable"
            self._redirect_binding(notice)

    try:
        server = _ProviderStatsServer(("127.0.0.1", port), Handler)
    except BaseException:
        if local_pool is not None:
            local_pool.shutdown()
        raise
    server.local_pool = local_pool
    thread = threading.Thread(target=server.serve_forever, name="provider-stats-viewer", daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}/"


def stop_provider_stats_server(server, thread):
    if server is not None:
        server.shutdown()
        server.server_close()
    if thread is not None:
        thread.join(timeout=2)
    if server is not None and server.local_pool is not None:
        server.local_pool.shutdown()


@contextmanager
def _owner_wait(owner_pid):
    """Tie an EXE-started viewer to the lifetime of that specific Windows process."""
    if owner_pid is None:
        yield None
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    synchronize = 0x00100000
    owner = kernel.OpenProcess(synchronize, False, owner_pid)
    if not owner:
        raise ctypes.WinError(ctypes.get_last_error())

    def wait(milliseconds):
        result = kernel.WaitForSingleObject(owner, milliseconds)
        if result == 0:
            return True
        if result == 258:  # WAIT_TIMEOUT
            return False
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        yield wait
    finally:
        kernel.CloseHandle(owner)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--owner-pid", type=int, help="Windows manager that started this viewer")
    parser.add_argument("--alchemy-state", type=Path)
    parser.add_argument("--binding-state", type=Path)
    parser.add_argument("--binding-simulation", action="store_true")
    args = parser.parse_args(argv)
    if args.owner_pid is not None and (sys.platform != "win32" or args.owner_pid <= 0):
        parser.error("--owner-pid requires a positive Windows process ID")
    with _owner_wait(args.owner_pid) as wait:
        if wait is not None and wait(0):
            return 0
        server, thread, _url = start_provider_stats_server(
            ProviderStatsClient(args.config), args.port, alchemy_state=args.alchemy_state,
            binding_state=args.binding_state, binding_simulation=args.binding_simulation)
        try:
            if wait is None:
                thread.join()
            else:
                wait(0xFFFFFFFF)  # INFINITE
        except KeyboardInterrupt:
            pass
        finally:
            stop_provider_stats_server(server, thread)


if __name__ == "__main__":
    raise SystemExit(main())
