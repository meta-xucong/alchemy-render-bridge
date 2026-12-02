"""Pair a dedicated provider node using the device's existing Alchemy enrollment."""
import base64
from hashlib import sha256
from hmac import compare_digest, digest
import json
import os
from pathlib import Path
import re
from secrets import token_bytes, token_urlsafe
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.parse import parse_qs, urlsplit

import httpx

from .agent.pool_client import validated_pool_url
from .agent.pool_node import _load_enrollment, ensure_provider_enrollment
from .provider_binding_ui import BindingSession, MESSAGES, PAIR, render_binding
from .provider_pool import PROFILE, automatic_node_id
from .shared_pool import SharedNodeIdentity
from .account_binding import ALCHEMY_BRIDGE_API


class BindingUnavailable(Exception):
    pass


_RECOVERY_KEY_FILE = "device.key"


def _recovery_key(root, *, create):
    if create:
        root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            root.chmod(0o700)
    path = root / _RECOVERY_KEY_FILE
    if create and not path.exists() and not path.is_symlink():
        with NamedTemporaryFile(dir=root, delete=False) as staged:
            pending = Path(staged.name)
            try:
                staged.write(token_bytes(32))
                staged.flush()
                os.fsync(staged.fileno())
                staged.close()
                try:
                    if os.name == "nt":
                        os.rename(pending, path)
                    else:
                        os.link(pending, path)
                except FileExistsError:
                    pass
            finally:
                staged.close()
                pending.unlink(missing_ok=True)
    if path.is_symlink():
        raise ValueError("Invalid provider binding key")
    key = path.read_bytes()
    if len(key) != 32:
        raise ValueError("Invalid provider binding key")
    return key


class DesktopProviderBinding:
    def __init__(self, endpoint, alchemy_state, state_dir, *, simulation=False, transport=None):
        self.endpoint = validated_pool_url(endpoint)
        address = urlsplit(self.endpoint)
        if simulation:
            if address.scheme != "http" or address.hostname != "127.0.0.1":
                raise ValueError("Package acceptance may only use a loopback provider")
        elif address.scheme != "https":
            raise ValueError("A dedicated HTTPS pool is required")
        self.alchemy_state, self.state_dir = Path(alchemy_state), Path(state_dir)
        self.transport = transport
        self.csrf = token_urlsafe(28)
        self.lock = Lock()

    def _client(self):
        return httpx.Client(base_url=self.endpoint, timeout=6, trust_env=False, follow_redirects=False,
                            transport=self.transport)

    def automatic_enroll(self, *, simulation=False):
        """Register or refresh this device with the central provider after local opt-in."""
        with self.lock, self._client() as client:
            parent = _load_enrollment(self.alchemy_state)
            if not simulation and parent["url"] != ALCHEMY_BRIDGE_API:
                raise BindingUnavailable("自动绑定需要已登记的官方 Alchemy 节点。")
            identity = SharedNodeIdentity(parent["pool_id"], parent["node_id"], parent["executor_instance"])
            node_id = automatic_node_id(identity)
            context = json.dumps([self.endpoint, identity.pool_id, identity.node_id, identity.executor_instance],
                                 separators=(",", ":")).encode("utf-8")
            token = "brg_node_" + base64.urlsafe_b64encode(
                digest(_recovery_key(self.state_dir, create=True), b"renderbridge-provider-auto-v1\x00" + context,
                       "sha256")).decode("ascii").rstrip("=")
            path = self.state_dir / "shared-node.json"
            prior = _load_enrollment(self.state_dir) if path.exists() or path.is_symlink() else None
            if prior and (prior["url"], prior["node_id"], prior["executor_instance"], prior["node_token"]) != (
                    self.endpoint, node_id, identity.executor_instance, token):
                raise BindingUnavailable("已有 404token 登记与当前设备不一致。")
            reply = client.post(PAIR + "/binding/auto-enroll", json={"consent": True}, headers={
                "X-Alchemy-Node-Token": parent["node_token"], "Authorization": "Bearer " + token})
            if reply.status_code in (401, 403, 404, 409, 503):
                raise BindingUnavailable("等待 Alchemy 绑定或 404token 服务端开通自动登记。")
            reply.raise_for_status()
            data = reply.json()
            if (data["enabled"] is not True or data["node_id"] != node_id
                    or data["executor_instance"] != identity.executor_instance
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", data["pool_id"])):
                raise BindingUnavailable("404token 返回的登记身份与本机不一致。")
            ensure_provider_enrollment(self.state_dir, {
                "url": self.endpoint, "pool_id": data["pool_id"], "node_id": node_id,
                "executor_instance": identity.executor_instance, "profiles": [PROFILE], "node_token": token,
            })

    @staticmethod
    def _headers(session):
        value = {"X-Alchemy-Node-Token": session.parent_token}
        if session.recovery_token:
            value["Authorization"] = "Bearer " + session.recovery_token
        return value

    def _session(self, client, *, save=True):
        parent = _load_enrollment(self.alchemy_state)
        token = parent["node_token"]
        if not re.fullmatch(r"brg_node_[A-Za-z0-9_-]{43}", token):
            raise BindingUnavailable("Alchemy 节点凭据不可用。请检查原有 Alchemy 绑定。")
        response = client.get(PAIR + "/binding/sponsor", headers={"X-Alchemy-Node-Token": token})
        if response.status_code == 403:
            raise BindingUnavailable("当前 Alchemy 节点没有可核验的 aiself 绑定。")
        if response.status_code == 404:
            raise BindingUnavailable("专用节点池尚未启用 Alchemy 账号复用。")
        response.raise_for_status()
        sponsor = response.json()
        names = ("pool_id", "node_id", "executor_instance")
        identity = tuple(parent[name] for name in names)
        owner = sponsor["account_user_id"]
        if tuple(sponsor[name] for name in names) != identity or type(owner) is not int or owner <= 0:
            raise BindingUnavailable("专用节点池返回的账号归属与本机 Alchemy 节点不一致。")
        serialized = json.dumps([self.endpoint, owner, *identity], separators=(",", ":")).encode("utf-8")
        node_id = "rb-" + sha256(serialized).hexdigest()[:28]
        child = BindingSession(f"账号 {owner}", None, token, node_id, parent["executor_instance"], csrf=self.csrf)
        state_path = self.state_dir / "shared-node.json"
        saved = state_path.exists() or state_path.is_symlink()
        if saved:
            existing = _load_enrollment(self.state_dir)
            if (existing["url"], existing["node_id"], existing["executor_instance"]) != (
                    self.endpoint, child.node_id, child.executor_instance):
                raise BindingUnavailable("本机已有另一账号或节点池的登记。请先核对原绑定。")
            child.recovery_token = existing["node_token"]
            if not re.fullmatch(r"brg_node_[A-Za-z0-9_-]{43}", child.recovery_token):
                raise BindingUnavailable("本机的专用节点凭据不可用。请核对原绑定。")
        else:
            child.recovery_token = "brg_node_" + base64.urlsafe_b64encode(
                digest(_recovery_key(self.state_dir, create=save), b"renderbridge-provider-binding-v1\x00" + serialized, "sha256")
            ).decode("ascii").rstrip("=")
        enrollment = client.get(PAIR + "/binding/enrollment", headers=self._headers(child))
        if enrollment.status_code == 404 and enrollment.json().get("error", {}).get("code") == "node_enrollment_missing":
            if saved:
                raise BindingUnavailable("专用节点池未返回本机已有的登记。请联系管理员核对。")
            return child
        enrollment.raise_for_status()
        registered = enrollment.json()
        if (registered["node_id"], registered["executor_instance"]) != (child.node_id, child.executor_instance):
            raise ValueError("Provider enrollment does not match this device")
        child.enrolled_pool, child.enrolled_token = registered["pool_id"], child.recovery_token
        child.linked = registered["enabled"] is True
        if save:
            self._save(child)
        return child

    def _save(self, child):
        ensure_provider_enrollment(self.state_dir, {
            "url": self.endpoint, "pool_id": child.enrolled_pool, "node_id": child.node_id,
            "executor_instance": child.executor_instance, "profiles": [PROFILE], "node_token": child.enrolled_token,
        })

    def page(self, notice):
        with self.lock, self._client() as client:
            child = self._session(client)
        if not child.linked:
            child.notice = notice
        return render_binding(child, True, "/binding/", "", "", back_to_stats=True)

    def status(self):
        """Show confirmed or pending enrollment without publishing local state."""
        with self.lock:
            files = (self.state_dir / name for name in ("shared-node.json", _RECOVERY_KEY_FILE))
            if not any(path.exists() or path.is_symlink() for path in files):
                return "unbound"
            with self._client() as client:
                child = self._session(client, save=False)
        if child.linked:
            return "bound"
        return "pending" if child.enrolled_token else "unbound"

    def submit(self, body):
        fields = parse_qs(body.decode("ascii"), keep_blank_values=True, max_num_fields=4)
        csrf = fields.get("csrf", [])
        if len(csrf) != 1 or not csrf[0].isascii() or not compare_digest(csrf[0], self.csrf):
            raise PermissionError
        with self.lock, self._client() as client:
            child = self._session(client)
            if child.linked:
                return ""
            headers = self._headers(child)
            if child.enrolled_token is None:
                codes = fields.get("code", [])
                if len(codes) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", codes[0].strip()) or fields.get("consent") != ["yes"]:
                    return "required"
                result = client.post(PAIR + "/enroll", headers=headers, json={
                    "code": codes[0].strip(), "node_id": child.node_id, "executor_instance": child.executor_instance,
                    "consent": True, "node_token": child.recovery_token,
                })
                if not result.is_success:
                    reason = result.json().get("error", {}).get("code")
                    return reason if isinstance(reason, str) and reason in MESSAGES else "unavailable"
                registered = result.json()
                if (registered["node_id"], registered["executor_instance"], registered["node_token"]) != (
                        child.node_id, child.executor_instance, child.recovery_token):
                    raise ValueError("Provider enrollment response did not match")
                child.enrolled_pool, child.enrolled_token = registered["pool_id"], child.recovery_token
                self._save(child)
            try:
                enabled = client.post(PAIR + "/binding/enable-linked", headers=headers)
                enabled.raise_for_status()
                return "" if enabled.json().get("bound") is True else "continue"
            except (httpx.HTTPError, ValueError, TypeError):
                return "continue"
