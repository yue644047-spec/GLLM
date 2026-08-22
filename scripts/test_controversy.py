# -*- coding: utf-8 -*-
"""争议挖掘引擎单元测试（纯逻辑，无需 Neo4j / LLM / 网络）

运行：python scripts/test_controversy.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain_kg import controversy as cv

_fail = []
_pass = [0]


def check(cond, msg):
    if cond:
        _pass[0] += 1
    else:
        _fail.append(msg)
        print("  [FAIL] %s" % msg)


def case_type(pred_a, pred_b, expect_type, reversed_direction=False):
    got = cv.classify(pred_a, pred_b, reversed_direction=reversed_direction)
    check(got["type"] == expect_type,
          "classify(%r, %r, rev=%s) -> %s(%.2f)，期望 %s｜%s" % (
              pred_a, pred_b, reversed_direction, got["type"], got["severity"],
              expect_type, got["reason"]))


# ---------------------------------------------------------------- 1. 谓词归一化
def test_normalize():
    print("[1] 谓词归一化")
    check(cv.normalize_predicate("提出了") == "提出", "提出了 -> 提出")
    check(cv.normalize_predicate("  显著提升了 ") == "提升", "显著提升了 -> 提升")
    check(cv.normalize_predicate("Improves") == "improves", "Improves -> improves")
    check(cv.normalize_predicate("应用于。") == "应用于", "去尾标点")
    check(cv.normalize_predicate("") == "", "空串安全")
    check(cv.normalize_predicate(None) == "", "None 安全")


# ---------------------------------------------------------------- 2. 语义组归类
def test_groups():
    print("[2] 语义组归类")
    for pred, group in [
        ("提出", "PROPOSE"), ("提出了", "PROPOSE"), ("创建", "PROPOSE"), ("首次提出", "PROPOSE"),
        ("是作者之一", "AUTHOR"), ("撰写", "AUTHOR"), ("合著", "AUTHOR"),
        ("是", "IS_A"), ("即", "IS_A"), ("是一种", "IS_A"),
        ("应用于", "USE"), ("使用", "USE"), ("基于", "USE"),
        ("显著提升", "IMPROVE"), ("提高了", "IMPROVE"), ("增强", "IMPROVE"),
        ("降低", "DEGRADE"), ("削弱", "DEGRADE"),
        ("优于", "OUTPERFORM"), ("不如", "UNDERPERFORM"),
        ("反驳", "REFUTE"), ("证实", "SUPPORT"),
        ("无关", "INDEPENDENT"), ("相关", "CORRELATE"),
        ("解决", "SOLVE"), ("失效", "FAIL"),
        ("包含", "HAS_PART"), ("属于", "PART_OF"),
    ]:
        info = cv.analyze_predicate(pred)
        check(info["group"] == group,
              "analyze(%r).group = %r，期望 %r" % (pred, info["group"], group))

    neg = cv.analyze_predicate("不提升")
    check(neg["negated"] and neg["group"] == "IMPROVE", "不提升 -> IMPROVE + negated")
    neg2 = cv.analyze_predicate("无法解决")
    check(neg2["group"] == "FAIL", "无法解决 命中 FAIL 词条（优先于否定拆解）")
    pas = cv.analyze_predicate("被提出")
    check(pas["passive"] and pas["group"] == "PROPOSE", "被提出 -> PROPOSE + passive")
    unknown = cv.analyze_predicate("咕咕嘎嘎")
    check(unknown["group"] == "", "未登录谓词 group 为空")


# ---------------------------------------------------------------- 3. 假阳性抑制
def test_false_positives():
    print("[3] 同义/近义假阳性抑制（旧实现在这里全判为争议）")
    for a, b in [("提出", "提出了"), ("提出了", "创建"), ("提出", "是作者之一"),
                 ("是", "即"), ("应用于", "用于"), ("撰写", "合著"),
                 ("提升", "提高"), ("evaluates", "benchmarks"),
                 ("提出了", "创建"), ("撰写", "发表于"), ("包含", "使用"),
                 ("引用", "使用"), ("定义", "提出"), ("是", "定义为")]:
        got = cv.classify(a, b)
        check(got["severity"] < cv.DEFAULT_MIN_SEVERITY,
              "%r vs %r 应判为非争议，实际 %s(%.2f)" % (a, b, got["type"], got["severity"]))


# ---------------------------------------------------------------- 4. 真实冲突识别
def test_real_conflicts():
    print("[4] 真实冲突识别")
    case_type("提升", "降低", "antonym")
    case_type("优于", "劣于", "antonym")
    case_type("证实", "反驳", "antonym")
    case_type("解决", "失效", "antonym")
    case_type("相关", "无关", "antonym")
    case_type("等价于", "不同于", "antonym")
    case_type("提升", "失效", "antonym")
    case_type("有效", "无效", "antonym")
    case_type("提升", "不提升", "negation")
    case_type("导致", "不导致", "negation")
    case_type("导致", "导致", "directional", reversed_direction=True)
    case_type("包含", "属于", "directional")
    case_type("包含", "属于", "synonym", reversed_direction=True)
    case_type("相关", "相关", "synonym", reversed_direction=True)
    case_type("提出", "被提出", "synonym", reversed_direction=True)
    case_type("提出", "反驳", "divergent")
    case_type("提出", "使用", "facet")
    case_type("不提升", "降低", "synonym")

    # 分类学断言与功能性断言互补（真实库中 "是一种" vs "解决" 曾被误判为分歧）
    case_type("是一种", "解决", "facet")
    case_type("是", "采用", "facet")
    case_type("使用", "是", "facet")
    # 实体别名对：同一性关系的方向差异只是措辞（DT 是 Decision Transformer）
    check(cv.alias_like("Decision Transformer", "DT"), "首字母缩写识别为别名")
    check(cv.alias_like("D4RL数据集", "D4RL"), "包含关系识别为别名")
    check(not cv.alias_like("Transformer", "自注意力"), "无关实体不判别名")
    check(not cv.alias_like("LLaMA", "大语言模型"), "中英不同名不误判别名")
    check(not cv.alias_like("", "DT"), "空名不判别名")
    case_type("是", "即", "directional", reversed_direction=True)
    got = cv.classify("是", "即", reversed_direction=True, alias_pair=True)
    check(got["severity"] == 0.0 or got["type"] in ("synonym", "identical"),
          "别名对的同一性关系方向反转不算争议，实际 %s(%.2f)" % (got["type"], got["severity"]))

    sev_neg = cv.classify("提升", "不提升")["severity"]
    sev_ant = cv.classify("提升", "降低")["severity"]
    sev_div = cv.classify("提出", "反驳")["severity"]
    check(sev_neg > sev_ant > sev_div, "严重度排序 negation > antonym > divergent")


# ---------------------------------------------------------------- 5. 断言序列化
def test_assertion_io():
    print("[5] 断言序列化 / 解析")
    legacy = cv.parse_assertion("2201.00978v1.pdf::提出")
    check(legacy["source"] == "2201.00978v1.pdf" and legacy["predicate"] == "提出"
          and legacy["weight"] is None and legacy["evidence"] == "", "旧格式兼容解析")

    raw = cv.format_assertion("p1.pdf", "提升", 0.87, "实验表明该模块显著提升准确率")
    got = cv.parse_assertion(raw)
    check(got["source"] == "p1.pdf" and got["predicate"] == "提升", "新格式往返：来源/谓词")
    check(abs((got["weight"] or 0) - 0.87) < 1e-6, "新格式往返：权重")
    check(got["evidence"].startswith("实验表明"), "新格式往返：原文依据")

    dirty = cv.format_assertion("p2.pdf", "提::升", 2.5, "a" * 500)
    parsed = cv.parse_assertion(dirty)
    check("::" not in parsed["predicate"], "谓词中的 :: 被清洗")
    check(abs((parsed["weight"] or 0) - 1.0) < 1e-6, "权重被裁剪到 <=1")
    check(len(parsed["evidence"]) <= cv.EVIDENCE_MAX_LEN, "原文依据被截断")
    check(cv.parse_assertion("")["predicate"] == "关联", "空断言兜底谓词")
    check(cv.parse_assertion("p3.pdf::关联::not-a-number")["evidence"] == "not-a-number",
          "第三段非数字时按依据解析")


# ---------------------------------------------------------------- 6. 端到端挖掘
_EDGES = [
    {"source": "Dropout", "target": "泛化能力", "weight": 0.8, "assertions": [
        cv.format_assertion("pA.pdf", "提升", 0.9, "加入 Dropout 后测试集准确率提升 3 个点"),
        cv.format_assertion("pB.pdf", "降低", 0.7, "Dropout 在小数据集上反而降低泛化能力"),
    ]},
    {"source": "Transformer", "target": "自注意力", "weight": 0.9, "assertions": [
        "pA.pdf::提出", "pC.pdf::提出了"]},
    {"source": "过拟合", "target": "模型容量", "weight": 0.6, "assertions": ["pA.pdf::导致"]},
    {"source": "模型容量", "target": "过拟合", "weight": 0.6, "assertions": ["pD.pdf::导致"]},
    {"source": "BERT", "target": "GLUE", "weight": 0.5, "assertions": ["pA.pdf::评估"]},
    # 别名对的正反向同一性断言：不应成为争议
    {"source": "Decision Transformer", "target": "DT", "weight": 0.5, "assertions": ["pA.pdf::即"]},
    {"source": "DT", "target": "Decision Transformer", "weight": 0.5, "assertions": ["pB.pdf::是"]},
    {"source": "X", "target": "X", "weight": 0.5, "assertions": ["pA.pdf::提升", "pB.pdf::降低"]},
    {"source": "", "target": "Y", "weight": 0.5, "assertions": ["pA.pdf::提升"]},
]
_PAPERS = {
    "pA.pdf": {"title": "论文A：正则化再研究", "published": "2021-05-01"},
    "pB.pdf": {"title": "论文B：小样本下的正则化陷阱", "published": "2023-09-12"},
    "pC.pdf": {"title": "论文C：注意力综述", "published": "2022-01-01"},
    "pD.pdf": {"title": "论文D：容量与过拟合的因果方向", "published": "2024-03-03"},
}


def test_mining():
    print("[6] 端到端挖掘")
    recs = cv.mine_pairs(_EDGES, _PAPERS)
    pairs = {(r["entity"], r["target"]) for r in recs}
    check(("Dropout", "泛化能力") in pairs or ("泛化能力", "Dropout") in pairs,
          "反义冲突被挖出")
    check(not any("Transformer" in p for p in pairs), "同义噪声被过滤")
    check(any("过拟合" in p for p in pairs), "跨反向边的方向倒置被合并挖出")
    check(not any("BERT" in p for p in pairs), "单篇断言不产生争议")
    check(not any("X" in p for p in pairs), "自环被跳过")
    check(not any("DT" in p for p in pairs), "别名对的同一性断言不产生争议")

    top = recs[0]
    check(top["conflict_type"] == "antonym", "最高分记录为反义对立，实际 %s" % top["conflict_type"])
    check(top["paper_count"] == 2, "论文数统计正确")
    check(top["year_span"] == [2021, 2023], "年份跨度：%s" % (top["year_span"],))
    check(top["has_evidence"], "原文依据被携带")
    check(top["pred1"] and top["paper1"] and top["conflict_score"] == top["score"],
          "兼容字段（pred1/paper1/conflict_score）齐备")
    check(all(0.0 <= r["score"] <= 1.0 for r in recs), "评分落在 0~1")
    check([r["score"] for r in recs] == sorted([r["score"] for r in recs], reverse=True),
          "按评分降序")

    check(len(cv.mine_pairs(_EDGES, _PAPERS, min_severity=0.99)) <= 1, "高阈值收紧结果")
    only = cv.mine_pairs(_EDGES, _PAPERS, entity="dropout")
    check(len(only) == 1 and only[0]["entity"] in ("Dropout", "泛化能力"),
          "实体过滤（大小写不敏感）生效")
    check(cv.mine_pairs([], {}) == [], "空输入安全")
    check(cv.mine_pairs(None, None) == [], "None 输入安全")

    nometa = cv.mine_pairs(_EDGES, {})
    check(all(c["title"] for r in nometa for c in r["claims"]), "缺元数据时标题回退 source")


# ---------------------------------------------------------------- 7. 聚合 / 概览
def test_aggregate():
    print("[7] 聚合与概览")
    recs = cv.mine_pairs(_EDGES, _PAPERS)
    ents = cv.aggregate_entities(recs)
    check(ents and ents[0]["conflicts"] >= 1, "实体榜非空")
    check(all("paper_sources" not in e for e in ents), "内部 set 字段已清理（可 JSON 序列化）")
    check(all(e["top_type_label"] for e in ents), "实体榜带类型标签")
    check(len(cv.aggregate_entities(recs, limit=1)) == 1, "实体榜 limit 生效")

    stat = cv.summarize(recs)
    check(stat["pairs"] == len(recs), "概览 pairs 一致")
    check(stat["papers"] >= 3 and stat["entities"] >= 4, "概览覆盖统计合理")
    check(sum(t["count"] for t in stat["by_type"]) == len(recs), "类型分布求和一致")
    check(cv.summarize([])["pairs"] == 0, "空概览安全")


# ---------------------------------------------------------------- 8. LLM 提示词 / 解析
def test_llm_helpers():
    print("[8] LLM 提示词与结构化解析")
    rec = cv.mine_pairs(_EDGES, _PAPERS)[0]
    prompt = cv.build_analysis_prompt(rec)
    check(rec["entity"] in prompt and rec["target"] in prompt, "提示词含实体对")
    check("原文依据" in prompt, "提示词携带原文依据")
    check("is_real" in prompt and "JSON" in prompt, "提示词要求结构化 JSON")

    good = cv.parse_analysis('{"is_real": true, "verdict": "真实争议", "confidence": 0.9, '
                             '"summary": "焦点", "positions": [{"paper": "A", "stance": "支持"}], '
                             '"root_causes": ["数据集差异"], "future_work": "复现实验"}')
    check(good["is_real"] and good["verdict"] == "真实争议", "结构化解析基本字段")
    check(abs(good["confidence"] - 0.9) < 1e-6, "置信度解析")
    check(good["positions"][0]["paper"] == "A", "立场列表解析")
    check(good["future_work"] == ["复现实验"], "字符串字段自动包装为列表")

    fenced = cv.parse_analysis(
        "说明如下：\n```json\n{\"is_real\": false, \"summary\": \"同义\"}\n```\n完")
    check(fenced and fenced["is_real"] is False, "代码块包裹的 JSON 可解析")
    trailing = cv.parse_analysis('{"is_real": true, "root_causes": ["a",],}')
    check(trailing.get("root_causes") == ["a"], "尾随逗号可修复")
    check(cv.parse_analysis("完全不是 JSON") == {}, "非 JSON 返回空字典")
    check(cv.parse_analysis("") == {}, "空文本返回空字典")
    check(cv.parse_analysis('{"confidence": "abc"}')["confidence"] == 0.0, "非法置信度兜底 0")


# ---------------------------------------------------------------- 9. 导出
def test_export():
    print("[9] 报告导出")
    recs = cv.mine_pairs(_EDGES, _PAPERS)
    md = cv.render_markdown(recs)
    check(md.startswith("# "), "Markdown 以标题开头")
    check(recs[0]["entity"] in md and "原文依据" in md, "Markdown 含实体与证据列")
    csv_text = cv.render_csv(recs)
    check(csv_text.splitlines()[0].startswith("实体,"), "CSV 表头正确")
    check(len([l for l in csv_text.splitlines() if l.strip()]) == len(recs) + 1,
          "CSV 行数 = 记录数 + 表头")
    info = cv.lexicon_info()
    check(info["groups"] >= 25 and info["predicates"] >= 250,
          "词典规模：%s 组 / %s 谓词" % (info["groups"], info["predicates"]))
    check(len(info["conflict_types"]) == len(cv.CONFLICT_TYPES), "冲突类型元数据完整")


def main():
    for fn in (test_normalize, test_groups, test_false_positives, test_real_conflicts,
               test_assertion_io, test_mining, test_aggregate, test_llm_helpers, test_export):
        fn()
    print("\n通过 %d 项断言，失败 %d 项" % (_pass[0], len(_fail)))
    if _fail:
        print("失败明细：")
        for m in _fail:
            print("  - %s" % m)
        return 1
    print("争议挖掘引擎全部测试通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
