# -*- coding: utf-8 -*-
"""arXiv API 元数据自动抓取（合规：官方限速每 3 秒最多 1 次请求）

用法：
  python arxiv_fetch.py --query "large language model agent" --max-results 10
  python arxiv_fetch.py --query "cat:cs.AI AND all:knowledge graph" --max-results 30 --download
  python arxiv_fetch.py --id-list 2309.05519v3,2604.17870v1 --download
  python arxiv_fetch.py --query "agent" --max-results 5 --inject        # 抓取→下载→注入图谱
"""
import argparse
import csv
import json
import os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根（scripts 的上一级）
import re
import time
import xml.etree.ElementTree as ET

import requests

from config import data_root

API_URL = "https://export.arxiv.org/api/query"
REQUEST_INTERVAL = 3.0  # 官方限速：每 3 秒最多 1 次请求
HEADERS = {"User-Agent": "BrainCognitiveGraphInjector/1.0 (research use)"}
# 429 限速重试：最多重试 4 次，按 Retry-After 或指数退避（30/60/120/240s）
MAX_429_RETRIES = 4
DEFAULT_429_WAIT = 30.0

ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV = "{http://arxiv.org/schemas/atom}"
OPEN = "{http://a9.com/-/spec/opensearch/1.1/}"

DEFAULT_META_DIR = os.path.join(data_root(), "arxiv")
DEFAULT_PDF_DIR = os.path.join(data_root(), "arxiv_pdfs")


def _handle_429(resp: requests.Response, attempt: int) -> float:
    """429 限速时计算等待秒数：优先 Retry-After header，否则指数退避。

    抛出原 HTTPError 当超过重试上限，由调用方决定是否放弃。
    返回需要 sleep 的秒数；调用方在 sleep 后重试请求。
    """
    if attempt >= MAX_429_RETRIES:
        resp.raise_for_status()  # 彻底放弃，抛出 429
    # 优先 Retry-After（arXiv 通常返回秒数）
    ra = resp.headers.get("Retry-After")
    wait = DEFAULT_429_WAIT * (2 ** attempt)  # 30/60/120/240
    if ra:
        try:
            wait = max(float(ra), 5.0)
        except (TypeError, ValueError):
            pass
    print(f"  ⚠️ arXiv 限速 429，{wait:.0f}s 后重试（第 {attempt+1}/{MAX_429_RETRIES} 次）...")
    return wait


def api_request(params: dict) -> ET.Element:
    """发送一次 API 请求并返回 Atom 根元素；请求后固定等待 3 秒（限速）。

    遇 429 限速时自动按 Retry-After 退避重试，避免定时抓取任务整体失败。
    """
    for attempt in range(MAX_429_RETRIES + 1):
        resp = requests.get(API_URL, params=params, headers=HEADERS, timeout=60)
        if resp.status_code == 429:
            wait = _handle_429(resp, attempt)
            time.sleep(wait)
            continue
        resp.raise_for_status()
        time.sleep(REQUEST_INTERVAL)
        return ET.fromstring(resp.content)
    # 理论上不会到达（_handle_429 会抛出）
    resp.raise_for_status()


def parse_entry(entry: ET.Element) -> dict:
    def text(tag):
        node = entry.find(tag)
        return node.text.strip() if node is not None and node.text else ""

    pdf_url = ""
    for link in entry.findall(f"{ATOM}link"):
        if link.get("title") == "pdf" or link.get("type") == "application/pdf":
            pdf_url = link.get("href", "")
            break

    return {
        "arxiv_id": text(f"{ATOM}id").split("/abs/")[-1],
        "title": re.sub(r"\s+", " ", text(f"{ATOM}title")),
        "authors": [a.find(f"{ATOM}name").text for a in entry.findall(f"{ATOM}author")],
        "abstract": re.sub(r"\s+", " ", text(f"{ATOM}summary")),
        "published": text(f"{ATOM}published"),
        "updated": text(f"{ATOM}updated"),
        "primary_category": (entry.find(f"{ARXIV}primary_category").get("term")
                             if entry.find(f"{ARXIV}primary_category") is not None else ""),
        "categories": [c.get("term") for c in entry.findall(f"{ARXIV}category")],
        "comment": text(f"{ARXIV}comment"),
        "journal_ref": text(f"{ARXIV}journal_ref"),
        "doi": text(f"{ARXIV}doi"),
        "pdf_url": pdf_url,
    }


def fetch(query: str = None, id_list: str = None, max_results: int = 10,
          sort_by: str = "relevance", page_size: int = 100) -> list:
    """分页抓取元数据，每页一次请求并限速"""
    entries = []
    start = 0
    while len(entries) < max_results:
        params = {"start": start, "max_results": min(page_size, max_results - len(entries))}
        if query:
            params["search_query"] = query
        if id_list:
            params["id_list"] = id_list
            max_results = max(max_results, len(id_list.split(",")))  # id_list 一次取完
        if sort_by:
            params["sortBy"] = sort_by
        root = api_request(params)
        batch = [parse_entry(e) for e in root.findall(f"{ATOM}entry")]
        if not batch:
            break
        entries.extend(batch)
        start += len(batch)
        if id_list or len(batch) < min(page_size, max_results - len(entries) + len(batch)):
            break
    return entries[:max_results]


def save_metadata(entries: list, meta_dir: str, tag: str) -> str:
    os.makedirs(meta_dir, exist_ok=True)
    slug = re.sub(r"[^\w\u4e00-\u9fff]+", "_", tag)[:60] or "results"
    json_path = os.path.join(meta_dir, f"{slug}.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
    csv_path = os.path.join(meta_dir, f"{slug}.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(entries[0].keys()) if entries else [])
        writer.writeheader()
        writer.writerows(entries)
    return json_path


_TITLE_MAP_FILE = ".titles.json"


def _save_title(download_dir: str, filename: str, title: str):
    """把 arXiv ID 文件名映射到论文标题，供文献列表显示真实标题（原子写）"""
    try:
        path = os.path.join(download_dir, _TITLE_MAP_FILE)
        data = {}
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        data[filename] = title
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        print(f"记录标题失败 {filename}: {e}")


def load_title_map(download_dir: str) -> dict:
    """读取 arXiv ID 文件名 -> 论文标题 映射（不存在时返回空 dict）"""
    path = os.path.join(download_dir, _TITLE_MAP_FILE)
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def download_pdf(entry: dict, download_dir: str) -> tuple:
    """下载 PDF（同样遵守 3 秒限速），返回 (路径, 是否已存在)。

    遇 429 限速时自动按 Retry-After 退避重试，避免单篇失败导致整批入库中断。
    """
    os.makedirs(download_dir, exist_ok=True)
    filename = entry["arxiv_id"].replace("/", "_") + ".pdf"
    path = os.path.join(download_dir, filename)
    _save_title(download_dir, filename, entry.get("title") or filename)
    if os.path.exists(path):
        return path, True
    pdf_url = entry["pdf_url"] or f"https://arxiv.org/pdf/{entry['arxiv_id']}"
    last_err = None
    for attempt in range(MAX_429_RETRIES + 1):
        try:
            resp = requests.get(pdf_url, headers=HEADERS, timeout=120, stream=True)
            if resp.status_code == 429:
                wait = _handle_429(resp, attempt)
                time.sleep(wait)
                continue
            resp.raise_for_status()
            with open(path, "wb") as f:
                for chunk in resp.iter_content(65536):
                    f.write(chunk)
            time.sleep(REQUEST_INTERVAL)
            return path, False
        except requests.HTTPError as e:
            last_err = e
            if e.response is not None and e.response.status_code == 429:
                # _handle_429 已在重试上限时抛出，这里不会到达
                continue
            raise  # 非 429 错误直接抛出
    if last_err:
        raise last_err
    return path, False


def run_injection(pdf_paths: list, max_chars: int = 0, skip_translate: bool = True):
    """把下载的 PDF 直接送入注入管线（翻译→抽取→写入图谱）

    注意：此为旧的直接注入流程。新的两阶段流程请使用：
      1. ingest_papers_to_library() —— 仅入库（创建 Paper 节点，标记 extracted_status=pending）
      2. 由文献管理库抽取任务（inject_service.start_library_extract_job）批量处理 pending
    """
    from brain_kg.brain_graph import Neo4jBrainCognitiveGraph
    from brain_kg.neo4j_driver import Neo4jDriver
    from config import Config
    from inject_pdfs import process_paper

    driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER, password=Config.NEO4J_PASSWORD)
    graph = Neo4jBrainCognitiveGraph(driver)
    graph._update_global_stats_from_db()
    print("注入前统计:", graph.stats())
    try:
        total = len(pdf_paths)
        for idx, p in enumerate(pdf_paths):
            r = process_paper(p, driver, max_chars, False, skip_translate,
                              base_pct=idx / total, pct_span=1.0 / total)
            print("完成:", r)
        print("\n注入后统计:", graph.stats())
    finally:
        driver.close()


def ingest_papers_to_library(entries: list, download_dir: str = DEFAULT_PDF_DIR) -> list:
    """**第一阶段：仅入库文献管理库（不做 LLM 抽取）**

    流程：保存元数据 + 下载 PDF + 写入 Neo4j Paper 节点（extracted_status=pending）
    后续由「文献库自动抽取」任务（第二阶段）对 pending 论文执行翻译/抽取/写入图谱。

    返回：成功入库的条目列表（每条目含 arxiv_id, title, source 文件名）
    """
    from brain_kg.neo4j_driver import Neo4jDriver
    from config import Config
    from inject import store_paper_metadata

    driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER, password=Config.NEO4J_PASSWORD)
    ingested = []
    try:
        for e in entries:
            filename = e["arxiv_id"].replace("/", "_") + ".pdf"
            pdf_path, _ = download_pdf(e, download_dir)
            meta = {
                "source": filename,
                "arxiv_id": e.get("arxiv_id", ""),
                "title": e.get("title", ""),
                "authors": e.get("authors", []) or [],
                "abstract": e.get("abstract", ""),
                "published": e.get("published", ""),
                "categories": e.get("categories", []) or [],
            }
            store_paper_metadata(driver, meta, extracted_status="pending")
            ingested.append({
                "arxiv_id": e.get("arxiv_id"),
                "title": e.get("title", ""),
                "source": filename,
                "pdf_path": pdf_path,
            })
            print(f"  ✅ 已入库（待抽取）: {filename}")
    finally:
        driver.close()
    return ingested


def main():
    parser = argparse.ArgumentParser(description="arXiv API 合规抓取（3 秒限速）")
    parser.add_argument("--query", help="搜索表达式（支持 arXiv 高级语法，如 cat:cs.AI AND all:agent）")
    parser.add_argument("--id-list", help="指定论文 ID，逗号分隔（如 2309.05519v3,2604.17870v1）")
    parser.add_argument("--max-results", type=int, default=10, help="最多抓取条数")
    parser.add_argument("--sort-by", default="relevance",
                        choices=["relevance", "lastUpdatedDate", "submittedDate"])
    parser.add_argument("--meta-dir", default=DEFAULT_META_DIR, help="元数据保存目录")
    parser.add_argument("--download", action="store_true", help="下载 PDF")
    parser.add_argument("--download-dir", default=DEFAULT_PDF_DIR, help="PDF 保存目录")
    parser.add_argument("--inject", action="store_true", help="抓取并注入图谱（隐含 --download）")
    parser.add_argument("--max-chars", type=int, default=0, help="注入时每篇最多处理前 N 字符")
    parser.add_argument("--no-skip-translate", action="store_true", help="注入时重新翻译（默认复用已有译文）")
    args = parser.parse_args()

    if not args.query and not args.id_list:
        parser.error("请提供 --query 或 --id-list")

    tag = args.query or args.id_list
    print(f"⏳ 抓取 arXiv 元数据（{tag}），限速 3 秒/次 ...")
    entries = fetch(args.query, args.id_list, args.max_results, args.sort_by)
    print(f"✅ 抓取到 {len(entries)} 条")

    if not entries:
        print("无结果，退出")
        return

    json_path = save_metadata(entries, args.meta_dir, tag)
    print(f"📄 元数据已保存: {json_path}")
    for e in entries[:5]:
        print(f"  - [{e['arxiv_id']}] {e['title'][:70]}")

    pdf_paths = []
    if args.download or args.inject:
        print("⬇️ 下载 PDF（限速 3 秒/篇）...")
        for e in entries:
            try:
                path, existed = download_pdf(e, args.download_dir)
                pdf_paths.append(path)
                print(f"  {'复用' if existed else '下载'}: {os.path.basename(path)}")
            except Exception as ex:
                print(f"  ❌ 下载失败 {e['arxiv_id']}: {ex}")
        print(f"✅ PDF 目录: {args.download_dir}（{len(pdf_paths)} 篇）")

    if args.inject and pdf_paths:
        run_injection(pdf_paths, args.max_chars, not args.no_skip_translate)


if __name__ == "__main__":
    main()
