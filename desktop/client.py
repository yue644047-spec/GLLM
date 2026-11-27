# -*- coding: utf-8 -*-
"""知识大脑 · 桌面客户端（Knowledge Brain Desktop Client）

职责：
  1. 依赖自检：Neo4j(7688) → MySQL(3306, 可选) → 后端服务(8101)，缺哪个自动拉起哪个
  2. 原生窗口（WebView2 / EdgeChromium）加载后端 Web 界面

两种运行形态：
  A. 开发模式（源码运行）：
     - 后端：clora 解释器 + uvicorn main:app
     - Neo4j：优先 Windows 服务 neo4j，回退 D:\neo4j-gllm 安装脚本
     - MySQL：优先服务 MySQL80/mysql
  B. 便携模式（打包后的 exe，与 release 目录同级的布局）：
     release\
       KnowledgeBrainClient.exe      ← 本程序
       KnowledgeBrain.exe            ← 后端服务 exe
       jdk\                          ← 内嵌 Java（跑 Neo4j）
       neo4j\                        ← 内嵌 Neo4j（含数据 data\）
       mysql\                        ← 内嵌 MySQL（bin\ + my.ini + Data\）
       .env
     客户端依次尝试：已运行实例 → 内嵌实例 → 系统服务。

用法：
  python desktop\client.py                # 一键启动
  python desktop\client.py --no-autostart # 只开窗口
  python desktop\client.py --self-test    # 无窗口自检
  python desktop\client.py --port 8101    # 指定后端端口
"""
import json
import os
import socket
import ssl  # noqa: E402 预加载 _ssl，避免 pythonnet 修改 DLL 搜索路径后加载失败
import subprocess
import sys
import time
import urllib.request

APP_TITLE = "知识大脑 · Knowledge Brain"


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


# Windows 控制台/重定向输出默认 GBK 无法打印 ✔/⚠ 等字符，统一强制 UTF-8
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# 项目根：开发时为源码根；打包后为 exe 所在目录（release 根）
_ROOT = (os.path.dirname(sys.executable) if _is_frozen()
         else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SCRIPTS_DIR = os.path.join(_ROOT, "scripts")
_DESKTOP_DIR = (os.path.join(_ROOT, "desktop") if not _is_frozen()
                else os.path.dirname(sys.executable))
_BACKEND_LOG = os.path.join(_DESKTOP_DIR, "backend.log")


# ---------------------------------------------------------------- 配置
def _load_env() -> dict:
    """与 config.py 同口径读取项目根 .env（只读，不改后端行为）"""
    env = {}
    p = os.path.join(_ROOT, ".env")
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    return env


_ENV = _load_env()


def _default_python() -> str:
    """后端运行解释器（开发模式用）：优先 clora，缺失回退 PATH 中的 python"""
    clora = r"D:\ProgramData\anaconda3\envs\clora\python.exe"
    return clora if os.path.isfile(clora) else "python"


def _bundled(path: str) -> str:
    """便携包内嵌组件路径（存在则返回，否则空串）"""
    p = os.path.join(_ROOT, path)
    return p if os.path.isfile(p) else ""


def _default_neo4j_bin() -> str:
    """Neo4j 启动脚本：内嵌 → .env → 本机安装"""
    b = _bundled(os.path.join("neo4j", "bin", "neo4j.bat"))
    if b:
        return b
    if _ENV.get("NEO4J_BIN"):
        return _ENV["NEO4J_BIN"]
    candidate = r"D:\neo4j-gllm\bin\neo4j.bat"
    return candidate if os.path.isfile(candidate) else ""


def _default_jdk() -> str:
    """内嵌 JDK 根目录（存在则返回，否则空串）"""
    java = _bundled(os.path.join("jdk", "bin", "java.exe"))
    if java:
        return os.path.dirname(os.path.dirname(java))
    return ""


def _default_mysqld() -> str:
    return _bundled(os.path.join("mysql", "bin", "mysqld.exe"))


def _default_myini() -> str:
    return _bundled(os.path.join("mysql", "my.ini"))


# 端口与地址（可用命令行覆盖）
HOST = "127.0.0.1"
PORT = int(_ENV.get("PORT", "8101"))


def base_url() -> str:
    return f"http://{HOST}:{PORT}"


# ---------------------------------------------------------------- 授权验证
# 客户端只内嵌公钥（Ed25519）：能验证 license.lic，但无法签发/伪造。
LICENSE_PUBKEY_HEX = "67c2367b3a0856e75e71c5aea6fdcbb779d9a841dc34a1d6016119818f75bffe"
LICENSE_FILE = os.path.join(_ROOT, "license.lic")


def check_license() -> dict:
    """读取程序目录下 license.lic 并验证签名与有效期（软授权，不阻断运行）。"""
    if not os.path.isfile(LICENSE_FILE):
        return {"ok": False, "payload": None,
                "error": "未找到 license.lic（未授权，演示模式）",
                "expired": False, "days_left": None}
    try:
        from license_tool import licgen
    except Exception as e:
        return {"ok": False, "payload": None,
                "error": f"授权验证模块不可用：{e}",
                "expired": False, "days_left": None}
    try:
        with open(LICENSE_FILE, encoding="utf-8") as f:
            return licgen.verify_license(f.read(), LICENSE_PUBKEY_HEX)
    except Exception as e:
        return {"ok": False, "payload": None, "error": str(e),
                "expired": False, "days_left": None}


def _lic_summary(result: dict) -> str:
    """把授权验证结果转成一行中文摘要。"""
    if not result.get("ok"):
        return result.get("error", "授权无效")
    p = result["payload"]
    name = p.get("customer", "?")
    if result.get("expired"):
        return f"授权已过期：{name}（到期 {p.get('expires')}）"
    if p.get("expires"):
        return f"授权有效：{name}，至 {p.get('expires')}，剩余 {result.get('days_left')} 天"
    return f"授权有效：{name}（永久）"


def _warn_box(msg: str):
    """弹出警告对话框（软授权提示，不阻断进程）。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, APP_TITLE + " · 授权提示", 0x30)
    except Exception:
        pass


def _acquire_single_instance() -> bool:
    """Windows 命名互斥锁：同一用户下只允许一个客户端实例"""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW(None, False, "Global\\KnowledgeBrainClientMutex")
        return kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return True


# ---------------------------------------------------------------- 激活页
_ACTIVATE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>激活</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: "Microsoft YaHei", sans-serif; background: #0f172a; color: #e2e8f0;
         display: flex; justify-content: center; align-items: center; height: 100vh; }
  .card { width: 460px; background: #1e293b; border-radius: 14px; padding: 32px; }
  h1 { font-size: 20px; margin-bottom: 6px; }
  .sub { color: #94a3b8; font-size: 12px; margin-bottom: 22px; line-height: 1.6; }
  textarea { width: 100%; height: 84px; background: #0f172a; border: 1px solid #334155;
             color: #7dd3fc; border-radius: 8px; padding: 10px; font-family: Consolas, monospace;
             font-size: 12px; resize: none; }
  .row { display: flex; gap: 10px; margin-top: 16px; }
  button { flex: 1; border: 0; border-radius: 8px; padding: 10px; font-size: 14px; cursor: pointer; }
  .primary { background: #2563eb; color: #fff; }
  .ghost { background: #334155; color: #e2e8f0; }
  button:hover { filter: brightness(1.12); }
  #status { font-size: 13px; margin-top: 14px; min-height: 18px; color: #34d399; }
  #status.err { color: #f87171; }
  .tip { color: #64748b; font-size: 11px; margin-top: 18px; line-height: 1.7; }
</style>
</head>
<body>
<div class="card">
  <h1>🔑 知识大脑 · 软件激活</h1>
  <div class="sub">未检测到有效授权。请输入 License 生成器签发的序列号（KB2-...），
  或把 .lic 授权文件放到程序目录后重启。</div>
  <textarea id="serial" placeholder="粘贴序列号，如 KB2-XXXXX-XXXXX-..."></textarea>
  <div class="row">
    <button class="primary" onclick="doActivate()">立即激活</button>
    <button class="ghost" onclick="demo()">演示模式继续</button>
  </div>
  <div id="status"></div>
  <div class="tip">序列号与 .lic 文件等价；激活成功后自动进入系统。
  演示模式仅做提示，不限制功能。</div>
</div>
<script>
var MAIN_URL = "http://127.0.0.1:8101/brain";
function setStatus(msg, isErr) {
  var s = document.getElementById('status');
  s.textContent = msg;
  s.className = isErr ? 'err' : '';
}
async function doActivate() {
  var serial = document.getElementById('serial').value.trim();
  if (!serial) { setStatus('请先粘贴序列号', true); return; }
  setStatus('正在验证…');
  try {
    var r = await pywebview.api.activate(serial);
    if (r.ok) {
      setStatus('激活成功，正在进入系统…');
      setTimeout(function () { window.location.href = MAIN_URL; }, 1200);
    } else {
      setStatus(r.msg, true);
    }
  } catch (e) { setStatus('激活失败：' + e, true); }
}
function demo() { window.location.href = MAIN_URL; }
</script>
</body>
</html>"""


class _ActivateApi:
    """激活页 js_api：验证序列号并写入 license.lic"""

    def activate(self, serial: str) -> dict:
        serial = (serial or "").strip()
        if not serial:
            return {"ok": False, "msg": "请输入序列号"}
        try:
            from license_tool import licgen
            v = licgen.verify_license(serial, LICENSE_PUBKEY_HEX)
        except Exception as e:
            return {"ok": False, "msg": f"验证模块不可用：{e}"}
        if not v["ok"]:
            return {"ok": False, "msg": v["error"]}
        if v["expired"]:
            return {"ok": False, "msg": f"授权已于 {v['payload']['expires']} 过期"}
        try:
            with open(LICENSE_FILE, "w", encoding="utf-8") as f:
                f.write(serial)
            return {"ok": True, "msg": "激活成功"}
        except Exception as e:
            return {"ok": False, "msg": f"写入授权文件失败：{e}"}


# ---------------------------------------------------------------- 日志
def log(msg: str):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    try:
        print(line)
        sys.stdout.flush()
    except Exception:
        pass
    try:
        with open(_BACKEND_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 探测
def tcp_ready(host: str, port: int, timeout: float = 1.2) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def http_get(path: str, timeout: float = 5):
    """返回 (status, body)；失败返回 (None, 错误信息)"""
    try:
        with urllib.request.urlopen(base_url() + path, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except Exception as e:
        return None, str(e)


def _wait(desc: str, ok_fn, timeout_s: int, interval: float = 2.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if ok_fn():
            log(f"✔ {desc} 就绪")
            return True
        time.sleep(interval)
    log(f"✘ {desc} 超时（{timeout_s}s）")
    return False


def _run_cmd(args: list, cwd: str = None, env: dict = None) -> int:
    """执行外部命令（容错：失败只返回非零码，不抛异常）"""
    try:
        r = subprocess.run(args, capture_output=True, text=True, cwd=cwd, env=env,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        return r.returncode
    except Exception as e:
        log(f"命令执行异常 {args[:2]}…: {e}")
        return -1


def _spawn(args: list, cwd: str, env: dict = None, stdout=None):
    """分离进程启动（随系统独立存活，与客户端生命周期解耦）"""
    return subprocess.Popen(
        args, cwd=cwd, env=env, stdout=stdout, stderr=subprocess.STDOUT,
        creationflags=(subprocess.CREATE_NO_WINDOW
                       | subprocess.DETACHED_PROCESS
                       | subprocess.CREATE_NEW_PROCESS_GROUP),
        close_fds=True,
    )


# ---------------------------------------------------------------- 依赖拉起
def ensure_neo4j() -> bool:
    if tcp_ready("127.0.0.1", 7688):
        log("✔ Neo4j 已运行（7688）")
        return True
    log("Neo4j 未运行，正在启动…")
    neo4j_bin = _default_neo4j_bin()
    env = dict(os.environ)
    jdk = _default_jdk()
    if jdk:
        env["JAVA_HOME"] = jdk
    if neo4j_bin:
        # 脚本/便携模式：console 子命令前台运行（分离进程拉起，.bat 需经 cmd 调用）
        log(f"使用 Neo4j 脚本启动：{neo4j_bin}" + (f"（JAVA_HOME={jdk}）" if jdk else ""))
        home = os.path.dirname(os.path.dirname(neo4j_bin))
        try:
            _spawn(["cmd", "/c", neo4j_bin, "console"], cwd=home, env=env)
        except Exception as e:
            log(f"Neo4j 脚本启动失败：{e}")
    else:
        # 无脚本：尝试 Windows 服务（服务名 neo4j）
        _run_cmd(["sc", "start", "neo4j"])
    return _wait("Neo4j(bolt 7688)", lambda: tcp_ready("127.0.0.1", 7688), 150)


def ensure_mysql() -> bool:
    """MySQL 是可选依赖（图谱镜像/全文检索），失败仅告警不阻断"""
    if tcp_ready("127.0.0.1", 3306):
        log("✔ MySQL 已运行（3306）")
        return True
    log("MySQL 未运行，尝试启动…")
    mysqld = _default_mysqld()
    myini = _default_myini()
    if mysqld and myini:
        log(f"使用内嵌 MySQL：{mysqld}")
        try:
            # cwd 必须是 mysql 根目录（my.ini 中 basedir/datadir 为相对路径）
            _spawn([mysqld, f"--defaults-file={myini}"],
                   cwd=os.path.dirname(os.path.dirname(mysqld)))
        except Exception as e:
            log(f"内嵌 MySQL 启动失败：{e}")
    else:
        _run_cmd(["net", "start", "MySQL80"]) or _run_cmd(["net", "start", "mysql"])
    ok = _wait("MySQL(3306)", lambda: tcp_ready("127.0.0.1", 3306), 90, interval=3.0)
    if not ok:
        log("⚠ MySQL 未能启动（可选组件：图谱检索功能不可用，其余功能正常）")
    return ok


def _backend_alive() -> bool:
    """后端存活判定：/health 200 且返回体含大脑特有字段 mode（防外来服务占用端口误判）"""
    status, body = http_get("/health", timeout=3)
    return status == 200 and '"mode"' in body


def ensure_backend() -> bool:
    if _backend_alive():
        log(f"✔ 后端服务已运行（{base_url()}）")
        return True
    log(f"后端服务未运行，正在启动（{base_url()}）…")
    log_file = open(_BACKEND_LOG, "ab", buffering=0)
    try:
        bexe = _bundled("KnowledgeBrain.exe")
        if bexe:
            log(f"使用后端 exe：{bexe}")
            _spawn([bexe], cwd=_ROOT, stdout=log_file)
        else:
            log("开发模式：uvicorn main:app")
            _spawn([_default_python(), "-X", "utf8", "-m", "uvicorn", "main:app",
                    "--host", HOST, "--port", str(PORT)],
                   cwd=_SCRIPTS_DIR, stdout=log_file)
    except Exception as e:
        log(f"后端启动失败：{e}")
        log_file.close()
        return False
    ok = _wait("后端服务", _backend_alive, 120)
    log_file.close()
    return ok


# ---------------------------------------------------------------- 主流程
def main():
    import argparse
    ap = argparse.ArgumentParser(description="知识大脑桌面客户端")
    ap.add_argument("--port", type=int, default=None, help="后端端口（默认取 .env 的 PORT）")
    ap.add_argument("--no-autostart", action="store_true", help="不自动启动缺失依赖")
    ap.add_argument("--self-test", action="store_true", help="无窗口自检模式")
    args = ap.parse_args()

    global PORT
    if args.port:
        PORT = args.port

    print("=" * 56)
    print("  知识大脑 · Knowledge Brain 桌面客户端")
    print("=" * 56)

    if args.self_test:
        _self_test(args)
        return

    # 单实例互斥：已有实例运行时直接退出
    if not _acquire_single_instance():
        print("已有知识大脑客户端在运行，本实例退出。")
        _warn_box("知识大脑客户端已在运行。\n请查看任务栏/系统托盘中的现有窗口。")
        sys.exit(0)

    # 授权校验（软授权：无效/过期时窗口内提供激活页，可演示模式继续）
    _lic = check_license()
    if _lic.get("ok"):
        log("✔ " + _lic_summary(_lic))
    else:
        log("⚠ " + _lic.get("error", "授权无效") + "（将显示激活页）")

    if not args.no_autostart:
        log("—— 依赖自检与自动启动 ——")
        if not ensure_neo4j():
            _fatal("Neo4j 未能启动。\n请查看 backend.log，或运行 start.bat 手动排查。")
        ensure_mysql()  # 可选，失败仅告警
        if not ensure_backend():
            _fatal(f"后端服务未能启动（{base_url()}）。\n请查看 backend.log，或运行 start.bat 手动排查。")
    else:
        if not _backend_alive():
            _fatal(f"后端服务未运行（{base_url()}），且已指定 --no-autostart。\n请先启动后端再打开客户端。")

    log("正在打开主窗口…")
    _open_window(_lic)


def _open_window(lic_result: dict = None):
    try:
        import webview  # noqa: WPS433
    except Exception as e:
        _fatal(f"缺少桌面客户端依赖：{e}\n请安装：pip install pywebview pythonnet")
        return
    try:
        if lic_result and lic_result.get("ok"):
            # 已授权：直接打开主界面，标题带客户名
            title = APP_TITLE + " · " + lic_result["payload"].get("customer", "")
            webview.create_window(
                title,
                f"{base_url()}/brain",
                width=1440, height=900, min_size=(1024, 680),
                confirm_close=False,
            )
        else:
            # 未授权：窗口内显示激活页（激活成功后自动跳转主界面）
            html = _ACTIVATE_HTML.replace(
                'var MAIN_URL = "http://127.0.0.1:8101/brain";',
                f'var MAIN_URL = "{base_url()}/brain";')
            webview.create_window(
                APP_TITLE + " · 激活",
                html=html,
                js_api=_ActivateApi(),
                width=560, height=480, min_size=(480, 420),
                confirm_close=False,
            )
        webview.start(gui="edgechromium", debug=False, private_mode=False)
    except Exception as e:
        _fatal(f"窗口创建失败：{e}\n可先用浏览器打开 {base_url()}/brain 使用 Web 版。")


def _fatal(msg: str):
    log("✘ " + msg.replace("\n", " | "))
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, APP_TITLE, 0x10)  # MB_ICONERROR
    except Exception:
        pass
    sys.exit(1)


def _self_test(args):
    """无窗口自检：逐项探测并输出结果（不启动 GUI）"""
    items = [
        ("Neo4j(7688)", lambda: tcp_ready("127.0.0.1", 7688)),
        ("MySQL(3306)", lambda: tcp_ready("127.0.0.1", 3306)),
        ("后端服务", _backend_alive),
        ("Web 前端", lambda: http_get("/brain", timeout=3)[0] == 200),
    ]
    all_ok = True
    lic_result = check_license()
    print(f"  [{'✔' if lic_result['ok'] else '✘'}] License: {_lic_summary(lic_result)}")
    log("自检 License: " + _lic_summary(lic_result))
    all_ok = all_ok and lic_result["ok"]
    for name, fn in items:
        ok = fn()
        print(f"  [{'✔' if ok else '✘'}] {name}")
        log(f"自检 {name}: {'OK' if ok else 'FAIL'}")
        all_ok = all_ok and ok
    print("  python 解释器:", _default_python())
    print("  内嵌 Neo4j:", _default_neo4j_bin() or "(无)")
    print("  内嵌 JDK:", _default_jdk() or "(无)")
    print("  内嵌 MySQL:", _default_mysqld() or "(无)")
    print("  后端 exe:", _bundled("KnowledgeBrain.exe") or "(无)")
    try:
        import webview
        import clr
        print("  [✔] pywebview / pythonnet 已安装")
        log("自检 pywebview/pythonnet: OK")
    except Exception as e:
        print(f"  [✘] pywebview / pythonnet 缺失: {e}")
        log(f"自检 pywebview/pythonnet: FAIL -> {e}")
        all_ok = False
    print("自检结论:", "全部就绪" if all_ok else "存在缺失项")
    log("自检结论: " + ("全部就绪" if all_ok else "存在缺失项"))
    sys.exit(0 if all_ok else 2)


if __name__ == "__main__":
    main()
