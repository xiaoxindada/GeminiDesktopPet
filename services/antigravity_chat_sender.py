"""管理 Antigravity 桌面端 Sidecar，并通过鉴权的本机回环端点投递消息。"""

from __future__ import annotations

from dataclasses import dataclass
import hmac
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import socket
import sys
import tempfile
import threading
import time

from models.app_version import get_user_config_dir
from services.antigravity_sidecar_bridge import (
    CAN_CREATE, CREATE_UNCERTAIN, INVALID, MAX_BODY, SEND_ERRORS, TOO_LARGE, UNAVAILABLE, UNCERTAIN,
    health_proof, retire_endpoint, valid_content, valid_conversation_id, valid_message,
)
from services.antigravity_sidecar_config import register_sidecar, uninstall_sidecar_registration


_NOT_READY = (
    "请确认 Antigravity 桌面端正在运行。首次启用时可在 Automations 中确认桌宠桥接，"
    "或重启一次 Antigravity 后重试。"
)
_OUTDATED = "桌宠桥接需要更新后才能新建对话，请重启一次 Antigravity 后重试。"
# 旧版桥接退出后由宿主重新拉起，留出比首次连接更长的等待时间。
_RESTART_WAIT = 12.0
_SETUP_FAILED = "无法启用桌宠桥接，请检查 Antigravity 配置格式、目录权限和桌宠安装文件。"


@dataclass(frozen=True)
class AntigravitySendResult:
    ok: bool
    conversation_id: str
    error: str = ""


class AntigravityChatSender:
    def __init__(
        self,
        gemini_config_dir: Path | None = None,
        pet_data_dir: Path | None = None,
        endpoint_path: Path | None = None,
        *,
        watcher_script: Path | None = None,
        python_exe: Path | None = None,
        bundled_watcher: Path | None = None,
    ) -> None:
        self.gemini_config_dir = gemini_config_dir or Path.home() / ".gemini" / "config"
        self.sidecar_dir = (pet_data_dir or get_user_config_dir()) / "sidecar"
        self.endpoint_path = endpoint_path or self.sidecar_dir / "bridge_endpoint.json"
        self._watcher_script = watcher_script or Path(__file__).resolve().parents[1] / "follow_watcher.py"
        self._python_exe = python_exe or Path(sys.executable)
        self._bundled_watcher = bundled_watcher
        self._setup_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._cancelled = threading.Event()
        self._connection: HTTPConnection | None = None

    def cancel(self) -> None:
        """停止本轮同步。唤醒等待中的线程，已投递的请求不尝试撤销或重发。"""
        self._cancelled.set()
        connection = self._connection
        sock = connection.sock if connection else None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _stage_bridge(self) -> Path:
        from services.app_follow_service import AppFollowService

        source = self._bundled_watcher or AppFollowService.get_bundled_watcher_exe_path()
        if source is None:
            raise FileNotFoundError("缺少桥接程序")
        # 与跟随守护分开部署，两个进程均不长期持有安装目录内的文件。
        target = self.sidecar_dir / "GeminiDesktopPet_SidecarBridge.exe"
        if AppFollowService._files_identical(source, target):
            return target
        self.sidecar_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.sidecar_dir, delete=False) as temp:
            temp_path = Path(temp.name)
        try:
            shutil.copy2(source, temp_path)
            os.replace(temp_path, target)
        finally:
            temp_path.unlink(missing_ok=True)
        return target

    def ensure_sidecar_registered(self) -> None:
        # 预热与首次发送可能相遇，避免对同一个配置进行并发读改写。
        with self._setup_lock:
            if self._cancelled.is_set():
                return
            args = ["--sidecar-bridge", "--endpoint-file", str(self.endpoint_path)]
            if getattr(sys, "frozen", False) or self._bundled_watcher is not None:
                executable = self._stage_bridge()
            else:
                pythonw = self._python_exe.with_name("pythonw.exe")
                executable = pythonw if pythonw.is_file() else self._python_exe
                args.insert(0, str(self._watcher_script))
            if not self._cancelled.is_set():
                register_sidecar(self.gemini_config_dir, str(executable), args)

    def uninstall_sidecar_registration(self) -> None:
        with self._setup_lock:
            uninstall_sidecar_registration(self.gemini_config_dir)

    def _request(
        self, endpoint: dict, *, timeout: float, body: bytes | None = None,
        path: str = "/send-message",
    ) -> dict:
        # 直连固定回环地址，不解析代理和重定向。正文只能走通过探测的同一条连接。
        token = endpoint["token"]
        if body is None:
            self._connection = HTTPConnection("127.0.0.1", endpoint["port"], timeout=timeout)
            self._connection.auto_open = False
            self._connection.connect()
            nonce = secrets.token_hex(16)
            headers = {"X-Bridge-Nonce": nonce, "X-Bridge-Token": health_proof(token, nonce)}
        else:
            headers = {"X-Bridge-Token": token, "Content-Type": "application/json"}
        connection = self._connection
        if self._cancelled.is_set() or connection is None or connection.sock is None:
            raise ConnectionError
        connection.sock.settimeout(timeout)
        if body is None:
            connection.request("GET", "/health", headers=headers)
        else:
            connection.request("POST", path, body=body, headers=headers)
            # Windows 上 shutdown 不一定唤醒已阻塞的 recv。等待工具执行期间分段检查取消标记。
            deadline = time.monotonic() + timeout
            while not self._cancelled.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                if select.select([connection.sock], [], [], min(0.1, remaining))[0]:
                    connection.sock.settimeout(remaining)
                    break
            if self._cancelled.is_set():
                raise ConnectionError
        with connection.getresponse() as response:
            if response.length is None or not 0 < response.length <= 2 * MAX_BODY:
                raise ValueError
            data = json.loads(response.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            if response.status != 200:
                return {"ok": False, "error": data.get("error")}
            if body is None:
                proof = data.get("proof")
                if not isinstance(proof, str) or not proof.isascii() or not hmac.compare_digest(
                    proof, health_proof(token, nonce, reply=True)
                ):
                    raise ValueError
            return data

    def _disconnect(self) -> None:
        if self._connection:
            self._connection.close()
            self._connection = None

    def _healthy_endpoint(self, timeout: float) -> dict | None:
        if self._cancelled.is_set():
            return None
        try:
            with self.endpoint_path.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                return None
            endpoint = json.loads(raw.decode("utf-8"))
            if not isinstance(endpoint, dict):
                return None
            token = endpoint.get("token")
            port = endpoint.get("port")
            if (
                type(port) is not int or not 1 <= port <= 65535
                or not isinstance(token, str) or len(token) != 43 or not token.isascii()
                or not token.replace("-", "").replace("_", "").isalnum()
                or type(endpoint.get("pid")) is not int or endpoint["pid"] <= 0
                or endpoint.get("version") != 1
            ):
                return None
            health = self._request(endpoint, timeout=timeout)
            if (
                health.get("ok") is True and type(health.get("pid")) is int
                and health["pid"] == endpoint["pid"]
            ):
                endpoint["agentapi_available"] = health.get("agentapi_available") is True
                capabilities = endpoint.get("capabilities")
                endpoint["can_create"] = isinstance(capabilities, list) and CAN_CREATE in capabilities
                return endpoint
        except (OSError, ValueError, HTTPException, RecursionError):
            pass
        self._disconnect()
        return None

    def send_message(
        self, conversation_id: str, content: str, *,
        auto_setup: bool = True, startup_wait_s: float = 5.0,
    ) -> AntigravitySendResult:
        with self._send_lock:
            try:
                return self._send_once(conversation_id, content, auto_setup, startup_wait_s)
            finally:
                self._disconnect()

    def create_conversation(
        self, content: str, *, auto_setup: bool = True, startup_wait_s: float = 5.0,
    ) -> AntigravitySendResult:
        """以首条消息在宿主机新建对话，成功时结果携带新对话的标识。"""
        with self._send_lock:
            try:
                return self._send_once("", content, auto_setup, startup_wait_s, create=True)
            finally:
                self._disconnect()

    def _usable_endpoint(self, timeout: float, create: bool) -> dict | None:
        endpoint = self._healthy_endpoint(timeout)
        if endpoint is not None and create and not endpoint["can_create"]:
            self._disconnect()
            return None
        return endpoint

    def _retire_outdated_bridge(self) -> bool:
        """桌宠更新后，宿主可能仍在运行不支持新建对话的旧桥接，让它退出并换用当前版本。"""
        endpoint = self._healthy_endpoint(0.6)
        if endpoint is None or endpoint["can_create"]:
            return False
        self._disconnect()
        try:
            retire_endpoint(self.endpoint_path, endpoint["token"])
        except (OSError, ValueError, RecursionError):
            pass
        return True

    def _send_once(
        self, conversation_id: str, content: str, auto_setup: bool, startup_wait_s: float,
        *, create: bool = False,
    ) -> AntigravitySendResult:
        uncertain = CREATE_UNCERTAIN if create else UNCERTAIN

        def failure(error: str) -> AntigravitySendResult:
            return AntigravitySendResult(False, conversation_id, error)

        if not (valid_content(content) if create else valid_message(conversation_id, content)):
            return failure(INVALID)
        payload = {"content": content}
        if not create:
            payload["conversation_id"] = conversation_id
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except UnicodeError:
            return failure(INVALID)
        if len(body) > MAX_BODY:
            return failure(TOO_LARGE)

        endpoint = self._usable_endpoint(0.6, create)
        outdated = False
        if endpoint is None and create and auto_setup and not self._cancelled.is_set():
            outdated = self._retire_outdated_bridge()
            if outdated:
                startup_wait_s = max(startup_wait_s, _RESTART_WAIT)
        if endpoint is None and auto_setup and not self._cancelled.is_set():
            try:
                self.ensure_sidecar_registered()
            except (OSError, ValueError, RecursionError):
                return failure(_SETUP_FAILED)
            deadline = time.monotonic() + max(0.0, startup_wait_s)
            while (remaining := deadline - time.monotonic()) > 0:
                endpoint = self._usable_endpoint(min(remaining, 0.6), create)
                if endpoint is not None:
                    break
                if self._cancelled.wait(min(0.25, max(0.0, deadline - time.monotonic()))):
                    break
        if self._cancelled.is_set():
            return failure(uncertain)
        if endpoint is None:
            return failure(_OUTDATED if outdated else _NOT_READY)
        if not endpoint["agentapi_available"]:
            return failure(UNAVAILABLE)

        # 只重试幂等的健康探测。发送阶段不重放正文，也不显示未知端点返回的原始错误。
        try:
            result = self._request(
                endpoint, timeout=30.0, body=body,
                path="/new-conversation" if create else "/send-message",
            )
        except (OSError, ValueError, HTTPException, RecursionError):
            return failure(uncertain)
        if result.get("ok") is True:
            target = result.get("conversation_id")
            if valid_conversation_id(target) if create else target == conversation_id:
                return AntigravitySendResult(True, target)
            return failure(uncertain)
        error = result.get("error")
        return failure(error if error in SEND_ERRORS else uncertain)
