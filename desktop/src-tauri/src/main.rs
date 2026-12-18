// 衡枢 HENGSHU 桌面端：安装向导 + 启动器
// 职责：环境检测（docker）→ 执行一键安装脚本（输出流式推前端）→ 服务管理 → 打开控制台
// release 必须是 GUI 子系统——否则 Windows 会额外分配一个「衡枢HENGSHU」控制台窗口，
// 用户关掉它就连带杀掉程序
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Serialize;
use std::collections::BTreeMap;
use std::io::{BufRead, BufReader, Read};
use std::process::{Command, Stdio};
use tauri::{AppHandle, Emitter, Manager};

// 子进程输出逐行转发到前端日志事件。
// Windows 中文区 PowerShell 输出是 GBK 而非 UTF-8——BufRead::lines() 的 UTF-8 解码
// 遇到 GBK 字节直接报错，配合 map_while(Result::ok) 会在第一行中文处静默截断（「死寂」根因之一）。
// 逐字节按行读，UTF-8 失败时回退 GBK 解码。
fn stream_lines<R: Read + Send + 'static>(r: R, win: AppHandle) -> std::thread::JoinHandle<()> {
    std::thread::spawn(move || {
        let mut br = BufReader::new(r);
        loop {
            let mut buf = Vec::new();
            match br.read_until(b'\n', &mut buf) {
                Ok(0) => break,
                Ok(_) => {
                    let line = match String::from_utf8(buf.clone()) {
                        Ok(s) => s,
                        Err(_) => encoding_rs::GBK.decode(&buf).0.into_owned(),
                    };
                    let _ = win.emit("install-log", line.trim_end().to_string());
                }
                Err(_) => break,
            }
        }
    })
}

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
    // 主程序页面 = 控制台本体：整窗导航过去（navigate 是官方 API，比 eval(location) 可靠）
    let win = app.get_webview_window("main").ok_or("no main window")?;
    let url = url::Url::parse("http://127.0.0.1:8080").map_err(|e: url::ParseError| e.to_string())?;
    win.navigate(url).map_err(|e| e.to_string())?;
    let _ = win.show();
    let _ = win.set_focus();
    Ok(())
}

#[tauri::command]
fn show_main(app: AppHandle) -> Result<(), String> {
    // 窗口初始 visible:false（避免已装平台用户看到向导闪屏）——判定完成后由前端调用显示
    let win = app.get_webview_window("main").ok_or("no main window")?;
    win.show().map_err(|e| e.to_string())?;
    let _ = win.set_focus();
    Ok(())
}

#[tauri::command]
fn install_docker(app: AppHandle) -> Result<(), String> {
    let win = app.clone();
    std::thread::spawn(move || {
        let emit = |l: String| { let _ = win.emit("install-log", l); };
        let done = |code: i32| { let _ = win.emit("docker-install-done", code); };
        #[cfg(target_os = "windows")]
        {
            emit("==> 下载 Docker Desktop 安装器（约 500MB）…".into());
            let tmp = std::env::temp_dir().join("DockerDesktopInstaller.exe");
            let mut dl = Command::new("curl.exe");
            dl.args(["-fSL", "--ssl-no-revoke", "--retry", "3", "-o"])
              .arg(&tmp)
              .arg("https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe")
              .stdout(Stdio::null()).stderr(Stdio::null());
            #[cfg(target_os = "windows")]
            {
                use std::os::windows::process::CommandExt;
                dl.creation_flags(0x08000000);
            }
            // 进度心跳：每 2 秒报一次已下载体积，让用户看得见活
            let tmp_probe = tmp.clone();
            let win_probe = win.clone();
            let stop_flag = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
            let stop2 = stop_flag.clone();
            let heartbeat = std::thread::spawn(move || {
                let mut last_mb = u64::MAX;
                while !stop2.load(std::sync::atomic::Ordering::Relaxed) {
                    std::thread::sleep(std::time::Duration::from_secs(2));
                    let mb = std::fs::metadata(&tmp_probe).map(|m| m.len() >> 20).unwrap_or(0);
                    if mb != last_mb {
                        let _ = win_probe.emit("install-log", format!("    …已下载 {mb} MB"));
                        last_mb = mb;
                    }
                }
            });
            let spawned = dl.spawn();
            let result = match spawned {
                Ok(mut child) => child.wait().map(|s| s.success()).unwrap_or(false),
                Err(_) => false,
            };
            stop_flag.store(true, std::sync::atomic::Ordering::Relaxed);
            let _ = heartbeat.join();
            match result {
                true => {
                    emit("✓ 下载完成，启动安装器（会弹 UAC 授权框，请允许）…".into());
                    match Command::new(&tmp).spawn() {
                        Ok(_) => {
                            emit("安装器已打开：按向导装完并启动 Docker Desktop，然后回来点「重新检测」。".into());
                            done(0);
                        }
                        Err(e) => { emit(format!("[×] 安装器启动失败: {e}")); done(-1); }
                    }
                }
                false => { emit("[×] 下载失败——检查网络后重试".into()); done(-1); }
            }
        }
        #[cfg(not(target_os = "windows"))]
        {
            emit("==> 一键安装 Docker（即将弹出系统授权框，请输入密码允许）…".into());
            let script = "curl -fsSL https://get.docker.com | bash && \
                          (systemctl enable --now docker 2>/dev/null || service docker start || true) && \
                          usermod -aG docker $(logname 2>/dev/null || echo $SUDO_USER)";
            let mut c = Command::new("pkexec");
            c.args(["bash", "-c", script]).stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
            match c.spawn() {
                Ok(mut child) => {
                    if let Some(e) = child.stderr.take() { stream_lines(e, win.clone()); }
                    if let Some(o) = child.stdout.take() {
                        let w2 = win.clone();
                        let mut br = BufReader::new(o);
                        loop {
                            let mut buf = Vec::new();
                            match br.read_until(b'\n', &mut buf) {
                                Ok(0) => break,
                                Ok(_) => {
                                    let line = match String::from_utf8(buf.clone()) {
                                        Ok(s) => s,
                                        Err(_) => encoding_rs::GBK.decode(&buf).0.into_owned(),
                                    };
                                    let _ = w2.emit("install-log", line.trim_end().to_string());
                                }
                                Err(_) => break,
                            }
                        }
                    }
                    match child.wait() {
                        Ok(st) if st.success() => {
                            emit("✓ Docker 安装完成。当前用户已加入 docker 组——注销重登后生效；点「重新检测」。".into());
                            done(0);
                        }
                        _ => { emit("[×] 安装未完成（可能取消了授权）".into()); done(-1); }
                    }
                }
                Err(e) => {
                    emit(format!("[×] pkexec 不可用({e})——请手动执行: curl -fsSL https://get.docker.com | sudo bash"));
                    done(-1);
                }
            }
        }
    });
    Ok(())
}

#[tauri::command]
fn start_docker(app: AppHandle) -> Result<(), String> {
    let win = app.clone();
    std::thread::spawn(move || {
        let emit = |l: String| { let _ = win.emit("install-log", l); };
        let done = |code: i32| { let _ = win.emit("docker-install-done", code); };
        #[cfg(target_os = "windows")]
        {
            emit("==> 启动 Docker Desktop（首次初始化需 1-3 分钟）…".into());
            // 安装路径三路探测：默认路径 → 注册表卸载项 InstallLocation → where docker 反推
            fn find_docker_desktop() -> Option<std::path::PathBuf> {
                let default = std::path::PathBuf::from(r"C:\Program Files\Docker\Docker\Docker Desktop.exe");
                if default.exists() { return Some(default); }
                // 注册表：HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Docker Desktop
                if let Some(out) = run_silent({
                    let mut c = Command::new("reg");
                    c.args(["query", r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Docker Desktop",
                            "/v", "InstallLocation"]);
                    c
                }) {
                    if let Some(line) = out.lines().find(|l| l.contains("InstallLocation")) {
                        if let Some(dir) = line.split("REG_SZ").nth(1) {
                            let p = std::path::PathBuf::from(dir.trim()).join("Docker Desktop.exe");
                            if p.exists() { return Some(p); }
                        }
                    }
                }
                // where docker → <root>\resources\bin\docker.exe 反推根目录
                if let Some(out) = run_silent({
                    let mut c = Command::new("where.exe");
                    c.arg("docker");
                    c
                }) {
                    if let Some(first) = out.lines().next() {
                        if let Some(root) = std::path::Path::new(first.trim()).parent()
                            .and_then(|p| p.parent()).and_then(|p| p.parent()) {
                            let p = root.join("Docker Desktop.exe");
                            if p.exists() { return Some(p); }
                        }
                    }
                }
                None
            }
            let p = match find_docker_desktop() {
                Some(p) => p,
                None => {
                    emit("[×] 找不到 Docker Desktop.exe（默认路径/注册表/where docker 三路均落空）——请手动从开始菜单启动 Docker Desktop，然后点「重新检测」".into());
                    done(-1);
                    return;
                }
            };
            emit(format!("    路径: {}", p.display()));
            match Command::new(&p).spawn() {
                Ok(_) => {
                    // 轮询等守护就绪（最多 3 分钟），每 15 秒报一次心跳
                    for i in 0..36 {
                        std::thread::sleep(std::time::Duration::from_secs(5));
                        if check_docker().running { emit("✓ Docker 已就绪".into()); done(0); return; }
                        if (i + 1) % 3 == 0 {
                            emit(format!("    …等待 Docker 就绪（{}s）", (i + 1) * 5));
                        }
                    }
                    emit("[!] Docker Desktop 还在初始化——稍等后点「重新检测」".into());
                    done(1);
                }
                Err(e) => { emit(format!("[×] 启动失败: {e}（路径 {}）", p.display())); done(-1); }
            }
        }
        #[cfg(not(target_os = "windows"))]
        {
            emit("==> 启动 docker 服务（可能弹授权框）…".into());
            let mut c = Command::new("pkexec");
            c.args(["bash", "-c", "systemctl start docker 2>/dev/null || service docker start"]);
            match run_silent(c) {
                Some(_) => { emit("✓ docker 服务已启动".into()); done(0); }
                None => { emit("[×] 启动失败——可能取消了授权或服务异常".into()); done(-1); }
            }
        }
    });
    Ok(())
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

        // 安装目录落注册表——卸载钩子据此清平台目录（cleanup.ps1 读取）
        #[cfg(target_os = "windows")]
        {
            let mut reg = Command::new("reg");
            reg.args(["add", r"HKCU\SOFTWARE\HENGSHU", "/v", "InstallDir", "/t", "REG_SZ", "/d", &dir, "/f"]);
            let _ = run_silent(reg);
        }

        #[cfg(target_os = "windows")]
        let mut cmd = {
            // 教训：不要用 "& script *>&1 | Tee-Object" 的 -Command 包装——PowerShell 管道在
            // 输出重定向到非 TTY 时按批缓冲，用户看到的就是「第一行后死寂」。
            // 直接 -File 跑：Write-Host/信息流即时进管道；脚本自身 Start-Transcript 已落盘日志。
            let script = res_dir.join("install.ps1");
            let mut c = Command::new("powershell");
            c.args(["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"])
             .arg(&script)
             .env("HS_SOURCE", &source)
             .env("HS_DIR", &dir)
             // stdin 必须置 null——继承 stdin 时 powershell 脚本结束后会等 stdin EOF，
             // 进程赖着不走（用户看到「安装完还有个 PowerShell 在跑，关 APP 才退」）
             .stdin(Stdio::null())
             .stdout(Stdio::piped()).stderr(Stdio::piped());
            if with_image { c.env("HS_WITH_IMAGE_SERVER", "1"); }
            c
        };
        #[cfg(not(target_os = "windows"))]
        let mut cmd = {
            let script = res_dir.join("install.sh");
            let mut c = Command::new("bash");
            c.arg(script).arg("--dir").arg(&dir)
             .env("HS_SOURCE", &source)
             .stdin(Stdio::null())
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
                if let Some(e) = child.stderr.take() { stream_lines(e, win.clone()); }
                if let Some(o) = child.stdout.take() {
                    let w2 = win.clone();
                    let mut br = BufReader::new(o);
                    loop {
                        let mut buf = Vec::new();
                        match br.read_until(b'\n', &mut buf) {
                            Ok(0) => break,
                            Ok(_) => {
                                let line = match String::from_utf8(buf.clone()) {
                                    Ok(s) => s,
                                    Err(_) => encoding_rs::GBK.decode(&buf).0.into_owned(),
                                };
                                let _ = w2.emit("install-log", line.trim_end().to_string());
                            }
                            Err(_) => break,
                        }
                    }
                }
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
            services_toggle, open_console, show_main, run_install,
            install_docker, start_docker
        ])
        .run(tauri::generate_context!())
        .expect("error while running 衡枢 HENGSHU desktop");
}
