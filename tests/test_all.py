import base64
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ovpn_local_proxy.config import ConfigError, ProxyConfig, load_config
from ovpn_local_proxy.ovpn import OvpnError, parse_ovpn
from ovpn_local_proxy.probe import probe_exit_ip
from ovpn_local_proxy.singbox import build_config, openvpn_endpoint
from ovpn_local_proxy.supervisor import backoff_delay


def pem(kind: str) -> str:
    body = base64.b64encode(b"\x30" * 64).decode()
    lines = [body[i : i + 64] for i in range(0, len(body), 64)]
    return "\n".join([f"-----BEGIN {kind}-----", *lines, f"-----END {kind}-----"])


def ovpn_text(extra: str = "") -> str:
    return f"""client
dev tun
proto tcp
remote vpn.example.com 2501
remote backup.example.com 1194 udp
cipher AES-256-CBC
auth SHA512
tls-cipher TLS-ECDHE-ECDSA-WITH-AES-128-GCM-SHA256
ignore-unknown-option block-outside-dns
link-mtu 1500
auth-user-pass
{extra}
<ca>
{pem("CERTIFICATE")}
</ca>
<cert>
{pem("CERTIFICATE")}
</cert>
<key>
{pem("PRIVATE KEY")}
</key>
"""


class OvpnParserTests(unittest.TestCase):
    def test_legacy_cbc_profile(self):
        parsed = parse_ovpn(ovpn_text())
        self.assertEqual(len(parsed.remotes), 2)
        self.assertEqual(parsed.remotes[0].proto, "tcp")
        self.assertEqual(parsed.remotes[1].proto, "udp")
        self.assertEqual(parsed.data_ciphers_fallback, "AES-256-CBC")
        self.assertEqual(parsed.auth, "SHA512")
        self.assertTrue(parsed.tls_cipher)
        self.assertTrue(parsed.needs_auth_user_pass)

    def test_rejects_scripts_and_compression(self):
        with self.assertRaises(OvpnError):
            parse_ovpn(ovpn_text("up /tmp/evil.sh"))
        with self.assertRaises(OvpnError):
            parse_ovpn(ovpn_text("comp-lzo"))

    def test_rejects_private_remote(self):
        text = ovpn_text().replace("vpn.example.com", "192.168.1.10")
        with self.assertRaises(OvpnError):
            parse_ovpn(text)


class ConfigTests(unittest.TestCase):
    def write(self, directory: Path, body: str) -> Path:
        (directory / "jp.ovpn").write_text(ovpn_text())
        path = directory / "config.toml"
        path.write_text(body)
        return path

    def test_loads_multiple_proxies_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.environ["TEST_OVPN_USER"] = "alice"
            try:
                path = self.write(
                    root,
                    """
[[proxy]]
name = "jp"
port = 1080
ovpn = "jp.ovpn"
username = "${TEST_OVPN_USER}"

[[proxy]]
name = "kr"
port = 1081
ovpn = "jp.ovpn"
""",
                )
                config = load_config(path)
            finally:
                del os.environ["TEST_OVPN_USER"]
            self.assertEqual([p.port for p in config.proxies], [1080, 1081])
            self.assertEqual(config.proxies[0].username, "alice")

    def test_duplicate_port_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.write(
                root,
                """
[[proxy]]
name = "a"
port = 1080
ovpn = "jp.ovpn"
[[proxy]]
name = "b"
port = 1080
ovpn = "jp.ovpn"
""",
            )
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_lan_requires_opt_in_and_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ovpn = root / "jp.ovpn"
            ovpn.write_text(ovpn_text())
            proxy = ProxyConfig(name="lan", ovpn=ovpn, listen="0.0.0.0")
            with self.assertRaises(ConfigError):
                proxy.validate()
            proxy.allow_lan = True
            with self.assertRaises(ConfigError):
                proxy.validate()
            proxy.proxy_username = "u"
            proxy.proxy_password = "p"
            proxy.validate()


class SingBoxConfigTests(unittest.TestCase):
    def make_proxy(self, **kwargs) -> ProxyConfig:
        return ProxyConfig(name="jp", ovpn=Path("jp.ovpn"), port=1080, **kwargs)

    def test_fail_closed_userspace_config(self):
        parsed = parse_ovpn(ovpn_text())
        endpoint = openvpn_endpoint(parsed, parsed.remotes[0], "u", "p")
        config = build_config(self.make_proxy(), endpoint)
        self.assertFalse(config["endpoints"][0]["system"])
        self.assertEqual(config["endpoints"][0]["domain_resolver"], "dns-local")
        self.assertEqual(config["route"]["final"], "vpn")
        self.assertNotIn("outbounds", config)  # no direct fallback exists
        inbound = config["inbounds"][0]
        self.assertEqual(inbound["type"], "mixed")
        self.assertEqual(inbound["listen"], "127.0.0.1")
        self.assertNotIn("users", inbound)
        # DNS for proxied traffic detours through the tunnel.
        dns = {s["tag"]: s for s in config["dns"]["servers"]}
        self.assertEqual(dns["dns"]["detour"], "vpn")
        # Private destinations are rejected by default.
        rules = config["route"]["rules"]
        self.assertTrue(any("ip_cidr" in r for r in rules))

    def test_proxy_auth_and_allow_private(self):
        parsed = parse_ovpn(ovpn_text())
        endpoint = openvpn_endpoint(parsed, parsed.remotes[0], "u", "p")
        proxy = self.make_proxy(
            proxy_username="pu", proxy_password="pp", allow_private=True
        )
        config = build_config(proxy, endpoint)
        self.assertEqual(
            config["inbounds"][0]["users"],
            [{"username": "pu", "password": "pp"}],
        )
        self.assertFalse(any("ip_cidr" in r for r in config["route"]["rules"]))


class ProbeTests(unittest.TestCase):
    def test_probe_through_fake_socks5(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def serve():
            conn, _ = server.accept()
            with conn:
                greeting = conn.recv(16)
                self.assertEqual(greeting[0], 5)
                conn.sendall(b"\x05\x00")
                request = conn.recv(64)
                self.assertEqual(request[1], 1)  # CONNECT
                conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x04\x38")
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
                    b'{"ip": "203.0.113.7"}'
                )
            server.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        ip = probe_exit_ip(
            "127.0.0.1", port, "", "", "http://probe.example/json", timeout=5
        )
        self.assertEqual(ip, "203.0.113.7")
        thread.join(timeout=5)


class SupervisorTests(unittest.TestCase):
    def test_backoff_caps(self):
        self.assertEqual(backoff_delay(0), 2.0)
        self.assertEqual(backoff_delay(99), 30.0)


if __name__ == "__main__":
    unittest.main()
