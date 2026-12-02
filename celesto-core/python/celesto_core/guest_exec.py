"""Bounded synchronous guest execution over Firecracker's Unix bridge."""

from __future__ import annotations

import http.client
import os
import sys

from . import _ffi
from .errors import CelestoCoreError, CoreUnavailableError


class ResponseTooLargeError(CelestoCoreError):
    """A response exceeded the bounded wire-body limit."""

    def __init__(self, status: int, limit: int) -> None:
        super().__init__(f"guest response exceeded {limit} bytes")
        self.status = status
        self.limit = limit


class ProtocolError(CelestoCoreError):
    """The bridge handshake or a declared response size was invalid."""


def available() -> bool:
    """Return whether the installed extension supports this connector."""
    probe = getattr(_ffi, "has_native_guest_exec", None)
    return bool(probe and probe())


def request(
    socket_path: str,
    port: int,
    body: bytes,
    connect_timeout: float,
    request_timeout: float,
    max_bytes: int,
) -> tuple[int, bytes]:
    """Submit exactly once, bound the response, and close before returning.

    Blocking I/O releases the GIL. Each request owns its executor and connection.
    Cancelling a Python waiter does not cancel the submitted guest command.
    """
    if not available():
        raise CoreUnavailableError("Native guest execution is unavailable in this core wheel.")
    try:
        status, data = _ffi.guest_exec_request(
            socket_path,
            port,
            body,
            connect_timeout,
            request_timeout,
            (max_bytes, sys.get_int_max_str_digits()),
        )
        return int(status), bytes(data)
    except _ffi.GuestExecError as exc:
        kind, *details = exc.args
        if kind == "os":
            raise OSError(details[0], os.strerror(details[0])) from exc
        if kind == "size":
            raise ResponseTooLargeError(*details) from exc
        if kind == "handshake":
            raise ProtocolError(f"vsock CONNECT handshake failed: {details[0]!r}") from exc
        if kind == "header":
            name, value = details
            try:
                size = int(value.strip())
            except ValueError:
                raise ProtocolError(
                    f"guest agent returned invalid {name} for POST /exec: {value!r}"
                ) from exc
            if size < 0:
                raise ProtocolError(f"guest agent returned negative {name} for POST /exec") from exc
            raise ProtocolError(
                f"guest agent returned invalid {name} for POST /exec: {value!r}"
            ) from exc
        if kind == "incomplete":
            raise http.client.IncompleteRead(*details) from exc
        if kind == "line":
            raise http.client.LineTooLong(details[0]) from exc
        if kind == "disconnected":
            raise http.client.RemoteDisconnected(
                "Remote end closed connection without response"
            ) from exc
        raise http.client.HTTPException(details[0]) from exc


__all__ = ["ProtocolError", "ResponseTooLargeError", "available", "request"]
