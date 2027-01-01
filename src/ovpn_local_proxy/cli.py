"""Command line interface for ovpn-local-proxy."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import __version__
from .config import AppConfig, ConfigError, ProxyConfig, load_config
from .ovpn import OvpnError, load_ovpn
from .singbox import (
    SingBoxError,
    build_config,
    check_sing_box,
    find_sing_box,
    openvpn_endpoint,
)
from .supervisor import run_proxies

EXAMPLE_CONFIG = """\
# ovpn-local-proxy configuration.
# Each [[proxy]] is one local HTTP+SOCKS5 proxy port backed by one
# OpenVPN profile. Applications pointed at the port use the VPN exit;
# everything else on this machine keeps the regular connection.

# Optional: path to the sing-box binary (default: ./bin/sing-box.exe,
# ./bin/sing-box, then PATH; or the SING_BOX_BIN environment variable).
# sing_box_bin = "bin/sing-box.exe"

[[proxy]]
name = "jp"
listen = "127.0.0.1"
port = 1080
ovpn = "vpn/jp.ovpn"
# Credentials for auth-user-pass profiles. Prefer environment variables
# over writing secrets here: username = "${OVPN_USER}"
username = ""
password = ""
dns = "1.1.1.1"

# A second profile is just another port:
# [[proxy]]
# name = "kr"
# listen = "127.0.0.1"
# port = 1081
# ovpn = "vpn/kr.ovpn"
# username = "${OVPN_USER}"
# password = "${OVPN_PASS}"
"""


def _env_value(name: str | None, flag: str) -> str:
    if not name:
        return ""
    if name not in os.environ:
        raise ConfigError(f"{flag}: environment variable {name} is not set")
    return os.environ[name]


def _quick_config(args: argparse.Namespace) -> AppConfig:
    proxy = ProxyConfig(
        name=args.name,
        ovpn=Path(args.ovpn).expanduser(),
        port=args.port,
        listen=args.listen,
        username=args.username or _env_value(args.username_env, "--username-env"),
        password=_env_value(args.password_env, "--password-env"),
        proxy_username=args.proxy_username or "",
        proxy_password=_env_value(args.proxy_password_env, "--proxy-password-env"),
        dns=args.dns,
        connect_timeout=args.connect_timeout,
        health_interval=args.health_interval,
        restart=not args.no_restart,
        allow_lan=args.allow_lan,
        allow_private=args.allow_private,
    )
    config = AppConfig(
        proxies=[proxy], sing_box_bin=args.sing_box, base_dir=Path.cwd()
    )
    config.validate()
    return config


def _load(args: argparse.Namespace) -> AppConfig:
    if getattr(args, "ovpn", None):
        return _quick_config(args)
    config = load_config(args.config)
    if getattr(args, "sing_box", None):
        config.sing_box_bin = args.sing_box
    names = getattr(args, "names", None)
    if names:
        selected = [p for p in config.proxies if p.name in names]
        missing = set(names) - {p.name for p in selected}
        if missing:
            raise ConfigError(f"unknown proxy name(s): {', '.join(sorted(missing))}")
        config.proxies = selected
    return config


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.config)
    if target.exists() and not args.force:
        print(f"{target} already exists (use --force to overwrite)")
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    (target.parent / "vpn").mkdir(exist_ok=True)
    (target.parent / "bin").mkdir(exist_ok=True)
    print(f"wrote {target}")
    print("next steps:")
    print("  1. put sing-box >= 1.14 in bin/ (sing-box.exe on Windows)")
    print("     https://github.com/SagerNet/sing-box/releases")
    print("  2. put your .ovpn file in vpn/ and edit the config")
    print("  3. ovpn-local-proxy check")
    print("  4. ovpn-local-proxy run")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    config = _load(args)
    for proxy in config.proxies:
        print(
            f"{proxy.name}: http://{proxy.listen}:{proxy.port} "
            f"socks5h://{proxy.listen}:{proxy.port}  ovpn={proxy.ovpn}"
        )
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    config = _load(args)
    print(f"config: {len(config.proxies)} proxy(ies)")
    for proxy in config.proxies:
        parsed = load_ovpn(proxy.ovpn)
        remotes = ", ".join(f"{r.host}:{r.port}/{r.proto}" for r in parsed.remotes)
        auth = "auth-user-pass" if parsed.needs_auth_user_pass else "certificate"
        print(f"  [{proxy.name}] {proxy.listen}:{proxy.port} remotes={remotes} ({auth})")
    binary = find_sing_box(config.sing_box_bin, base_dir=config.base_dir)
    version = check_sing_box(binary)
    print(f"sing-box: {binary} (version {'.'.join(map(str, version))})")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    config = _load(args)
    binary = find_sing_box(config.sing_box_bin, base_dir=config.base_dir)
    check_sing_box(binary)
    for proxy in config.proxies:
        parsed = load_ovpn(proxy.ovpn)
        if parsed.needs_auth_user_pass and not proxy.username:
            raise ConfigError(
                f"[{proxy.name}] this .ovpn needs auth-user-pass; "
                "set username/password"
            )
        endpoint = openvpn_endpoint(
            parsed, parsed.remotes[0], proxy.username, proxy.password
        )
        generated = build_config(proxy, endpoint)
        with tempfile.TemporaryDirectory(prefix="ovpn-local-proxy-check-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(generated), encoding="utf-8")
            result = subprocess.run(
                [str(binary), "check", "-c", str(path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise SingBoxError(f"[{proxy.name}] sing-box check failed: {detail}")
        print(f"[{proxy.name}] ok: {proxy.listen}:{proxy.port} <- {proxy.ovpn}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    config = _load(args)
    binary = find_sing_box(config.sing_box_bin, base_dir=config.base_dir)
    version = check_sing_box(binary)
    print(
        f"ovpn-local-proxy {__version__} | sing-box {'.'.join(map(str, version))} "
        f"| {len(config.proxies)} proxy(ies), Ctrl+C to stop",
        flush=True,
    )
    return run_proxies(config, binary)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ovpn-local-proxy",
        description=(
            "Local HTTP+SOCKS5 proxy ports backed by OpenVPN profiles "
            "through a sing-box userspace tunnel. No TUN, no admin, "
            "the machine itself keeps its regular connection."
        ),
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_config(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--config", default="config.toml", help="config file (default: config.toml)"
        )
        p.add_argument("--sing-box", help="path to the sing-box binary")

    p_init = sub.add_parser("init", help="write an example config.toml")
    p_init.add_argument("--config", default="config.toml")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=cmd_init)

    def add_quick(p: argparse.ArgumentParser) -> None:
        """Quick mode: a single .ovpn file instead of config.toml."""
        p.add_argument("--ovpn", help="quick mode: use a single .ovpn file")
        p.add_argument("--port", type=int, default=1080, help="quick mode port")
        p.add_argument("--listen", default="127.0.0.1", help="quick mode listen IP")
        p.add_argument("--name", default="proxy", help="quick mode name")
        p.add_argument("--username", help="quick mode OpenVPN username")
        p.add_argument(
            "--username-env", help="env var holding the OpenVPN username"
        )
        p.add_argument(
            "--password-env", help="env var holding the OpenVPN password"
        )
        p.add_argument("--proxy-username", help="require this proxy username")
        p.add_argument(
            "--proxy-password-env", help="env var holding the proxy password"
        )
        p.add_argument(
            "--dns", default="1.1.1.1", help="DNS server inside the tunnel"
        )
        p.add_argument("--connect-timeout", type=float, default=30.0)
        p.add_argument(
            "--health-interval",
            type=float,
            default=60.0,
            help="seconds between exit-IP health probes (0 = off)",
        )
        p.add_argument("--no-restart", action="store_true")
        p.add_argument(
            "--allow-lan",
            action="store_true",
            help="allow a non-loopback listen address (proxy auth required)",
        )
        p.add_argument(
            "--allow-private",
            action="store_true",
            help="allow the proxy to reach private/VPN-side addresses",
        )

    p_list = sub.add_parser("list", help="list configured proxies")
    add_config(p_list)
    p_list.set_defaults(func=cmd_list)

    p_doctor = sub.add_parser("doctor", help="check config, .ovpn files and sing-box")
    add_config(p_doctor)
    add_quick(p_doctor)
    p_doctor.set_defaults(func=cmd_doctor)

    p_check = sub.add_parser(
        "check", help="validate everything, including `sing-box check`"
    )
    add_config(p_check)
    add_quick(p_check)
    p_check.set_defaults(func=cmd_check)

    p_run = sub.add_parser("run", help="run the proxy/proxies")
    add_config(p_run)
    p_run.add_argument("names", nargs="*", help="only run these proxy names")
    add_quick(p_run)
    p_run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, OvpnError, SingBoxError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
