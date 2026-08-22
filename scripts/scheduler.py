# -*- coding: utf-8 -*-
"""定时任务脚本：每小时自动运行一次 auto_fetch.py，抓取 arXiv 最新论文并注入知识图谱

用法：
  python scheduler.py --categories cs.AI,cs.CL --since-hours 24 --max-results 10
  python scheduler.py --query "cat:cs.AI AND all:knowledge graph"
  python scheduler.py --interval 30                      # 每 30 分钟运行一次
  python scheduler.py --once                             # 立即执行一轮后退出（测试用）

注册为 Windows 计划任务（开机后台运行，日志写入 auto_fetch.log）：
  schtasks /Create /TN "BrainAutoFetch" /TR "python 本脚本绝对路径 --categories cs.AI --since-hours 24" /SC MINUTE /MO 60 /RU SYSTEM /RL HIGHEST
"""
import argparse
import datetime
import os
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AUTO_FETCH = os.path.join(SCRIPT_DIR, "auto_fetch.py")


def run_auto_fetch(args, log_file) -> bool:
    """运行一轮 auto_fetch.py，输出与日志记录，返回是否成功"""
    cmd = [sys.executable, AUTO_FETCH, "--max-results", str(args.max_results)]
    if args.query:
        cmd += ["--query", args.query]
    if args.categories:
        cmd += ["--categories", args.categories]
    if args.since_hours:
        cmd += ["--since-hours", str(args.since_hours)]
    if args.max_chars:
        cmd += ["--max-chars", str(args.max_chars)]

    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    header = f"\n{'=' * 60}\n[{stamp}] 执行: {' '.join(cmd)}\n{'=' * 60}"
    print(header, flush=True)
    if log_file:
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(header + "\n")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        output = (r.stdout or "") + (r.stderr or "")
        print(output, flush=True)
        if log_file:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(output + "\n")
        if r.returncode != 0:
            print(f"⚠️ auto_fetch 返回码 {r.returncode}（本轮失败，不影响下轮）", flush=True)
        return r.returncode == 0
    except Exception as e:
        msg = f"❌ 运行 auto_fetch 失败: {e}"
        print(msg, flush=True)
        if log_file:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        return False


def main():
    p = argparse.ArgumentParser(description="定时任务：每小时自动运行 auto_fetch.py 抓取最新论文")
    p.add_argument("--query", help="arXiv 搜索表达式（传给 auto_fetch.py）")
    p.add_argument("--categories", help="arXiv 分类，逗号分隔（如 cs.AI,cs.CL）")
    p.add_argument("--since-hours", type=int, default=0, help="可选：每次只抓最近 N 小时的论文（0=不限制，靠去重跳过已注入，默认 0）")
    p.add_argument("--max-results", type=int, default=10, help="每次最多抓取条数")
    p.add_argument("--max-chars", type=int, default=0, help="注入时每篇最多处理前 N 字符")
    p.add_argument("--interval", type=float, default=60.0, help="运行间隔（分钟），默认 60")
    p.add_argument("--log-file", default=os.path.join(SCRIPT_DIR, "auto_fetch.log"),
                   help="日志文件路径（默认 auto_fetch.log）")
    p.add_argument("--once", action="store_true", help="只执行一轮后退出（测试用）")
    args = p.parse_args()

    if not args.query and not args.categories:
        print("ℹ️ 未指定 --query / --categories，将抓取 arXiv 全站最新论文")

    print(f"🔁 定时任务已启动：每 {args.interval} 分钟运行一次 auto_fetch.py")
    print(f"   参数: since_hours={args.since_hours} max_results={args.max_results} log={args.log_file}")
    print("   （自动跳过库中已注入的论文，按最新提交排序抓取）\n")
    while True:
        run_auto_fetch(args, args.log_file)
        if args.once:
            break
        nxt = datetime.datetime.now() + datetime.timedelta(minutes=args.interval)
        print(f"\n😴 本轮完成，下次运行: {nxt.strftime('%Y-%m-%d %H:%M:%S')}\n", flush=True)
        time.sleep(args.interval * 60)


if __name__ == "__main__":
    main()
