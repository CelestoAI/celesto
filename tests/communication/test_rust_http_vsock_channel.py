# Copyright 2026 Celesto AI
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the Rust HTTP-over-vsock host channel."""

from __future__ import annotations

import asyncio
import errno
import http.client
import io
import json
import os
import queue
import socket
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import celesto.comm.rust_http_vsock_channel as vsock_channel
from celesto.comm.base import CommChannel
from celesto.comm.rust_http_vsock_channel import (
    CELESTO_TERMINAL_PORT,
    ControlCapabilities,
    RustHttpVsockChannel,
    _directory_to_tar,
    _pack_terminal_frame,
    _read_terminal_frame,
    _SocketHTTPConnection,
    _vsock_family,
    _vsock_unavailable_message,
)
from celesto.exceptions import CelestoError, OperationTimeoutError

Handler = Callable[[str, str, bytes], Any]


def test_control_capabilities_accept_flat_dotted_features() -> None:
    capabilities = ControlCapabilities(
        protocol_version=2,
        features={"files.stream": True, "ports": {"wait": "true"}},
        limits={},
    )

    assert capabilities.enabled("file_raw", "files.stream")
    assert capabilities.enabled("ports.wait")
    assert not capabilities.enabled("env.managed")


def test_feature_required_error_names_recreate_commands() -> None:
    channel = RustHttpVsockChannel.from_cid(42, sandbox_name="sbx-riemann")
    channel._capabilities = ControlCapabilities(
        protocol_version=2,
        features={},
        limits={},
    )

    with pytest.raises(CelestoError) as exc_info:
        channel.attach_terminal()

    message = str(exc_info.value)
    assert "Computer sbx-riemann was created from an older image" in message
    assert "celesto computer delete sbx-riemann" in message
    assert "celesto computer create --name sbx-riemann" in message


class FakeRustChannel(RustHttpVsockChannel):
    def __init__(self, handlers: list[Handler]) -> None:
        super().__init__(guest_cid=42)
        self.handlers = handlers
        self.requests: list[tuple[str, str, bytes]] = []

    def _open(self) -> socket.socket:
        host, guest = socket.socketpair()
        handler = self.handlers.pop(0)

        def _serve() -> None:
            with guest:
                _serve_http_request(guest, handler, self.requests)

        threading.Thread(target=_serve, daemon=True).start()
        return host


def _serve_http_request(guest: socket.socket, handler: Handler, requests: list) -> None:
    data = _read_http_request(guest)
    method, path, body = data
    requests.append(data)
    result = handler(method, path, body)
    status = 200
    headers: dict[str, str] = {}
    if isinstance(result, tuple):
        if len(result) == 3:
            status, result, headers = result
        else:
            status, result = result
    if isinstance(result, bytes):
        payload = result
        headers.setdefault("Content-Type", "application/octet-stream")
    else:
        payload = result.encode() if isinstance(result, str) else json.dumps(result).encode()
        headers.setdefault("Content-Type", "application/json")
    status_text = "OK" if status < 400 else "ERROR"
    header_bytes = b"".join(f"{name}: {value}\r\n".encode() for name, value in headers.items())
    if headers.get("Transfer-Encoding") == "chunked":
        payload = f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n\r\n"
    elif "Content-Length" not in headers:
        header_bytes += f"Content-Length: {len(payload)}\r\n".encode()
    guest.sendall(
        f"HTTP/1.1 {status} {status_text}\r\n".encode()
        + header_bytes
        + b"Connection: close\r\n\r\n"
        + payload
    )


class FakeTerminalChannel(FakeRustChannel):
    def __init__(self, handlers: list[Handler], *, output_frame: bytes | None = None) -> None:
        super().__init__(handlers)
        self.output_frame = output_frame
        self.terminal_requests: list[dict[str, Any]] = []
        self.terminal_stdin: list[bytes] = []

    def _open_port(self, port: int) -> socket.socket:
        if port != CELESTO_TERMINAL_PORT:
            return self._open()

        host, guest = socket.socketpair()

        def _serve() -> None:
            with guest:
                line = b""
                while not line.endswith(b"\n"):
                    line += guest.recv(1)
                self.terminal_requests.append(json.loads(line))
                guest.sendall(json.dumps({"ok": True, "pid": 1234}).encode() + b"\n")
                frame_type, payload = _read_terminal_frame(guest)
                assert frame_type == 1
                self.terminal_stdin.append(payload)
                if self.output_frame is not None:
                    guest.sendall(self.output_frame)
                    return
                guest.sendall(_pack_terminal_frame(101, b"ok\r\n"))
                guest.sendall(_pack_terminal_frame(102, json.dumps({"exit_code": 7}).encode()))

        threading.Thread(target=_serve, daemon=True).start()
        return host


class TimingOutRustChannel(RustHttpVsockChannel):
    """Channel whose guest agent never answers, so every request times out.

    The stub socket records the timeout the channel actually applied to it
    before raising, so tests can compare what was applied against what the
    resulting error reports.
    """

    def __init__(self, *, connect_timeout: int = 7) -> None:
        super().__init__(guest_cid=42, connect_timeout=connect_timeout)
        self.applied_timeouts: list[float] = []

    def _open(self) -> socket.socket:
        applied = self.applied_timeouts

        class _UnansweredSocket:
            def settimeout(self, timeout: float) -> None:
                applied.append(timeout)
                raise TimeoutError("guest agent did not answer")

            def close(self) -> None:
                pass

        return _UnansweredSocket()  # type: ignore[return-value]


def _read_http_request(sock: socket.socket) -> tuple[str, str, bytes]:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise AssertionError("HTTP request closed before headers")
        buf.extend(chunk)
    header_bytes, body = bytes(buf).split(b"\r\n\r\n", 1)
    lines = header_bytes.decode().split("\r\n")
    method, path, _version = lines[0].split(" ", 2)
    content_length = 0
    for line in lines[1:]:
        name, _sep, value = line.partition(":")
        if name.lower() == "content-length":
            content_length = int(value.strip())
    while len(body) < content_length:
        chunk = sock.recv(content_length - len(body))
        if not chunk:
            raise AssertionError("HTTP request closed before full body")
        body += chunk
    if (method, path) == ("POST", "/exec"):
        headers = dict(line.split(": ", 1) for line in lines[1:])
        headers = {name.lower(): value for name, value in headers.items()}
        assert headers["host"] == "celesto-guest-agent"
        assert headers["connection"] == "close"
        assert headers["content-type"] == "application/json"
        assert headers["accept"] == "application/json"
        assert int(headers["content-length"]) == len(body)
    return method, path, body


def test_rust_http_channel_satisfies_comm_channel() -> None:
    channel = RustHttpVsockChannel.from_cid(42)
    assert isinstance(channel, CommChannel)
    assert channel.kind == "vsock"


def test_vsock_family_falls_back_to_linux_abi_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(socket, "AF_VSOCK", raising=False)
    monkeypatch.setattr("celesto.comm.rust_http_vsock_channel.sys.platform", "linux")

    assert _vsock_family() == 40


def test_open_vsock_uses_raw_connect_when_python_lacks_af_vsock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}

    class FakeSocket:
        def settimeout(self, timeout: float) -> None:
            calls["timeout"] = timeout

        def close(self) -> None:
            calls["closed"] = True

    fake = FakeSocket()
    monkeypatch.delattr(socket, "AF_VSOCK", raising=False)
    monkeypatch.setattr("celesto.comm.rust_http_vsock_channel.sys.platform", "linux")
    monkeypatch.setattr(
        socket,
        "socket",
        lambda family, kind: calls.update(family=family, kind=kind) or fake,
    )
    monkeypatch.setattr(
        vsock_channel,
        "_connect_vsock_raw",
        lambda sock, cid, port, timeout: calls.update(
            raw_sock=sock,
            raw_cid=cid,
            raw_port=port,
            raw_timeout=timeout,
        ),
    )

    channel = RustHttpVsockChannel.from_cid(123, connect_timeout=4)

    assert channel._open_vsock(1029) is fake
    assert calls["family"] == 40
    assert calls["kind"] == socket.SOCK_STREAM
    assert calls["timeout"] == 4.0
    assert calls["raw_sock"] is fake
    assert calls["raw_cid"] == 123
    assert calls["raw_port"] == 1029
    assert calls["raw_timeout"] == 4.0
    assert "closed" not in calls


def test_vsock_unavailable_message_names_ssh_recovery_command() -> None:
    message = _vsock_unavailable_message("sbx-pauling")

    assert "AF_VSOCK" not in message
    assert "vhost_vsock" not in message
    assert "celesto computer delete sbx-pauling" in message
    assert "celesto computer create --name sbx-pauling --comm-channel ssh" in message


def test_wait_ready_uses_health() -> None:
    channel = FakeRustChannel(
        [lambda method, path, body: {"status": "ok", "agent_version": "0.1.0"}]
    )
    channel.wait_ready(timeout=1)
    assert channel.connected is True
    assert channel.requests[0][0:2] == ("GET", "/health")


def test_wait_ready_polls_quickly_during_early_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = FakeRustChannel(
        [
            lambda method, path, body: {"status": "starting"},
            lambda method, path, body: {"status": "starting"},
            lambda method, path, body: {"status": "ok", "agent_version": "0.1.0"},
        ]
    )
    sleeps: list[float] = []
    monkeypatch.setattr(
        "celesto.comm.rust_http_vsock_channel.time.sleep",
        lambda duration: sleeps.append(duration),
    )

    channel.wait_ready(timeout=1, interval=0.1)

    assert channel.connected is True
    assert sleeps == [0.02, 0.02]


def test_from_uds_closes_socket_when_connect_rejected(exec_route) -> None:
    sock_dir = tempfile.TemporaryDirectory(prefix="svsock-", dir="/tmp")
    uds = str(Path(sock_dir.name) / "vsock.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(uds)
    server.listen(1)
    closed = queue.Queue()

    def _serve() -> None:
        conn, _ = server.accept()
        with conn:
            line = b""
            while not line.endswith(b"\n"):
                chunk = conn.recv(1)
                if not chunk:
                    break
                line += chunk
            assert line.startswith(b"CONNECT")
            conn.sendall(b"ERR denied\n")
            conn.settimeout(2)
            closed.put(conn.recv(1))

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        channel = RustHttpVsockChannel.from_uds(uds)
        with pytest.raises(CelestoError, match="CONNECT handshake failed"):
            channel.run("must not run")
        assert closed.get(timeout=2) == b""
    finally:
        server.close()
        thread.join(timeout=5)
        sock_dir.cleanup()


def test_socket_http_connection_uses_request_timeout_for_reads() -> None:
    host, guest = socket.socketpair()
    host.settimeout(1.0)
    try:
        conn = _SocketHTTPConnection(lambda: host, timeout=123.0)
        conn.connect()
        assert conn.sock is not None
        assert conn.sock.gettimeout() == 123.0
    finally:
        host.close()
        guest.close()


def test_run_maps_command_result() -> None:
    def _handler(method: str, path: str, body: bytes) -> dict:
        assert method == "POST"
        assert path == "/exec"
        request = json.loads(body)
        assert request["command"] == "printf ok"
        assert request["shell"] == "raw"
        return {"ok": True, "exit_code": 0, "stdout": "ok", "stderr": "", "timed_out": False}

    result = FakeRustChannel([_handler]).run("printf ok", shell="raw")
    assert result.exit_code == 0
    assert result.stdout == "ok"


@pytest.mark.parametrize("framing", ["declared", "chunked"])
def test_capabilities_response_is_bounded_before_json_parse(framing: str) -> None:
    limit = 1024 * 1024
    if framing == "declared":
        response = (200, {"protocol_version": 2}, {"Content-Length": str(limit + 1)})
    else:
        response = (200, b" " * limit + b"{}", {"Transfer-Encoding": "chunked"})
    channel = FakeRustChannel([lambda method, path, body: response])

    with pytest.raises(CelestoError, match="exceeded 1048576 bytes"):
        _ = channel.capabilities


def test_run_accepts_the_json_envelope_for_one_mib_of_guest_output() -> None:
    output = "\0" * (1024 * 1024)
    channel = FakeRustChannel(
        [lambda method, path, body: {"ok": True, "exit_code": 0, "stdout": output}]
    )

    assert channel.run("printf output").stdout == output


def test_run_stream_parses_guest_sse_events() -> None:
    def _handler(method: str, path: str, body: bytes):
        assert method == "POST"
        assert path == "/exec/stream"
        assert json.loads(body) == {
            "command": "printf ok",
            "shell": "raw",
            "timeout_seconds": 30,
        }
        return (
            200,
            'data: {"type":"started","command_id":"cmd-1",'
            '"started_at_unix_ms":1,"timeout_seconds":30}\n\n'
            'data: {"type":"stdout","data":"ok"}\n\n'
            'data: {"type":"exit","exit_code":0,"command_id":"cmd-1",'
            '"timed_out":false}\n\n',
            {"Content-Type": "text/event-stream"},
        )

    events = list(FakeRustChannel([_handler]).run_stream("printf ok", shell="raw"))

    assert [event.type for event in events] == ["started", "stdout", "exit"]
    assert events[1].data == "ok"  # type: ignore[union-attr]


def test_run_stream_rejects_missing_exit_event() -> None:
    channel = FakeRustChannel(
        [
            lambda method, path, body: (
                200,
                'data: {"type":"stdout","data":"partial"}\n\n',
                {"Content-Type": "text/event-stream"},
            )
        ]
    )

    with pytest.raises(CelestoError, match="before the command exited"):
        list(channel.run_stream("printf partial"))


def test_run_serializes_float_timeout_as_integer_seconds() -> None:
    def _handler(expected_timeout_seconds: int):
        def handle(method: str, path: str, body: bytes) -> dict:
            assert method == "POST"
            assert path == "/exec"
            request = json.loads(body)
            assert request["timeout_seconds"] == expected_timeout_seconds
            assert isinstance(request["timeout_seconds"], int)
            return {"ok": True, "exit_code": 0, "stdout": "", "stderr": "", "timed_out": False}

        return handle

    result = FakeRustChannel([_handler(10)]).run("true", timeout=10.0, shell="raw")
    assert result.exit_code == 0

    result = FakeRustChannel([_handler(11)]).run("true", timeout=10.1, shell="raw")
    assert result.exit_code == 0


@pytest.mark.parametrize("oversized_frame", [False, True])
def test_attach_terminal_streams_output_within_host_limit(
    monkeypatch: pytest.MonkeyPatch, oversized_frame: bool
) -> None:
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"exit\n")
    os.close(write_fd)

    class _PipeInput:
        buffer: _PipeInput

        def __init__(self, fd: int) -> None:
            self.fd = fd
            self.buffer = self

        def fileno(self) -> int:
            return self.fd

    output = io.BytesIO()
    monkeypatch.setattr("celesto.comm.rust_http_vsock_channel.sys.stdin", _PipeInput(read_fd))
    monkeypatch.setattr("celesto.comm.rust_http_vsock_channel.sys.stdout", output)
    monkeypatch.setenv("TERM", "xterm-test")

    advertised_limit = 1024 * 1024 + 1
    output_frame = bytes([101]) + advertised_limit.to_bytes(4, "big") if oversized_frame else None
    channel = FakeTerminalChannel(
        [_capabilities({"terminal": True}, limits={"terminal_frame_bytes": advertised_limit})],
        output_frame=output_frame,
    )
    try:
        if oversized_frame:
            with pytest.raises(CelestoError, match="Terminal response exceeded 1048576 bytes"):
                channel.attach_terminal()
            assert output.getvalue() == b""
            return
        exit_code = channel.attach_terminal()
    finally:
        os.close(read_fd)

    assert exit_code == 7
    assert output.getvalue() == b"ok\r\n"
    assert channel.terminal_stdin == [b"exit\n"]
    assert channel.terminal_requests[0]["version"] == 1
    assert channel.terminal_requests[0]["term"] == "xterm-test"


def test_attach_terminal_requires_terminal_capability() -> None:
    channel = FakeRustChannel([_capabilities({})])

    with pytest.raises(CelestoError, match="fast shell access"):
        channel.attach_terminal()


def test_run_timeout_maps_to_operation_timeout() -> None:
    channel = FakeRustChannel(
        [
            lambda method, path, body: {
                "ok": False,
                "exit_code": -1,
                "stdout": "",
                "stderr": "",
                "timed_out": True,
                "error": "Command timed out after 1s",
            }
        ]
    )
    with pytest.raises(OperationTimeoutError):
        channel.run("sleep 10", timeout=1)


def test_json_request_timeout_reports_connect_timeout() -> None:
    channel = TimingOutRustChannel(connect_timeout=7)

    with pytest.raises(OperationTimeoutError) as exc_info:
        channel.supports("file_raw")

    error = exc_info.value
    # The reported number must be the one applied to the socket, never 0.
    assert error.timeout_seconds == 7.0
    assert channel.applied_timeouts == [7.0]
    assert "guest agent request: GET /capabilities" in str(error)
    assert "timed out after 7.0s" in str(error)
    assert "timed out after 0s" not in str(error)


def test_bytes_request_timeout_reports_connect_timeout() -> None:
    channel = TimingOutRustChannel(connect_timeout=7)

    with pytest.raises(OperationTimeoutError) as exc_info:
        channel._request_bytes("GET", "/files/content")

    error = exc_info.value
    assert error.timeout_seconds == 7.0
    assert channel.applied_timeouts == [7.0]
    assert "timed out after 7.0s" in str(error)
    assert "timed out after 0s" not in str(error)


def test_json_request_timeout_reports_explicit_timeout() -> None:
    channel = TimingOutRustChannel(connect_timeout=7)

    with pytest.raises(OperationTimeoutError) as exc_info:
        channel._request_json("GET", "/health", timeout=3.5)

    error = exc_info.value
    assert error.timeout_seconds == 3.5
    assert channel.applied_timeouts == [3.5]
    assert "timed out after 3.5s" in str(error)
    assert "timed out after 0s" not in str(error)


def test_bytes_request_timeout_reports_explicit_timeout() -> None:
    channel = TimingOutRustChannel(connect_timeout=7)

    with pytest.raises(OperationTimeoutError) as exc_info:
        channel._request_bytes("GET", "/files/content", timeout=3.5)

    error = exc_info.value
    assert error.timeout_seconds == 3.5
    assert channel.applied_timeouts == [3.5]
    assert "timed out after 3.5s" in str(error)
    assert "timed out after 0s" not in str(error)


def test_wait_ready_reports_the_timeout_that_was_applied() -> None:
    channel = TimingOutRustChannel(connect_timeout=7)

    with pytest.raises(OperationTimeoutError) as exc_info:
        channel.wait_ready(timeout=0.05, interval=0.01)

    message = str(exc_info.value)
    # wait_ready embeds the inner error's message, so the inner number must
    # still be the one that was applied.
    assert f"timed out after {channel.applied_timeouts[0]}s" in message
    assert "timed out after 0s" not in message


def test_sync_posts_dedicated_endpoint() -> None:
    def _handler(method: str, path: str, body: bytes) -> dict:
        assert method == "POST"
        assert path == "/sync"
        assert body == b""
        return {"ok": True}

    FakeRustChannel([_capabilities({"sync": True}), _handler]).sync(timeout=10)


def test_sync_error_maps_to_celesto_error() -> None:
    channel = FakeRustChannel(
        [_capabilities({"sync": True}), lambda method, path, body: {"ok": False, "error": "busy"}]
    )

    with pytest.raises(CelestoError, match="busy"):
        channel.sync()


def test_sync_requires_sync_capability() -> None:
    channel = FakeRustChannel([_capabilities({})])

    with pytest.raises(CelestoError, match="saving files before shutdown"):
        channel.sync(timeout=10)


def test_put_file_requires_streaming_capability(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("payload")

    channel = FakeRustChannel([_capabilities({})])
    with pytest.raises(CelestoError, match="fast file transfer"):
        channel.put_file(source, "/tmp/source.txt")


def test_put_and_get_file_use_raw_streaming_and_cache_capabilities(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("payload")
    source.chmod(0o644)
    destination = tmp_path / "download.txt"

    def _raw_put(method: str, path: str, body: bytes) -> dict:
        assert method == "PUT"
        assert path == "/files/content?path=%2Ftmp%2Fsource.txt&name=source.txt&mode=420"
        assert body == b"payload"
        return {"ok": True}

    def _raw_get(method: str, path: str, body: bytes) -> tuple[int, bytes, dict[str, str]]:
        assert method == "GET"
        assert path == "/files/content?path=%2Ftmp%2Fsource.txt"
        assert body == b""
        return (
            200,
            b"payload",
            {"x-celesto-file-mode": "640", "x-celesto-file-size": "7"},
        )

    channel = FakeRustChannel([_capabilities({"file_raw": True}), _raw_put, _raw_get])
    channel.put_file(source, "/tmp/source.txt")
    channel.get_file("/tmp/source.txt", destination)

    assert destination.read_text() == "payload"
    assert destination.stat().st_mode & 0o777 == 0o640
    assert [request[:2] for request in channel.requests] == [
        ("GET", "/capabilities"),
        ("PUT", "/files/content?path=%2Ftmp%2Fsource.txt&name=source.txt&mode=420"),
        ("GET", "/files/content?path=%2Ftmp%2Fsource.txt"),
    ]


def test_put_file_does_not_fallback_when_raw_endpoint_missing(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("payload")

    def _missing_raw(method: str, path: str, body: bytes) -> tuple[int, str]:
        assert method == "PUT"
        assert path.startswith("/files/content?")
        return (404, "")

    channel = FakeRustChannel([_capabilities({"file_raw": True}), _missing_raw])
    with pytest.raises(CelestoError, match="guest agent HTTP 404"):
        channel.put_file(source, "/tmp/source.txt")


def test_put_file_rejects_local_size_over_cap_before_upload(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("payload")

    def _unexpected_put(method: str, path: str, body: bytes) -> dict:
        raise AssertionError(f"unexpected request: {method} {path} {len(body)} bytes")

    channel = FakeRustChannel(
        [
            _capabilities(
                {"file_raw": True},
                limits={"max_stream_size_bytes": 4},
            ),
            _unexpected_put,
        ]
    )

    with pytest.raises(CelestoError, match="up to 4 bytes"):
        channel.put_file(source, "/tmp/source.txt")
    assert [request[:2] for request in channel.requests] == [("GET", "/capabilities")]


def test_get_directory_rejects_unsafe_tar_entries(tmp_path: Path) -> None:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        info = tarfile.TarInfo("../escape.txt")
        payload = b"nope"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    def _tar_get(method: str, path: str, body: bytes) -> tuple[int, bytes, dict[str, str]]:
        assert method == "GET"
        assert path == "/directories/tar?path=%2Ftmp%2Fdata"
        return (200, archive.getvalue(), {"Content-Type": "application/x-tar"})

    channel = FakeRustChannel([_capabilities({"dir_tar": True}), _tar_get])
    with pytest.raises(CelestoError, match="outside destination"):
        channel.get_directory("/tmp/data", tmp_path / "download")
    assert not (tmp_path / "escape.txt").exists()


def test_raw_file_download_rejects_declared_size_over_cap(tmp_path: Path) -> None:
    destination = tmp_path / "download.txt"

    def _raw_get(method: str, path: str, body: bytes) -> tuple[int, bytes, dict[str, str]]:
        assert method == "GET"
        assert path == "/files/content?path=%2Ftmp%2Fsource.txt"
        assert body == b""
        return (200, b"payload", {"x-celesto-file-size": "7"})

    channel = FakeRustChannel(
        [
            _capabilities(
                {"file_raw": True},
                limits={"max_stream_size_bytes": 4},
            ),
            _raw_get,
        ]
    )

    with pytest.raises(CelestoError, match="exceeded 4 bytes"):
        channel.get_file("/tmp/source.txt", destination)


def test_guest_cannot_raise_host_file_receive_ceiling(tmp_path: Path) -> None:
    destination = tmp_path / "download.txt"
    larger_than_host_limit = 256 * 1024 * 1024 + 1
    channel = FakeRustChannel(
        [
            _capabilities(
                {"file_raw": True},
                limits={"max_stream_size_bytes": larger_than_host_limit},
            ),
            lambda method, path, body: (
                200,
                b"payload",
                {"x-celesto-file-size": str(larger_than_host_limit)},
            ),
        ]
    )

    with pytest.raises(CelestoError, match="exceeded 268435456 bytes"):
        channel.get_file("/tmp/source.txt", destination)
    assert not destination.exists()


def test_get_file_honors_a_lower_caller_receive_limit(tmp_path: Path) -> None:
    destination = tmp_path / "download.txt"

    def _raw_get(method: str, path: str, body: bytes) -> tuple[int, bytes, dict[str, str]]:
        assert method == "GET"
        assert path == "/files/content?path=%2Ftmp%2Fsource.txt"
        assert body == b""
        return (200, b"payload", {"x-celesto-file-size": "7"})

    channel = FakeRustChannel(
        [
            _capabilities(
                {"file_raw": True},
                limits={"max_stream_size_bytes": 1024},
            ),
            _raw_get,
        ]
    )

    with pytest.raises(CelestoError, match="exceeded 4 bytes"):
        channel.get_file("/tmp/source.txt", destination, max_bytes=4)

    assert not destination.exists()


def test_directory_transfer_requires_tar_capability(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.txt").write_text("hello")
    channel = FakeRustChannel([_capabilities({})])

    with pytest.raises(CelestoError, match="directory transfer"):
        channel.put_directory(source, "/tmp/target")


def test_directory_tar_strips_owner_metadata(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    private_key = source / "id_ed25519"
    private_key.write_text("PRIVATE")
    private_key.chmod(0o600)

    data = _directory_to_tar(source)

    assert b"././@PaxHeader" not in data
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        members = archive.getmembers()

    assert members
    assert all(member.uid == 0 and member.gid == 0 for member in members)
    assert all(member.uname == "" and member.gname == "" for member in members)
    key_member = next(member for member in members if member.name == "id_ed25519")
    assert key_member.mode & 0o777 == 0o600


def test_directory_tar_wraps_ustar_path_limit_errors(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    long_name = "a" * 120
    (source / long_name).write_text("too long for ustar")

    with pytest.raises(CelestoError, match="file path is too long"):
        _directory_to_tar(source)


def test_env_helpers_use_v2_env_endpoint() -> None:
    def _set(method: str, path: str, body: bytes) -> dict:
        assert method == "PUT"
        assert path == "/env"
        request = json.loads(body)
        assert request == {"vars": {"FOO": "bar"}, "merge": True}
        return {"ok": True, "vars": {"FOO": "bar"}}

    def _get(method: str, path: str, body: bytes) -> dict:
        assert method == "GET"
        assert path == "/env"
        return {"ok": True, "vars": {"FOO": "bar"}}

    def _delete(method: str, path: str, body: bytes) -> dict:
        assert method == "DELETE"
        assert path == "/env"
        assert json.loads(body) == {"keys": ["FOO"]}
        return {"ok": True, "vars": {}}

    channel = FakeRustChannel([_capabilities({"env_managed": True}), _set, _get, _get, _delete])
    assert channel.set_env_vars({"FOO": "bar"}) == ["FOO"]
    assert channel.list_env_vars() == {"FOO": "bar"}
    assert channel.unset_env_vars(["FOO"]) == {"FOO": "bar"}


def test_env_helpers_require_managed_env_capability() -> None:
    channel = FakeRustChannel([_capabilities({})])

    with pytest.raises(CelestoError, match="managed environment variables"):
        channel.set_managed_env({"FOO": "bar"})


def test_wait_for_ports_and_boot_milestones_use_v2_endpoints() -> None:
    def _ports(method: str, path: str, body: bytes) -> dict:
        assert method == "POST"
        assert path == "/ports/wait"
        request = json.loads(body)
        assert request == {"ports": [3000], "timeout_ms": 1000, "host": "127.0.0.1"}
        return {"ok": True, "ready_ports": [3000]}

    def _milestones(method: str, path: str, body: bytes) -> dict:
        assert method == "GET"
        assert path == "/boot/milestones"
        return {
            "ok": True,
            "milestones": [{"stage": "guest-agent-started", "uptime_s": 0.24}],
        }

    channel = FakeRustChannel([_ports, _milestones])
    assert channel.wait_for_ports([3000], timeout=1.0) == [3000]
    assert channel.boot_milestones() == [{"stage": "guest-agent-started", "uptime_s": 0.24}]


def test_wait_for_ports_validates_inputs_before_request() -> None:
    channel = FakeRustChannel([])

    with pytest.raises(ValueError, match="ports cannot be empty"):
        channel.wait_for_ports([])
    with pytest.raises(ValueError, match="valid IP address"):
        channel.wait_for_ports([3000], host="localhost")


def test_wait_for_ports_preserves_guest_validation_errors() -> None:
    def _ports(method: str, path: str, body: bytes) -> dict:
        assert method == "POST"
        assert path == "/ports/wait"
        return {"ok": False, "error": "invalid host: not-an-ip"}

    channel = FakeRustChannel([_ports])

    with pytest.raises(CelestoError, match="invalid host"):
        channel.wait_for_ports([3000])


def test_wait_for_ports_preserves_guest_timeout_validation_errors() -> None:
    def _ports(method: str, path: str, body: bytes) -> dict:
        assert method == "POST"
        assert path == "/ports/wait"
        return {"ok": False, "error": "timeout_ms must be at most 300000"}

    channel = FakeRustChannel([_ports])

    with pytest.raises(CelestoError, match="timeout_ms must be at most"):
        channel.wait_for_ports([3000])


def _capabilities(features: dict[str, bool], *, limits: dict[str, Any] | None = None) -> Handler:
    def _handler(method: str, path: str, body: bytes) -> dict:
        assert method == "GET"
        assert path == "/capabilities"
        return {"protocol_version": 2, "features": features, "limits": limits or {}}

    return _handler


@contextmanager
def _unix_guest(handlers, *, raw=False):
    """Real CONNECT listener, sharing the existing HTTP handler/writer."""
    with tempfile.TemporaryDirectory(prefix="exec-", dir="/tmp") as directory:
        path = str(Path(directory) / "vsock.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(path)
            server.listen(len(handlers))
            server.settimeout(4)
            errors = queue.Queue()
            requests = []
            workers = []

            def serve(conn, handler):
                try:
                    with conn:
                        conn.settimeout(4)
                        line = bytearray()
                        while not line.endswith(b"\n"):
                            byte = conn.recv(1)
                            assert byte, "closed before CONNECT"
                            line.extend(byte)
                        assert bytes(line) == b"CONNECT 1024\n"
                        conn.sendall(b"OK 1024\n")
                        if raw:
                            handler(conn, requests)
                        elif callable(handler):
                            _serve_http_request(conn, handler, requests)
                        else:
                            requests.append(_read_http_request(conn))
                            conn.sendall(handler)
                        try:
                            conn.shutdown(socket.SHUT_WR)
                        except OSError as exc:
                            if exc.errno == errno.ENOTCONN:
                                return  # Darwin reports an already closed peer here.
                            raise
                        assert conn.recv(1) == b"", "client retained its connection"
                except (BrokenPipeError, ConnectionResetError):
                    pass  # Expected when a bounded reader rejects a reply early.
                except (Exception, pytest.fail.Exception) as exc:
                    errors.put(exc)

            def accept():
                try:
                    for handler in handlers:
                        conn, _ = server.accept()
                        worker = threading.Thread(target=serve, args=(conn, handler))
                        workers.append(worker)
                        worker.start()
                except (Exception, pytest.fail.Exception) as exc:
                    errors.put(exc)

            thread = threading.Thread(target=accept)
            thread.start()
            try:
                yield path, requests
            finally:
                thread.join(6)
                for worker in workers:
                    worker.join(6)
                    assert not worker.is_alive()
                assert not thread.is_alive()
                if not errors.empty():
                    raise errors.get()


@pytest.fixture(params=[False, True], ids=["python", "native"])
def exec_route(request, monkeypatch):
    from celesto_core import guest_exec

    if request.param and sys.platform != "linux":
        pytest.skip("native SDK selection is limited to Linux Unix bridges")
    assert guest_exec.available(), "native boundary tests require the candidate core"
    monkeypatch.setattr(vsock_channel, "_NATIVE_EXEC_ENABLED", request.param)
    if request.param:

        def no_python_socket(self):
            pytest.fail("forced native execution used Python I/O")

        monkeypatch.setattr(RustHttpVsockChannel, "_open", no_python_socket)
    return request.param


@pytest.mark.parametrize("timeout,rounded", [(10.0, 10), (10.1, 11)])
@pytest.mark.parametrize("exit_code", [0, 7])
def test_exec_unix_request_and_result(exec_route, timeout, rounded, exit_code):
    def handler(method, path, body):
        assert (method, path) == ("POST", "/exec")
        assert (
            body
            == json.dumps(
                {"command": "echo ☃", "shell": "raw", "timeout_seconds": rounded}
            ).encode()
        )
        return {"ok": True, "exit_code": exit_code, "stdout": "☃", "stderr": "err"}

    with _unix_guest([handler]) as (path, requests):
        result = RustHttpVsockChannel.from_uds(path).run("echo ☃", timeout=timeout, shell="raw")
    assert (result.exit_code, result.stdout, result.stderr) == (exit_code, "☃", "err")
    assert len(requests) == 1


@pytest.mark.parametrize("encoding", ["ascii", "utf8", "escaped"])
@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("framing", ["declared", "chunked", "eof"])
def test_exec_wire_limit(exec_route, encoding, delta, framing):
    # Always exercise the production 8MiB cap, independently of decoded output.
    limit = vsock_channel._MAX_EXEC_JSON_RESPONSE_BYTES
    text = {"ascii": "a", "utf8": "☃", "escaped": "\x00"}[encoding]
    ensure_ascii = encoding != "utf8"
    overhead = len(json.dumps({"ok": True, "stdout": ""}).encode())
    unit = len(json.dumps(text, ensure_ascii=ensure_ascii).encode()) - 2
    text *= (limit + delta - overhead) // unit
    encoded = json.dumps({"ok": True, "stdout": text}, ensure_ascii=ensure_ascii).encode()
    payload = encoded + b" " * (limit + delta - len(encoded))
    if framing == "eof":
        response = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + payload
    else:
        headers = {"Transfer-Encoding": "chunked"} if framing == "chunked" else {}

        def response(*_):
            return 200, payload, headers

    from celesto.exceptions import GuestResponseTooLargeError

    with _unix_guest([response]) as (path, _):
        channel = RustHttpVsockChannel.from_uds(path)
        if delta > 0:
            with pytest.raises(GuestResponseTooLargeError) as caught:
                channel.run("true")
            assert caught.value.limit_bytes == limit
        else:
            assert channel.run("true").stdout == text


@pytest.mark.parametrize(
    "response,exception,message",
    [
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\n{}",
            http.client.IncompleteRead,
            "2 bytes read, 6 more expected",
        ),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nabc",
            http.client.IncompleteRead,
            None,
        ),
        (b"", http.client.RemoteDisconnected, "Remote end closed connection without response"),
        (
            b"HTTP/1.1 500 ERROR\r\nContent-Length: 3\r\n\r\nbad",
            CelestoError,
            "guest agent HTTP 500 for POST /exec: bad",
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nx-celesto-file-size: -1\r\n\r\n{}",
            CelestoError,
            "negative x-celesto-file-size",
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nx-celesto-file-size: nope\r\n\r\n{}",
            CelestoError,
            "invalid x-celesto-file-size",
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]",
            CelestoError,
            "non-object JSON response",
        ),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n{}x", json.JSONDecodeError, "Extra data"),
    ],
)
def test_exec_errors_never_replay(exec_route, response, exception, message):
    with _unix_guest([response]) as (path, requests), pytest.raises(exception, match=message):
        RustHttpVsockChannel.from_uds(path).run("mutating command")
    assert len(requests) == 1


@pytest.mark.parametrize("status,limit", [(200, 8 * 1024 * 1024), (500, 1024 * 1024)])
@pytest.mark.parametrize("header", ["Content-Length", "x-celesto-file-size"])
def test_exec_declared_size_precedes_http_error(exec_route, status, limit, header):
    from celesto.exceptions import GuestResponseTooLargeError

    response = f"HTTP/1.1 {status} reply\r\n{header}: {limit + 1}\r\n\r\n".encode()
    with _unix_guest([response]) as (path, _):
        with pytest.raises(GuestResponseTooLargeError) as caught:
            RustHttpVsockChannel.from_uds(path).run("true")
        assert caught.value.limit_bytes == limit


@pytest.mark.parametrize(
    "reply,exception,message",
    [
        (
            {"timed_out": True},
            OperationTimeoutError,
            "Operation 'vsock run: sleep' timed out after 2s",
        ),
        ({"ok": False, "error": "denied"}, CelestoError, "guest agent error during run: denied"),
    ],
)
def test_exec_domain_errors(exec_route, reply, exception, message):
    with _unix_guest([lambda *_: reply]) as (path, _), pytest.raises(exception, match=message):
        RustHttpVsockChannel.from_uds(path).run("sleep", timeout=1.1)


def test_exec_concurrent_calls_release_gil_and_cleanup(exec_route):
    from concurrent.futures import ThreadPoolExecutor

    count = 8
    barrier = threading.Barrier(count)

    def handler(*_):
        barrier.wait(3)  # Requires Python to run while every native caller waits.
        return {"ok": True, "stdout": "done"}

    before = len(os.listdir("/proc/self/fd")) if Path("/proc/self/fd").exists() else None
    with _unix_guest([handler] * count) as (path, requests):
        channel = RustHttpVsockChannel.from_uds(path)
        with ThreadPoolExecutor(max_workers=count) as pool:
            assert all(r.stdout == "done" for r in pool.map(channel.run, ["true"] * count))
    assert len(requests) == count
    if before is not None:
        assert len(os.listdir("/proc/self/fd")) == before


def test_exec_async_cancellation_keeps_guest_outcome(exec_route):
    from unittest.mock import MagicMock

    from celesto import Celesto
    from celesto.types import VMState

    submitted, release, completed = threading.Event(), threading.Event(), threading.Event()

    def handler(*_):
        submitted.set()
        assert release.wait(3)
        completed.set()  # Observable guest outcome survives waiter cancellation.
        return {"ok": True, "stdout": "completed"}

    with _unix_guest([handler]) as (path, requests):
        channel = RustHttpVsockChannel.from_uds(path)
        vm = Celesto.__new__(Celesto)
        vm._refresh_info = MagicMock()
        vm._info = MagicMock(status=VMState.RUNNING)
        vm.can_run_commands = MagicMock(return_value=True)
        vm._ensure_control_for_operation = MagicMock(return_value=channel)

        async def scenario():
            task = asyncio.create_task(vm.async_run("write sentinel"))
            assert await asyncio.to_thread(submitted.wait, 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()

        asyncio.run(scenario())  # to_thread worker finishes before executor shutdown.
    assert completed.is_set() and len(requests) == 1


def test_exec_selection_old_core_and_rollback(monkeypatch):
    from celesto_core import guest_exec

    monkeypatch.setattr(vsock_channel, "_NATIVE_EXEC_ENABLED", True)
    monkeypatch.setattr(guest_exec, "available", lambda: False)
    # A real Unix route must select Python before I/O when the core is older.
    with _unix_guest([lambda *_: {"ok": True}]) as (path, _):
        assert RustHttpVsockChannel.from_uds(path).run("true").exit_code == -1
    monkeypatch.setattr(guest_exec, "available", lambda: True)
    monkeypatch.setattr(vsock_channel, "_NATIVE_EXEC_ENABLED", False)
    with _unix_guest([lambda *_: {"ok": True}]) as (path, _):
        assert RustHttpVsockChannel.from_uds(path).run("true").exit_code == -1


@pytest.mark.parametrize("phase", ["handshake", "http"])
def test_native_exec_timeout_phases_and_cleanup(tmp_path, phase):
    from celesto_core import guest_exec

    assert guest_exec.available()
    # Test core with short durations without changing the public SDK timeout floor.
    with tempfile.TemporaryDirectory(prefix="phase-", dir="/tmp") as directory:
        path = str(Path(directory) / "sock")
        closed = queue.Queue()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(path)
            listener.listen(1)

            def serve():
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(2)
                    assert conn.recv(1024) == b"CONNECT 1024\n"
                    if phase == "http":
                        conn.sendall(b"OK 1024\n")
                        _read_http_request(conn)
                    closed.put(conn.recv(1))

            thread = threading.Thread(target=serve)
            thread.start()
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                guest_exec.request(path, 1024, b"{}", 0.15, 0.4, 1024)
            elapsed = time.monotonic() - started
            assert elapsed >= (0.15 if phase == "handshake" else 0.4)
            assert elapsed < 1.5
            assert closed.get(timeout=2) == b""
            thread.join(2)


def test_native_exec_missing_socket_preserves_errno():
    from celesto_core import guest_exec

    # macOS's pytest temporary directory can exceed sockaddr_un.sun_path.
    with (
        tempfile.TemporaryDirectory(prefix="missing-", dir="/tmp") as directory,
        pytest.raises(FileNotFoundError) as caught,
    ):
        guest_exec.request(str(Path(directory) / "sock"), 1024, b"{}", 1.0, 2.0, 1024)
    assert caught.value.errno == errno.ENOENT
    assert str(caught.value) == str(FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT)))


def test_exec_ignores_bytes_after_declared_body(exec_route):
    payload = b'{"ok": true}'
    response = f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
    with _unix_guest([response + payload + b"extra bytes"]) as (path, _):
        assert RustHttpVsockChannel.from_uds(path).run("true").exit_code == -1


@pytest.mark.parametrize(
    "response,exception,message",
    [
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: bad\r\n\r\n{}",
            CelestoError,
            "guest agent returned invalid Content-Length for POST /exec: 'bad'",
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n{}",
            CelestoError,
            "guest agent returned negative Content-Length for POST /exec",
        ),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nabc",
            http.client.IncompleteRead,
            "IncompleteRead(0 bytes read)",
        ),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n5\r\nabc",
            http.client.IncompleteRead,
            "IncompleteRead(2 bytes read)",
        ),
    ],
)
def test_exec_malformed_response_exact_errors(exec_route, response, exception, message):
    with _unix_guest([response]) as (path, _):
        with pytest.raises(exception) as caught:
            RustHttpVsockChannel.from_uds(path).run("true")
        assert str(caught.value) == message


@pytest.mark.parametrize("phase", ["total_write", "response_read"])
@pytest.mark.parametrize("receive_bytes", [1024, 16384])
def test_exec_large_submission_preserves_timeout_phases(exec_route, phase, receive_bytes):
    from celesto_core import guest_exec

    body = json.dumps({"command": "x" * (1024 * 1024)}).encode()
    observed = {}
    write_timeout = phase == "total_write"

    def slow_guest(conn, requests):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            assert chunk, "client closed before request headers"
            data += chunk
        headers, first = data.split(b"\r\n\r\n", 1)
        method, path, _ = headers.split(b"\r\n", 1)[0].decode().split()
        size = int(
            next(
                line.split(b":", 1)[1]
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
        )
        requests.append((method, path, b""))
        received = len(first)
        started = time.monotonic()
        upload_seconds = 0.65 if write_timeout else 0.3
        try:
            while received < size:
                chunk = conn.recv(min(receive_bytes, size - received))
                if not chunk:
                    break
                received += len(chunk)
                if write_timeout:
                    conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
                # Pace bytes, not recv calls: packet sizes differ across OSes.
                # gstack-timing-ok: controlled peer backpressure is the timeout condition.
                delay = started + upload_seconds * received / size - time.monotonic()
                if delay >= 0.01:
                    time.sleep(delay)
            if received == size:
                if not write_timeout:
                    # gstack-timing-ok: this is guest response latency, after its upload phase.
                    time.sleep(0.3)
                conn.sendall(
                    b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}'
                )
        finally:
            observed["received"] = received

    timeout = 0.2 if write_timeout else 0.5
    with _unix_guest([slow_guest], raw=True) as (path, requests):

        def submit():
            if exec_route:
                return guest_exec.request(path, 1024, body, 1.0, timeout, 1024)[1]
            return RustHttpVsockChannel.from_uds(path)._request_bytes(
                "POST",
                "/exec",
                body,
                content_type="application/json",
                timeout=timeout,
                max_bytes=1024,
            )[1]

        if write_timeout:
            with pytest.raises((TimeoutError, OperationTimeoutError)):
                submit()
        else:
            assert submit() == b'{"ok":true}'
    assert len(requests) == 1
    assert observed["received"] < len(body) if write_timeout else observed["received"] == len(body)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Unix backlog returns immediate EAGAIN")
def test_native_exec_preserves_backlog_error():
    from celesto_core import guest_exec

    with tempfile.TemporaryDirectory(prefix="backlog-", dir="/tmp") as directory:
        path = str(Path(directory) / "sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(path)
            listener.listen(0)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as blocker:
                blocker.connect(path)
                with pytest.raises(BlockingIOError) as caught:
                    guest_exec.request(path, 1024, b"{}", 0.2, 0.5, 1024)
                assert caught.value.errno == errno.EAGAIN


@pytest.mark.parametrize("header", ["Content-Length", "x-celesto-file-size"])
@pytest.mark.parametrize(
    "value",
    [
        "+11",
        "1_1",
        "00011",
        "-0",
        " +11 ",
        "\xa011\xa0",
        "++11",
        "1__1",
        "11_",
        "+_11",
        "-11",
        "bad",
    ],
)
def test_exec_size_headers_preserve_python_integer_rules(exec_route, header, value):
    payload = b'{"ok":true}'
    response = (
        f"HTTP/1.1 200 OK\r\n{header}: {value}\r\nConnection: close\r\n\r\n".encode("latin1")
        + payload
    )
    with _unix_guest([response]) as (path, _):
        channel = RustHttpVsockChannel.from_uds(path)
        if value in ("++11", "1__1", "11_", "+_11", "-11", "bad"):
            message = (
                f"guest agent returned negative {header} for POST /exec"
                if value == "-11"
                else f"guest agent returned invalid {header} for POST /exec: {value!r}"
            )
            with pytest.raises(CelestoError) as caught:
                channel.run("true")
            assert str(caught.value) == message
        elif header == "Content-Length" and value == "-0":
            with pytest.raises(json.JSONDecodeError):
                channel.run("true")
        else:
            assert channel.run("true").exit_code == -1


@pytest.mark.parametrize("header", ["Content-Length", "x-celesto-file-size"])
def test_exec_repeated_size_headers_preserve_combined_error(exec_route, header):
    response = f"HTTP/1.1 200 OK\r\n{header}: 11\r\n{header}: 11\r\n\r\n".encode() + b'{"ok":true}'
    with _unix_guest([response]) as (path, _), pytest.raises(CelestoError) as caught:
        RustHttpVsockChannel.from_uds(path).run("true")
    assert str(caught.value) == (f"guest agent returned invalid {header} for POST /exec: '11, 11'")


@pytest.mark.parametrize("digits_limit", [0, 640])
@pytest.mark.parametrize("header", ["Content-Length", "x-celesto-file-size"])
def test_exec_size_headers_preserve_integer_digit_limit(exec_route, header, digits_limit):
    value = "1" + "0" * 640
    response = f"HTTP/1.1 200 OK\r\n{header}: {value}\r\n\r\n".encode()
    original = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(digits_limit)
        with _unix_guest([response]) as (path, _), pytest.raises(CelestoError) as caught:
            RustHttpVsockChannel.from_uds(path).run("true")
        expected = (
            f"guest agent returned invalid {header} for POST /exec: {value!r}"
            if digits_limit
            else "guest agent response for POST /exec exceeded 8388608 bytes"
        )
        assert str(caught.value) == expected
    finally:
        sys.set_int_max_str_digits(original)


@pytest.mark.parametrize("fragment_size", [1, 7])
def test_exec_fragmented_truncated_chunk_keeps_only_complete_chunks(exec_route, fragment_size):
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"2\r\nok\r\n5\r\nabc"
    )

    def fragmented(conn, requests):
        requests.append(_read_http_request(conn))
        for start in range(0, len(response), fragment_size):
            conn.sendall(response[start : start + fragment_size])
            # gstack-timing-ok: exercise partial headers/chunks across socket reads.
            time.sleep(0.001)

    with (
        _unix_guest([fragmented], raw=True) as (path, _),
        pytest.raises(http.client.IncompleteRead) as caught,
    ):
        RustHttpVsockChannel.from_uds(path).run("true")
    assert caught.value.partial == b"ok"
    assert caught.value.expected is None
    assert str(caught.value) == "IncompleteRead(2 bytes read)"


@pytest.mark.parametrize(
    "fragment_size,line_size,count", [(1, 128, 3), (7, 128, 3), (8192, 65536, 98)]
)
def test_exec_fragmented_headers_after_interim_responses(
    exec_route, fragment_size, line_size, count
):
    payload = b'{"ok":true}'
    line = b"X: " + b"a" * (line_size - 5) + b"\r\n"
    response = (
        b"HTTP/1.1 100 Continue\r\nX: interim\r\n\r\n" * 3
        + b"HTTP/1.1 200 OK\r\n"
        + line * count
        + b"Content-Length: +00011\r\n\r\n"
        + payload
    )

    def fragmented(conn, requests):
        requests.append(_read_http_request(conn))
        for start in range(0, len(response), fragment_size):
            conn.sendall(response[start : start + fragment_size])
            if fragment_size < 8192:
                # gstack-timing-ok: split status lines, CRLF and interim boundaries.
                time.sleep(0.001)

    with _unix_guest([fragmented], raw=True) as (path, requests):
        assert RustHttpVsockChannel.from_uds(path).run("true").exit_code == -1
    assert len(requests) == 1


@pytest.mark.parametrize("ending", [b"", b"\r", b"\r\n"])
def test_exec_accepts_eof_after_zero_chunk(exec_route, ending):
    response = (
        b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nb\r\n{"ok":true}\r\n0' + ending
    )
    with _unix_guest([response]) as (path, _):
        assert RustHttpVsockChannel.from_uds(path).run("true").exit_code == -1


def test_exec_invalid_chunk_size_retains_complete_chunks(exec_route):
    response = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\nwrong\r\n"
    with _unix_guest([response]) as (path, _), pytest.raises(http.client.IncompleteRead) as caught:
        RustHttpVsockChannel.from_uds(path).run("true")
    assert caught.value.partial == b"hello"
    assert caught.value.expected is None


@pytest.mark.parametrize("length", ["", "bad", "11", "0"])
@pytest.mark.parametrize("ending", [b"", b"\r", b"\r\n"])
def test_exec_eof_during_headers_preserves_python_result(exec_route, length, ending):
    response = f"HTTP/1.1 200 OK\r\nContent-Length: {length}".encode() + ending
    with _unix_guest([response]) as (path, _):
        channel = RustHttpVsockChannel.from_uds(path)
        if length in ("", "bad"):
            with pytest.raises(CelestoError) as caught:
                channel.run("true")
            assert str(caught.value) == (
                f"guest agent returned invalid Content-Length for POST /exec: {length!r}"
            )
        elif length == "11":
            with pytest.raises(http.client.IncompleteRead) as caught:
                channel.run("true")
            assert caught.value.partial == b""
            assert caught.value.expected == 11
        else:
            with pytest.raises(json.JSONDecodeError):
                channel.run("true")


@pytest.mark.parametrize("kind", ["status line", "header line"])
@pytest.mark.parametrize("line_size", [65536, 65537])
def test_exec_preserves_unterminated_header_line_limits(exec_route, kind, line_size):
    prefix = b"HTTP/1.1 200 " if kind == "status line" else b"X-Test: "
    line = prefix + b"a" * (line_size - len(prefix))
    response = line if kind == "status line" else b"HTTP/1.1 200 OK\r\n" + line
    with _unix_guest([response]) as (path, _):
        if line_size > 65536:
            with pytest.raises(http.client.LineTooLong) as caught:
                RustHttpVsockChannel.from_uds(path).run("true")
            assert str(caught.value) == str(http.client.LineTooLong(kind))
        else:
            with pytest.raises(json.JSONDecodeError):
                RustHttpVsockChannel.from_uds(path).run("true")


@pytest.mark.parametrize("status,limit", [(200, 8 * 1024 * 1024), (500, 1024 * 1024)])
def test_exec_chunked_body_cap_precedes_invalid_trailers(exec_route, status, limit):
    from celesto.exceptions import GuestResponseTooLargeError

    response = (
        f"HTTP/1.1 {status} reply\r\nTransfer-Encoding: chunked\r\n\r\n{limit + 1:x}\r\n".encode()
        + b"x" * (limit + 1)
        + b"\r\n0\r\nX-Test: "
        + b"a" * 65536
        + b"\r\n\r\n"
    )
    with _unix_guest([response]) as (path, _), pytest.raises(GuestResponseTooLargeError) as caught:
        RustHttpVsockChannel.from_uds(path).run("true")
    assert caught.value.status_code == status
    assert caught.value.limit_bytes == limit


@pytest.mark.parametrize("kind", ["status line", "header line", "chunk size", "trailer line"])
@pytest.mark.parametrize("line_size", [65535, 65536, 65537])
def test_exec_preserves_http_line_limits(exec_route, kind, line_size):
    payload = b'{"ok":true}'
    if kind == "status line":
        prefix = b"HTTP/1.1 200 "
        response = prefix + b"a" * (line_size - len(prefix) - 2) + b"\r\n\r\n" + payload
    elif kind == "header line":
        prefix = b"X-Test: "
        response = (
            b"HTTP/1.1 200 OK\r\n"
            + prefix
            + b"a" * (line_size - len(prefix) - 2)
            + b"\r\n\r\n"
            + payload
        )
    else:
        head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        if kind == "chunk size":
            response = head + b"0" * (line_size - 3) + b"b\r\n" + payload + b"\r\n0\r\n\r\n"
        else:
            prefix = b"X-Test: "
            response = (
                head
                + b"b\r\n"
                + payload
                + b"\r\n0\r\n"
                + prefix
                + b"a" * (line_size - len(prefix) - 2)
                + b"\r\n\r\n"
            )
    with _unix_guest([response]) as (path, _):
        if line_size > 65536:
            with pytest.raises(http.client.LineTooLong) as caught:
                RustHttpVsockChannel.from_uds(path).run("true")
            assert str(caught.value) == str(http.client.LineTooLong(kind))
        else:
            assert RustHttpVsockChannel.from_uds(path).run("true").exit_code == -1


@pytest.mark.parametrize("padding", [0, 17])
def test_exec_padded_chunk_size_preserves_completed_partial(exec_route, padding):
    response = (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        + b"0" * padding
        + b"5\r\nhello\r\n5\r\nabc"
    )
    with _unix_guest([response]) as (path, _), pytest.raises(http.client.IncompleteRead) as caught:
        RustHttpVsockChannel.from_uds(path).run("true")
    assert caught.value.partial == b"hello"
    assert caught.value.expected is None


@pytest.mark.parametrize("kind", ["headers", "interim responses", "trailers"])
@pytest.mark.parametrize("overflow", [False, True])
def test_exec_preserves_http_count_limits(exec_route, kind, overflow):
    payload = b'{"ok":true}'
    if kind == "headers":
        count = 100 if overflow else 99
        response = b"HTTP/1.1 200 OK\r\n" + b"X: a\r\n" * count + b"\r\n" + payload
    elif kind == "interim responses":
        count = 100 if overflow else 99
        response = b"HTTP/1.1 100 Continue\r\n\r\n" * count + b"HTTP/1.1 200 OK\r\n\r\n" + payload
    else:
        count = 101 if overflow else 100
        response = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nb\r\n"
            + payload
            + b"\r\n0\r\n"
            + b"discarded\r\n" * count
            + b"\r\n"
        )
    expected_error = f"got more than 100 {kind}" if overflow else None
    if not exec_route:
        # Python delegates these bounds to its interpreter; older supported
        # patch releases have no interim/trailer count cap. Rust stays bounded.
        expected_error = None
        reference_socket = SimpleNamespace(makefile=lambda _mode: io.BytesIO(response))
        with http.client.HTTPResponse(reference_socket) as reference:
            try:
                reference.begin()
                reference.read()
            except http.client.HTTPException as error:
                expected_error = str(error)
    with _unix_guest([response]) as (path, _):
        if expected_error is not None:
            with pytest.raises(http.client.HTTPException) as caught:
                RustHttpVsockChannel.from_uds(path).run("true")
            assert str(caught.value) == expected_error
        else:
            assert RustHttpVsockChannel.from_uds(path).run("true").exit_code == -1
