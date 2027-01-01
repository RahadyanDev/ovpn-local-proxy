"""Strict allowlist parser for OpenVPN client configs.

An ``.ovpn`` file is untrusted input and should never be able to run
code or change system routing here: nothing is
executed, no TUN device is created, and only validated fields are
forwarded into a sing-box ``openvpn-client`` endpoint. Scripts, plugins,
management, routes, redirect-gateway, compression and unknown directives
are rejected outright.
"""

from __future__ import annotations

import base64
import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path

MAX_CONFIG_BYTES = 256 * 1024
MAX_REMOTES = 4
MAX_PEM_BYTES = 64 * 1024

ALLOWED_CIPHERS = {
    "AES-256-GCM", "AES-128-GCM", "AES-192-GCM", "CHACHA20-POLY1305",
    "AES-256-CBC", "AES-192-CBC", "AES-128-CBC",
}
ALLOWED_AUTH = {"SHA1", "SHA224", "SHA256", "SHA384", "SHA512"}
INLINE_BLOCKS = {"ca", "cert", "key", "tls-auth", "tls-crypt", "tls-crypt-v2"}
IGNORED = {
    "client", "tls-client", "nobind", "persist-key", "persist-tun", "float",
    "fast-io", "auth-nocache", "remote-random", "explicit-exit-notify",
    "mute-replay-warnings", "dev", "dev-type", "resolv-retry", "auth-retry",
    "ignore-unknown-option", "block-outside-dns", "setenv",
    "pull", "push-peer-info", "block-ipv6", "register-dns",
    "route-method", "windows-driver", "dhcp-option", "socket-flags",
    "mtu-disc", "allow-pull-fqdn", "remote-random-hostname",
}
IGNORED_NUMERIC = {
    "verb", "mute", "ping", "ping-restart", "ping-exit", "keepalive",
    "reneg-sec", "hand-window", "tran-window", "tls-timeout",
    "connect-timeout", "connect-retry", "connect-retry-max",
    "server-poll-timeout", "inactive", "sndbuf", "rcvbuf", "txqueuelen",
    "shaper", "keysize", "replay-window", "max-routes",
    "link-mtu", "route-delay", "mtu-test",
}
# File-reference directives we resolve ourselves (relative to the .ovpn).
FILE_BLOCKS = {"ca": "ca", "cert": "cert", "key": "key",
               "tls-auth": "tls-auth", "tls-crypt": "tls-crypt",
               "tls-crypt-v2": "tls-crypt-v2"}


class OvpnError(ValueError):
    pass


@dataclass
class Remote:
    host: str
    port: int
    proto: str  # "udp" | "tcp"


@dataclass
class ParsedOvpn:
    remotes: list[Remote]
    ca_pem: list[str]
    cert_pem: list[str] | None = None
    key_pem: list[str] | None = None
    tls_auth: list[str] | None = None
    tls_crypt: list[str] | None = None
    tls_crypt_v2: list[str] | None = None
    key_direction: str | None = None  # "server" | "client"
    data_ciphers: list[str] = field(default_factory=list)
    data_ciphers_fallback: str | None = None
    auth: str | None = None
    verify_x509_name: tuple[str, str] | None = None  # (name, subject|name|name-prefix)
    remote_cert_tls: str | None = None
    ns_cert_type: str | None = None
    tls_version_min: str | None = None
    tls_cipher: str | None = None
    fragment: int | None = None
    mss_fix: int | None = None
    tun_mtu: int | None = None
    needs_auth_user_pass: bool = False


def _tokenize(line: str) -> list[str]:
    out, cur, in_quotes = [], "", False
    for ch in line:
        if ch == '"':
            in_quotes = not in_quotes
        elif ch in "#;" and not in_quotes and not cur:
            break
        elif ch.isspace() and not in_quotes:
            if cur:
                out.append(cur)
                cur = ""
        else:
            cur += ch
    if cur:
        out.append(cur)
    return out


def _validate_host(host: str) -> str:
    host = host.strip().strip("[]")
    if not host or len(host) > 253:
        raise OvpnError("invalid remote host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_unspecified or ip.is_multicast or ip.is_reserved):
            raise OvpnError("remote points at a private/local address")
        return str(ip)
    lower = host.lower()
    if lower == "localhost" or lower.endswith((".localhost", ".local", ".internal")):
        raise OvpnError("remote points at a local address")
    labels = lower.split(".")
    if len(labels) < 2 or any(
        not label or len(label) > 63
        or not re.fullmatch(r"[a-z0-9-]+", label)
        or label.startswith("-") or label.endswith("-")
        for label in labels
    ):
        raise OvpnError("invalid remote hostname")
    return lower


def _parse_proto(raw: str) -> str:
    proto = raw.lower()
    if proto in ("udp", "udp4", "udp6"):
        return "udp"
    if proto in ("tcp", "tcp-client", "tcp4-client", "tcp6-client", "tcp4", "tcp6"):
        return "tcp"
    raise OvpnError(f"unsupported proto {raw!r}")


def _validate_cipher(raw: str) -> str:
    cipher = raw.strip().lstrip("?").upper()
    if cipher not in ALLOWED_CIPHERS:
        raise OvpnError(f"unsupported or weak cipher {raw!r}")
    return cipher


def _validate_pem(lines: list[str], kinds: tuple[str, ...], required: bool) -> list[str] | None:
    """Validate PEM block(s) of the given kind(s); return normalized lines."""
    if not lines:
        if required:
            raise OvpnError(f"missing {'/'.join(kinds)} material")
        return None
    out: list[str] = []
    inside: str | None = None
    body = ""
    blocks = 0
    total = 0
    for raw in lines:
        line = raw.strip()
        total += len(line)
        if total > MAX_PEM_BYTES:
            raise OvpnError("PEM material too large")
        begin = next((k for k in kinds if line == f"-----BEGIN {k}-----"), None)
        end = next((k for k in kinds if line == f"-----END {k}-----"), None)
        if begin:
            if inside:
                raise OvpnError("nested PEM block")
            inside, blocks = begin, blocks + 1
            out.append(line)
        elif end:
            if inside != end:
                raise OvpnError("incomplete PEM block")
            inside = None
            out.append(line)
        elif inside:
            if not line:
                continue
            if ":" in line and blocks and not body:
                continue  # legacy PEM header, e.g. Proc-Type
            if not re.fullmatch(r"[A-Za-z0-9+/=]+", line):
                raise OvpnError("invalid PEM content")
            body += line
            out.append(line)
        elif line:
            # OpenVPN static key files carry a comment header before BEGIN.
            if kinds == ("OpenVPN Static key V1",) and line.startswith("#"):
                continue
            raise OvpnError("unexpected content outside PEM block")
    if inside or blocks == 0:
        raise OvpnError("incomplete PEM block")
    try:
        decoded = base64.b64decode(body, validate=True)
    except Exception as exc:
        raise OvpnError("PEM body is not valid base64") from exc
    if len(decoded) < 32:
        raise OvpnError("PEM material suspiciously small (empty CA?)")
    return out


def parse_ovpn(text: str, base_dir: str | Path | None = None) -> ParsedOvpn:
    if len(text.encode()) > MAX_CONFIG_BYTES:
        raise OvpnError("config too large")
    blocks: dict[str, list[str]] = {}
    remotes: list[Remote] = []
    default_proto = "udp"
    parsed = ParsedOvpn(remotes=remotes, ca_pem=[])
    current_block: str | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if current_block:
            if line == f"</{current_block}>":
                current_block = None
            else:
                blocks.setdefault(current_block, []).append(raw_line)
            continue
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("<") and line.endswith(">") and not line.startswith("</"):
            name = line[1:-1].strip().lower()
            if name not in INLINE_BLOCKS:
                raise OvpnError(f"unsupported inline block <{name}>")
            current_block = name
            blocks.setdefault(name, [])
            continue
        tokens = _tokenize(line)
        if not tokens:
            continue
        directive, args = tokens[0].lower(), tokens[1:]

        if directive in IGNORED:
            continue
        if directive in IGNORED_NUMERIC:
            continue
        if directive == "proto" and args:
            default_proto = _parse_proto(args[0])
        elif directive == "remote" and args:
            if len(remotes) >= MAX_REMOTES:
                raise OvpnError("too many remotes")
            host = _validate_host(args[0])
            port = 1194
            proto = default_proto
            for extra in args[1:]:
                if extra.isdigit():
                    port = int(extra)
                    if not 1 <= port <= 65535:
                        raise OvpnError("invalid remote port")
                else:
                    proto = _parse_proto(extra)
            remotes.append(Remote(host, port, proto))
        elif directive in FILE_BLOCKS and args:
            if base_dir is None:
                raise OvpnError(
                    f"{directive} references an external file; inline it or load from a file path"
                )
            ref = (Path(base_dir) / args[0]).resolve()
            if Path(base_dir).resolve() not in ref.parents and ref.parent != Path(base_dir).resolve():
                raise OvpnError(f"{directive} file escapes the config directory")
            if not ref.is_file() or ref.stat().st_size > MAX_PEM_BYTES:
                raise OvpnError(f"{directive} file not found or too large: {args[0]}")
            blocks[FILE_BLOCKS[directive]] = ref.read_text(errors="strict").splitlines()
            if directive == "tls-auth" and len(args) > 1 and args[1] in ("0", "1"):
                parsed.key_direction = "server" if args[1] == "0" else "client"
        elif directive == "key-direction" and args:
            if args[0] not in ("0", "1"):
                raise OvpnError("invalid key-direction")
            parsed.key_direction = "server" if args[0] == "0" else "client"
        elif directive == "cipher" and args:
            parsed.data_ciphers_fallback = _validate_cipher(args[0])
            if parsed.data_ciphers_fallback not in parsed.data_ciphers:
                parsed.data_ciphers.append(parsed.data_ciphers_fallback)
        elif directive == "data-ciphers" and args:
            parsed.data_ciphers = [_validate_cipher(c) for c in args[0].split(":") if c]
        elif directive == "data-ciphers-fallback" and args:
            parsed.data_ciphers_fallback = _validate_cipher(args[0])
        elif directive == "auth" and args:
            if args[0].upper() not in ALLOWED_AUTH:
                raise OvpnError(f"unsupported auth {args[0]!r}")
            parsed.auth = args[0].upper()
        elif directive == "auth-user-pass":
            parsed.needs_auth_user_pass = True
        elif directive == "verify-x509-name" and args:
            kind = "subject"
            if len(args) > 1:
                kind = {"subject": "subject", "name": "name",
                        "name-prefix": "name-prefix"}.get(args[1].lower(), "")
                if not kind:
                    raise OvpnError("unsupported verify-x509-name type")
            parsed.verify_x509_name = (args[0], kind)
        elif directive == "remote-cert-tls" and args:
            if args[0].lower() not in ("server", "client"):
                raise OvpnError("invalid remote-cert-tls")
            parsed.remote_cert_tls = args[0].lower()
        elif directive == "ns-cert-type" and args:
            parsed.ns_cert_type = args[0].lower()
        elif directive == "tls-version-min" and args:
            if not re.fullmatch(r"1\.[0-3]", args[0]):
                raise OvpnError("invalid tls-version-min")
            parsed.tls_version_min = args[0]
        elif directive in ("fragment", "mssfix", "tun-mtu") and args and args[0].isdigit():
            value = int(args[0])
            if not 0 < value <= 65535:
                raise OvpnError(f"invalid {directive}")
            setattr(parsed, {"fragment": "fragment", "mssfix": "mss_fix",
                             "tun-mtu": "tun_mtu"}[directive], value)
        elif directive == "tls-cipher" and args:
            parsed.tls_cipher = args[0]
        elif directive == "tls-ciphersuites":
            pass  # TLS 1.3 suites are not configurable in sing-box; server negotiates
        else:
            raise OvpnError(f"unsupported directive {directive!r} (rejected for safety)")

    if current_block:
        raise OvpnError(f"unterminated <{current_block}> block")
    if not remotes:
        raise OvpnError("no remote directive")
    parsed.ca_pem = _validate_pem(blocks.get("ca", []), ("CERTIFICATE",), required=True) or []
    parsed.cert_pem = _validate_pem(blocks.get("cert", []), ("CERTIFICATE",), required=False)
    parsed.key_pem = _validate_pem(
        blocks.get("key", []),
        ("PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY", "ENCRYPTED PRIVATE KEY"),
        required=False,
    )
    if bool(parsed.cert_pem) != bool(parsed.key_pem):
        raise OvpnError("client cert and key must both be present or both absent")
    static = ("OpenVPN Static key V1",)
    parsed.tls_auth = _validate_pem(blocks.get("tls-auth", []), static, required=False)
    parsed.tls_crypt = _validate_pem(blocks.get("tls-crypt", []), static, required=False)
    parsed.tls_crypt_v2 = _validate_pem(blocks.get("tls-crypt-v2", []), static, required=False)
    return parsed


def load_ovpn(path: str | Path) -> ParsedOvpn:
    path = Path(path)
    if not path.is_file():
        raise OvpnError(f"ovpn file not found: {path}")
    return parse_ovpn(path.read_text(errors="strict"), base_dir=path.parent)
