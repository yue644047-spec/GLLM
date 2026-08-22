# -*- coding: utf-8 -*-
"""知识大脑一键备份

- Neo4j：停止服务 → neo4j-admin database dump neo4j → 重启服务
        （社区版 dump 仅支持离线，停止期间约 30~60 秒）
- MySQL：mysqldump --single-transaction 在线导出 brain_kg（无需停机）
- 归档至 backups\\backup_YYYYmmdd_HHMMSS\\，默认保留最近 7 份（按目录名排序）

用法:
  python scripts\\backup.py                 # 完整备份
  python scripts\\backup.py --keep 14       # 保留最近 14 份
  python scripts\\backup.py --skip-mysql    # 跳过 MySQL
"""
import argparse
import os
import socket
import subprocess
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from config import Config  # noqa: E402

BACKUP_ROOT = os.path.join(_ROOT, "backups")


def log(msg: str):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}")
    sys.stdout.flush()


def tcp_ready(host: str, port: int, timeout: float = 1.5) -> bool:
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def wait_port(port: int, up: bool, timeout_s: int, interval: float = 3.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if tcp_ready("127.0.0.1", port) == up:
            return True
        time.sleep(interval)
    return False


def _find(candidates):
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return ""


def find_neo4j_admin() -> str:
    return _find([
        os.environ.get("NEO4J_ADMIN", ""),
        r"D:\neo4j-gllm\bin\neo4j-admin.bat",
        os.path.join(_ROOT, "release", "neo4j", "bin", "neo4j-admin.bat"),
    ])


def find_mysqldump() -> str:
    return _find([
        os.environ.get("MYSQLDUMP", ""),
        r"C:\Program Files\MySQL\MySQL Server 8.0\bin\mysqldump.exe",
        os.path.join(_ROOT, "release", "mysql", "bin", "mysqldump.exe"),
    ])


def _run(args, timeout=600):
    """执行外部命令，输出写临时日志（避免管道 reader 线程异常）"""
    import tempfile
    log_file = os.path.join(tempfile.gettempdir(), "kb_backup_cmd.log")
    try:
        with open(log_file, "ab") as f:
            f.write(("\n=== CMD: " + " ".join(args[:4]) + " ...\n").encode("utf-8", "replace"))
            return subprocess.run(args, stdout=f, stderr=subprocess.STDOUT,
                                  timeout=timeout,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as e:
        log(f"命令异常 {args[:2]}: {e}")
        return None


def backup_neo4j(out_dir: str) -> bool:
    admin = find_neo4j_admin()
    if not admin:
        log("✘ 未找到 neo4j-admin.bat，跳过 Neo4j 备份")
        return False
    if not tcp_ready("127.0.0.1", 7688):
        log("⚠ Neo4j 未运行，无法离线 dump，跳过（如需要请先启动后重试）")
        return False
    log("Neo4j：停止服务（离线 dump 需要，约 30~60 秒）…")
    _run(["sc", "stop", "neo4j"])
    if not wait_port(7688, up=False, timeout_s=90):
        log("✘ Neo4j 停止超时，中止 Neo4j 备份")
        _run(["sc", "start", "neo4j"])
        return False
    try:
        r = _run(["cmd", "/c", admin, "database", "dump", "neo4j",
                  f"--to-path={out_dir}"], timeout=900)
        if r is not None and r.returncode == 0:
            log("✔ Neo4j dump 完成")
            return True
        log(f"✘ Neo4j dump 失败，详见 %TEMP%\\kb_backup_cmd.log")
        return False
    finally:
        _restart_neo4j()


def _restart_neo4j() -> bool:
    """重启 Neo4j 服务（dump 结束后进程清理未完，start 可能失败，带重试）"""
    log("Neo4j：重启服务…")
    for attempt in range(5):
        _run(["sc", "start", "neo4j"])
        if wait_port(7688, up=True, timeout_s=30):
            log("✔ Neo4j 服务已恢复（7688）")
            return True
        log(f"第 {attempt + 1} 次启动未就绪，10 秒后重试…")
        time.sleep(10)
    log("✘ Neo4j 恢复失败，请手动执行: sc start neo4j")
    return False


def backup_mysql(out_dir: str) -> bool:
    if not tcp_ready("127.0.0.1", Config.MYSQL_PORT):
        log("⚠ MySQL 未运行，跳过 MySQL 备份（可选组件）")
        return False
    dump = find_mysqldump()
    if not dump:
        log("✘ 未找到 mysqldump.exe，跳过 MySQL 备份")
        return False
    out_file = os.path.join(out_dir, "brain_kg.sql")
    log("MySQL：在线导出 brain_kg…")
    try:
        with open(out_file, "wb") as f:
            r = subprocess.run(
                [dump, "-h", Config.MYSQL_HOST, "-P", str(Config.MYSQL_PORT),
                 "-u", Config.MYSQL_USER, f"-p{Config.MYSQL_PASSWORD}",
                 "--single-transaction", "--routines", "--databases", "brain_kg"],
                stdout=f, stderr=subprocess.PIPE, timeout=900,
                creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode == 0:
            size = os.path.getsize(out_file) / 1024 / 1024
            log(f"✔ MySQL 导出完成（{size:.1f} MB）")
            return True
        log(f"✘ MySQL 导出失败: {(r.stderr or b'').decode('utf-8', 'replace')[-300:]}")
        return False
    except Exception as e:
        log(f"✘ MySQL 导出异常: {e}")
        return False


def prune(keep: int):
    dirs = sorted(
        (d for d in os.listdir(BACKUP_ROOT)
         if os.path.isdir(os.path.join(BACKUP_ROOT, d)) and d.startswith("backup_")),
        reverse=True)
    for old in dirs[keep:]:
        shutil.rmtree(os.path.join(BACKUP_ROOT, old), ignore_errors=True)
        log(f"已清理过期备份: {old}")
    return dirs[:keep]


def main():
    ap = argparse.ArgumentParser(description="知识大脑一键备份")
    ap.add_argument("--keep", type=int, default=7, help="保留最近 N 份备份（默认 7）")
    ap.add_argument("--skip-mysql", action="store_true", help="跳过 MySQL 备份")
    args = ap.parse_args()

    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_dir = os.path.join(BACKUP_ROOT, f"backup_{stamp}")
    os.makedirs(out_dir, exist_ok=True)
    log(f"开始备份 → {out_dir}")

    results = {"neo4j": None, "mysql": None}
    results["neo4j"] = backup_neo4j(out_dir)
    if not args.skip_mysql:
        results["mysql"] = backup_mysql(out_dir)

    with open(os.path.join(out_dir, "manifest.txt"), "w", encoding="utf-8") as f:
        f.write(f"备份时间: {stamp}\n")
        f.write(f"Neo4j: {'成功' if results['neo4j'] else '失败/跳过'}\n")
        f.write(f"MySQL: {'成功' if results['mysql'] else '失败/跳过' if results['mysql'] is not None else '跳过'}\n")

    kept = prune(args.keep)
    log(f"备份完成：neo4j={'OK' if results['neo4j'] else 'FAIL'} "
        f"mysql={'OK' if results['mysql'] else 'FAIL/跳过'}")
    log(f"当前保留 {len(kept)} 份备份")
    sys.exit(0 if results["neo4j"] else 1)


if __name__ == "__main__":
    main()
