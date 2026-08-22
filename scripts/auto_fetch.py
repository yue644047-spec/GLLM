# -*- coding: utf-8 -*-
"""arXiv 自动获取脚本：抓取元数据 → 预检索去重 → 下载 PDF → 注入知识图谱

自动流水线（自动跳过库中已存在的论文，不重复注入）：
  arXiv API(3秒限速) → 元数据 → 与知识库比对去重 → 下载新 PDF → 翻译/抽取/写入 Neo4j

用法：
  python auto_fetch.py --query "cat:cs.AI AND all:knowledge graph" --max-results 20
  python auto_fetch.py --categories cs.AI,cs.CL --since-hours 24          # 最近 24h 新论文
  python auto_fetch.py --query "agent" --dry-run                          # 仅抓取+去重预览
  python auto_fetch.py --categories cs.AI --since-hours 24 --loop --interval 60  # 每小时自动跑
"""
import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根（scripts 的上一级）
from arxiv_fetch import (DEFAULT_META_DIR, DEFAULT_PDF_DIR, download_pdf,
                         fetch, ingest_papers_to_library, save_metadata)
from inject_service import list_existing_papers


def build_query(categories=None, since_hours=None, base_query=None) -> str:
    """构造 arXiv 高级搜索表达式：基础词 AND (分类) AND 时间窗"""
    parts = []
    if base_query and base_query.strip():
        parts.append(f"({base_query.strip()})")
    if categories:
        cats = " OR ".join(f"cat:{c.strip()}" for c in categories.split(",") if c.strip())
        if cats:
            parts.append(f"({cats})")
    if since_hours:
        # arXiv 时间窗需闭区间 [开始 TO 结束]，开区间 TO * 会返回 500
        now = datetime.now(timezone.utc)
        start = (now - timedelta(hours=int(since_hours))).strftime("%Y%m%d%H%M%S")
        end = now.strftime("%Y%m%d%H%M%S")
        parts.append(f"submittedDate:[{start} TO {end}]")
    return " AND ".join(parts) if parts else ""


def precheck_existing() -> set:
    """从知识库加载已注入论文的文件名集合（用于去重）"""
    return {p["source"] for p in list_existing_papers()}


def fetch_new_entries(query: str, max_results: int, existing: set, sort_by: str) -> tuple:
    """抓取 arXiv 并按库中已有数据过滤，返回 (待处理条目, 已存在跳过条目)"""
    print(f"⏳ 抓取 arXiv 元数据: {query or '(全部)'}（限速 3 秒/次）...")
    entries = fetch(query=query or None, max_results=max_results, sort_by=sort_by)
    print(f"✅ 抓取到 {len(entries)} 条")
    pending, skipped = [], []
    for e in entries:
        fname = e["arxiv_id"].replace("/", "_") + ".pdf"
        if fname in existing:
            skipped.append(e)
            print(f"  ⏭️ 跳过（库中已存在）: {fname}")
        else:
            pending.append(e)
    print(f"📊 待处理 {len(pending)} 篇，已存在跳过 {len(skipped)} 篇")
    return pending, skipped


def run_once(args) -> int:
    """执行一轮：抓取 → 去重 → **入库文献管理库（extracted_status=pending）**
    （不再直接注入图谱；抽取由文献库抽取任务在第二阶段执行）
    返回本次入库论文数。
    """
    existing = precheck_existing()
    query = build_query(args.categories, args.since_hours, args.query)
    pending, _ = fetch_new_entries(query, args.max_results, existing, args.sort_by)
    if not pending:
        print("⚠️ 没有新论文，结束本次自动获取")
        return 0

    if args.dry_run:
        print("\n--- 待入库清单（dry-run，未执行）---")
        for e in pending:
            print(f"  [{e['arxiv_id']}] {e['title'][:70]}")
        return len(pending)

    tag = args.tag or query or "auto_fetch"
    save_metadata(pending, args.meta_dir, tag)
    print("📥 入库文献管理库（下载 PDF + 写入 Paper 节点，待后续抽取）...")
    ingested = ingest_papers_to_library(pending, args.download_dir)
    print(f"\n✅ 本轮入库完成：{len(ingested)} 篇（状态：待抽取 pending）")
    print("💡 提示：可在注入页面点击「从文献库抽取」处理待抽取论文")
    return len(ingested)


def main():
    p = argparse.ArgumentParser(description="arXiv 自动获取脚本：抓取→去重→下载→注入知识图谱")
    p.add_argument("--query", help="arXiv 搜索表达式（高级语法，如 cat:cs.AI AND all:knowledge graph）")
    p.add_argument("--categories", help="arXiv 分类，逗号分隔（如 cs.AI,cs.CL,cs.LG）")
    p.add_argument("--since-hours", type=int, help="只抓取最近 N 小时内提交的论文")
    p.add_argument("--max-results", type=int, default=10, help="最多抓取条数")
    p.add_argument("--sort-by", default="submittedDate",
                   choices=["relevance", "lastUpdatedDate", "submittedDate"])
    p.add_argument("--tag", default="", help="元数据保存标签（默认用搜索词）")
    p.add_argument("--meta-dir", default=DEFAULT_META_DIR, help="元数据保存目录")
    p.add_argument("--download-dir", default=DEFAULT_PDF_DIR, help="PDF 保存目录")
    p.add_argument("--dry-run", action="store_true", help="只抓取+去重预览，不下载不注入")
    p.add_argument("--loop", action="store_true", help="循环模式（定时自动获取）")
    p.add_argument("--interval", type=float, default=60.0, help="循环间隔（分钟）")
    p.add_argument("--max-chars", type=int, default=0, help="注入时每篇最多处理前 N 字符")
    p.add_argument("--no-skip-translate", action="store_true", help="注入时重新翻译（默认复用已有译文）")
    args = p.parse_args()

    if not args.query and not args.categories and not args.since_hours:
        p.error("请提供 --query、--categories 或 --since-hours 至少一项")

    if args.loop:
        print(f"🔁 自动获取循环已启动，每 {args.interval} 分钟执行一次（Ctrl+C 停止）")
        while True:
            try:
                run_once(args)
            except KeyboardInterrupt:
                print("\n👋 已停止")
                break
            except Exception as e:
                print(f"❌ 本轮自动获取失败: {type(e).__name__}: {e}")
            if args.interval <= 0:
                break
            print(f"\n😴 休眠 {args.interval} 分钟...\n")
            time.sleep(args.interval * 60)
    else:
        run_once(args)


if __name__ == "__main__":
    main()
