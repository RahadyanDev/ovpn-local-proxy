"""Exit-IP probe through the local SOCKS5 proxy (stdlib only)."""

from __future__ import annotations

import json
import socket
import ssl
from urllib.parse import urlparse


class ProbeError(RuntimeError):
    pass


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    chunks = b""
    while len(chunks) < count:
        chunk = sock.recv(count - len(chunks))
        if not chunk:
            raise ProbeError("connection closed during SOCKS5 handshake")
        chunks += chunk
    return chunks


def _socks5_connect(
    proxy_host: str,
    proxy_port: int,
    username: str,
    password: str,
    dest_host: str,
    dest_port: int,
    timeout: float,
) -> socket.socket:
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    sock.settimeout(timeout)
    try:
        methods = b"\x00\x02" if username else b"\x00"
        sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
        reply = _recv_exact(sock, 2)
        if reply[0] != 5 or reply[1] == 0xFF:
            raise ProbeError("SOCKS5 handshake rejected")
        if reply[1] == 2:
            user, passwd = username.encode(), password.encode()
            if len(user) > 255 or len(passwd) > 255:
                raise ProbeError("proxy username/password too long")
            sock.sendall(
                b"\x01" + bytes([len(user)]) + user + bytes([len(passwd)]) + passwd
            )
            auth = _recv_exact(sock, 2)
            if auth[1] != 0:
                raise ProbeError("SOCKS5 authentication failed")
        host_bytes = dest_host.encode()
        sock.sendall(
            b"\x05\x01\x00\x03"
            + bytes([len(host_bytes)])
            + host_bytes
            + dest_port.to_bytes(2, "big")
        )
        head = _recv_exact(sock, 4)
        if head[1] != 0:
            raise ProbeError(f"SOCKS5 connect failed (code {head[1]})")
        atyp = head[3]
        if atyp == 1:
            _recv_exact(sock, 4)
        elif atyp == 3:
            _recv_exact(sock, _recv_exact(sock, 1)[0])
        elif atyp == 4:
            _recv_exact(sock, 16)
        else:
            raise ProbeError(f"unknown SOCKS5 address type {atyp}")
        _recv_exact(sock, 2)  # bound port
        return sock
    except Exception:
        sock.close()
        raise


def probe_exit_ip(
    proxy_host: str,
    proxy_port: int,
    username: str,
    password: str,
    probe_url: str,
    timeout: float = 10.0,
) -> str:
    """Return the public IP seen through the proxy."""
    target = urlparse(probe_url)
    if target.scheme not in ("http", "https") or not target.hostname:
        raise ProbeError(f"invalid probe_url {probe_url!r}")
    dest_port = target.port or (443 if target.scheme == "https" else 80)
    # When the proxy listens on 0.0.0.0, probe it via loopback.
    connect_host = "127.0.0.1" if proxy_host in ("0.0.0.0", "::") else proxy_host
    sock = _socks5_connect(
        connect_host, proxy_port, username, password,
        target.hostname, dest_port, timeout,
    )
    try:
        if target.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(
                sock, server_hostname=target.hostname
            )
        path = target.path or "/"
        if target.query:
            path += "?" + target.query
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {target.hostname}\r\n"
            "User-Agent: ovpn-local-proxy/0.1\r\nConnection: close\r\n\r\n".encode()
        )
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        sock.close()
    body = (
        b"".join(chunks).partition(b"\r\n\r\n")[2].decode("utf-8", errors="replace").strip()
    )
    try:
        data = json.loads(body)
        ip = str(data.get("ip") or data.get("query") or "")
        if ip:
            return ip
    except (json.JSONDecodeError, AttributeError):
        pass
    if body and all(c in "0123456789." for c in body):
        return body
    raise ProbeError(f"exit probe returned unexpected body: {body[:120]!r}")
