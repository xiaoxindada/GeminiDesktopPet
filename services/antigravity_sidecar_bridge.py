"""由 Antigravity 启动的本机桥接。独立入口只能依赖标准库。"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata

from models.app_version import get_user_config_dir
from services.antigravity_sidecar_config import atomic_write_json

if os.name == "nt":
    from services.win32_ipc import subprocess_hidden_kwargs


MAX_BODY = 512 * 1024
UNAVAILABLE = "未找到可用的 Antigravity 发送工具，请检查桌面端安装或更新版本。"
INVALID = "目标对话或消息内容无效，请重新选择对话并检查输入。"
TOO_LARGE = "消息过长，请分段发送。"
FAILED = "Antigravity 未能发送消息，请确认桌面端仍在运行且目标对话可用。"
UNCERTAIN = "暂时无法确认是否送达，请先在 Antigravity 查看原对话，避免重复发送。"
CREATE_FAILED = "Antigravity 未能新建对话，请确认桌面端仍在运行且账号状态正常。"
CREATE_UNCERTAIN = "暂时无法确认新对话是否已创建，请先在 Antigravity 查看对话列表，避免重复创建。"
SEND_ERRORS = (UNAVAILABLE, INVALID, TOO_LARGE, FAILED, UNCERTAIN, CREATE_FAILED, CREATE_UNCERTAIN)
# 写入端点文件，供桌宠识别宿主是否仍在运行不支持新建对话的旧版桥接。
CAN_CREATE = "new-conversation"


def health_proof(token: str, nonce: str, *, reply: bool = False) -> str:
    """端口可能已被其他进程复用。双向验证探测请求，避免向未知服务发出令牌或正文。"""
    prefix = "reply:" if reply else "probe:"
    return hmac.digest(token.encode("ascii"), (prefix + nonce).encode("ascii"), "sha256").hex()


def valid_conversation_id(value: object) -> bool:
    return bool(
        isinstance(value, str) and value and not value.startswith("-")
        and not any(c.isspace() or unicodedata.category(c).startswith("C") for c in value)
    )


def valid_content(value: object) -> bool:
    return bool(isinstance(value, str) and value.strip() and "\x00" not in value)


def valid_message(conversation_id: object, content: object) -> bool:
    return valid_conversation_id(conversation_id) and valid_content(content)


def find_agentapi() -> str | None:
    native = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE")
    candidates = [Path(native)] if native else []
    # Windows 默认搜索可能先命中项目工作目录或批处理。仅使用宿主指定的绝对路径和 PATH 中的原生程序。
    filename = "agentapi.exe" if os.name == "nt" else "agentapi"
    candidates.extend(Path(folder.strip('"')) / filename for folder in os.get_exec_path())
    for path in candidates:
        if not path.is_absolute() or (os.name == "nt" and path.suffix.lower() != ".exe"):
            continue
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def agentapi_command_prefix(executable: str) -> list[str]:
    """宿主注入的是多合一 language_server 可执行文件时，需附加 agentapi 子命令。"""
    stem = Path(executable).stem.lower()
    if "language_server" in stem or "language-server" in stem:
        return [executable, "agentapi"]
    return [executable]


def _run_once(
    executable: str, arguments: list[str], receipt_key: str, *, failed: str, uncertain: str,
) -> tuple[dict, str]:
    """只执行一次，返回（回执，错误文案）。超时和异常回执都可能已经生效，不能盲目重试。"""
    command = [*agentapi_command_prefix(executable), *arguments]
    try:
        # Windows 按转义后的 UTF-16 命令行计长，末尾还要留一个空字符。
        if os.name == "nt" and len(subprocess.list2cmdline(command).encode("utf-16-le")) >= 32767 * 2:
            return {}, TOO_LARGE
        result = subprocess.run(
            command, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding="utf-8", errors="surrogateescape", timeout=25,
            **(subprocess_hidden_kwargs() if os.name == "nt" else {}),
        )
    except (subprocess.TimeoutExpired, UnicodeError):
        return {}, uncertain
    except (OSError, ValueError) as exc:
        # 不回传命令行、异常文本或工具输出，避免泄露正文、令牌和本机路径。
        return {}, TOO_LARGE if getattr(exc, "winerror", None) == 206 else failed
    if result.returncode:
        return {}, failed
    try:
        # Windows 用独立线程读取管道，在这里统一识别解码异常和不匹配的回执。
        result.stdout.encode("utf-8")
        data = json.loads(result.stdout.lstrip("\ufeff"))
        response = data["response"]
        receipt = response[receipt_key]
        if any(
            obj.get("errors") or obj.get("error") or obj.get("ok") is False
            for obj in (data, response, receipt)
        ):
            return {}, uncertain
    except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
        return {}, uncertain
    return receipt, ""


def send_as_user(executable: str, conversation_id: str, content: str) -> dict:
    receipt, error = _run_once(
        executable, ["send-message", "--as-user", "--", conversation_id, content], "sendMessage",
        failed=FAILED, uncertain=UNCERTAIN,
    )
    if not error and (
        receipt.get("recipientId") != conversation_id or receipt.get("content") != content
    ):
        error = UNCERTAIN
    return {"ok": False, "error": error} if error else {"ok": True, "conversation_id": conversation_id}


def create_conversation(executable: str, content: str) -> dict:
    """以首条消息新建对话。模型与权限沿用官方工具的默认值，不替用户指定。"""
    receipt, error = _run_once(
        executable, ["new-conversation", "--", content], "newConversation",
        failed=CREATE_FAILED, uncertain=CREATE_UNCERTAIN,
    )
    conversation_id, prompt = receipt.get("conversationId"), receipt.get("prompt")
    if not error and not (
        isinstance(prompt, str) and prompt.strip() == content.strip()
        and valid_conversation_id(conversation_id)
    ):
        error = CREATE_UNCERTAIN
    return {"ok": False, "error": error} if error else {"ok": True, "conversation_id": conversation_id}


class _BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        # windowed 进程没有控制台，也不记录请求或鉴权信息。
        pass

    def send_error(self, code, message=None, explain=None) -> None:
        # 标准库的错误页可能回显请求行或方法名。
        self._reply(code, ok=False, error=INVALID)

    def handle_expect_100(self) -> bool:
        # 本地协议不使用分阶段上传，鉴权前不发送继续传输的响应。
        self._reply(417, ok=False, error=INVALID)
        return False

    def setup(self) -> None:
        self.request.settimeout(5)
        super().setup()

    def _reply(self, status: int, **result) -> None:
        body = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if status != 200 or self.command != "GET":
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        expected = self.server.token
        self.nonce = None
        nonces = self.headers.get_all("X-Bridge-Nonce", [])
        if nonces:
            if (
                self.command != "GET" or self.path != "/health" or len(nonces) != 1
                or len(nonces[0]) != 32 or not nonces[0].isascii() or not nonces[0].isalnum()
            ):
                self._reply(403, ok=False, error="桥接验证失败。")
                return False
            self.nonce = nonces[0]
            expected = health_proof(self.server.token, self.nonce)
        supplied = self.headers.get_all("X-Bridge-Token", [])
        if len(supplied) != 1 or not hmac.compare_digest(
            supplied[0].encode("utf-8"), expected.encode("ascii")
        ):
            self._reply(403, ok=False, error="桥接验证失败。")
            return False
        return True

    def do_GET(self) -> None:
        if self.path != "/health":
            self._reply(404, ok=False, error="未知请求。")
            return
        if "Transfer-Encoding" in self.headers or self.headers.get_all("Content-Length", []) not in ([], ["0"]):
            self._reply(400, ok=False, error=INVALID)
            return
        proof = {}
        if self.nonce:
            proof["proof"] = health_proof(self.server.token, self.nonce, reply=True)
        self._reply(200, ok=True, pid=os.getpid(), agentapi_available=bool(self.server.agentapi), **proof)

    def do_POST(self) -> None:
        create = self.path == "/new-conversation"
        if not create and self.path != "/send-message":
            self._reply(404, ok=False, error="未知请求。")
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if (
                "Transfer-Encoding" in self.headers or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit()
            ):
                raise ValueError
            length = int(lengths[0])
            if length > MAX_BODY:
                self._reply(413, ok=False, error=TOO_LARGE)
                return
            if length <= 0:
                raise ValueError
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict) or not (
                valid_content(data.get("content")) if create
                else valid_message(data.get("conversation_id"), data.get("content"))
            ):
                raise ValueError
            data["content"].encode("utf-8")
        except (ValueError, RecursionError, OSError):
            self._reply(400, ok=False, error=INVALID)
            return
        if not self.server.agentapi:
            self._reply(503, ok=False, error=UNAVAILABLE)
            return
        if create:
            result = create_conversation(self.server.agentapi, data["content"])
        else:
            result = send_as_user(self.server.agentapi, data["conversation_id"], data["content"])
        self._reply(200 if result["ok"] else 502, **result)


@contextmanager
def _endpoint_lock(path: Path):
    """跨实例串行发布与清理，避免旧实例在校验和删除之间误删新端点。"""
    with path.with_name(path.name + ".lock").open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX)
        # 关闭文件时系统释放锁，进程被终止也不会留下死锁。
        yield


def retire_endpoint(path: Path, token: str) -> None:
    """移除指定实例的端点。桥接发现端点消失后自行退出，宿主会按重启策略拉起当前版本。"""
    with _endpoint_lock(path):
        info = json.loads(path.read_text(encoding="utf-8"))
        # 期间可能已有新实例发布端点，只移除刚才确认过的那一个。
        if isinstance(info, dict) and info.get("token") == token:
            path.unlink()


class BridgeServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def handle_error(self, request, client_address) -> None:
        # 客户端退出或连接中断时不要向无控制台的宿主输出异常堆栈。
        pass

    def __init__(self, endpoint_file: Path) -> None:
        self.endpoint_file = endpoint_file
        self.token = secrets.token_urlsafe(32)
        self.agentapi = find_agentapi()
        self._slots = threading.BoundedSemaphore(8)
        super().__init__(("127.0.0.1", 0), _BridgeHandler)

    def process_request(self, request, client_address) -> None:
        # 请求头也可能迟迟不到，必须在线程创建前限制并发连接数。
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def publish(self) -> None:
        self.endpoint_file.parent.mkdir(parents=True, exist_ok=True)
        with _endpoint_lock(self.endpoint_file):
            atomic_write_json(self.endpoint_file, {
                "pid": os.getpid(),
                "port": self.server_port,
                "token": self.token,
                "started_at": time.time(),
                "agentapi_available": bool(self.agentapi),
                "version": 1,
                "capabilities": [CAN_CREATE],
            })

    def cleanup(self) -> None:
        try:
            if not self.endpoint_file.exists():
                return
            with _endpoint_lock(self.endpoint_file):
                info = json.loads(self.endpoint_file.read_text(encoding="utf-8"))
                if (
                    isinstance(info, dict)
                    and info.get("pid") == os.getpid()
                    and info.get("token") == self.token
                ):
                    self.endpoint_file.unlink()
        except (OSError, ValueError, RecursionError):
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sidecar-bridge", action="store_true")
    parser.add_argument("--endpoint-file", type=Path)
    args = parser.parse_args(argv)
    path = args.endpoint_file or get_user_config_dir() / "sidecar" / "bridge_endpoint.json"
    # 宿主以 sidecar 注册目录为工作目录启动，切离该目录避免 Windows 注销清理时出现目录占用。
    try:
        os.chdir(tempfile.gettempdir())
    except OSError:
        pass
    stopping = False

    def stop(*_args) -> None:
        nonlocal stopping
        stopping = True

    # 信号处理器只设置标志，在服务线程调用 shutdown() 会自锁。
    with BridgeServer(path) as server:
        server.timeout = 0.25
        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            server.publish()
            # 清理工具注销后删除专属端点。即使宿主尚未热加载，也能释放独立程序。
            while not stopping and path.exists():
                server.handle_request()
        finally:
            server.cleanup()
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    return 0
