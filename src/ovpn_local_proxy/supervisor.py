"""Supervise one sing-box process per configured proxy.

Persistence model: the proxy port stays put while the tunnel behind it
is kept alive. sing-box/OpenVPN keepalives hold the session; if the
process exits or repeated exit-IP probes fail, the supervisor restarts
that proxy's sing-box with backoff, trying the .ovpn remotes in order
again. While the tunnel is down the proxy fails closed (there is no
direct route in the generated config), so applications using the proxy
get errors instead of silently leaking onto the real connection.
Connections that were open during a restart will drop and need to
reconnect; the proxy address itself never changes.
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .config import AppConfig, ProxyConfig
from .ovpn import load_ovpn
from .probe import probe_exit_ip
from .singbox import build_config, openvpn_endpoint

BACKOFFS = (2.0, 5.0, 10.0, 20.0, 30.0)


def backoff_delay(attempt: int) -> float:
    return BACKOFFS[min(attempt, len(BACKOFFS) - 1)]


def _log(name: str, message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"[{stamp}] [{name}] {message}", flush=True)


class ProxyRunner(threading.Thread):
    def __init__(
        self,
        proxy: ProxyConfig,
        sing_box: Path,
        runtime_dir: Path,
        stop_event: threading.Event,
    ) -> None:
        super().__init__(name=f"proxy-{proxy.name}", daemon=True)
        self.proxy = proxy
        self.sing_box = sing_box
        self.runtime_dir = runtime_dir
        self.stop_event = stop_event
        self.ready = threading.Event()
        self.exit_ip: str | None = None
        self.error: str | None = None
        self._process: subprocess.Popen | None = None

    # -- lifecycle -----------------------------------------------------

    def stop(self) -> None:
        process = self._process
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()

    def run(self) -> None:  # noqa: C901 - the supervisor loop is linear
        proxy = self.proxy
        try:
            parsed = load_ovpn(proxy.ovpn)
        except Exception as exc:
            self.error = str(exc)
            _log(proxy.name, f"ERROR: {exc}")
            return
        if parsed.needs_auth_user_pass and not proxy.username:
            self.error = "this .ovpn needs auth-user-pass; set username/password"
            _log(proxy.name, f"ERROR: {self.error}")
            return

        attempt = 0
        while not self.stop_event.is_set():
            started = time.monotonic()
            served = self._serve_once(parsed)
            self.ready.clear()
            if self.stop_event.is_set():
                break
            if not proxy.restart:
                if not served:
                    self.error = self.error or "tunnel failed and restart is off"
                break
            # A session that stayed up a while earns a fresh backoff.
            if time.monotonic() - started > 60:
                attempt = 0
            delay = backoff_delay(attempt)
            attempt += 1
            _log(proxy.name, f"restarting in {delay:.0f}s")
            if self.stop_event.wait(delay):
                break

    # -- one sing-box lifetime ------------------------------------------

    def _serve_once(self, parsed) -> bool:
        """Try each remote until one serves; return True if it ever did."""
        proxy = self.proxy
        errors: list[str] = []
        for remote in parsed.remotes:
            if self.stop_event.is_set():
                return False
            label = f"{remote.host}:{remote.port}/{remote.proto}"
            try:
                process, config_path = self._start(parsed, remote)
            except Exception as exc:
                errors.append(f"{label}: {exc}")
                _log(proxy.name, f"{label} failed to start: {exc}")
                continue
            try:
                exit_ip = self._wait_ready(process)
                self.exit_ip = exit_ip
                self.ready.set()
                auth = " (auth required)" if proxy.proxy_username else ""
                _log(
                    proxy.name,
                    f"ready: http://{proxy.listen}:{proxy.port} and "
                    f"socks5h://{proxy.listen}:{proxy.port}{auth} "
                    f"-> exit IP {exit_ip} via {label}",
                )
                self._monitor(process)
                return True
            except Exception as exc:
                errors.append(f"{label}: {exc}")
                _log(proxy.name, f"{label} failed: {exc}")
            finally:
                self._process = None
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                config_path.unlink(missing_ok=True)
        self.error = "; ".join(errors) or "no remote could be tried"
        return False

    def _start(self, parsed, remote) -> tuple[subprocess.Popen, Path]:
        proxy = self.proxy
        self._check_port_free()
        endpoint = openvpn_endpoint(parsed, remote, proxy.username, proxy.password)
        config = build_config(proxy, endpoint)
        # The generated config embeds credentials and key material, so it
        # lives in a private temp directory and is deleted on shutdown.
        config_path = self.runtime_dir / f"{proxy.name}.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        try:
            config_path.chmod(0o600)
        except OSError:
            pass
        process = subprocess.Popen(
            [str(self.sing_box), "run", "-c", str(config_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._process = process
        threading.Thread(
            target=self._forward_output, args=(process,), daemon=True
        ).start()
        return process, config_path

    def _forward_output(self, process: subprocess.Popen) -> None:
        if process.stdout is None:
            return
        for line in process.stdout:
            line = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
            if line:
                _log(self.proxy.name, f"sing-box: {line}")

    def _check_port_free(self) -> None:
        proxy = self.proxy
        with socket.socket() as sock:
            try:
                sock.bind((proxy.listen, proxy.port))
            except OSError as exc:
                raise RuntimeError(
                    f"{proxy.listen}:{proxy.port} is already in use"
                ) from exc

    def _probe(self, timeout: float = 10.0) -> str:
        proxy = self.proxy
        return probe_exit_ip(
            proxy.listen,
            proxy.port,
            proxy.proxy_username,
            proxy.proxy_password,
            proxy.probe_url,
            timeout=timeout,
        )

    def _wait_ready(self, process: subprocess.Popen) -> str:
        deadline = time.monotonic() + self.proxy.connect_timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline and not self.stop_event.is_set():
            if process.poll() is not None:
                raise RuntimeError(f"sing-box exited early (code {process.returncode})")
            try:
                return self._probe(timeout=8.0)
            except Exception as exc:  # tunnel still coming up
                last_error = exc
                if self.stop_event.wait(1.0):
                    break
        raise RuntimeError(
            f"tunnel did not come up in {self.proxy.connect_timeout:.0f}s: {last_error}"
        )

    def _monitor(self, process: subprocess.Popen) -> None:
        proxy = self.proxy
        failures = 0
        next_probe = time.monotonic() + proxy.health_interval
        while not self.stop_event.is_set():
            if process.poll() is not None:
                _log(proxy.name, f"sing-box exited (code {process.returncode})")
                return
            if proxy.health_interval > 0 and time.monotonic() >= next_probe:
                next_probe = time.monotonic() + proxy.health_interval
                try:
                    self.exit_ip = self._probe()
                    if failures:
                        _log(proxy.name, f"health check recovered, exit IP {self.exit_ip}")
                    failures = 0
                except Exception as exc:
                    failures += 1
                    _log(
                        proxy.name,
                        f"health check failed ({failures}/{proxy.health_failures}): {exc}",
                    )
                    if failures >= proxy.health_failures:
                        _log(proxy.name, "tunnel looks dead; restarting sing-box")
                        return
            if self.stop_event.wait(0.5):
                return


def run_proxies(config: AppConfig, sing_box: Path) -> int:
    """Run all proxies until Ctrl+C; return a process exit code."""
    stop_event = threading.Event()
    with tempfile.TemporaryDirectory(prefix="ovpn-local-proxy-") as tmp:
        runners = [
            ProxyRunner(proxy, sing_box, Path(tmp), stop_event)
            for proxy in config.proxies
        ]
        for runner in runners:
            runner.start()
        try:
            while True:
                if all(not runner.is_alive() for runner in runners):
                    break
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("\nstopping...", flush=True)
        finally:
            stop_event.set()
            for runner in runners:
                runner.stop()
            for runner in runners:
                runner.join(timeout=10)
    failed = [r for r in runners if r.error and not r.ready.is_set()]
    if failed and len(failed) == len(runners):
        return 1
    return 0
