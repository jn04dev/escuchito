#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod asset_scope;

use serde_json::{json, Value};
use std::{collections::HashMap, io::{BufRead, BufReader, Write}, process::{Child, ChildStdin, Command, Stdio}, sync::{Arc, Mutex, atomic::{AtomicBool, AtomicU64, Ordering}, mpsc}, time::{Duration, Instant}};
use tauri::{Emitter, Manager, State, AppHandle, PhysicalPosition, PhysicalSize, Rect, menu::{Menu, MenuItem}, tray::{TrayIconBuilder, TrayIconEvent, MouseButton, MouseButtonState}};

type Reply = Result<Value, String>;
type Pending = Arc<Mutex<HashMap<u64, mpsc::Sender<Reply>>>>;

#[derive(Clone)]
struct CoreBridge {
    input: Arc<Mutex<Option<ChildStdin>>>,
    child: Arc<Mutex<Option<Child>>>,
    pending: Pending,
    serial: Arc<AtomicU64>,
    closed: Arc<AtomicBool>,
}

impl CoreBridge {
    fn spawn(app: &tauri::AppHandle) -> Result<Self, String> {
        let mut cmd = match dev_python(cfg!(debug_assertions), std::env::var("ESCUCHITO_DEV_PYTHON").ok()) {
            #[cfg(debug_assertions)]
            Some(python) => {
                let mut cmd = Command::new(python);
                cmd.args(["-m", "escuchito_core", "app"]);
                cmd.current_dir(std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../core"));
                cmd
            }
            _ => {
                let bundled = app.path().resource_dir().map_err(|e| e.to_string())?.join("core/escuchito-core");
                if !bundled.exists() {
                    #[cfg(debug_assertions)]
                    return Err("Build the bundled core first, or set ESCUCHITO_DEV_PYTHON for development".into());
                    #[cfg(not(debug_assertions))]
                    return Err("The bundled transcription core is missing. Reinstall Escuchito.".into());
                }
                let mut cmd = Command::new(&bundled);
                cmd.arg("app");
                cmd
            }
        };
        cmd.env("ESCUCHITO_APP_PID", std::process::id().to_string());
        if let Some(bundle) = running_app_bundle() {
            cmd.env("ESCUCHITO_APP_BUNDLE", bundle);
        }
        let mut child = cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::inherit()).spawn().map_err(|e| format!("Could not start transcription core: {e}"))?;
        let input = child.stdin.take();
        let output = child.stdout.take().ok_or("Core stdout is unavailable")?;
        let bridge = Self { input: Arc::new(Mutex::new(input)), child: Arc::new(Mutex::new(Some(child))), pending: Arc::new(Mutex::new(HashMap::new())), serial: Arc::new(AtomicU64::new(1)), closed: Arc::new(AtomicBool::new(false)) };
        let pending = bridge.pending.clone();
        let closed = bridge.closed.clone();
        let handle = app.clone();
        std::thread::spawn(move || {
            let mut reader = BufReader::new(output);
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) | Err(_) => break,
                    Ok(_) => {}
                }
                let frame: Value = match serde_json::from_str(&line) {
                    Ok(v) => v,
                    Err(_) => { let _ = handle.emit("core-error", "Invalid response from the transcription core"); continue; }
                };
                if let Some(id) = frame.get("id").and_then(Value::as_u64) {
                    if let Some(tx) = pending.lock().unwrap().remove(&id) {
                        let result = if let Some(error) = frame.get("error") {
                            Err(error.get("message").and_then(Value::as_str).unwrap_or("Core request failed").to_string())
                        } else { Ok(frame.get("result").cloned().unwrap_or(Value::Null)) };
                        let _ = tx.send(result);
                    }
                } else { let _ = handle.emit("core-event", frame); }
            }
            closed.store(true, Ordering::SeqCst);
            for (_, tx) in pending.lock().unwrap().drain() { let _ = tx.send(Err("The transcription core stopped".into())); }
            let _ = handle.emit("core-error", "The transcription core stopped. Quit and reopen Escuchito; saved audio is retained.");
        });
        Ok(bridge)
    }

    fn call(&self, method: String, params: Value) -> Reply {
        if self.closed.load(Ordering::SeqCst) { return Err("The transcription core is not running".into()); }
        let id = self.serial.fetch_add(1, Ordering::SeqCst);
        let (tx, rx) = mpsc::channel();
        self.pending.lock().unwrap().insert(id, tx);
        let timeout = timeout_secs(&method);
        let request = format!("{}\n", json!({"type":"request", "id":id, "method":method, "params":params}));
        let sent = self.input.lock().unwrap().as_mut().ok_or_else(|| "Core is closed".to_string()).and_then(|pipe| pipe.write_all(request.as_bytes()).and_then(|_| pipe.flush()).map_err(|e| e.to_string()));
        if let Err(error) = sent { self.pending.lock().unwrap().remove(&id); return Err(error); }
        match rx.recv_timeout(Duration::from_secs(timeout)) {
            Ok(result) => result,
            Err(_) => { self.pending.lock().unwrap().remove(&id); Err("The core did not respond in time. Check Health Check before retrying.".into()) }
        }
    }

    fn shutdown(&self) {
        // Closing stdin is the core's orderly shutdown signal. It finalizes capture
        // and terminates/reaps its own supervisor and worker before exiting.
        self.input.lock().unwrap().take();
        let deadline = Instant::now() + Duration::from_secs(20);
        loop {
            let done = self.child.lock().unwrap().as_mut().map(|p| matches!(p.try_wait(), Ok(Some(_)))).unwrap_or(true);
            if done || Instant::now() >= deadline { break; }
            std::thread::sleep(Duration::from_millis(100));
        }
        if let Some(mut child) = self.child.lock().unwrap().take() {
            if !matches!(child.try_wait(), Ok(Some(_))) { let _ = child.kill(); }
            let _ = child.wait();
        }
    }
}

/// The Python that runs the core from source, if any. `spawn` asks before it looks for a
/// bundled core, so in a debug build a set ESCUCHITO_DEV_PYTHON wins: a stale frozen copy
/// in the resources never runs under it (plan Appendix D, R24), and an unresolvable
/// resource folder cannot stop it. A release build ignores the variable.
fn dev_python(debug: bool, value: Option<String>) -> Option<String> {
    value.filter(|python| debug && !python.is_empty())
}

/// If the shell executable sits inside `<Name>.app/Contents/MacOS/<exe>`, return `<Name>.app`.
fn running_app_bundle() -> Option<std::path::PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let macos_dir = exe.parent()?;
    if macos_dir.file_name().and_then(|s| s.to_str()) != Some("MacOS") { return None; }
    let contents_dir = macos_dir.parent()?;
    if contents_dir.file_name().and_then(|s| s.to_str()) != Some("Contents") { return None; }
    let bundle = contents_dir.parent()?;
    if bundle.extension().and_then(|s| s.to_str()) == Some("app") { Some(bundle.to_path_buf()) } else { None }
}

/// Seconds the shell waits for a reply. Long work runs as a core job that answers at once.
fn timeout_secs(method: &str) -> u64 {
    if method == "transcripts.batch" || method == "transcripts.empty_deleted" { 300 } else { 30 }
}

struct BridgeState(Result<CoreBridge, String>);

#[tauri::command]
async fn rpc(state: State<'_, BridgeState>, method: String, params: Option<Value>) -> Reply {
    let bridge = state.0.as_ref().map_err(Clone::clone)?.clone();
    tauri::async_runtime::spawn_blocking(move || bridge.call(method, params.unwrap_or(Value::Null))).await.map_err(|e| e.to_string())?
}

#[tauri::command]
async fn choose_files(window: tauri::WebviewWindow) -> Result<Vec<String>, String> {
    // macOS rejects valid audio selections with rfd's deprecated allowedFileTypes
    // filter. Validate extensions after choosing instead, keeping the native picker.
    let files = rfd::AsyncFileDialog::new().set_parent(&window).pick_files().await.unwrap_or_default();
    for file in &files {
        let ext = file.path().extension().and_then(|x| x.to_str()).unwrap_or("").to_ascii_lowercase();
        if !["wav", "mp3", "m4a", "flac", "opus", "ogg", "aiff", "aif"].contains(&ext.as_str()) {
            return Err("Choose WAV, MP3, M4A, FLAC, Ogg/Opus or AIFF audio files.".into());
        }
    }
    Ok(files.iter().map(|f| f.path().to_string_lossy().into_owned()).collect())
}

#[tauri::command]
async fn choose_folder(window: tauri::WebviewWindow) -> Result<Option<String>, String> {
    Ok(rfd::AsyncFileDialog::new().set_parent(&window).pick_folder().await.map(|f| f.path().to_string_lossy().into_owned()))
}

#[tauri::command]
fn reveal_path(path: String) -> Result<(), String> {
    let target = std::path::Path::new(&path);
    if !target.is_absolute() || !target.exists() { return Err("This local file or folder no longer exists".into()); }
    #[cfg(target_os = "macos")]
    let result = Command::new("/usr/bin/open").arg("-R").arg(target).status();
    #[cfg(target_os = "windows")]
    let result = Command::new("explorer.exe").arg(format!("/select,{}", target.display())).status();
    #[cfg(not(any(target_os = "macos", target_os = "windows")))]
    let result = Command::new("xdg-open").arg(target.parent().unwrap_or(target)).status();
    result.map_err(|e| e.to_string()).and_then(|s| if s.success() { Ok(()) } else { Err("The file manager could not open this location".into()) })
}

fn show(app: &tauri::AppHandle) {
    hide_compact(app);
    #[cfg(target_os = "macos")]
    let _ = app.set_activation_policy(tauri::ActivationPolicy::Regular);
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn popup_position(tray: Rect, popup: PhysicalSize<u32>, work_area: tauri::PhysicalRect<i32, u32>) -> PhysicalPosition<i32> {
    let tray_position = tray.position.to_physical::<f64>(1.0);
    let tray_size = tray.size.to_physical::<f64>(1.0);
    let tray_center = tray_position.x + tray_size.width / 2.0;
    let mut x = (tray_center - f64::from(popup.width) / 2.0).round() as i64;
    let mut y = (tray_position.y + tray_size.height + 4.0).round() as i64;
    let left = i64::from(work_area.position.x);
    let top = i64::from(work_area.position.y);
    let right = left + i64::from(work_area.size.width);
    let bottom = top + i64::from(work_area.size.height);
    x = x.clamp(left, (right - i64::from(popup.width)).max(left));
    y = y.clamp(top, (bottom - i64::from(popup.height)).max(top));
    PhysicalPosition::new(x as i32, y as i32)
}

#[derive(Default)]
struct CompactState { tray_pressed_while_open: AtomicBool }

fn hide_compact(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("compact") {
        let _ = window.hide();
    }
}

fn toggle_compact(app: &AppHandle, tray: Rect) {
    let Some(window) = app.get_webview_window("compact") else { return; };
    if window.is_visible().unwrap_or(false) {
        let _ = window.hide();
        return;
    }
    let popup_size_hint = PhysicalSize::new(360_u32, 480_u32);
    let tray_position = tray.position.to_physical::<f64>(1.0);
    let tray_size = tray.size.to_physical::<f64>(1.0);
    let tray_center = tray_position.x + tray_size.width / 2.0;
    let monitor = app.available_monitors().ok().and_then(|monitors| monitors.into_iter().find(|m| {
        let origin = m.position();
        let size = m.size();
        let x = f64::from(origin.x);
        let y = f64::from(origin.y);
        let right = x + f64::from(size.width);
        let bottom = y + f64::from(size.height);
        tray_center >= x && tray_center < right && tray_position.y >= y && tray_position.y < bottom
    })).or_else(|| app.primary_monitor().ok().flatten());
    let Some(monitor) = monitor else { return; };
    let scale = monitor.scale_factor();
    let popup_size = PhysicalSize::new(
        (f64::from(popup_size_hint.width) * scale).round() as u32,
        (f64::from(popup_size_hint.height) * scale).round() as u32,
    );
    let _ = window.set_size(tauri::LogicalSize::new(360.0, 480.0));
    let _ = window.set_position(popup_position(tray, popup_size, *monitor.work_area()));
    let _ = window.show();
    let _ = window.set_focus();
}

#[tauri::command]
fn show_main_window(app: AppHandle) { show(&app); }

#[tauri::command]
fn hide_compact_window(app: AppHandle) { hide_compact(&app); }

#[tauri::command]
fn quit_app(app: tauri::AppHandle) { app.exit(0); }

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app)))
        .invoke_handler(tauri::generate_handler![rpc, choose_files, choose_folder, reveal_path, quit_app, show_main_window, hide_compact_window])
        .setup(|app| {
            // Keep the visible app accessible through the Dock and window switcher.
            // Switch to menu-bar-only activation after the main window is hidden.
            #[cfg(target_os = "macos")]
            app.set_activation_policy(tauri::ActivationPolicy::Regular);
            app.manage(CompactState::default());
            let show_item = MenuItem::with_id(app, "show", "Open main window / Abrir ventana", true, None::<&str>)?;
            let update_item = MenuItem::with_id(app, "check_updates", "Check for Updates… / Buscar actualizaciones…", true, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit", "Quit / Salir", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&show_item, &update_item, &quit_item])?;
            TrayIconBuilder::with_id("main-tray")
                .icon(tauri::image::Image::from_bytes(include_bytes!("../icons/tray.png"))?)
                .icon_as_template(true)
                .tooltip("Escuchito")
                .menu(&menu).show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "show" => show(app),
                    "check_updates" => { show(app); let _ = app.emit("check-for-updates", ()); }
                    "quit" => app.exit(0),
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click { button: MouseButton::Left, button_state, rect, .. } = event {
                        let app = tray.app_handle();
                        let state = app.state::<CompactState>();
                        if button_state == MouseButtonState::Down {
                            let visible = app.get_webview_window("compact").is_some_and(|w| w.is_visible().unwrap_or(false));
                            state.tray_pressed_while_open.store(visible, Ordering::SeqCst);
                        } else if state.tray_pressed_while_open.swap(false, Ordering::SeqCst) {
                            hide_compact(app);
                        } else {
                            toggle_compact(app, rect);
                        }
                    }
                }).build(app)?;
            asset_scope::grant(&app.asset_protocol_scope());
            app.manage(BridgeState(CoreBridge::spawn(app.handle())));
            Ok(())
        })
        .on_window_event(|window, event| {
            if window.label() == "compact" && matches!(event, tauri::WindowEvent::Focused(false)) {
                // Let a click on the tray finish toggling before dismissing for
                // focus loss; a held mouse-down still remembers the open state.
                let app = window.app_handle().clone();
                std::thread::spawn(move || {
                    std::thread::sleep(Duration::from_millis(120));
                    let handle = app.clone();
                    let _ = app.run_on_main_thread(move || {
                        if let Some(compact) = handle.get_webview_window("compact") {
                            if compact.is_visible().unwrap_or(false) && !compact.is_focused().unwrap_or(false) {
                                let _ = compact.hide();
                            }
                        }
                    });
                });
            }
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                if window.label() == "main" {
                    hide_compact(window.app_handle());
                }
                let _ = window.hide();
                if window.label() == "main" {
                    #[cfg(target_os = "macos")]
                    let _ = window.app_handle().set_activation_policy(tauri::ActivationPolicy::Accessory);
                }
            }
        })
        .build(tauri::generate_context!()).expect("Could not build Escuchito desktop application");
    app.run(|handle, event| match event {
        tauri::RunEvent::Ready => show(handle),
        #[cfg(target_os = "macos")]
        tauri::RunEvent::Reopen { .. } => show(handle),
        tauri::RunEvent::Exit => {
            if let Some(state) = handle.try_state::<BridgeState>() {
                if let Ok(bridge) = &state.0 { bridge.shutdown(); }
            }
        }
        _ => {}
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn popup_is_centered_under_tray_and_clamped_to_work_area() {
        let tray = Rect {
            position: PhysicalPosition::new(900, 20).into(),
            size: PhysicalSize::new(24, 24).into(),
        };
        let work_area = tauri::PhysicalRect {
            position: PhysicalPosition::new(0, 25),
            size: PhysicalSize::new(1000, 700),
        };
        assert_eq!(popup_position(tray, PhysicalSize::new(360, 480), work_area), PhysicalPosition::new(640, 48));

        let edge_tray = Rect {
            position: PhysicalPosition::new(995, 700).into(),
            size: PhysicalSize::new(24, 24).into(),
        };
        assert_eq!(popup_position(edge_tray, PhysicalSize::new(360, 480), work_area), PhysicalPosition::new(640, 245));
    }
    #[test]
    fn popup_supports_retina_and_negative_monitor_coordinates() {
        let work_area = tauri::PhysicalRect {
            position: PhysicalPosition::new(-2880, -1540),
            size: PhysicalSize::new(2880, 1500),
        };
        let tray = Rect {
            position: PhysicalPosition::new(-70, -1580).into(),
            size: PhysicalSize::new(48, 48).into(),
        };
        assert_eq!(popup_position(tray, PhysicalSize::new(720, 960), work_area), PhysicalPosition::new(-720, -1528));
        let left_tray = Rect {
            position: PhysicalPosition::new(-2880, -1580).into(),
            size: PhysicalSize::new(48, 48).into(),
        };
        assert_eq!(popup_position(left_tray, PhysicalSize::new(720, 960), work_area), PhysicalPosition::new(-2880, -1528));
    }
    #[test]
    fn only_the_two_bulk_trash_methods_wait_longer_than_30_seconds() {
        // Spec appendix B: the jev methods are gone, and no new method gets more than 30 s.
        for method in ["jev.connect", "jev.test", "ping", "library.audio", "models.download", "export.write"] {
            assert_eq!(timeout_secs(method), 30, "{method}");
        }
        assert_eq!(timeout_secs("transcripts.batch"), 300);
        assert_eq!(timeout_secs("transcripts.empty_deleted"), 300);
    }
    #[test]
    fn escuchito_dev_python_counts_in_a_debug_build_only_and_only_when_not_empty() {
        let py = || Some("/venv/bin/python".to_string());
        assert_eq!(dev_python(true, py()), py());
        assert_eq!(dev_python(true, Some(String::new())), None);
        assert_eq!(dev_python(true, None), None);
        assert_eq!(dev_python(false, py()), None);
    }

}
