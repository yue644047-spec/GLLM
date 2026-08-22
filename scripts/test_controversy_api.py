# -*- coding: utf-8 -*-
"""争议挖掘 API 集成测试：用桩驱动替代 Neo4j / LLM，验证模块4 全部接口。

覆盖：概览、列表（实体过滤/阈值/类型/排序/分页）、实体榜、详情、LLM 分析
（结构化 + 缓存 + 旧前端兼容）、导出（md/csv/json）、缓存刷新。

运行：python scripts/test_controversy_api.py
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

from fastapi import FastAPI
from fastapi.testclient import TestClient

import brain_api
from brain_kg import controversy as cv

_fail = []
_pass = [0]


def check(cond, msg):
    if cond:
        _pass[0] += 1
    else:
        _fail.append(msg)
        print("  [FAIL] %s" % msg)


# ---------------------------------------------------------------- 桩：Neo4j 驱动
def _asrt(src, pred, w=None, ev=""):
    return cv.format_assertion(src, pred, w, ev)


_EDGES = [
    # 真实反义冲突（带原文依据、跨 3 篇论文）
    {"source": "Dropout", "target": "泛化能力", "weight": 0.9, "assertions": [
        _asrt("pA.pdf", "提升", 0.9, "加入 Dropout 后测试集准确率提升 3.2 个点"),
        _asrt("pB.pdf", "降低", 0.6, "在小样本设定下 Dropout 反而损害泛化"),
        _asrt("pC.pdf", "提高", 0.8, "复现实验同样观察到泛化提升"),
    ]},
    # 直接否定
    {"source": "批量归一化", "target": "训练稳定性", "weight": 0.7, "assertions": [
        _asrt("pA.pdf", "提升", 0.8, "BN 让训练曲线更平滑"),
        _asrt("pD.pdf", "不提升", 0.5, "在该架构下 BN 并未提升稳定性"),
    ]},
    # 方向倒置（两条反向边）
    {"source": "过拟合", "target": "模型容量", "weight": 0.6, "assertions": [_asrt("pA.pdf", "导致")]},
    {"source": "模型容量", "target": "过拟合", "weight": 0.6, "assertions": [_asrt("pD.pdf", "导致")]},
    # 同义噪声：必须被过滤（旧实现会把这些当争议）
    {"source": "Transformer", "target": "自注意力", "weight": 0.9,
     "assertions": [_asrt("pA.pdf", "提出"), _asrt("pB.pdf", "提出了")]},
    {"source": "Ashish Vaswani", "target": "Attention Is All You Need", "weight": 0.8,
     "assertions": [_asrt("pB.pdf", "提出"), _asrt("pC.pdf", "是作者之一")]},
]

_PAPERS = [
    {"source": "pA.pdf", "title": "论文A：正则化再研究", "published": "2021-05-01",
     "authors": ["张三"], "categories": ["cs.LG"]},
    {"source": "pB.pdf", "title": "论文B：小样本正则化陷阱", "published": "2023-09-12",
     "authors": ["李四"], "categories": ["cs.LG"]},
    {"source": "pC.pdf", "title": "论文C：可复现性研究", "published": "2024-02-02",
     "authors": ["王五"], "categories": ["cs.LG"]},
    {"source": "pD.pdf", "title": "论文D：归一化的边界条件", "published": "2025-01-09",
     "authors": ["赵六"], "categories": ["cs.CV"]},
]


class StubDriver:
    """按查询特征分派的 Neo4j 桩驱动，记录调用次数便于验证缓存生效"""

    def __init__(self):
        self.calls = []

    def read(self, query, **params):
        self.calls.append(query)
        if "asserted_edges" in query:
            return [{"asserted_edges": 7504, "total_edges": 7572, "papers": len(_PAPERS)}]
        if "abstract" in query:
            want = set(params.get("sources") or [])
            return [dict(p, abstract="摘要片段…") for p in _PAPERS if p["source"] in want]
        if "MATCH (p:Paper)" in query:
            want = set(params.get("sources") or [])
            return [p for p in _PAPERS if p["source"] in want]
        if "MATCH (e:Entity) WHERE e.id IN $ids" in query:
            return [{"id": i, "type": "概念", "description": "%s 的描述" % i,
                     "degree": 12, "papers": 3} for i in (params.get("ids") or [])]
        if "collect({source: a.id" in query:
            groups = {}
            for e in _EDGES:
                key = tuple(sorted([e["source"], e["target"]]))
                groups.setdefault(key, []).append(e)
            return [{"edges": v} for v in groups.values()]
        raise AssertionError("桩驱动未覆盖的查询：%s" % query[:120])


_LLM_JSON = ('{"is_real": true, "verdict": "真实争议", "confidence": 0.82, '
             '"summary": "Dropout 对泛化的作用依赖数据规模", '
             '"positions": [{"paper": "论文A", "stance": "提升泛化", "basis": "大数据集实验"}, '
             '{"paper": "论文B", "stance": "损害泛化", "basis": "小样本设定"}], '
             '"root_causes": ["数据规模差异", "评测协议不同"], '
             '"resolution": "在同一数据规模下重做消融实验", '
             '"future_work": ["数据规模自适应正则化"], "risk": "小样本任务上误用正则化"}')

_llm_calls = [0]


def _fake_llm(prompt, temperature=0.7, json_mode=False):
    _llm_calls[0] += 1
    assert "Dropout" in prompt or "实体对" in prompt, "提示词应包含争议上下文"
    return _LLM_JSON


def _install_stubs():
    from brain_kg import llm_client
    brain_api._driver_instance = StubDriver()
    llm_client.generate_response = _fake_llm
    brain_api._cache_store.clear()
    brain_api._analysis_cache.clear()


app = FastAPI()
app.include_router(brain_api.router)
client = TestClient(app)


# ---------------------------------------------------------------- 1. 概览
def test_overview():
    print("[1] /api/controversy/overview")
    r = client.get("/api/controversy/overview")
    check(r.status_code == 200, "概览返回 200，实际 %s %s" % (r.status_code, r.text[:200]))
    d = r.json()
    check(d["candidate_pairs"] == 5, "候选实体对数：%s" % d["candidate_pairs"])
    check(d["controversial_pairs"] == 3, "真实争议对数应为 3，实际 %s" % d["controversial_pairs"])
    check(d["filtered_noise"] == 2, "同义噪声被过滤 2 条，实际 %s" % d["filtered_noise"])
    check(d["signal_pairs"] == 4, "存在差异信号的对为 4，实际 %s" % d["signal_pairs"])
    check(any(t["type"] == "synonym" for t in d["noise_by_type"]), "噪声分布可解释")
    check(d["graph"]["asserted_edges"] == 7504, "图谱统计透传")
    check(d["summary"]["papers"] >= 3, "概览覆盖论文数：%s" % d["summary"]["papers"])
    check(len(d["top_entities"]) > 0 and d["top_entities"][0]["entity"], "Top 实体榜非空")
    check(d["lexicon"]["groups"] >= 25, "词典信息随概览返回")
    check(all("claims" not in p for p in d["top_pairs"]), "概览 top_pairs 不带完整 claims")
    check(any(t["type"] == "antonym" for t in d["summary"]["by_type"]), "类型分布含反义对立")


# ---------------------------------------------------------------- 2. 列表
def test_topics():
    print("[2] /api/controversy/topics")
    r = client.get("/api/controversy/topics")
    d = r.json()
    check(r.status_code == 200, "列表返回 200")
    check(d["total"] == 3, "默认阈值下 total=3，实际 %s" % d["total"])
    types = {c["conflict_type"] for c in d["controversies"]}
    check("antonym" in types and "negation" in types and "directional" in types,
          "三类真实冲突均被挖出：%s" % types)
    check(not any("Transformer" in c["entity"] or "Transformer" in c["target"]
                  for c in d["controversies"]), "同义噪声不出现在列表中")

    top = d["controversies"][0]
    check(top["conflict_type"] in cv.REAL_CONFLICT_TYPES, "首条为真实冲突类型")
    scores = [c["score"] for c in d["controversies"]]
    check(scores == sorted(scores, reverse=True), "默认按综合评分降序")
    by_sev = client.get("/api/controversy/topics", params={"sort": "severity"}).json()
    check(by_sev["controversies"][0]["conflict_type"] == "negation",
          "按严重度排序时直接否定居首，实际 %s" % by_sev["controversies"][0]["conflict_type"])
    check(top["pred1"] and top["paper1"] and "conflict_score" in top, "旧前端兼容字段保留")
    check(top["claims"] and top["claims"][0]["title"].startswith("论文"), "claims 带论文标题")
    check(any(c.get("evidence") for c in top["claims"]), "claims 带原文依据")

    # 服务端实体过滤（旧实现只能前端过滤 top100，会漏）
    r2 = client.get("/api/controversy/topics", params={"entity": "泛化能力"})
    d2 = r2.json()
    check(d2["total"] == 1, "按实体过滤命中 1 条，实际 %s" % d2["total"])
    check("Dropout" in (d2["controversies"][0]["entity"], d2["controversies"][0]["target"]),
          "过滤不区分方向：作为 target 出现的实体也能命中")
    check(client.get("/api/controversy/topics",
                     params={"entity": "DROPOUT"}).json()["total"] == 1, "实体过滤大小写不敏感")
    check(client.get("/api/controversy/topics",
                     params={"entity": "不存在的实体"}).json()["total"] == 0, "无命中返回空列表")

    # 阈值 / 类型 / 排序 / 分页
    loose = client.get("/api/controversy/topics", params={"min_severity": 0}).json()
    check(loose["total"] == 4, "阈值 0 时纳入同义记录，实际 %s" % loose["total"])
    check(any(c["conflict_type"] == "synonym" for c in loose["controversies"]),
          "阈值 0 时可见被判同义的对（便于人工复核规则）")
    check(client.get("/api/controversy/topics",
                     params={"min_severity": 0.99}).json()["total"] == 1, "阈值 0.99 仅剩否定型")
    only = client.get("/api/controversy/topics", params={"conflict_type": "antonym"}).json()
    check(only["total"] == 1 and only["controversies"][0]["conflict_type"] == "antonym",
          "类型过滤生效")
    multi = client.get("/api/controversy/topics",
                       params={"conflict_type": "antonym,negation"}).json()
    check(multi["total"] == 2, "多类型过滤（逗号分隔）生效")
    page = client.get("/api/controversy/topics", params={"limit": 1, "offset": 1}).json()
    check(len(page["controversies"]) == 1 and page["total"] == 3, "分页 limit/offset 生效")
    check(page["controversies"][0]["entity"] != top["entity"], "offset 真正跳过了首条")
    recent = client.get("/api/controversy/topics", params={"sort": "recent"}).json()
    check(recent["controversies"][0]["year_span"][-1] >= 2024, "按最新年份排序生效")
    papers_sort = client.get("/api/controversy/topics", params={"sort": "papers"}).json()
    check(papers_sort["controversies"][0]["paper_count"] == 3, "按论文数排序生效")
    slim = client.get("/api/controversy/topics", params={"with_claims": False}).json()
    check(all("claims" not in c for c in slim["controversies"]), "with_claims=false 可精简响应")
    check("stats" in d and d["stats"]["pairs"] == d["total"], "列表附带统计")


# ---------------------------------------------------------------- 3. 实体榜
def test_entities():
    print("[3] /api/controversy/entities")
    d = client.get("/api/controversy/entities").json()
    check(len(d["entities"]) == 6, "3 组争议涉及 6 个实体，实际 %s" % len(d["entities"]))
    e0 = d["entities"][0]
    for f in ("entity", "conflicts", "max_severity", "score", "paper_count",
              "predicates", "targets", "top_type_label"):
        check(f in e0, "实体榜含字段 %s" % f)
    check(isinstance(e0["predicates"], list) and isinstance(e0["paper_count"], int),
          "旧前端使用的 predicates/paper_count 字段类型正确")
    check(client.get("/api/controversy/entities", params={"limit": 2}).json()["total"] == 2,
          "实体榜 limit 生效")
    check(client.get("/api/controversy/entities",
                     params={"conflict_type": "directional"}).json()["total"] == 2,
          "实体榜类型过滤生效")


# ---------------------------------------------------------------- 4. 详情
def test_detail():
    print("[4] /api/controversy/detail")
    r = client.get("/api/controversy/detail",
                   params={"entity": "Dropout", "target": "泛化能力"})
    check(r.status_code == 200, "详情返回 200，实际 %s %s" % (r.status_code, r.text[:200]))
    d = r.json()
    check(len(d["claims"]) == 3, "详情返回 3 条断言，实际 %s" % len(d["claims"]))
    check(len(d["papers"]) == 3 and d["papers"][0]["abstract"], "详情带论文元数据与摘要")
    check(len(d["entity_meta"]) == 2 and all(v["description"] for v in d["entity_meta"].values()),
          "详情带实体元数据")
    check(d["conflict_type_meta"].get("label"), "详情带冲突类型说明")
    check(len(d["conflicts"]) >= 2, "详情返回完整冲突两两对比")
    rev = client.get("/api/controversy/detail",
                     params={"entity": "泛化能力", "target": "Dropout"})
    check(rev.status_code == 200, "详情实体顺序无关")
    check(client.get("/api/controversy/detail",
                     params={"entity": "X", "target": "Y"}).status_code == 404,
          "未知实体对返回 404")
    check(client.get("/api/controversy/detail", params={"entity": "Dropout"}).status_code == 422,
          "缺少必填参数返回 422")


# ---------------------------------------------------------------- 5. LLM 分析
def test_analyze():
    print("[5] /api/controversy/analyze")
    _llm_calls[0] = 0
    r = client.post("/api/controversy/analyze",
                    json={"entity": "Dropout", "target": "泛化能力"})
    check(r.status_code == 200, "分析返回 200，实际 %s %s" % (r.status_code, r.text[:300]))
    d = r.json()
    check(d["llm_structured"] and d["structured"]["verdict"] == "真实争议", "结构化裁决解析成功")
    check(abs(d["structured"]["confidence"] - 0.82) < 1e-6, "置信度透传")
    check(len(d["structured"]["positions"]) == 2, "双方立场解析")
    check("【结论】" in d["analysis"] and "分歧根因" in d["analysis"],
          "analysis 文本兼容旧前端渲染")
    check(d["severity"] > 0 and d["conflict_label"], "响应带规则引擎判定结果")
    check(len(d["claims"]) == 3 and d["cached"] is False, "首次调用未走缓存")

    r2 = client.post("/api/controversy/analyze",
                     json={"entity": "Dropout", "target": "泛化能力"}).json()
    check(r2["cached"] is True and _llm_calls[0] == 1, "二次调用命中缓存，未重复调 LLM")
    client.post("/api/controversy/analyze",
                json={"entity": "Dropout", "target": "泛化能力", "force": True})
    check(_llm_calls[0] == 2, "force=true 绕过缓存")

    # 旧前端调用形态：图谱中没有该实体对，用请求里的两条断言兜底
    legacy = client.post("/api/controversy/analyze", json={
        "entity": "方法X", "target": "指标Y", "pred1": "提升", "pred2": "降低",
        "paper1": "论文甲", "paper2": "论文乙"}).json()
    check(legacy["conflict_type"] == "antonym", "兜底记录仍能判定冲突类型")
    check(legacy["paper1"] == "论文甲" and legacy["pred2"] == "降低", "兜底记录回显旧字段")
    same = client.post("/api/controversy/analyze", json={
        "entity": "方法X", "target": "指标Z", "pred1": "提出", "pred2": "提出了",
        "paper1": "论文甲", "paper2": "论文乙"}).json()
    check(same["conflict_type"] in ("synonym", "identical"), "同义兜底记录如实标注为非争议")
    check(client.post("/api/controversy/analyze", json={"entity": ""}).status_code == 400,
          "缺少实体返回 400")


# ---------------------------------------------------------------- 6. 导出
def test_export():
    print("[6] /api/controversy/export")
    md = client.get("/api/controversy/export", params={"format": "md"})
    check(md.status_code == 200 and "text/markdown" in md.headers["content-type"],
          "Markdown 导出 Content-Type")
    check("attachment" in md.headers.get("content-disposition", ""), "带下载附件头")
    check(md.text.startswith("# ") and "Dropout" in md.text, "Markdown 内容正确")
    csv_r = client.get("/api/controversy/export", params={"format": "csv"})
    check("text/csv" in csv_r.headers["content-type"], "CSV Content-Type")
    check(csv_r.text.startswith("\ufeff"), "CSV 带 BOM（Excel 友好）")
    check(len([l for l in csv_r.text.splitlines() if l.strip()]) == 4, "CSV 行数 = 3 争议 + 表头")
    js = client.get("/api/controversy/export", params={"format": "json"}).json()
    check(js["total"] == 3 and js["stats"]["pairs"] == 3, "JSON 导出含统计")
    check(js["records"][0]["claims"], "JSON 导出含完整证据链")
    check(client.get("/api/controversy/export",
                     params={"format": "md", "entity": "Dropout"}).text.count("## ") == 1,
          "导出支持实体过滤")
    check(client.get("/api/controversy/export", params={"format": "xls"}).status_code == 400,
          "非法格式返回 400")


# ---------------------------------------------------------------- 7. 缓存刷新
def test_refresh():
    print("[7] /api/controversy/refresh")
    client.get("/api/controversy/topics")
    before = len(brain_api._driver_instance.calls)
    client.get("/api/controversy/topics")
    check(len(brain_api._driver_instance.calls) == before, "TTL 缓存命中，未重复查询 Neo4j")
    d = client.post("/api/controversy/refresh").json()
    check(d["cleared_cache_keys"] >= 1 and "message" in d, "刷新返回清理统计")
    client.get("/api/controversy/topics")
    check(len(brain_api._driver_instance.calls) > before, "刷新后重新查询 Neo4j")
    check(brain_api._analysis_cache == {}, "LLM 分析缓存被清空")


def main():
    _install_stubs()
    for fn in (test_overview, test_topics, test_entities, test_detail,
               test_analyze, test_export, test_refresh):
        fn()
    print("\n通过 %d 项断言，失败 %d 项" % (_pass[0], len(_fail)))
    if _fail:
        print("失败明细：")
        for m in _fail:
            print("  - %s" % m)
        return 1
    print("争议挖掘 API 全部测试通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
