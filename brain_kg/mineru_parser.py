# -*- coding: utf-8 -*-
"""MinerU 文档解析适配层（opendatalab 开源，PDF→Markdown/JSON，公式→LaTeX）

MinerU 是上海 AI Lab OpenDataLab 的高精度文档解析引擎，专治：
  - 公式（→ LaTeX，完整保留不被切片）
  - 表格（→ HTML/Markdown 表格）、多栏排版、扫描件 OCR
输出按阅读顺序排列的 Markdown/JSON，可直接对接知识抽取、RAG 等下游任务。

接入方式：
  1. 安装：`uv pip install -U "mineru[core]"`（Windows 推荐 Python 3.10~3.12）
  2. 首次运行自动下载模型权重（默认 modelscope 源，国内友好）
  3. 后端选择：pipeline=纯CPU（低门槛） / vlm=视觉模型（需GPU） / hybrid（推荐）

本适配层通过 CLI 子进程调用（API 跨版本稳定），解析结果保证公式以
LaTeX（$...$ / $$...$$）形式完整保留，随后进入注入流程的翻译与抽取。
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import OrderedDict

from config import Config

# 进程内缓存：同一 PDF 的 MinerU 结果（markdown + 结构化块）只算一次，
# 避免 extract_pdf_text 与 公式抽取阶段重复调用 MinerU（每篇 30~90s）。
# 键为 (abspath, mtime)；使用 OrderedDict 限制条目数，防止批量注入时无限累积内存。
_PARSE_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_PARSE_CACHE_MAX = 20  # 最多缓存最近 20 篇论文的解析结果（单篇约 0.5~2MB）


def _cache_put(key, value):
    """写入解析缓存并裁剪：超出上限时淘汰最久未用的条目。"""
    _PARSE_CACHE[key] = value
    _PARSE_CACHE.move_to_end(key)
    while len(_PARSE_CACHE) > _PARSE_CACHE_MAX:
        _PARSE_CACHE.popitem(last=False)


def available() -> bool:
    """MinerU 是否可用：云端 API（配置了 Token）或本地 CLI 任一可用。"""
    if Config.MINERU_API_TOKEN.strip():
        return True
    return available_local()


def available_local() -> bool:
    """本地 MinerU CLI 是否可用（子进程方式，实际调用 Config.MINERU_EXE）。"""
    exe = Config.MINERU_EXE
    if exe and os.path.exists(exe):
        return True
    try:
        import mineru  # noqa: F401
        return True
    except ImportError:
        return False


def _run_mineru_local(path: str) -> tuple:
    """调用本地 MinerU CLI 解析 PDF，返回 (markdown, blocks)。

    - markdown: 主文档 Markdown 文本（公式→LaTeX 完整保留）
    - blocks: 结构化块列表 [{type, text|latex, page_idx}]，来自 *_content_list.json，
      用于公式页码归因。结果按 (abspath, mtime) 缓存。

    未安装 mineru 或解析失败时抛出异常，由调用方决定回退策略。
    """
    abspath = os.path.abspath(path)
    key = (abspath, os.path.getmtime(abspath)) if os.path.exists(abspath) else (abspath, 0)
    cached = _PARSE_CACHE.get(key)
    if cached is not None:
        return cached

    if not available_local():
        raise RuntimeError("未安装 mineru，请先执行: pip install -U \"mineru[core]\"")
    out_dir = tempfile.mkdtemp(prefix="mineru_")
    try:
        env = dict(os.environ)
        env.setdefault("MINERU_MODEL_SOURCE", Config.MINERU_MODEL_SOURCE)
        # Windows 下 torch/paddle 多 OpenMP 运行时冲突，需放开重复加载
        env.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
        # 禁止 user site（D:\python_user_packages\...）混入 sys.path，否则旧版 pyarrow
        # 会抢先加载并导致 DLL load failed（本机实测，clora 自带 pyarrow 25.0.0 正常）
        env["PYTHONNOUSERSITE"] = "1"
        cmd = [
            Config.MINERU_EXE, "-p", abspath,
            "-o", out_dir,
            "-b", Config.MINERU_BACKEND,
            "--lang", Config.MINERU_LANG,
        ]
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=Config.MINERU_TIMEOUT, env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"MinerU 解析失败: {proc.stderr[-500:] or proc.stdout[-500:]}")
        mds = glob.glob(os.path.join(out_dir, "**", "*.md"), recursive=True)
        if not mds:
            raise RuntimeError("MinerU 未生成 Markdown 输出")
        # 取主文档（体积最大/路径最深）的 md
        main_md = max(mds, key=os.path.getsize)
        with open(main_md, encoding="utf-8") as f:
            markdown = f.read()
        if not markdown.strip():
            raise RuntimeError("MinerU 输出为空")
        markdown = markdown.strip()

        # 解析结构化块（含 page_idx）：优先主文档同目录的 *_content_list.json
        blocks = _load_content_list(main_md, markdown)

        result = (markdown, blocks)
        _cache_put(key, result)
        return result
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _run_mineru_api(path: str) -> tuple:
    """调用 MinerU 云端精准解析 API（https://mineru.net）解析 PDF，返回 (markdown, blocks)。

    优先使用官方 SDK（mineru-open-sdk，需 pip install），SDK 缺失时回退裸 REST 实现。
    流程：申请上传链接 → PUT 上传 → 轮询批量结果 → 下载 zip → 解压归一化。
    云端输出（full.md + *_content_list.json）与本地 MinerU 一致，下游零改动。

    未配置 Token 或调用失败时抛出异常，由调用方决定回退策略。
    """
    import time
    import uuid

    import requests

    token = Config.MINERU_API_TOKEN.strip()
    if not token:
        raise RuntimeError("未配置 MINERU_API_TOKEN（https://mineru.net/apiManage/token 申请）")

    abspath = os.path.abspath(path)
    key = (abspath, os.path.getmtime(abspath)) if os.path.exists(abspath) else (abspath, 0)
    cached = _PARSE_CACHE.get(key)
    if cached is not None:
        return cached

    result = _run_mineru_api_sdk(abspath, token) or _run_mineru_api_rest(abspath, token)
    _cache_put(key, result)
    return result


def _run_mineru_api_sdk(path: str, token: str):
    """用官方 SDK 解析（含 zip 解压归一化）。SDK 不可用时返回 None。"""
    def _import_sdk():
        try:
            from mineru import MinerU  # noqa: F401
            return MinerU
        except ImportError:
            return None

    MinerU = _import_sdk()
    if MinerU is None:
        # 支持项目内 .userpkg 私有安装（沙箱禁止写入系统 site-packages 时的安装位置）
        userpkg = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            ".userpkg", "Python313", "site-packages")
        if os.path.isdir(userpkg) and userpkg not in sys.path:
            sys.path.insert(0, userpkg)
        # 本地 MinerU CLI 安装也占用包名 mineru（无 MinerU 类），且已缓存进 sys.modules，
        # 不清理缓存则永远导入不到 .userpkg 中的 SDK
        mod = sys.modules.get("mineru")
        if mod is not None and not hasattr(mod, "MinerU"):
            del sys.modules["mineru"]
        MinerU = _import_sdk()
    if MinerU is None:
        return None
    try:
        client = MinerU(token)
        try:
            result = client.extract(
                path,
                model=Config.MINERU_API_MODEL,
                formula=True,
                table=True,
                language="auto",
                timeout=Config.MINERU_API_TIMEOUT,
            )
        finally:
            client.close()
        if result.state != "done":
            raise RuntimeError(f"MinerU API 解析失败: {result.error or result.state}")
        markdown = (result.markdown or "").strip()
        if not markdown:
            raise RuntimeError("MinerU API 输出为空")
        blocks = _normalize_content_list(result.content_list) if result.content_list else []
        return markdown, blocks
    except Exception as e:
        raise RuntimeError(f"MinerU API(SDK) 失败: {e}") from e


def _run_mineru_api_rest(path: str, token: str) -> tuple:
    """裸 REST 实现（SDK 缺失时的回退）：上传→轮询→下载 zip→归一化。"""
    import io
    import time
    import uuid
    import zipfile

    import requests

    base = "https://mineru.net"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    fname = os.path.basename(path)

    # 1) 申请上传链接（单文件也走批量接口，系统上传后自动提交解析任务）
    resp = requests.post(
        f"{base}/api/v4/file-urls/batch",
        headers=headers,
        json={
            "files": [{"name": fname, "data_id": uuid.uuid4().hex[:16]}],
            "model_version": Config.MINERU_API_MODEL,
            "enable_formula": True,
            "enable_table": True,
            "language": "auto",
        },
        timeout=60,
    )
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != 0:
        raise RuntimeError(f"MinerU API 申请上传链接失败: {body.get('msg')}")
    data = body.get("data") or {}
    batch_id = data.get("batch_id")
    upload_urls = data.get("file_urls") or []
    if not batch_id or not upload_urls:
        raise RuntimeError(f"MinerU API 响应缺少 batch_id/file_urls: {body}")

    # 2) PUT 上传文件（文档要求：无须设置 Content-Type）
    with open(path, "rb") as f:
        up = requests.put(upload_urls[0], data=f, timeout=600)
        up.raise_for_status()

    # 3) 轮询批量任务结果（批量查询端点：/extract-results/batch/{batch_id}）
    poll_url = f"{base}/api/v4/extract-results/batch/{batch_id}"
    deadline = time.time() + Config.MINERU_API_TIMEOUT
    result = None
    while time.time() < deadline:
        time.sleep(Config.MINERU_API_POLL_INTERVAL)
        try:
            q = requests.get(poll_url, headers=headers, timeout=60)
            q.raise_for_status()
            qb = q.json()
        except Exception:
            continue
        if qb.get("code") != 0:
            continue
        items = (qb.get("data") or {}).get("extract_result") or []
        for it in items:
            state = it.get("state")
            if state == "done":
                result = it
                break
            if state == "failed":
                raise RuntimeError(f"MinerU API 解析失败: {it.get('err_msg')}")
        if result:
            break
    if not result:
        raise RuntimeError(f"MinerU API 解析超时（{Config.MINERU_API_TIMEOUT}s）")

    # 4) 下载结果 zip 并解压，归一化为 (markdown, blocks)
    zip_url = result.get("full_zip_url")
    if not zip_url:
        raise RuntimeError("MinerU API 结果缺少 full_zip_url")
    zr = requests.get(zip_url, timeout=120)
    zr.raise_for_status()
    out_dir = tempfile.mkdtemp(prefix="mineru_api_")
    try:
        with zipfile.ZipFile(io.BytesIO(zr.content)) as zf:
            zf.extractall(out_dir)
        mds = glob.glob(os.path.join(out_dir, "**", "*.md"), recursive=True)
        if not mds:
            raise RuntimeError("MinerU API 未生成 Markdown 输出")
        main_md = max(mds, key=os.path.getsize)
        with open(main_md, encoding="utf-8") as f:
            markdown = f.read().strip()
        if not markdown:
            raise RuntimeError("MinerU API 输出为空")
        blocks = _load_content_list(main_md, markdown)
        return markdown, blocks
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _run_mineru(path: str) -> tuple:
    """MinerU 解析 PDF，返回 (markdown, blocks)。

    优先云端 API（配置 MINERU_API_TOKEN 时）；失败自动回退本地 CLI。
    结果按 (abspath, mtime) 缓存，parse_pdf / parse_pdf_structured 共享同一次调用。
    """
    abspath = os.path.abspath(path)
    key = (abspath, os.path.getmtime(abspath)) if os.path.exists(abspath) else (abspath, 0)
    cached = _PARSE_CACHE.get(key)
    if cached is not None:
        return cached

    errors = []
    # 优先云端 API
    if Config.MINERU_API_TOKEN.strip():
        try:
            result = _run_mineru_api(abspath)
            _cache_put(key, result)
            return result
        except Exception as e:
            errors.append(f"MinerU API 失败: {e}")

    # 回退本地 CLI
    if not available_local():
        msg = "本地 MinerU 不可用" + (f"（{errors[0]}）" if errors else "")
        raise RuntimeError(msg)
    try:
        result = _run_mineru_local(abspath)
        _cache_put(key, result)
        return result
    except Exception as e:
        errors.append(f"本地 MinerU 失败: {e}")
        raise RuntimeError("；".join(errors))


def _normalize_content_list(raw: list) -> list:
    """将 MinerU 原始 *_content_list.json（本地或云端同构）归一化为统一块结构：
    [{type: text|equation|table, text|latex, page}]，page 为 1-indexed（无则 None）。
    """
    blocks = []
    for b in raw or []:
        t = (b.get("type") or "").lower()
        page = b.get("page_idx")
        page = int(page) + 1 if isinstance(page, int) else None  # 转 1-indexed
        if "equation" in t:
            latex = (b.get("latex") or b.get("text") or "").strip()
            if latex:
                blocks.append({"type": "equation", "latex": latex, "page": page})
        elif t in ("text", ""):
            txt = (b.get("text") or "").strip()
            if txt:
                blocks.append({"type": "text", "text": txt, "page": page})
        elif t == "table":
            txt = (b.get("text") or b.get("html") or "").strip()
            if txt:
                blocks.append({"type": "table", "text": txt, "page": page})
    return blocks


def _load_content_list(main_md_path: str, markdown: str) -> list:
    """从 MinerU 输出目录读取 *_content_list.json，归一化为统一块结构。
    缺失时回退：按 $$...$ / $...$ 切分 Markdown（无 page_idx）。"""
    md_dir = os.path.dirname(main_md_path)
    jsons = glob.glob(os.path.join(md_dir, "**", "*_content_list.json"), recursive=True)
    # 取与主文档同源（路径最深/体积最大）的 content_list
    if jsons:
        try:
            cl = max(jsons, key=os.path.getsize)
            with open(cl, encoding="utf-8") as f:
                raw = json.load(f)
            blocks = _normalize_content_list(raw)
            if blocks:
                return blocks
        except Exception:
            pass  # JSON 解析失败 → 回退切分
    # 回退：用正则切分 Markdown，公式块与文本块交替（无页码）
    import re
    blocks = []
    pos = 0
    for m in re.finditer(r"\$\$[^\$]*\$\$|\$[^\$\n]+\$", markdown):
        if m.start() > pos:
            txt = markdown[pos:m.start()].strip()
            if txt:
                blocks.append({"type": "text", "text": txt, "page": None})
        blocks.append({"type": "equation", "latex": m.group(0), "page": None})
        pos = m.end()
    if pos < len(markdown):
        txt = markdown[pos:].strip()
        if txt:
            blocks.append({"type": "text", "text": txt, "page": None})
    return blocks


def parse_pdf(path: str) -> str:
    """调用 MinerU 解析 PDF，返回 Markdown 文本（公式→LaTeX 完整保留）。

    未安装 mineru 或解析失败时抛出异常，由调用方决定回退策略。
    """
    return _run_mineru(path)[0]


def parse_pdf_structured(path: str) -> list:
    """调用 MinerU 解析 PDF，返回结构化块列表 [{type, text|latex, page}]。

    每个块携带 page（1-indexed 页码，用于公式精确归因）；type ∈ text/equation/table。
    与 parse_pdf 共享同一次 MinerU 调用（进程内缓存），不产生重复开销。
    """
    return _run_mineru(path)[1]
