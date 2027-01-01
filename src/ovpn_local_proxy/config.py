"""TOML configuration for ovpn-local-proxy (stdlib only, Python 3.11+)."""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class ConfigError(ValueError):
    pass


def expand_env(value: str, where: str) -> str:
    """Expand ${VAR} references; a missing variable is a hard error."""

    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in os.environ:
            raise ConfigError(f"{where}: environment variable {name} is not set")
        return os.environ[name]

    return ENV_RE.sub(repl, value)


@dataclass
class ProxyConfig:
    name: str
    ovpn: Path
    port: int = 1080
    listen: str = "127.0.0.1"
    username: str = ""
    password: str = ""
    proxy_username: str = ""
    proxy_password: str = ""
    dns: str = "1.1.1.1"
    probe_url: str = "https://api.ipify.org?format=json"
    connect_timeout: float = 30.0
    health_interval: float = 60.0  # seconds between exit-IP probes; 0 = off
    health_failures: int = 3  # consecutive failed probes before restart
    restart: bool = True
    allow_lan: bool = False
    allow_private: bool = False  # let the proxy reach private/VPN-side IPs

    @property
    def is_loopback(self) -> bool:
        return ipaddress.ip_address(self.listen).is_loopback

    def validate(self) -> None:
        if not NAME_RE.fullmatch(self.name):
            raise ConfigError(f"invalid proxy name {self.name!r}")
        if not 1 <= self.port <= 65535:
            raise ConfigError(f"[{self.name}] port must be 1-65535")
        try:
            ipaddress.ip_address(self.listen)
        except ValueError as exc:
            raise ConfigError(f"[{self.name}] listen must be an IP address") from exc
        if not self.ovpn.is_file():
            raise ConfigError(f"[{self.name}] ovpn file not found: {self.ovpn}")
        if bool(self.proxy_username) != bool(self.proxy_password):
            raise ConfigError(
                f"[{self.name}] proxy_username and proxy_password must be set together"
            )
        if not self.is_loopback:
            if not self.allow_lan:
                raise ConfigError(
                    f"[{self.name}] listen={self.listen} is not loopback; "
                    "set allow_lan = true if you really want other devices to use it"
                )
            if not self.proxy_username:
                raise ConfigError(
                    f"[{self.name}] a non-loopback listener requires "
                    "proxy_username/proxy_password"
                )
        if self.connect_timeout <= 0:
            raise ConfigError(f"[{self.name}] connect_timeout must be positive")
        if self.health_interval < 0 or self.health_failures < 1:
            raise ConfigError(f"[{self.name}] invalid health-check settings")


@dataclass
class AppConfig:
    proxies: list[ProxyConfig]
    sing_box_bin: str | None = None
    base_dir: Path = field(default_factory=Path.cwd)

    def validate(self) -> None:
        if not self.proxies:
            raise ConfigError("no [[proxy]] entries configured")
        names: set[str] = set()
        ports: set[tuple[str, int]] = set()
        for proxy in self.proxies:
            proxy.validate()
            if proxy.name in names:
                raise ConfigError(f"duplicate proxy name {proxy.name!r}")
            names.add(proxy.name)
            key = (proxy.listen, proxy.port)
            if key in ports:
                raise ConfigError(f"duplicate listen address {proxy.listen}:{proxy.port}")
            ports.add(key)


def _str(raw: dict, key: str, default: str, where: str) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{where}: {key} must be a string")
    return expand_env(value, f"{where}.{key}")


def load_config(path: str | Path) -> AppConfig:
    path = Path(path).expanduser()
    if not path.is_file():
        raise ConfigError(f"config file not found: {path} (run `ovpn-local-proxy init`)")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    base_dir = path.resolve().parent

    entries = raw.get("proxy")
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"{path}: add at least one [[proxy]] table")

    proxies: list[ProxyConfig] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ConfigError(f"proxy #{index + 1}: must be a table")
        name = _str(entry, "name", f"proxy{index + 1}", f"proxy #{index + 1}")
        where = f"[{name}]"
        ovpn_raw = _str(entry, "ovpn", "", where)
        if not ovpn_raw:
            raise ConfigError(f"{where} ovpn is required")
        ovpn = Path(ovpn_raw).expanduser()
        if not ovpn.is_absolute():
            ovpn = base_dir / ovpn
        try:
            proxy = ProxyConfig(
                name=name,
                ovpn=ovpn,
                port=int(entry.get("port", 1080)),
                listen=_str(entry, "listen", "127.0.0.1", where),
                username=_str(entry, "username", "", where),
                password=_str(entry, "password", "", where),
                proxy_username=_str(entry, "proxy_username", "", where),
                proxy_password=_str(entry, "proxy_password", "", where),
                dns=_str(entry, "dns", "1.1.1.1", where),
                probe_url=_str(
                    entry, "probe_url", "https://api.ipify.org?format=json", where
                ),
                connect_timeout=float(entry.get("connect_timeout", 30)),
                health_interval=float(entry.get("health_interval", 60)),
                health_failures=int(entry.get("health_failures", 3)),
                restart=bool(entry.get("restart", True)),
                allow_lan=bool(entry.get("allow_lan", False)),
                allow_private=bool(entry.get("allow_private", False)),
            )
        except (TypeError, ValueError) as exc:
            if isinstance(exc, ConfigError):
                raise
            raise ConfigError(f"{where} invalid numeric/boolean value: {exc}") from exc
        proxies.append(proxy)

    sing_box_bin = raw.get("sing_box_bin")
    if sing_box_bin is not None:
        if not isinstance(sing_box_bin, str):
            raise ConfigError("sing_box_bin must be a string")
        sing_box_bin = expand_env(sing_box_bin, "sing_box_bin")
        candidate = Path(sing_box_bin).expanduser()
        if not candidate.is_absolute() and (base_dir / candidate).exists():
            sing_box_bin = str(base_dir / candidate)

    config = AppConfig(proxies=proxies, sing_box_bin=sing_box_bin, base_dir=base_dir)
    config.validate()
    return config
