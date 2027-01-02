"""临时目录中的本机回环与注册测试，所有官方工具调用均替换为模拟回执。"""

from __future__ import annotations

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import patch

import pytest

from services import antigravity_sidecar_bridge as bridge
from services.antigravity_chat_sender import AntigravityChatSender, AntigravitySendResult
from services.antigravity_sidecar_config import SIDECAR_NAME


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def sender(tmp_path: Path) -> AntigravityChatSender:
    return AntigravityChatSender(
        tmp_path / "config", tmp_path / "pet", tmp_path / "runtime" / "test.json",
        watcher_script=tmp_path / "follow_watcher.py", python_exe=tmp_path / "python.exe",
    )


@pytest.fixture
def running_bridge(sender, tmp_path, monkeypatch):
    tool = tmp_path / "示例程序.exe"
    tool.touch()
    monkeypatch.setenv("ANTIGRAVITY_AGENTAPI_EXE", str(tool))
    with bridge.BridgeServer(sender.endpoint_path) as server, patch.object(subprocess, "run") as run:
        assert server.agentapi == str(tool)
        server.publish()
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server, run
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.cleanup()


def _request(server, token, body=None, *, length=None):
    client = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    headers = {"X-Bridge-Token": token} if token else {}
    if length is not None:
        headers["Content-Length"] = str(length)
    try:
        if body is None:
            client.request("GET", "/health", headers=headers)
        else:
            client.request("POST", "/send-message", body=body, headers=headers)
        response = client.getresponse()
        return response.status, json.loads(response.read())
    finally:
        client.close()


def test_endpoint_auth_and_health(running_bridge, sender):
    server, run = running_bridge
    info = _read(sender.endpoint_path)
    assert server.server_address == ("127.0.0.1", info["port"])
    assert info["token"] == server.token
    assert info["started_at"] > 0 and info["version"] == 1
    for bad in (None, "invalid-placeholder"):
        assert _request(server, bad)[0] == 403
        assert _request(server, bad, b"{}")[0] == 403
    assert _request(server, server.token) == (
        200, {"ok": True, "pid": os.getpid(), "agentapi_available": True}
    )
    for invalid in ("", "-option", "bad id", "bad\x01id"):
        body = json.dumps({"conversation_id": invalid, "content": "示例"}).encode()
        assert _request(server, server.token, body)[0] == 400
    assert _request(server, server.token, b'{"conversation_id":"demo","content":" "}')[0] == 400
    assert _request(server, server.token, b"", length=bridge.MAX_BODY + 1)[0] == 413
    run.assert_not_called()


def test_atomic_endpoint_cleanup(sender):
    with (
        patch.object(bridge, "find_agentapi", return_value=None),
        bridge.BridgeServer(sender.endpoint_path) as old,
        bridge.BridgeServer(sender.endpoint_path) as new,
    ):
        with patch("os.replace", wraps=os.replace) as replace:
            old.publish()
            src, dst = replace.call_args.args
            assert Path(src).parent == dst.parent and dst == sender.endpoint_path
        new.publish()
        old.cleanup()
        assert _read(sender.endpoint_path)["token"] == new.token
        with patch.object(os, "getpid", return_value=-1):
            new.cleanup()
        assert sender.endpoint_path.exists()
        new.cleanup()
        assert not sender.endpoint_path.exists()


def test_missing_injected_tool_falls_back_to_path(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_AGENTAPI_EXE", str(tmp_path / "absent.exe"))
    fallback = tmp_path / ("agentapi.exe" if os.name == "nt" else "agentapi")
    fallback.touch(mode=0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert bridge.find_agentapi() == str(fallback)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", ".")
    monkeypatch.setenv("ANTIGRAVITY_AGENTAPI_EXE", fallback.name)
    assert bridge.find_agentapi() is None


def test_sender_delivers_once_without_proxy_or_shell(running_bridge, sender, monkeypatch):
    server, run = running_bridge
    content = '-中文消息 & "引号"\n第二行 | %示例%'
    receipt = {"response": {"sendMessage": {"recipientId": "demo", "content": content}}}
    run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(receipt))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    result = sender.send_message("demo", content, auto_setup=False)
    assert result == AntigravitySendResult(True, "demo")
    run.assert_called_once()
    assert run.call_args.args[0] == [
        server.agentapi, "send-message", "--as-user", "--", "demo", content,
    ]
    options = run.call_args.kwargs
    assert options["shell"] is False and options["encoding"] == "utf-8" and options["timeout"] == 25
    if os.name == "nt":
        assert options["creationflags"] & subprocess.CREATE_NO_WINDOW
    assert not sender.gemini_config_dir.exists()


def test_language_server_executable_uses_agentapi_subcommand(sender, tmp_path, monkeypatch):
    tool = tmp_path / "language_server.exe"
    tool.touch()
    monkeypatch.setenv("ANTIGRAVITY_AGENTAPI_EXE", str(tool))
    content = "- 中文多行\n第二行"
    receipt = {"response": {"sendMessage": {"recipientId": "demo", "content": content}}}
    with bridge.BridgeServer(sender.endpoint_path) as server, patch.object(subprocess, "run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(receipt))
        server.publish()
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            assert sender.send_message("demo", content, auto_setup=False) == AntigravitySendResult(True, "demo")
            assert run.call_args.args[0] == [
                str(tool), "agentapi", "send-message", "--as-user", "--", "demo", content,
            ]
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.cleanup()


def test_bridge_errors_do_not_expose_details_or_replay(running_bridge, sender):
    server, run = running_bridge
    body = b'{"conversation_id":"demo","content":"example"}'
    detail = f"{server.token} {sender.endpoint_path}"
    run.return_value = subprocess.CompletedProcess([], 1, stdout=detail, stderr=detail)
    status, data = _request(server, server.token, body)
    assert status == 502 and data == {"ok": False, "error": bridge.FAILED}
    run.side_effect = subprocess.TimeoutExpired(detail, 25)
    result = sender.send_message("demo", "示例")
    assert not result.ok and result.error == bridge.UNCERTAIN
    assert run.call_count == 2


@pytest.mark.parametrize("receipt", [
    None, "not-json", "[]", "\udcff",
    '{"response":{"sendMessage":{"recipientId":"other","content":"example"}}}',
    '{"response":{"sendMessage":{"recipientId":"demo","content":""}}}',
    '{"errors":["example"],"response":{"sendMessage":{"recipientId":"demo","content":"example"}}}',
])
def test_unconfirmed_receipts_are_never_replayed(running_bridge, sender, receipt):
    _, run = running_bridge
    run.return_value = subprocess.CompletedProcess([], 0, stdout=receipt)
    assert sender.send_message("demo", "example") == AntigravitySendResult(False, "demo", bridge.UNCERTAIN)
    run.assert_called_once()


def test_create_conversation_returns_new_id(running_bridge, sender):
    server, run = running_bridge
    content = "-首条消息\n第二行"
    receipt = {"response": {"newConversation": {"prompt": content, "conversationId": "new-demo"}}}
    run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(receipt))
    assert sender.create_conversation(content, auto_setup=False) == AntigravitySendResult(True, "new-demo")
    run.assert_called_once()
    assert run.call_args.args[0] == [server.agentapi, "new-conversation", "--", content]
    assert not sender.create_conversation(" ", auto_setup=False).ok
    run.assert_called_once()


@pytest.mark.parametrize("code, response, error", [
    (1, {}, bridge.CREATE_FAILED),
    (0, {"newConversation": {"prompt": "示例"}}, bridge.CREATE_UNCERTAIN),
    (0, {"newConversation": {"prompt": "其他", "conversationId": "demo"}}, bridge.CREATE_UNCERTAIN),
])
def test_unconfirmed_creation_is_never_replayed(running_bridge, sender, code, response, error):
    _, run = running_bridge
    run.return_value = subprocess.CompletedProcess([], code, stdout=json.dumps({"response": response}))
    assert sender.create_conversation("示例", auto_setup=False) == AntigravitySendResult(False, "", error)
    run.assert_called_once()


@pytest.mark.parametrize("host_restarts", [True, False])
def test_outdated_bridge_is_replaced_before_creation(running_bridge, sender, monkeypatch, host_restarts):
    server, run = running_bridge
    receipt = {"response": {"newConversation": {"prompt": "示例", "conversationId": "new-demo"}}}
    run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(receipt))
    old = _read(sender.endpoint_path)
    del old["capabilities"]
    sender.endpoint_path.write_text(json.dumps(old), encoding="utf-8")
    monkeypatch.setattr("services.antigravity_chat_sender._RESTART_WAIT", 1.0 if host_restarts else 0.1)

    def restart() -> None:
        assert not sender.endpoint_path.exists()
        if host_restarts:
            server.publish()

    monkeypatch.setattr(sender, "ensure_sidecar_registered", restart)
    result = sender.create_conversation("示例", startup_wait_s=0.05)
    assert result.ok is host_restarts
    assert run.call_count == int(host_restarts)
    if not host_restarts:
        assert "重启" in result.error


def test_duplicate_headers_and_invalid_lengths_are_rejected(running_bridge):
    server, run = running_bridge
    for extra, expected in (
        (("X-Bridge-Token", server.token), 403),
        (("Content-Length", "2"), 400),
        (("Transfer-Encoding", ""), 400),
    ):
        client = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        try:
            client.putrequest("POST", "/send-message")
            client.putheader("X-Bridge-Token", server.token)
            client.putheader("Content-Length", "2")
            client.putheader(*extra)
            client.endheaders(b"{}")
            assert client.getresponse().status == expected
        finally:
            client.close()
    assert _request(server, server.token, b"{}", length="+2")[0] == 400
    run.assert_not_called()


def test_stale_port_and_redirect_never_receive_token_or_message(running_bridge, sender):
    server, run = running_bridge
    probes = []

    def fake_probe(handler):
        probes.append(handler.headers["X-Bridge-Token"])
        if len(probes) == 1:
            handler.send_response(307)
            handler.send_header("Location", f"http://127.0.0.1:{server.server_port}/health")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            handler._reply(200, ok=True, pid=os.getpid(), agentapi_available=True)

    with patch.object(bridge._BridgeHandler, "do_GET", fake_probe):
        for count in (1, 2):
            assert not sender.send_message("demo", "example", auto_setup=False).ok
            assert len(probes) == count
    assert server.token not in probes and probes[0] != probes[1]
    run.assert_not_called()


def test_cancel_interrupts_pending_receipt_without_resend(running_bridge, sender):
    _, run = running_bridge
    entered, resume = threading.Event(), threading.Event()
    results = []

    def blocked(*args, **kwargs):
        entered.set()
        resume.wait(4)
        return subprocess.CompletedProcess([], 1, stdout="")

    run.side_effect = blocked
    thread = threading.Thread(target=lambda: results.append(sender.send_message("demo", "example")))
    thread.start()
    try:
        assert entered.wait(2)
        sender.cancel()
        thread.join(1)
        assert not thread.is_alive()
        assert results == [AntigravitySendResult(False, "demo", bridge.UNCERTAIN)]
        assert not sender.send_message("demo", "example").ok
        run.assert_called_once()
    finally:
        resume.set()
        thread.join(2)


def test_size_limits_before_tool_execution(running_bridge, sender):
    _, run = running_bridge
    assert sender.send_message("demo", "文" * (bridge.MAX_BODY // 3)).error == bridge.TOO_LARGE
    if os.name == "nt":
        assert sender.send_message("demo", "🐾" * 16500).error == bridge.TOO_LARGE
    run.assert_not_called()


def test_registration_preserves_user_config_and_skips_unchanged(sender, tmp_path):
    config = sender.gemini_config_dir
    config.mkdir()
    pythonw = tmp_path / "pythonw.exe"
    pythonw.touch()
    path = config / "config.json"
    original = {"language": "中文", "sidecars": {"other": {"enabled": False, "option": [1, 2]}}}
    path.write_text(json.dumps(original), encoding="utf-8")
    sender.ensure_sidecar_registered()
    manifest = config / "sidecars" / SIDECAR_NAME / "sidecar.json"
    spec = _read(manifest)
    assert set(spec) == {"command", "args", "restart_policy", "display_name", "description"}
    assert spec["command"] == str(pythonw) and spec["restart_policy"] == "always"
    assert spec["args"] == [
        str(tmp_path / "follow_watcher.py"), "--sidecar-bridge", "--endpoint-file", str(sender.endpoint_path)
    ]
    changed = _read(path)
    assert changed["sidecars"].pop(SIDECAR_NAME) == {"enabled": True}
    assert changed == original
    with patch("os.replace") as replace:
        sender.ensure_sidecar_registered()
        replace.assert_not_called()
    sender.uninstall_sidecar_registration()
    assert not manifest.parent.exists() and _read(path) == original


def test_frozen_bridge_staged_separately(tmp_path):
    bundled = tmp_path / "_internal" / "FollowWatcher.exe"
    bundled.parent.mkdir()
    bundled.write_bytes(b"example")
    sender = AntigravityChatSender(tmp_path / "config", tmp_path / "pet", bundled_watcher=bundled)
    sender.ensure_sidecar_registered()
    target = tmp_path / "pet" / "sidecar" / "GeminiDesktopPet_SidecarBridge.exe"
    assert target.read_bytes() == bundled.read_bytes()
    manifest = sender.gemini_config_dir / "sidecars" / SIDECAR_NAME / "sidecar.json"
    assert _read(manifest)["command"] == str(target)
    assert not (tmp_path / "pet" / "watcher").exists()
    with patch("shutil.copy2") as copy:
        sender.ensure_sidecar_registered()
        copy.assert_not_called()
    bundled.write_bytes(b"updated")
    sender.ensure_sidecar_registered()
    assert target.read_bytes() == b"updated"


@pytest.mark.parametrize("original", [
    "{", "[]", '{"sidecars":false}', '{"a":1,"a":2}', '{"value":NaN}',
    '{"sidecars":{"' + SIDECAR_NAME + '":false}}',
])
def test_invalid_config_is_not_replaced(sender, original):
    sender.gemini_config_dir.mkdir()
    path = sender.gemini_config_dir / "config.json"
    path.write_text(original, encoding="utf-8")
    result = sender.send_message("demo", "示例", startup_wait_s=0)
    assert not result.ok and "配置" in result.error
    assert path.read_text(encoding="utf-8") == original
    assert not (sender.gemini_config_dir / "sidecars").exists()


def test_registration_preserves_unrelated_json_verbatim(sender):
    sender.gemini_config_dir.mkdir()
    path = sender.gemini_config_dir / "config.json"
    precise = '"other": {"amount":0.12345678901234567890,"escaped":"\\u4e2d"}'
    for entries in (
        [precise], [precise, '"before":{}'], ['"after":{}', precise],
    ):
        original = ('{\r\n "sidecars": {' + ', '.join(entries) + '}\r\n}').encode("utf-8-sig")
        path.write_bytes(original)
        sender.ensure_sidecar_registered()
        assert precise.encode() in path.read_bytes()
        sender.uninstall_sidecar_registration()
        assert path.read_bytes() == original


def test_concurrent_config_edit_is_not_overwritten(sender):
    from services import antigravity_sidecar_config as config

    sender.gemini_config_dir.mkdir()
    path = sender.gemini_config_dir / "config.json"
    path.write_text("{}", encoding="utf-8")
    write_json = config.atomic_write_json

    def concurrent_write(target, data, **kwargs):
        if target == path:
            path.write_text('{"other": true}', encoding="utf-8")
        write_json(target, data, **kwargs)

    with patch.object(config, "atomic_write_json", side_effect=concurrent_write):
        with pytest.raises(ValueError):
            sender.ensure_sidecar_registered()
    assert _read(path) == {"other": True}
    assert not (sender.gemini_config_dir / "sidecars" / SIDECAR_NAME / "sidecar.json").exists()


def test_setup_waits_for_hot_load_and_reports_offline(sender):
    offline = sender.send_message("demo", "示例", auto_setup=False)
    assert not offline.ok and not sender.gemini_config_dir.exists()
    assert "桌面端" in sender.send_message("demo", "示例", startup_wait_s=0).error
    endpoint = {"agentapi_available": True}
    with (
        patch.object(sender, "_healthy_endpoint", side_effect=[None, None, endpoint]),
        patch.object(sender, "ensure_sidecar_registered") as register,
        patch.object(sender._cancelled, "wait", return_value=False) as sleep,
        patch.object(sender, "_request", return_value={"ok": True, "conversation_id": "demo"}) as post,
    ):
        assert sender.send_message("demo", "示例").ok
        register.assert_called_once()
        sleep.assert_called_once_with(0.25)
        post.assert_called_once()


def test_both_entry_points_dispatch_bridge(tmp_path):
    import cli
    import follow_watcher

    args = ["--sidecar-bridge", "--endpoint-file", str(tmp_path / "test.json")]
    with patch.object(bridge, "main", return_value=0) as start:
        assert follow_watcher.main(args) == 0
        assert cli.main(args) == 0
        assert start.call_count == 2
        start.assert_called_with(args)


def test_bridge_entry_imports_only_lightweight_modules():
    subprocess.run(
        [sys.executable, "-c", (
            "import sys; "
            "blocked = 'PySide6 shiboken6 psutil google PIL requests urllib3 certifi "
            "charset_normalizer idna tkinter unittest'.split(); "
            "sys.modules.update(dict.fromkeys(blocked)); "
            "import follow_watcher, cli, services.antigravity_sidecar_bridge"
        )],
        cwd=Path(__file__).resolve().parents[1], check=True,
    )
