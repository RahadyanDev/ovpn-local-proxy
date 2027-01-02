//! radzproxy GUI: a small Windows tray app in the spirit of the
//! OpenVPN GUI client, except each profile runs a *local proxy port*
//! instead of taking over the machine. The tunnel itself is still the
//! proven CLI (`radzproxy.exe`) spawning sing-box in userspace:
//! no TUN, no admin, the machine keeps its regular ISP connection and
//! only applications pointed at 127.0.0.1:<port> use the VPN exit.
//!
//! The GUI owns profile bookkeeping (gui-profiles.json next to the exe,
//! passwords in the OS credential store), starts/stops one CLI process
//! per connected profile, parses its log lines for the ready/exit-IP
//! state, and lives in the system tray.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::collections::VecDeque;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::{Arc, Mutex};

use eframe::egui;
use serde::{Deserialize, Serialize};
use tray_icon::menu::{Menu, MenuEvent, MenuItem, PredefinedMenuItem};
use tray_icon::{Icon, TrayIcon, TrayIconBuilder, TrayIconEvent};

// ---------------------------------------------------------------- data

#[derive(Clone, Serialize, Deserialize)]
struct Profile {
    name: String,
    /// Path to the .ovpn file, relative to the exe folder when possible.
    ovpn: String,
    port: u16,
    #[serde(default)]
    username: String,
}

#[derive(Clone, Serialize, Deserialize)]
struct Store {
    #[serde(default)]
    profiles: Vec<Profile>,
    #[serde(default = "default_true")]
    close_to_tray: bool,
}

fn default_true() -> bool {
    true
}

impl Default for Store {
    fn default() -> Self {
        Store { profiles: Vec::new(), close_to_tray: true }
    }
}

#[derive(Clone, PartialEq)]
enum Status {
    Disconnected,
    Connecting,
    Connected(String), // exit IP
    Failed(String),
}

impl Status {
    fn label(&self) -> String {
        match self {
            Status::Disconnected => "disconnected".into(),
            Status::Connecting => "connecting…".into(),
            Status::Connected(ip) => format!("connected · exit IP {ip}"),
            Status::Failed(msg) => format!("failed: {msg}"),
        }
    }
    fn color(&self) -> egui::Color32 {
        match self {
            Status::Disconnected => egui::Color32::GRAY,
            Status::Connecting => egui::Color32::from_rgb(230, 170, 40),
            Status::Connected(_) => egui::Color32::from_rgb(60, 190, 90),
            Status::Failed(_) => egui::Color32::from_rgb(220, 70, 60),
        }
    }
}

struct Running {
    child: Child,
    status: Status,
}

enum Msg {
    Log(String, String), // profile name, line
    Exited(String),
}

/// Tray events arrive on a dedicated thread: when the window is hidden
/// in the tray, eframe may stop calling `update`, so polling the tray
/// receivers there would leave Quit/Show clicks unprocessed forever.
enum TrayMsg {
    Menu(muda::MenuId),
    DoubleClick,
}

// ---------------------------------------------------------------- paths

fn exe_dir() -> PathBuf {
    std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
        .unwrap_or_else(|| PathBuf::from("."))
}

fn store_path() -> PathBuf {
    exe_dir().join("radzproxy-profiles.json")
}

fn load_store() -> Store {
    // Pre-rebrand installs kept profiles in gui-profiles.json.
    let legacy = exe_dir().join("gui-profiles.json");
    let path = if store_path().exists() || !legacy.exists() {
        store_path()
    } else {
        legacy
    };
    std::fs::read_to_string(path)
        .ok()
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or_default()
}

fn save_store(store: &Store) {
    if let Ok(text) = serde_json::to_string_pretty(store) {
        let _ = std::fs::write(store_path(), text);
    }
}

/// The CLI that does the real work: next to this exe in the release zip.
fn cli_path() -> Option<PathBuf> {
    let candidate = exe_dir().join("radzproxy.exe");
    if candidate.exists() {
        return Some(candidate);
    }
    let candidate = exe_dir().join("radzproxy");
    if candidate.exists() {
        return Some(candidate);
    }
    None
}

// ------------------------------------------------------------- passwords

fn keyring_entry(profile: &str) -> Option<keyring::Entry> {
    keyring::Entry::new("radzproxy-gui", profile).ok()
}

fn load_password(profile: &str) -> String {
    keyring_entry(profile)
        .and_then(|e| e.get_password().ok())
        // Pre-rebrand credential service name.
        .or_else(|| {
            keyring::Entry::new("ovpn-local-proxy-gui", profile)
                .ok()
                .and_then(|e| e.get_password().ok())
        })
        .unwrap_or_default()
}

fn save_password(profile: &str, password: &str) {
    if let Some(entry) = keyring_entry(profile) {
        if password.is_empty() {
            let _ = entry.delete_credential();
        } else {
            let _ = entry.set_password(password);
        }
    }
}

// -------------------------------------------------------------- autostart

#[cfg(windows)]
fn autostart_enabled() -> bool {
    use winreg::enums::HKEY_CURRENT_USER;
    use winreg::RegKey;
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    hkcu.open_subkey(r"Software\Microsoft\Windows\CurrentVersion\Run")
        .and_then(|key| key.get_value::<String, _>("radzproxy-gui"))
        .is_ok()
}

#[cfg(windows)]
fn set_autostart(enabled: bool) {
    use winreg::enums::HKEY_CURRENT_USER;
    use winreg::RegKey;
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    if let Ok((key, _)) =
        hkcu.create_subkey(r"Software\Microsoft\Windows\CurrentVersion\Run")
    {
        if enabled {
            if let Ok(exe) = std::env::current_exe() {
                let value = format!("\"{}\" --tray", exe.display());
                let _ = key.set_value("radzproxy-gui", &value);
            }
        } else {
            let _ = key.delete_value("radzproxy-gui");
        }
    }
}

#[cfg(not(windows))]
fn autostart_enabled() -> bool {
    false
}

#[cfg(not(windows))]
fn set_autostart(_enabled: bool) {}

// ------------------------------------------------------------------ icon

fn make_icon(connected: bool) -> Icon {
    // 32x32 RGBA: a filled circle, green when any profile is connected,
    // grey otherwise, with a darker ring so it reads on light taskbars.
    let size = 32i32;
    let mut rgba = Vec::with_capacity((size * size * 4) as usize);
    let (r, g, b) = if connected { (46u8, 180, 90u8) } else { (140u8, 140, 140u8) };
    for y in 0..size {
        for x in 0..size {
            let dx = x - size / 2;
            let dy = y - size / 2;
            let dist = ((dx * dx + dy * dy) as f32).sqrt();
            let (pr, pg, pb, pa) = if dist > 14.0 {
                (0, 0, 0, 0)
            } else if dist > 11.5 {
                (r / 2, g / 2, b / 2, 255)
            } else {
                (r, g, b, 255)
            };
            rgba.extend_from_slice(&[pr, pg, pb, pa]);
        }
    }
    Icon::from_rgba(rgba, size as u32, size as u32).expect("icon")
}

// ------------------------------------------------------------------- app

#[derive(Default)]
struct Editor {
    open: bool,
    index: Option<usize>, // None = new profile
    name: String,
    ovpn: String,
    port: String,
    username: String,
    password: String,
    error: String,
}

struct App {
    store: Store,
    running: Vec<Option<Running>>,
    log: VecDeque<String>,
    tx: Sender<Msg>,
    rx: Receiver<Msg>,
    tray: Option<TrayIcon>,
    tray_show: Option<muda::MenuId>,
    tray_quit: Arc<Mutex<Option<muda::MenuId>>>,
    tray_profiles: Vec<(muda::MenuId, usize)>,
    tray_rx: Receiver<TrayMsg>,
    child_pids: Arc<Mutex<Vec<u32>>>,
    editor: Editor,
    autostart: bool,
    visible: bool,
    quit: bool,
}

impl App {
    fn new(start_hidden: bool, ctx: egui::Context) -> App {
        let store = load_store();
        let count = store.profiles.len();
        let (tx, rx) = channel();
        let (tray_tx, tray_rx) = channel();
        let tray_quit: Arc<Mutex<Option<muda::MenuId>>> =
            Arc::new(Mutex::new(None));
        let child_pids: Arc<Mutex<Vec<u32>>> = Arc::new(Mutex::new(Vec::new()));
        spawn_tray_thread(
            ctx,
            tray_tx,
            tray_quit.clone(),
            child_pids.clone(),
        );
        App {
            store,
            running: (0..count).map(|_| None).collect(),
            log: VecDeque::new(),
            tx,
            rx,
            tray: None,
            tray_show: None,
            tray_quit,
            tray_profiles: Vec::new(),
            tray_rx,
            child_pids,
            editor: Editor::default(),
            autostart: autostart_enabled(),
            visible: !start_hidden,
            quit: false,
        }
    }

    fn push_log(&mut self, line: String) {
        self.log.push_back(line);
        while self.log.len() > 500 {
            self.log.pop_front();
        }
    }

    fn status_of(&self, index: usize) -> Status {
        match self.running.get(index) {
            Some(Some(running)) => running.status.clone(),
            _ => Status::Disconnected,
        }
    }

    fn any_connected(&self) -> bool {
        self.running.iter().flatten().any(|r| matches!(r.status, Status::Connected(_)))
    }

    // ------------------------------------------------------------ tray

    fn build_tray(&mut self) {
        let menu = Menu::new();
        let show = MenuItem::new("Open radzproxy", true, None);
        self.tray_show = Some(show.id().clone());
        let _ = menu.append(&show);
        let _ = menu.append(&PredefinedMenuItem::separator());
        self.tray_profiles.clear();
        for (index, profile) in self.store.profiles.iter().enumerate() {
            let status = self.status_of(index);
            let verb = match status {
                Status::Disconnected | Status::Failed(_) => "Connect",
                _ => "Disconnect",
            };
            let item = MenuItem::new(
                format!("{verb} {} (127.0.0.1:{})", profile.name, profile.port),
                true,
                None,
            );
            self.tray_profiles.push((item.id().clone(), index));
            let _ = menu.append(&item);
        }
        if !self.store.profiles.is_empty() {
            let _ = menu.append(&PredefinedMenuItem::separator());
        }
        let quit = MenuItem::new("Quit", true, None);
        if let Ok(mut slot) = self.tray_quit.lock() {
            *slot = Some(quit.id().clone());
        }
        let _ = menu.append(&quit);

        match &self.tray {
            Some(tray) => {
                tray.set_menu(Some(Box::new(menu)));
                let _ = tray.set_icon(Some(make_icon(self.any_connected())));
            }
            None => {
                self.tray = TrayIconBuilder::new()
                    .with_menu(Box::new(menu))
                    .with_tooltip("radzproxy")
                    .with_icon(make_icon(self.any_connected()))
                    .build()
                    .ok();
            }
        }
    }

    // --------------------------------------------------------- connect

    fn connect(&mut self, index: usize) {
        let Some(profile) = self.store.profiles.get(index).cloned() else {
            return;
        };
        if self.running[index].is_some() {
            return;
        }
        let Some(cli) = cli_path() else {
            self.push_log(
                "ERROR: radzproxy.exe not found next to the GUI. \
                 Keep both exes in the same folder (release zip layout)."
                    .into(),
            );
            self.running[index] = Some(Running {
                child: dummy_child(),
                status: Status::Failed("CLI exe not found".into()),
            });
            self.build_tray();
            return;
        };

        let mut command = Command::new(&cli);
        command
            .current_dir(exe_dir())
            .arg("run")
            .arg("--ovpn")
            .arg(&profile.ovpn)
            .arg("--port")
            .arg(profile.port.to_string())
            .arg("--name")
            .arg(&profile.name)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        if !profile.username.is_empty() {
            command
                .env("OVPN_GUI_USER", &profile.username)
                .env("OVPN_GUI_PASS", load_password(&profile.name))
                .arg("--username-env")
                .arg("OVPN_GUI_USER")
                .arg("--password-env")
                .arg("OVPN_GUI_PASS");
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }

        match command.spawn() {
            Ok(mut child) => {
                let name = profile.name.clone();
                if let Some(stdout) = child.stdout.take() {
                    spawn_reader(stdout, name.clone(), self.tx.clone());
                }
                if let Some(stderr) = child.stderr.take() {
                    spawn_reader(stderr, name.clone(), self.tx.clone());
                }
                self.push_log(format!(
                    "[{}] starting proxy on 127.0.0.1:{} …",
                    profile.name, profile.port
                ));
                if let Ok(mut pids) = self.child_pids.lock() {
                    pids.push(child.id());
                }
                self.running[index] = Some(Running {
                    child,
                    status: Status::Connecting,
                });
            }
            Err(err) => {
                self.push_log(format!("[{}] ERROR: cannot start CLI: {err}", profile.name));
            }
        }
        self.build_tray();
    }

    fn disconnect(&mut self, index: usize) {
        if let Some(mut running) = self.running[index].take() {
            if let Ok(mut pids) = self.child_pids.lock() {
                pids.retain(|pid| *pid != running.child.id());
            }
            let _ = running.child.kill();
            let _ = running.child.wait();
            if let Some(profile) = self.store.profiles.get(index) {
                self.push_log(format!("[{}] disconnected", profile.name));
            }
        }
        self.build_tray();
    }

    fn toggle(&mut self, index: usize) {
        match self.status_of(index) {
            Status::Disconnected | Status::Failed(_) => {
                // Clear a failed placeholder before reconnecting.
                if matches!(self.status_of(index), Status::Failed(_)) {
                    self.running[index] = None;
                }
                self.connect(index);
            }
            _ => self.disconnect(index),
        }
    }

    fn handle_messages(&mut self) {
        let mut tray_dirty = false;
        while let Ok(msg) = self.rx.try_recv() {
            match msg {
                Msg::Log(name, line) => {
                    self.push_log(line.clone());
                    if let Some(index) =
                        self.store.profiles.iter().position(|p| p.name == name)
                    {
                        if let Some(Some(running)) = self.running.get_mut(index) {
                            if let Some(ip) = parse_ready_ip(&line) {
                                running.status = Status::Connected(ip);
                                tray_dirty = true;
                            } else if line.contains("failed") {
                                running.status =
                                    Status::Failed(short_reason(&line));
                                tray_dirty = true;
                            }
                        }
                    }
                }
                Msg::Exited(name) => {
                    if let Some(index) =
                        self.store.profiles.iter().position(|p| p.name == name)
                    {
                        if self.running[index].is_some() {
                            let was_connected = matches!(
                                self.status_of(index),
                                Status::Connected(_)
                            );
                            self.running[index] = None;
                            self.push_log(format!(
                                "[{name}] proxy process exited{}",
                                if was_connected { " (tunnel dropped)" } else { "" }
                            ));
                            tray_dirty = true;
                        }
                    }
                }
            }
        }
        // Reap children that exited without closing their pipes cleanly.
        for index in 0..self.running.len() {
            if let Some(running) = &mut self.running[index] {
                if let Ok(Some(_)) = running.child.try_wait() {
                    let name = self.store.profiles[index].name.clone();
                    self.running[index] = None;
                    self.push_log(format!("[{name}] proxy process exited"));
                    tray_dirty = true;
                }
            }
        }
        if tray_dirty {
            self.build_tray();
        }
        // Keep the shared PID list exact for the tray thread's Quit.
        if let Ok(mut pids) = self.child_pids.lock() {
            *pids = self
                .running
                .iter()
                .flatten()
                .map(|running| running.child.id())
                .collect();
        }
    }
}

/// Forward tray menu/icon events to the app and wake it up. Quit is
/// handled right here — kill the CLI children, then exit — because a
/// hidden window cannot be trusted to run another frame to do it.
fn spawn_tray_thread(
    ctx: egui::Context,
    tx: Sender<TrayMsg>,
    quit_id: Arc<Mutex<Option<muda::MenuId>>>,
    child_pids: Arc<Mutex<Vec<u32>>>,
) {
    std::thread::spawn(move || loop {
        let mut acted = false;
        while let Ok(event) = MenuEvent::receiver().try_recv() {
            acted = true;
            let is_quit = quit_id
                .lock()
                .map(|id| id.as_ref() == Some(&event.id))
                .unwrap_or(false);
            if is_quit {
                if let Ok(pids) = child_pids.lock() {
                    for pid in pids.iter() {
                        kill_pid_tree(*pid);
                    }
                }
                std::process::exit(0);
            }
            if tx.send(TrayMsg::Menu(event.id)).is_err() {
                return;
            }
            ctx.request_repaint();
        }
        while let Ok(event) = TrayIconEvent::receiver().try_recv() {
            acted = true;
            if let TrayIconEvent::DoubleClick { .. } = event {
                // Show immediately from here; the app also gets the
                // message to sync its own visibility flag.
                ctx.send_viewport_cmd(egui::ViewportCommand::Visible(true));
                ctx.send_viewport_cmd(egui::ViewportCommand::Focus);
                if tx.send(TrayMsg::DoubleClick).is_err() {
                    return;
                }
                ctx.request_repaint();
            }
        }
        if !acted {
            std::thread::sleep(std::time::Duration::from_millis(80));
        }
    });
}

fn kill_pid_tree(pid: u32) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let _ = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(not(windows))]
    {
        let _ = Command::new("kill")
            .arg(pid.to_string())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
}

fn spawn_reader<R: std::io::Read + Send + 'static>(
    reader: R,
    name: String,
    tx: Sender<Msg>,
) {
    std::thread::spawn(move || {
        for line in BufReader::new(reader).lines() {
            match line {
                Ok(line) if !line.trim().is_empty() => {
                    if tx.send(Msg::Log(name.clone(), line)).is_err() {
                        return;
                    }
                }
                Ok(_) => {}
                Err(_) => break,
            }
        }
        let _ = tx.send(Msg::Exited(name));
    });
}

/// A harmless already-exited child, used as a placeholder for Failed.
fn dummy_child() -> Child {
    #[cfg(windows)]
    let mut command = {
        let mut c = Command::new("cmd");
        c.args(["/C", "exit", "1"]);
        c
    };
    #[cfg(not(windows))]
    let mut command = {
        let mut c = Command::new("false");
        c
    };
    command
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("dummy child")
}

fn parse_ready_ip(line: &str) -> Option<String> {
    // "[22:29:19] [proxy] ready: http://127.0.0.1:1080 and
    //  socks5h://127.0.0.1:1080 -> exit IP 185.18.222.69 via host:2501/tcp"
    if !line.contains("ready:") {
        return None;
    }
    let after = line.split("exit IP ").nth(1)?;
    let ip = after.split_whitespace().next()?;
    Some(ip.to_string())
}

fn short_reason(line: &str) -> String {
    let trimmed = line.trim();
    if trimmed.len() > 90 {
        format!("{}…", &trimmed[..90])
    } else {
        trimmed.to_string()
    }
}

// ------------------------------------------------------------- importing

/// Copy an .ovpn (and any sibling cert/key files it references) into the
/// vpn/ folder next to the exe, returning the stored relative path.
fn import_ovpn(source: &Path) -> std::io::Result<String> {
    let vpn_dir = exe_dir().join("vpn");
    std::fs::create_dir_all(&vpn_dir)?;
    let file_name = source
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "profile.ovpn".into());
    let dest = vpn_dir.join(&file_name);
    let same = std::fs::canonicalize(source).ok()
        == std::fs::canonicalize(&dest).ok()
        && dest.exists();
    if !same {
        std::fs::copy(source, &dest)?;
        // Copy referenced external files (ca/cert/key/tls-auth/…) too.
        if let Ok(text) = std::fs::read_to_string(source) {
            for line in text.lines() {
                let mut parts = line.split_whitespace();
                let (Some(directive), Some(file)) = (parts.next(), parts.next())
                else {
                    continue;
                };
                if matches!(
                    directive,
                    "ca" | "cert" | "key" | "tls-auth" | "tls-crypt" | "pkcs12"
                        | "crl-verify"
                ) && !file.starts_with('<')
                {
                    if let Some(parent) = source.parent() {
                        let sibling = parent.join(file);
                        if sibling.exists() {
                            if let Some(name) = Path::new(file).file_name() {
                                let _ = std::fs::copy(&sibling, vpn_dir.join(name));
                            }
                        }
                    }
                }
            }
        }
    }
    Ok(format!("vpn/{file_name}"))
}

// ------------------------------------------------------------------- UI

impl App {
    fn open_editor(&mut self, index: Option<usize>) {
        self.editor = match index {
            Some(i) => {
                let p = &self.store.profiles[i];
                Editor {
                    open: true,
                    index: Some(i),
                    name: p.name.clone(),
                    ovpn: p.ovpn.clone(),
                    port: p.port.to_string(),
                    username: p.username.clone(),
                    password: load_password(&p.name),
                    error: String::new(),
                }
            }
            None => {
                let used: Vec<u16> =
                    self.store.profiles.iter().map(|p| p.port).collect();
                let mut port = 1080u16;
                while used.contains(&port) {
                    port += 1;
                }
                Editor {
                    open: true,
                    index: None,
                    port: port.to_string(),
                    ..Editor::default()
                }
            }
        };
    }

    fn save_editor(&mut self) {
        let name = self.editor.name.trim().to_string();
        if name.is_empty() {
            self.editor.error = "Name is required.".into();
            return;
        }
        let duplicate = self.store.profiles.iter().enumerate().any(|(i, p)| {
            p.name == name && Some(i) != self.editor.index
        });
        if duplicate {
            self.editor.error = "A profile with this name already exists.".into();
            return;
        }
        let Ok(port) = self.editor.port.trim().parse::<u16>() else {
            self.editor.error = "Port must be a number (1024–65535).".into();
            return;
        };
        if port < 1024 {
            self.editor.error = "Port must be 1024 or higher.".into();
            return;
        }
        let port_taken = self.store.profiles.iter().enumerate().any(|(i, p)| {
            p.port == port && Some(i) != self.editor.index
        });
        if port_taken {
            self.editor.error = format!("Port {port} is used by another profile.");
            return;
        }
        let ovpn_input = self.editor.ovpn.trim().to_string();
        if ovpn_input.is_empty() {
            self.editor.error = "Choose an .ovpn file.".into();
            return;
        }
        let ovpn_path = {
            let path = PathBuf::from(&ovpn_input);
            let absolute = if path.is_absolute() {
                path
            } else {
                exe_dir().join(&path)
            };
            if !absolute.exists() {
                self.editor.error = format!("File not found: {ovpn_input}");
                return;
            }
            match import_ovpn(&absolute) {
                Ok(stored) => stored,
                Err(err) => {
                    self.editor.error = format!("Cannot copy .ovpn: {err}");
                    return;
                }
            }
        };
        let profile = Profile {
            name: name.clone(),
            ovpn: ovpn_path,
            port,
            username: self.editor.username.trim().to_string(),
        };
        match self.editor.index {
            Some(i) => {
                if self.running[i].is_some() {
                    self.disconnect(i);
                }
                self.store.profiles[i] = profile;
            }
            None => {
                self.store.profiles.push(profile);
                self.running.push(None);
            }
        }
        save_password(&name, &self.editor.password);
        save_store(&self.store);
        self.editor.open = false;
        self.build_tray();
    }

    fn delete_profile(&mut self, index: usize) {
        if self.running[index].is_some() {
            self.disconnect(index);
        }
        let removed = self.store.profiles.remove(index);
        self.running.remove(index);
        save_password(&removed.name, "");
        save_store(&self.store);
        self.push_log(format!("[{}] profile deleted", removed.name));
        self.build_tray();
    }
}

impl eframe::App for App {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        self.handle_messages();

        // Tray events, forwarded by the tray thread (Quit is handled
        // there directly, so it works even while the window is hidden).
        while let Ok(msg) = self.tray_rx.try_recv() {
            match msg {
                TrayMsg::Menu(id) => {
                    if Some(&id) == self.tray_show.as_ref() {
                        self.visible = true;
                        ctx.send_viewport_cmd(egui::ViewportCommand::Visible(true));
                        ctx.send_viewport_cmd(egui::ViewportCommand::Focus);
                    } else if let Some((_, index)) =
                        self.tray_profiles.iter().find(|(pid, _)| *pid == id)
                    {
                        let index = *index;
                        self.toggle(index);
                    }
                }
                TrayMsg::DoubleClick => {
                    self.visible = true;
                }
            }
        }

        // Close button hides to tray instead of quitting.
        if ctx.input(|i| i.viewport().close_requested())
            && self.store.close_to_tray
            && !self.quit
        {
            ctx.send_viewport_cmd(egui::ViewportCommand::CancelClose);
            ctx.send_viewport_cmd(egui::ViewportCommand::Visible(false));
            self.visible = false;
        }

        ctx.request_repaint_after(std::time::Duration::from_millis(400));

        egui::TopBottomPanel::top("header").show(ctx, |ui| {
            ui.horizontal(|ui| {
                ui.heading("radzproxy");
                ui.label("local proxy ports backed by OpenVPN — machine stays on ISP IP");
            });
        });

        egui::TopBottomPanel::bottom("log").resizable(true).show(ctx, |ui| {
            ui.horizontal(|ui| {
                ui.strong("Log");
                if ui.button("Clear").clicked() {
                    self.log.clear();
                }
                ui.separator();
                let mut close_to_tray = self.store.close_to_tray;
                if ui.checkbox(&mut close_to_tray, "Close button hides to tray").changed() {
                    self.store.close_to_tray = close_to_tray;
                    save_store(&self.store);
                }
                let mut autostart = self.autostart;
                if ui.checkbox(&mut autostart, "Start with Windows (to tray)").changed() {
                    self.autostart = autostart;
                    set_autostart(autostart);
                }
            });
            egui::ScrollArea::vertical()
                .stick_to_bottom(true)
                .max_height(160.0)
                .show(ui, |ui| {
                    for line in &self.log {
                        ui.monospace(line);
                    }
                });
        });

        egui::CentralPanel::default().show(ctx, |ui| {
            if cli_path().is_none() {
                ui.colored_label(
                    egui::Color32::from_rgb(220, 70, 60),
                    "radzproxy.exe not found next to this GUI — \
                     keep both exes in the same folder.",
                );
                ui.separator();
            }
            if self.store.profiles.is_empty() {
                ui.label("No profiles yet. Add an .ovpn file to get started:");
            }
            let mut toggle: Option<usize> = None;
            let mut edit: Option<usize> = None;
            let mut delete: Option<usize> = None;
            for index in 0..self.store.profiles.len() {
                let profile = self.store.profiles[index].clone();
                let status = self.status_of(index);
                ui.group(|ui| {
                    ui.horizontal(|ui| {
                        let (rect, _) = ui.allocate_exact_size(
                            egui::vec2(12.0, 12.0),
                            egui::Sense::hover(),
                        );
                        ui.painter().circle_filled(rect.center(), 6.0, status.color());
                        ui.strong(&profile.name);
                        ui.label(format!("127.0.0.1:{}", profile.port));
                        ui.label(status.label());
                    });
                    ui.horizontal(|ui| {
                        let verb = match status {
                            Status::Disconnected | Status::Failed(_) => "Connect",
                            _ => "Disconnect",
                        };
                        if ui.button(verb).clicked() {
                            toggle = Some(index);
                        }
                        if ui.button("Copy http:// proxy").clicked() {
                            ctx.copy_text(format!("http://127.0.0.1:{}", profile.port));
                        }
                        if ui.button("Copy socks5:// proxy").clicked() {
                            ctx.copy_text(format!("socks5://127.0.0.1:{}", profile.port));
                        }
                        if ui.button("Edit").clicked() {
                            edit = Some(index);
                        }
                        if ui.button("Delete").clicked() {
                            delete = Some(index);
                        }
                    });
                });
            }
            if ui.button("＋ Add profile (.ovpn)…").clicked() {
                self.open_editor(None);
            }
            ui.label(
                "Point a browser/app at the profile's port (ZeroOmega: SOCKS5 \
                 127.0.0.1:<port>; Chromium/Patchright: http://127.0.0.1:<port>).",
            );
            if let Some(index) = toggle {
                self.toggle(index);
            }
            if let Some(index) = edit {
                self.open_editor(Some(index));
            }
            if let Some(index) = delete {
                self.delete_profile(index);
            }
        });

        // Profile editor window.
        if self.editor.open {
            let mut open = true;
            let mut save = false;
            egui::Window::new(if self.editor.index.is_some() {
                "Edit profile"
            } else {
                "Add profile"
            })
            .open(&mut open)
            .collapsible(false)
            .resizable(false)
            .show(ctx, |ui| {
                egui::Grid::new("editor").num_columns(2).show(ui, |ui| {
                    ui.label("Name");
                    ui.text_edit_singleline(&mut self.editor.name);
                    ui.end_row();
                    ui.label(".ovpn file");
                    ui.horizontal(|ui| {
                        ui.text_edit_singleline(&mut self.editor.ovpn);
                        if ui.button("Browse…").clicked() {
                            if let Some(path) = rfd::FileDialog::new()
                                .add_filter("OpenVPN profile", &["ovpn"])
                                .pick_file()
                            {
                                self.editor.ovpn = path.display().to_string();
                                if self.editor.name.trim().is_empty() {
                                    if let Some(stem) =
                                        path.file_stem().map(|s| s.to_string_lossy())
                                    {
                                        self.editor.name = stem.to_string();
                                    }
                                }
                            }
                        }
                    });
                    ui.end_row();
                    ui.label("Local port");
                    ui.text_edit_singleline(&mut self.editor.port);
                    ui.end_row();
                    ui.label("Username");
                    ui.text_edit_singleline(&mut self.editor.username);
                    ui.end_row();
                    ui.label("Password");
                    ui.add(
                        egui::TextEdit::singleline(&mut self.editor.password)
                            .password(true),
                    );
                    ui.end_row();
                });
                ui.label(
                    "Leave username/password empty for certificate-only profiles. \
                     Password is stored in Windows Credential Manager, never in a file.",
                );
                if !self.editor.error.is_empty() {
                    ui.colored_label(
                        egui::Color32::from_rgb(220, 70, 60),
                        &self.editor.error,
                    );
                }
                ui.horizontal(|ui| {
                    if ui.button("Save").clicked() {
                        save = true;
                    }
                    if ui.button("Cancel").clicked() {
                        self.editor.open = false;
                    }
                });
            });
            if !open {
                self.editor.open = false;
            }
            if save {
                self.save_editor();
            }
        }
    }
}

// ------------------------------------------------------------------ main

fn main() -> eframe::Result {
    let start_hidden = std::env::args().any(|a| a == "--tray");
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("radzproxy")
            .with_inner_size([640.0, 560.0])
            .with_min_inner_size([480.0, 400.0])
            .with_visible(!start_hidden),
        ..Default::default()
    };
    eframe::run_native(
        "radzproxy",
        options,
        Box::new(move |cc| {
            let mut app = App::new(start_hidden, cc.egui_ctx.clone());
            app.build_tray();
            app.push_log(
                "GUI ready. Connect a profile, then point your browser at its port."
                    .into(),
            );
            Ok(Box::new(app))
        }),
    )
}
