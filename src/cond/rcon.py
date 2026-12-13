"""Minimal Source RCON client (stdlib only).

Conan Exiles speaks the Source RCON protocol (the wiki calls it
Minecraft-compatible; the packet format is Valve's). Only two operations are
needed: authenticate, and run a command. Passwords are never placed on a
command line: the CLI reads them from the environment.

No command is invented here. The documented commands used by the runtime are
``broadcast`` (chat message) and, when the server confirms support, ``shutdown``.
Unsupported commands surface as a server error string, which callers treat as
"not available" rather than assuming success.
"""

from __future__ import annotations

import socket
import struct
import time

from .errors import RconError

SERVERDATA_AUTH = 3
SERVERDATA_AUTH_RESPONSE = 2
SERVERDATA_EXECCOMMAND = 2
SERVERDATA_RESPONSE_VALUE = 0
MAX_PACKET = 65536
MAX_RESPONSE = 1024 * 1024


class _IdleReply(TimeoutError):
    pass


class RconClient:
    def __init__(self, host: str, port: int, password: str, *, timeout: float = 5.0) -> None:
        if not password:
            raise RconError("RCON password is empty")
        self.host = host
        self.port = port
        self.password = password
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._request_id = 0

    # ---- transport ------------------------------------------------------
    def connect(self, *, deadline: float | None = None) -> None:
        self.close()
        deadline = time.monotonic() + self.timeout if deadline is None else deadline
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=_remaining(deadline))
        except OSError as error:
            raise RconError(f"cannot connect to RCON {self.host}:{self.port}: {error}") from None
        try:
            self._authenticate(deadline)
        except OSError:
            self.close()
            raise RconError("RCON authentication transport failed or timed out") from None
        except RconError:
            self.close()
            raise

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _send(self, request_id: int, kind: int, body: str, deadline: float) -> None:
        assert self._sock is not None
        payload = struct.pack("<ii", request_id, kind) + body.encode("utf-8") + b"\x00\x00"
        if len(payload) > MAX_PACKET or "\x00" in body:
            raise RconError("invalid RCON request body")
        self._sock.settimeout(_remaining(deadline))
        self._sock.sendall(struct.pack("<i", len(payload)) + payload)

    def _read_packet(self, deadline: float, *, idle: float | None = None) -> tuple[int, int, str]:
        assert self._sock is not None
        header = _recv_exact(self._sock, 4, deadline, idle=idle)
        (size,) = struct.unpack("<i", header)
        if size < 10 or size > MAX_PACKET:
            raise RconError(f"invalid RCON packet size {size}")
        payload = _recv_exact(self._sock, size, deadline)
        if not payload.endswith(b"\x00\x00"):
            raise RconError("RCON response is missing its terminators")
        request_id, kind = struct.unpack_from("<ii", payload, 0)
        body = payload[8:].rstrip(b"\x00").decode("utf-8", errors="replace")
        return request_id, kind, body

    def _authenticate(self, deadline: float) -> None:
        request_id = self._next_id()
        self._send(request_id, SERVERDATA_AUTH, self.password, deadline)
        while time.monotonic() < deadline:
            try:
                response_id, kind, body = self._read_packet(deadline)
            except TimeoutError:
                break
            if response_id == -1:
                raise RconError("RCON authentication failed")
            # Conan answers with id 0 and the body "Authenticated."; other
            # implementations echo the request id. Accept either, instead of
            # blocking until the timeout on a server that did authenticate.
            if kind == SERVERDATA_AUTH_RESPONSE and (
                response_id == request_id or (response_id == 0 and body.strip().casefold() == "authenticated.")
            ):
                return
        raise RconError("RCON authentication timed out")

    def execute(self, command: str, *, deadline: float | None = None) -> str:
        if self._sock is None:
            raise RconError("RCON client is not connected")
        deadline = time.monotonic() + self.timeout if deadline is None else deadline
        request_id = self._next_id()
        chunks: list[str] = []
        size = 0
        try:
            self._send(request_id, SERVERDATA_EXECCOMMAND, command, deadline)
            while time.monotonic() < deadline:
                response_id, kind, body = self._read_packet(deadline, idle=1.0 if chunks else None)
                if kind not in (SERVERDATA_RESPONSE_VALUE, SERVERDATA_AUTH_RESPONSE):
                    continue
                size += len(body.encode("utf-8"))
                if size > MAX_RESPONSE:
                    raise RconError("RCON response exceeds size limit")
                chunks.append(body)
                # Conan can reply with the preceding auth ID and type 2.
                if response_id == request_id or len(body) < 4000:
                    return "".join(chunks)
        except _IdleReply:
            return "".join(chunks)
        except TimeoutError:
            self.close()
            raise RconError("RCON command timed out before a complete reply") from None
        except OSError:
            self.close()
            raise RconError("RCON command transport failed") from None
        except RconError:
            self.close()
            raise
        self.close()
        raise RconError("no complete response to RCON command")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def __enter__(self) -> RconClient:
        self.connect()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _recv_exact(sock: socket.socket, size: int, deadline: float, *, idle: float | None = None) -> bytes:
    buffer = bytearray()
    while len(buffer) < size:
        remaining = _remaining(deadline)
        wait = min(idle, remaining) if idle is not None and not buffer else remaining
        sock.settimeout(wait)
        try:
            chunk = sock.recv(size - len(buffer))
        except TimeoutError:
            if idle is not None and not buffer and wait == idle:
                raise _IdleReply from None
            raise
        if not chunk:
            raise RconError("RCON connection closed by server")
        buffer.extend(chunk)
    return bytes(buffer)


def broadcast(host: str, port: int, password: str, message: str, *, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    client = RconClient(host, port, password, timeout=timeout)
    client.connect(deadline=deadline)
    try:
        return client.execute(f"broadcast {message}", deadline=deadline)
    finally:
        client.close()
