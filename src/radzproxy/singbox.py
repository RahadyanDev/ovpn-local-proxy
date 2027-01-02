"""sing-box userspace tunnel: OpenVPN endpoint in, local proxy out.

No TUN device, no admin rights, no system routing changes. sing-box
holds the OpenVPN tunnel (``system: false``) and exposes a mixed
(SOCKS5+HTTP) inbound on the configured local port. Only applications
pointed at that proxy use the tunnel; everything else on the machine
keeps using the regular connection and the real ISP address. DNS for
proxied traffic resolves through the tunnel, and the route table has
no direct fallback: if the tunnel is down, proxied traffic fails
instead of leaking onto the real connection (fail-closed).

Requires sing-box >= 1.14 (openvpn-client endpoint) built with the
``with_openvpn`` and ``with_gvisor`` tags; the official release
binaries include both.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .config import ProxyConfig
from .ovpn import ParsedOvpn, Remote

MIN_VERSION = (1, 14, 0)


class SingBoxError(RuntimeError):
    pass


def find_sing_box(
    explicit: str | None = None, base_dir: str | Path | None = None
) -> Path:
    candidates: list[str | Path] = []
    if explicit:
        candidates.append(explicit)
    if os.environ.get("SING_BOX_BIN"):
        candidates.append(os.environ["SING_BOX_BIN"])
    roots: list[Path] = []
    if base_dir:
        roots.append(Path(base_dir))
    roots.append(Path.cwd())
    for root in roots:
        candidates += [
            root / "bin" / "sing-box.exe",
            root / "bin" / "sing-box",
            root / "sing-box.exe",
            root / "sing-box",
        ]
    for name in ("sing-box", "sing-box.exe"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file() and (os.access(path, os.X_OK) or path.suffix == ".exe"):
            return path
    raise SingBoxError(
        "sing-box binary not found. Download sing-box >= 1.14 from "
        "https://github.com/SagerNet/sing-box/releases and put sing-box.exe "
        "in ./bin/ next to your config, on PATH, or set sing_box_bin / "
        "SING_BOX_BIN."
    )


def sing_box_version(binary: str | Path) -> tuple[int, int, int] | None:
    try:
        out = subprocess.run(
            [str(binary), "version"], capture_output=True, text=True, timeout=10
        ).stdout
    except OSError:
        return None
    match = re.search(r"sing-box version (\d+)\.(\d+)\.(\d+)", out)
    if not match:
        return None
    return tuple(int(g) for g in match.groups())  # type: ignore[return-value]


def check_sing_box(binary: str | Path) -> tuple[int, int, int]:
    version = sing_box_version(binary)
    if version is None:
        raise SingBoxError(f"could not read sing-box version from {binary}")
    if version < MIN_VERSION:
        raise SingBoxError(
            f"sing-box {'.'.join(map(str, version))} is too old; "
            f"the openvpn-client endpoint needs >= {'.'.join(map(str, MIN_VERSION))}"
        )
    return version


def openvpn_endpoint(
    parsed: ParsedOvpn, remote: Remote, username: str, password: str
) -> dict[str, Any]:
    tls: dict[str, Any] = {"certificate": parsed.ca_pem}
    if parsed.cert_pem and parsed.key_pem:
        tls["client_certificate"] = parsed.cert_pem
        tls["client_key"] = parsed.key_pem
    if parsed.verify_x509_name:
        tls["server_name"], tls["server_name_type"] = parsed.verify_x509_name
    if parsed.remote_cert_tls:
        tls["remote_certificate_tls"] = parsed.remote_cert_tls
    if parsed.ns_cert_type:
        tls["ns_certificate_type"] = parsed.ns_cert_type
    if parsed.tls_version_min:
        tls["version_min"] = parsed.tls_version_min
    if parsed.tls_cipher:
        tls["cipher"] = parsed.tls_cipher
    for kind, key in (
        ("tls_auth", parsed.tls_auth),
        ("tls_crypt", parsed.tls_crypt),
        ("tls_crypt_v2", parsed.tls_crypt_v2),
    ):
        if key:
            wrap: dict[str, Any] = {"type": kind, "key": key}
            if kind == "tls_auth" and parsed.key_direction:
                wrap["direction"] = parsed.key_direction
            tls["control_wrap"] = wrap
    endpoint: dict[str, Any] = {
        "type": "openvpn-client",
        "tag": "vpn",
        "system": False,
        "mode": "tls",
        # The endpoint's own server hostname must resolve *outside* the
        # tunnel: resolving it through tunnel DNS is a circular
        # dependency (the tunnel cannot come up until its server name
        # resolves). Proxied DNS still goes through the tunnel.
        "domain_resolver": "dns-local",
        "servers": [
            {"server": remote.host, "server_port": remote.port, "network": remote.proto}
        ],
        "tls": tls,
        "username": username,
        "password": password,
    }
    if parsed.data_ciphers:
        endpoint["data_ciphers"] = parsed.data_ciphers
    if parsed.data_ciphers_fallback:
        endpoint["data_ciphers_fallback"] = parsed.data_ciphers_fallback
    if parsed.auth:
        endpoint["auth"] = parsed.auth
    if parsed.fragment:
        endpoint["fragment"] = parsed.fragment
    if parsed.mss_fix:
        endpoint["mss_fix"] = parsed.mss_fix
    if parsed.tun_mtu:
        endpoint["mtu"] = parsed.tun_mtu
    return endpoint


_PRIVATE_CIDRS = [
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "::1/128", "fc00::/7", "fe80::/10",
]


def build_config(proxy: ProxyConfig, endpoint: dict[str, Any]) -> dict[str, Any]:
    inbound: dict[str, Any] = {
        "type": "mixed",
        "tag": "in",
        "listen": proxy.listen,
        "listen_port": proxy.port,
    }
    if proxy.proxy_username:
        inbound["users"] = [
            {"username": proxy.proxy_username, "password": proxy.proxy_password}
        ]
    rules: list[dict[str, Any]] = [
        {"domain": ["localhost"], "action": "reject"},
        {"domain_suffix": [".localhost", ".local", ".internal"], "action": "reject"},
        {"action": "resolve", "strategy": "ipv4_only"},
    ]
    if not proxy.allow_private:
        # The proxy is for reaching the internet through the VPN exit,
        # not for reaching the LAN or the VPN-side private network.
        rules.append({"ip_cidr": _PRIVATE_CIDRS, "action": "reject"})
    rules.append({"ip_version": 6, "action": "reject"})
    return {
        "log": {"level": "info", "timestamp": False},
        "dns": {
            "servers": [
                {"type": "local", "tag": "dns-local"},
                {"type": "tcp", "tag": "dns", "server": proxy.dns, "detour": "vpn"},
            ],
            "final": "dns",
            "strategy": "ipv4_only",
        },
        "endpoints": [endpoint],
        "inbounds": [inbound],
        "route": {
            "rules": rules,
            "final": "vpn",
            "default_domain_resolver": "dns",
        },
    }
