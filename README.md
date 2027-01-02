# radzproxy

*Formerly `ovpn-local-proxy` — renamed in v0.3.0; same program, same
profiles and ports.*

Local HTTP+SOCKS5 proxy ports backed by OpenVPN profiles, through a
[sing-box](https://github.com/SagerNet/sing-box) userspace tunnel.

The idea: instead of wrapping every browser or application in its own
VPN encapsulation, run the tunnel **once** as a localhost proxy and
point whatever you like at the port.

```text
Browser / app A ──► 127.0.0.1:1080 ──► OpenVPN tunnel ──► internet (VPN exit IP)
Browser / app B ──► 127.0.0.1:1081 ──► OpenVPN tunnel ──► internet (other exit IP)
Everything else ─────────────────────────────────────────► internet (your real ISP IP)
```

- **No TUN device, no admin rights, no routing changes.** sing-box runs
  the OpenVPN client in userspace (`system: false`); the machine itself
  keeps its regular connection and IP address.
- **One port per profile.** Each `[[proxy]]` in the config is an
  independent local proxy (HTTP and SOCKS5 on the same port) backed by
  one `.ovpn` file. Run as many countries/profiles side by side as you
  have ports.
- **Persistent.** The proxy address never changes. If sing-box exits or
  repeated exit-IP health probes fail, that proxy's tunnel is restarted
  with backoff, trying the profile's remotes in order. Open connections
  drop during a restart and reconnect to the same port.
- **Fail-closed.** The generated sing-box config has no direct route:
  while a tunnel is down, applications using its proxy get errors
  instead of silently leaking onto your real connection. DNS for
  proxied traffic resolves through the tunnel, and private/LAN
  destinations are rejected by default.
- **Legacy profiles welcome.** The strict `.ovpn` parser forwards
  validated fields only (including CBC ciphers and `tls-cipher`, so
  VPNGate-style and older provider configs work) and rejects scripts,
  plugins, routes, compression and unknown directives.
- **Stdlib-only Python** (>= 3.11), no pip dependencies. The only
  external piece is the sing-box binary itself.

## Requirements

- Python 3.11+ (or the Windows `.exe` from Releases)
- sing-box >= 1.14, official release binaries:
  <https://github.com/SagerNet/sing-box/releases>

## GUI (Windows tray app)

Easiest install: **`radzproxy-<version>-setup.exe`** from
Releases — a per-user NSIS installer (no admin) that installs to
`%LOCALAPPDATA%\Programs\radzproxy`, adds it to your PATH so
`radzproxy` works from any terminal, creates Start Menu/desktop
shortcuts, and registers an uninstaller (your profiles, `.ovpn` files
and `sing-box.exe` are kept on uninstall). It is unsigned, so
SmartScreen may warn. The zip remains available for portable use.

The release zip also contains **`radzproxy-gui.exe`** — a small
native Rust + [egui](https://github.com/emilk/egui) app in the spirit
of the OpenVPN GUI client, except each profile runs a local proxy port
instead of taking over the machine:

- Add a profile by picking an `.ovpn` file (it is copied into `vpn/`,
  together with any sibling cert/key files it references), choose its
  local port, and Connect. The status dot turns green with the exit IP
  once the tunnel is verified.
- Lives in the **system tray**: the tray menu connects/disconnects each
  profile, double-click reopens the window, the close button hides to
  tray, and an optional "Start with Windows" starts it hidden in the
  tray (`--tray`).
- One click copies the `http://` or `socks5://` proxy address for
  ZeroOmega, Chromium/Patchright, or any other app.
- Passwords for `auth-user-pass` profiles are stored in Windows
  Credential Manager, never in a file; profile metadata lives in
  `gui-profiles.json` next to the exe.
- The GUI starts one `radzproxy.exe` CLI process per connected
  profile, so keep both exes in the same folder and `sing-box.exe` in
  `bin\` as usual.

Build it yourself with `cargo build --release --manifest-path gui/Cargo.toml`.

## Quick start (Windows)

```powershell
git clone https://github.com/RahadyanDev/radzproxy
cd radzproxy
pip install .

radzproxy init          # writes config.toml, creates vpn/ and bin/
# 1. download sing-box from the releases page, put sing-box.exe in bin\
# 2. put your profile at vpn\jp.ovpn and edit config.toml
radzproxy check         # validates config + .ovpn + sing-box config
radzproxy run           # serves 127.0.0.1:1080 until Ctrl+C
```

Then point a browser or app at the proxy:

- HTTP proxy: `127.0.0.1`, port `1080`
- or SOCKS5: `127.0.0.1`, port `1080` (enable "proxy DNS" / remote DNS
  if the app offers it, e.g. Firefox's *Proxy DNS when using SOCKS v5*)

Verify the two IPs differ:

```powershell
curl.exe https://api.ipify.org
curl.exe --proxy http://127.0.0.1:1080 https://api.ipify.org
curl.exe --proxy socks5h://127.0.0.1:1080 https://api.ipify.org
```

The first line is your real ISP address; the other two are the VPN exit.

### Proving it in Edge/Chrome with an extension

[Proxy SwitchyOmega 3 (ZeroOmega)](https://github.com/zero-peak/ZeroOmega)
is a maintained Manifest V3 proxy switcher for Chrome and Edge (the
original SwitchyOmega is Manifest V2 and no longer runs in current
Chrome). Install it from the
[Chrome Web Store](https://chromewebstore.google.com/detail/pfnededegaaopdmhkdmcofjmoldfiped)
or [Microsoft Edge Add-ons](https://microsoftedge.microsoft.com/addons/detail/zeroomegaproxy-switchy-/dmaldhchmoafliphkijbfhaomcgglmgd),
then:

1. **New profile… → Proxy Profile**, name it e.g. `JP`.
2. Protocol `SOCKS5`, server `127.0.0.1`, port `1080`, **Apply changes**.
   (If you set `proxy_username`/`proxy_password`, choose protocol
   `HTTP` instead: Chromium cannot send SOCKS5 credentials.)
3. Click the ZeroOmega toolbar icon and select `JP`.
4. Open <https://api.ipify.org> — it shows the VPN exit IP. Switch the
   icon back to **Direct** and reload: your real ISP IP returns. A
   second browser without the extension stays on the ISP IP the whole
   time.

Add one ZeroOmega profile per `[[proxy]]` port (JP `1080`, KR `1081`,
…) to switch countries with one click. FoxyProxy is a good alternative
extension with the same idea.

### Quick mode (no config file)

```powershell
$env:OVPN_USER = "your-username"
$env:OVPN_PASS = "your-password"
radzproxy run --ovpn vpn\jp.ovpn --port 1080 `
    --username-env OVPN_USER --password-env OVPN_PASS
```

Certificate-only profiles need no username/password.

## Configuration

See [`config.example.toml`](config.example.toml). Each `[[proxy]]`
accepts:

| Key | Default | Meaning |
| --- | --- | --- |
| `name` | `proxyN` | Label used in logs; `run <name>` runs only that proxy |
| `listen` | `127.0.0.1` | Listen IP. Non-loopback needs `allow_lan = true` + proxy auth |
| `port` | `1080` | Local proxy port (HTTP + SOCKS5) |
| `ovpn` | — | Path to the `.ovpn` file, relative to the config |
| `username` / `password` | `""` | For `auth-user-pass` profiles; `${ENV}` references supported |
| `proxy_username` / `proxy_password` | `""` | Require proxy authentication |
| `dns` | `1.1.1.1` | DNS server reached through the tunnel |
| `connect_timeout` | `30` | Seconds to wait for the tunnel + exit-IP probe |
| `health_interval` | `60` | Seconds between exit-IP probes (`0` disables) |
| `health_failures` | `3` | Failed probes in a row before restarting the tunnel |
| `restart` | `true` | Restart the tunnel automatically when it dies |
| `allow_lan` | `false` | Allow other devices to use this proxy |
| `allow_private` | `false` | Allow reaching private/VPN-side addresses |

Top-level `sing_box_bin` points at the sing-box binary if it is not in
`./bin/`, on `PATH`, or in `SING_BOX_BIN`.

Commands: `init`, `list`, `doctor`, `check`, `run [names...]`.

## Sharing with other devices (LAN)

Set `listen = "0.0.0.0"`, `allow_lan = true`, and a
`proxy_username`/`proxy_password` (required for non-loopback), then use
`<this-machine's-LAN-IP>:1080` as the proxy on the other device. The
machine itself still uses its regular connection. Do not expose the
port to the internet.

## Security notes

- The default listener is loopback-only with no proxy password, which
  is the convenient setting for browsers on the same machine (note that
  Chromium cannot do SOCKS5 proxy authentication; use the HTTP proxy
  form if you set a proxy password).
- Generated sing-box configs embed your credentials and key material.
  They are written to a private temp directory, `chmod 600` where
  supported, and deleted on shutdown.
- `config.toml`, `vpn/` and `*.ovpn` are gitignored. Keep secrets in
  environment variables (`${OVPN_PASS}`) where you can.
- A proxy only carries traffic from applications configured to use it.
  Browser WebRTC can still reveal your real address in some setups;
  disable WebRTC or use a browser/profile that routes it through the
  proxy if that matters to you.
- IPv6 destinations and (by default) private/LAN destinations are
  rejected through the proxy, so it cannot become a route into your
  local network or leak around the tunnel.

## How it works

For each proxy, radzproxy parses the `.ovpn` with a strict
allowlist parser, generates a sing-box config with an
`openvpn-client` endpoint (`system: false`, endpoint hostname resolved
locally, proxied DNS detoured through the tunnel) and a `mixed`
inbound on your port, then supervises the sing-box process. A proxy is
only announced as ready after an exit-IP probe through it succeeds.

## Development

```bash
python -m unittest discover -s tests -v
```

No network or VPN is needed for the tests.

## License

MIT. sing-box is a separate project (GPL-3.0-or-later) and is not
bundled; download it from its own releases page.

---
Made by Brudzewo Muse AI · Owned by [RahadyanRizqy](https://github.com/RahadyanRizqy)
