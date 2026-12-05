// 衡枢 HENGSHU 桌面端：安装向导 + 启动器
// 职责：环境检测（docker）→ 执行一键安装脚本（输出流式推前端）→ 服务管理 → 打开控制台
use serde::Serialize;
use std::collections::BTreeMap;
use std::io::{BufRead, BufReader};
use std::process::{Command, Stdio};
use tauri::{AppHandle, Emitter, Manager};

const CONSOLE_HEALTHZ: &str = "http://127.0.0.1:8080/api/healthz";
const SERVICES: [&str; 4] = ["hengshu-redis", "hengshu-console", "hengshu-router", "hengshu-hse"];

#[derive(Serialize)]
struct DockerState { installed: bool, running: bool, version: String }

#[derive(Serialize)]
struct PlatformState { running: bool, version: String, services: BTreeMap<String, bool> }

fn run_silent(mut cmd: Command) -> Option<String> {
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }
    let out = cmd.output().ok()?;
    if out.status.success() { Some(String::from_utf8_lossy(&out.stdout).trim().to_string()) } else { None }
}

#[tauri::command]
fn check_docker() -> DockerState {
    let v = run_silent({
        let mut c = Command::new("docker");
        c.args(["version", "--format", "{{.Server.Version}}"]);
        c
    });
    match v {
        Some(ver) => DockerState { installed: true, running: true, version: ver },
        None => {
            // version 失败：可能未装（找不到命令）或装了没跑——再探 compose 之外的轻命令区分
            let mut c2 = Command::new("docker");
            c2.arg("--version");
            let installed = run_silent(c2).is_some();
            DockerState { installed, running: false, version: String::new() }
        }
    }
}

fn container_running(name: &str) -> bool {
    let mut c = Command::new("docker");
    c.args(["inspect", "-f", "{{.State.Running}}", name]);
    matches!(run_silent(c), Some(s) if s.trim() == "true")
}

#[tauri::command]
fn check_platform() -> PlatformState {
    let mut services = BTreeMap::new();
    for s in SERVICES { services.insert(s.to_string(), container_running(s)); }
    // console 健康检查（小 HTTP GET，纯 std 实现避免引 http 依赖）
    let mut version = String::new();
    let mut running = false;
    if let Ok(mut stream) = std::net::TcpStream::connect("127.0.0.1:8080") {
        use std::io::{Read, Write};
        let _ = stream.set_read_timeout(Some(std::time::Duration::from_secs(3)));
        if stream.write_all(b"GET /api/healthz HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").is_ok() {
            let mut buf = String::new();
            if stream.read_to_string(&mut buf).is_ok() && buf.contains("\"ok\":true") {
                running = true;
                if let Some(i) = buf.find("\"version\":\"") {
                    let rest = &buf[i + 11..];
                    if let Some(j) = rest.find('"') { version = rest[..j].to_string(); }
                }
            }
        }
    }
    PlatformState { running, version, services }
}

#[tauri::command]
fn default_install_dir() -> String {
    let home = std::env::var("USERPROFILE")
        .or_else(|_| std::env::var("HOME"))
        .unwrap_or_else(|_| "~".into());
    let sep = if cfg!(windows) { "\\" } else { "/" };
    format!("{home}{sep}hengshu")
}

#[tauri::command]
fn services_toggle(start: bool) -> bool {
    let op = if start { "start" } else { "stop" };
    let mut all = true;
    for s in SERVICES {
        let mut c = Command::new("docker");
        c.args([op, s]);
        all &= run_silent(c).is_some();
    }
    all
}

#[tauri::command]
fn open_console(app: AppHandle) -> Result<(), String> {
    // 直接把主窗口导航到控制台（同进程 webview，保持桌面图标入口）
    let win = app.get_webview_window("main").ok_or("no main window")?;
    win.eval("window.location.replace('http://127.0.0.1:8080')").map_err(|e| e.to_string())
}

#[tauri::command]
fn run_install(app: AppHandle, dir: String, source: String, with_image: bool) -> Result<(), String> {
    let res_dir = app.path().resource_dir().map_err(|e| e.to_string())?
        .join("resources");
    let win = app.clone();

    std::thread::spawn(move || {
        let emit = |line: String| { let _ = win.emit("install-log", line); };
        let done = |code: i32| { let _ = win.emit("install-done", code); };
        emit(format!("==> 衡枢 HENGSHU 安装开始（源：{}）", source));

        #[cfg(target_os = "windows")]
        let mut cmd = {
            let script = res_dir.join("install.ps1");
            let log = std::env::temp_dir().join("hengshu-install-wrapper.log");
            let _ = std::fs::remove_file(&log);
            let img = if with_image { " -WithImage" } else { "" };
            let args = format!(
                "$env:HS_SOURCE='{source}'; $env:HS_DIR='{dir}'; \
                 & '{script}' -Dir '{dir}'{img} *>&1 | Tee-Object -FilePath '{log}'",
                script = script.display(),
                log = log.display(),
            );
            let mut c = Command::new("powershell");
            c.args(["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", &args])
             .stdout(Stdio::piped()).stderr(Stdio::piped());
            c
        };
        #[cfg(not(target_os = "windows"))]
        let mut cmd = {
            let script = res_dir.join("install.sh");
            let mut c = Command::new("bash");
            c.arg(script).arg("--dir").arg(&dir)
             .env("HS_SOURCE", &source)
             .stdout(Stdio::piped()).stderr(Stdio::piped());
            if with_image { c.arg("--with-image-server"); }
            c
        };

        #[cfg(target_os = "windows")]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x08000000);
        }

        match cmd.spawn() {
            Ok(mut child) => {
                let out = child.stdout.take();
                let err = child.stderr.take();
                let w2 = win.clone();
                let t = std::thread::spawn(move || {
                    if let Some(e) = err {
                        for line in BufReader::new(e).lines().map_while(Result::ok) {
                            let _ = w2.emit("install-log", line);
                        }
                    }
                });
                if let Some(o) = out {
                    for line in BufReader::new(o).lines().map_while(Result::ok) {
                        emit(line);
                    }
                }
                let _ = t.join();
                match child.wait() {
                    Ok(st) => {
                        let code = st.code().unwrap_or(-1);
                        emit(if code == 0 { "[✓] 安装脚本执行完成".into() }
                             else { format!("[×] 安装脚本退出码 {code}") });
                        done(code);
                    }
                    Err(e) => { emit(format!("[×] 等待安装进程失败: {e}")); done(-1); }
                }
            }
            Err(e) => { emit(format!("[×] 无法启动安装进程: {e}")); done(-1); }
        }
    });
    Ok(())
}

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            check_docker, check_platform, default_install_dir,
            services_toggle, open_console, run_install
        ])
        .run(tauri::generate_context!())
        .expect("error while running 衡枢 HENGSHU desktop");
}
