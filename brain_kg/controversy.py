# -*- coding: utf-8 -*-
"""争议挖掘引擎：谓词语义归一化 -> 冲突类型判定 -> 争议强度评分 -> 报告渲染。

背景
----
图谱中同一实体对可能被多篇论文断言为不同谓词（RELATES_TO.assertions 累积
"论文source::谓词[::权重::原文依据]"）。但"谓词字符串不同"绝大多数只是同义
表达（提出 / 提出了 / 创建），若直接把"谓词不同"当作争议，会产出几乎全是
假阳性的列表（本库实测多断言边中真实矛盾为 0）。

本模块把谓词映射到语义组（PROPOSE / IMPROVE / REFUTE ...），再按语义组之间的
关系判定冲突类型与严重度：

    negation    直接否定    同一语义一篇肯定、一篇否定（有效 vs 无效）    1.00
    antonym     反义对立    结论方向相反（提升 vs 降低、优于 vs 劣于）    0.85~0.95
    directional 方向倒置    非对称关系被断言为相反方向（A导致B/B导致A）  0.72
    divergent   语义分歧    落在不同语义范畴的互斥断言                    0.45
    facet       视角差异    同一事实的不同描述侧面，争议性弱              0.22
    synonym     同义表达    语义等价，不构成争议                          0.00
    identical   完全一致    归一化后完全相同                              0.00

同时处理三类容易误判的语言现象：
  * 否定（不/未/无/非/无法...）：与反义组叠加时会"抵消"（不提升 ~= 降低）；
  * 被动（被/受/由/经）：使论断方向反转（A 被 B 提出 == B 提出 A）；
  * 逆关系（包含 / 属于）：方向相反时两条断言其实一致。

纯函数实现，不依赖 Neo4j / LLM / 网络，可单独单测（见 scripts/test_controversy.py）。
"""
from __future__ import annotations

import math
import re

# ============================================================ 冲突类型元数据
# base：该类型的基准严重度（0~1），前端据 color/label 渲染徽标
CONFLICT_TYPES = {
    "negation": {"label": "直接否定", "color": "#e5484d", "base": 1.00,
                 "desc": "同一语义关系被一篇论文肯定、另一篇否定"},
    "antonym": {"label": "反义对立", "color": "#f76808", "base": 0.90,
                "desc": "两篇论文给出方向相反的结论（如提升 vs 降低）"},
    "directional": {"label": "方向倒置", "color": "#f5a623", "base": 0.72,
                    "desc": "非对称关系被断言为相反的作用方向"},
    "divergent": {"label": "语义分歧", "color": "#3b82f6", "base": 0.45,
                  "desc": "同一实体对被归入互斥的语义范畴"},
    "facet": {"label": "视角差异", "color": "#8b8d98", "base": 0.22,
              "desc": "同一事实的不同描述侧面，争议性较弱"},
    "synonym": {"label": "同义表达", "color": "#30a46c", "base": 0.00,
                "desc": "语义等价的不同措辞，不构成争议"},
    "identical": {"label": "完全一致", "color": "#30a46c", "base": 0.00,
                  "desc": "谓词归一化后完全相同"},
}

# 真实争议类型（严重度阈值之上才纳入争议列表）
REAL_CONFLICT_TYPES = ("negation", "antonym", "directional", "divergent")
# 类型排序权重（越大越严重），用于挑选"代表性冲突"
_TYPE_RANK = {"negation": 6, "antonym": 5, "directional": 4, "divergent": 3,
              "facet": 2, "synonym": 1, "identical": 0}

DEFAULT_MIN_SEVERITY = 0.4   # 默认只展示 divergent 及以上
EVIDENCE_MAX_LEN = 160       # 单条原文依据入库长度上限


# ============================================================ 谓词语义词典
# group -> (中文代表词, 同义谓词/表达列表)
_GROUP_DEFS = {
    "PROPOSE": ("提出", [
        "提出", "提出了", "首次提出", "率先提出", "引入", "引入了", "提议", "创建", "创建了",
        "构建", "构造", "设计", "设计了", "开发", "开发了", "发明", "推出", "建立", "给出",
        "propose", "proposes", "proposed", "introduce", "introduces", "present", "presents"]),
    "AUTHOR": ("撰写", [
        "作者", "是作者之一", "第一作者", "通讯作者", "合作者", "撰写", "撰写了", "合著",
        "著", "编写", "共同撰写", "署名", "author", "authored", "co-author", "wrote"]),
    "PUBLISH": ("发表于", [
        "发表于", "发表", "收录于", "刊载于", "刊登于", "投稿至", "published in", "appears in"]),
    "AFFILIATE": ("隶属于", [
        "隶属于", "任职于", "就职于", "来自", "所属机构", "affiliated with"]),
    "IS_A": ("是", [
        "是", "即", "为", "是一种", "是一个", "是一类", "称为", "又称", "叫做", "被称为",
        "归类为", "视为", "is", "is a", "is an", "refers to"]),
    "HAS_PART": ("包含", [
        "包含", "包括", "含有", "具有", "拥有", "涵盖", "内含", "由组成", "由构成",
        "contains", "includes", "consists of", "comprises"]),
    "PART_OF": ("属于", [
        "属于", "组成", "构成", "是的一部分", "隶属", "归属于", "belongs to", "part of"]),
    "USE": ("使用", [
        "使用", "采用", "利用", "应用", "应用于", "用于", "基于", "借助", "依托", "调用",
        "运用", "uses", "used", "applies", "applied to", "based on", "leverages"]),
    "REQUIRE": ("依赖", [
        "依赖", "依赖于", "需要", "要求", "前提是", "必须", "以为前提",
        "requires", "depends on", "relies on"]),
    "IMPROVE": ("提升", [
        "提升", "提高", "改进", "优化", "增强", "改善", "增加", "加速", "促进", "强化",
        "改良", "有助于", "有效", "improve", "improves", "enhance", "enhances", "boost",
        "increase", "increases", "accelerates", "benefits"]),
    "DEGRADE": ("降低", [
        "降低", "减少", "削弱", "恶化", "下降", "损害", "抑制", "阻碍", "破坏", "减弱",
        "无效", "degrade", "degrades", "reduce", "reduces", "decrease", "decreases",
        "hurts", "harms", "impairs"]),
    "OUTPERFORM": ("优于", [
        "优于", "超过", "超越", "好于", "强于", "胜过", "领先于", "高于", "outperform",
        "outperforms", "surpasses", "exceeds", "better than"]),
    "UNDERPERFORM": ("劣于", [
        "劣于", "不如", "弱于", "差于", "低于", "落后于", "逊于", "underperforms",
        "worse than", "falls behind"]),
    "SUPPORT": ("支持", [
        "支持", "证实", "印证", "佐证", "验证", "证明", "确认", "支撑", "复现",
        "confirms", "supports", "validates", "proves", "corroborates"]),
    "REFUTE": ("反驳", [
        "反驳", "否定", "质疑", "推翻", "反对", "驳斥", "证伪", "挑战", "批评",
        "refutes", "contradicts", "challenges", "disproves", "questions"]),
    "CAUSE": ("导致", [
        "导致", "引起", "造成", "产生", "诱发", "决定", "引发", "带来", "触发",
        "causes", "leads to", "results in", "induces"]),
    "CORRELATE": ("相关", [
        "相关", "关联", "有关", "相关联", "相关性", "正相关", "呈正相关", "耦合",
        "correlates", "related to", "associated with"]),
    "INDEPENDENT": ("无关", [
        "无关", "不相关", "独立于", "互不影响", "无影响", "无关联", "不受影响",
        "independent of", "unrelated", "orthogonal to"]),
    "EQUIVALENT": ("等价于", [
        "等价于", "等同于", "等同", "一致", "相同", "相当于", "可互换", "同构于",
        "equivalent to", "same as", "identical to"]),
    "DIFFER": ("不同于", [
        "不同于", "区别于", "有别于", "差异", "不同", "区分", "对立于",
        "differs from", "distinct from", "differs"]),
    "SOLVE": ("解决", [
        "解决", "克服", "处理", "缓解", "修复", "消除", "攻克", "解决了", "适用于",
        "solves", "addresses", "mitigates", "overcomes", "alleviates"]),
    "FAIL": ("失效", [
        "失效", "无法解决", "不适用", "局限", "局限于", "失败", "不奏效", "难以处理",
        "存在缺陷", "fails", "fails to", "limitation of", "inapplicable"]),
    "EVALUATE": ("评估", [
        "评估", "测试", "评测", "基准测试", "实验验证", "衡量", "度量", "对标",
        "evaluates", "benchmarks", "measures", "tested on"]),
    "EXTEND": ("扩展", [
        "扩展", "泛化", "推广", "继承", "延伸", "拓展", "衍生", "改编",
        "extends", "generalizes", "inherits"]),
    "REPLACE": ("替代", [
        "替代", "取代", "代替", "替换", "淘汰", "replaces", "substitutes", "supersedes"]),
    "DEFINE": ("定义", [
        "定义", "定义为", "定义于", "形式化", "刻画", "表述为", "defines", "formalizes"]),
    "COOPERATE": ("合作", [
        "合作", "共同研究", "协作", "联合", "合著于", "collaborates", "cooperates"]),
    "TRAIN": ("训练", [
        "训练", "预训练", "微调", "训练于", "拟合", "trains", "trained on",
        "fine-tunes", "pretrained on"]),
    "COMPARE": ("对比", [
        "对比", "比较", "相比", "对照", "compares", "compared with", "versus"]),
    "REFERENCE": ("引用", [
        "引用", "参考", "引述", "沿用", "cites", "references"]),
    "STUDY": ("研究", [
        "研究", "探讨", "分析", "考察", "讨论", "描述", "阐述", "综述", "关注",
        "studies", "analyzes", "investigates", "discusses", "describes"]),
    "GENERATE": ("生成", [
        "生成", "产出", "输出", "合成", "预测", "generates", "produces", "outputs"]),
    "IMPLEMENT": ("实现", [
        "实现", "部署", "落地", "实施", "集成", "implements", "deploys", "integrates"]),
}

GROUP_LABELS = {g: v[0] for g, v in _GROUP_DEFS.items()}

_PRED2GROUP = {}
for _g, (_lab, _words) in _GROUP_DEFS.items():
    for _w in _words:
        _PRED2GROUP.setdefault(_w.lower(), _g)
# 子串扫描用键（长度 >= 2，避免单字"是/为"在长谓词中乱命中）；长键优先
_SCAN_KEYS = sorted((k for k in _PRED2GROUP if len(k) >= 2), key=len, reverse=True)

# 粗粒度语义家族：同家族的不同语义组视为"视角差异"，跨家族视为"语义分歧"
_FAMILIES = {
    "META": ("AUTHOR", "PUBLISH", "AFFILIATE", "REFERENCE", "COOPERATE"),
    "TAXONOMY": ("IS_A", "HAS_PART", "PART_OF", "EQUIVALENT", "DIFFER", "DEFINE"),
    "METHOD": ("PROPOSE", "USE", "IMPLEMENT", "TRAIN", "EXTEND", "REPLACE", "REQUIRE", "GENERATE"),
    "EFFECT": ("IMPROVE", "DEGRADE", "CAUSE", "SOLVE", "FAIL", "OUTPERFORM",
               "UNDERPERFORM", "CORRELATE", "INDEPENDENT"),
    "RESEARCH": ("STUDY", "EVALUATE", "COMPARE", "SUPPORT", "REFUTE"),
}
_GROUP2FAMILY = {g: fam for fam, gs in _FAMILIES.items() for g in gs}

# 分类学语义组：描述"是什么/由什么组成"，与功能性断言（使用/解决/提升）互补而非矛盾
_TAXONOMY_GROUPS = frozenset({"IS_A", "HAS_PART", "PART_OF", "EQUIVALENT", "DIFFER", "DEFINE"})
# 同一性语义组：当两个实体互为别名/缩写时，这类关系的方向无意义（DT 是 Decision Transformer）
_IDENTITY_GROUPS = frozenset({"IS_A", "EQUIVALENT", "DEFINE"})

# 对称语义组：方向反转不构成矛盾（A 与 B 相关 == B 与 A 相关）
_SYMMETRIC = frozenset({"CORRELATE", "INDEPENDENT", "EQUIVALENT", "DIFFER", "COOPERATE", "COMPARE"})

# 逆关系对：方向相反时两条断言其实一致（A 包含 B == B 属于 A）
_INVERSE_PAIRS = frozenset({frozenset({"HAS_PART", "PART_OF"})})

# 显式反义组对（严重度 0.95）
_ANTONYM_PAIRS = frozenset(frozenset(p) for p in (
    ("IMPROVE", "DEGRADE"), ("OUTPERFORM", "UNDERPERFORM"), ("SUPPORT", "REFUTE"),
    ("SOLVE", "FAIL"), ("CORRELATE", "INDEPENDENT"), ("CAUSE", "INDEPENDENT"),
    ("EQUIVALENT", "DIFFER"), ("REQUIRE", "INDEPENDENT"), ("IS_A", "DIFFER"),
    ("USE", "REPLACE"), ("EXTEND", "REPLACE"),
))

# 兼容组对：跨语义家族但描述的是同一事实（"提出" 与 "是作者之一"、"包含" 与 "使用"），
# 不能因为跨家族就判为分歧，否则会产生大量抽取口径造成的假阳性
_COMPATIBLE_PAIRS = frozenset(frozenset(p) for p in (
    ("PROPOSE", "AUTHOR"), ("PROPOSE", "PUBLISH"), ("AUTHOR", "PUBLISH"),
    ("PROPOSE", "DEFINE"), ("PROPOSE", "STUDY"), ("STUDY", "DEFINE"),
    ("USE", "EVALUATE"), ("USE", "HAS_PART"), ("USE", "REFERENCE"),
    ("TRAIN", "EVALUATE"), ("GENERATE", "USE"), ("IMPLEMENT", "STUDY"),
))

# 结论极性：正/负极性交叉即为反义（严重度 0.85），可覆盖 提升 vs 失效 等组合
_POSITIVE = frozenset({"IMPROVE", "OUTPERFORM", "SUPPORT", "SOLVE"})
_NEGATIVE = frozenset({"DEGRADE", "UNDERPERFORM", "REFUTE", "FAIL"})

# 否定 / 被动 前缀
_NEG_RE = re.compile(r"^(不能|不会|不再|不可|不曾|并非|尚未|难以|无法|未能|没有|不|未|无|非|勿)")
_NEG_EN_RE = re.compile(
    r"^(not\s+|no\s+|non-|never\s+|cannot\s+|fails?\s+to\s+|does\s+not\s+|doesn't\s+|isn't\s+)")
_PASSIVE_RE = re.compile(r"^(被|受到|受|由|经由|经)")
_PASSIVE_EN_RE = re.compile(r"^(is\s+\w+ed\s+by\s+|was\s+\w+ed\s+by\s+)")

# 归一化时剥除的语气/时态尾缀与装饰字符
_TAIL_RE = re.compile(r"(了|着|过|的|地|得)+$")
_PUNCT_RE = re.compile("[\\s\u3000.,;:!?，。；：！？、\"'“”‘’()（）\\[\\]【】<>《》—\\-_/\\\\|]+")
_MODIFIER_RE = re.compile(
    r"^(显著|明显|大幅|略微|稍微|进一步|有效地|成功|可以|能够|可能|通常|往往|通过|将|把|会|已|正在)+")
_ELLIPSIS_RE = re.compile(r"[.]{2,}|…+")


# ============================================================ 谓词解析
def normalize_predicate(pred) -> str:
    """谓词归一化：去标点/省略号/修饰副词/语气尾缀，英文转小写。

    "显著提升了" -> "提升"；"由...组成" -> "由组成"；"Improves" -> "improves"
    """
    s = str(pred or "").strip()
    if not s:
        return ""
    s = _ELLIPSIS_RE.sub("", s)
    s = _PUNCT_RE.sub(" ", s).strip()
    s = re.sub(r"\s+", " ", s)
    if re.search(r"[\u4e00-\u9fff]", s):
        s = s.replace(" ", "")
        s = _MODIFIER_RE.sub("", s) or s
        s = _TAIL_RE.sub("", s) or s
    else:
        s = s.lower()
    return s.strip()


def _lookup(norm: str) -> str:
    """语义组查表：先精确匹配，再按最长子串扫描"""
    if not norm:
        return ""
    hit = _PRED2GROUP.get(norm) or _PRED2GROUP.get(norm.lower())
    if hit:
        return hit
    for key in _SCAN_KEYS:
        if key in norm:
            return _PRED2GROUP[key]
    return ""


def analyze_predicate(pred) -> dict:
    """解析单个谓词 -> {raw, norm, base, group, group_label, negated, passive}

    解析顺序（很关键）：先整体查表（"不如"/"无关"/"不同于" 本身就是独立语义组），
    再剥否定前缀，再剥被动前缀，最后做最长子串扫描。
    """
    raw = str(pred or "").strip()
    norm = normalize_predicate(raw)
    negated = False
    passive = False
    base = norm
    group = _PRED2GROUP.get(norm) or _PRED2GROUP.get(norm.lower(), "")

    if not group and norm:
        stripped = _NEG_RE.sub("", norm, count=1)
        if stripped == norm:
            stripped = _NEG_EN_RE.sub("", norm, count=1)
        if stripped != norm and stripped:
            negated = True
            base = _TAIL_RE.sub("", stripped) or stripped
            group = _PRED2GROUP.get(base) or _PRED2GROUP.get(base.lower(), "")

    if not group and base:
        stripped = _PASSIVE_RE.sub("", base, count=1)
        if stripped == base:
            stripped = _PASSIVE_EN_RE.sub("", base, count=1)
        if stripped != base and stripped:
            passive = True
            base = stripped
            group = _PRED2GROUP.get(base) or _PRED2GROUP.get(base.lower(), "")

    if not group:
        group = _lookup(base)

    return {"raw": raw, "norm": norm, "base": base, "group": group,
            "group_label": GROUP_LABELS.get(group, ""), "negated": negated, "passive": passive}


def _bigrams(s: str) -> set:
    s = s or ""
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def predicate_similarity(a: str, b: str) -> float:
    """字符二元组 Jaccard 相似度（0~1），用于兜底判断未登录谓词是否同义"""
    ba, bb = _bigrams(a), _bigrams(b)
    if not ba or not bb:
        return 1.0 if a == b else 0.0
    return len(ba & bb) / float(len(ba | bb))


# ============================================================ 实体别名判定
_ACRONYM_STOP = frozenset({"of", "the", "and", "for", "a", "an", "de", "la", "le", "on", "in"})
_TRIM_RE = re.compile(r"[\s\-_/·．.]+")


def _acronym(name: str) -> str:
    """取英文多词名的首字母缩写：Decision Transformer -> DT"""
    words = [w for w in _TRIM_RE.split(str(name or "")) if w]
    if len(words) < 2:
        return ""
    return "".join(w[0] for w in words if w.lower() not in _ACRONYM_STOP).upper()


def alias_like(a: str, b: str) -> bool:
    """两个实体名是否互为别名/缩写。

    命中场景：DT / Decision Transformer（首字母缩写）、D4RL数据集 / D4RL（包含）。
    这类实体对之间的"是/即/等价于"方向反转只是措辞差异，不应判为方向倒置争议。
    """
    x, y = str(a or "").strip(), str(b or "").strip()
    if not x or not y:
        return False
    if x == y:
        return True
    nx, ny = _TRIM_RE.sub("", x).lower(), _TRIM_RE.sub("", y).lower()
    if not nx or not ny:
        return False
    if nx in ny or ny in nx:
        return True
    return _acronym(x) == ny.upper() or _acronym(y) == nx.upper()


# ============================================================ 冲突判定
def _result(ctype: str, severity: float, reason: str) -> dict:
    return {"type": ctype, "label": CONFLICT_TYPES[ctype]["label"],
            "severity": round(max(0.0, min(1.0, severity)), 3), "reason": reason}


def classify(pred_a, pred_b, reversed_direction: bool = False,
             alias_pair: bool = False) -> dict:
    """判定两条断言的冲突类型 -> {type, label, severity, reason}

    reversed_direction=True 表示两条断言的主客方向相反（一条 A->B，一条 B->A）。
    alias_pair=True 表示两端实体互为别名/缩写，此时同一性关系（是/等价于/定义）
    的方向差异只是措辞不同，不算冲突。
    """
    pa, pb = analyze_predicate(pred_a), analyze_predicate(pred_b)
    ga, gb = pa["group"], pb["group"]
    # 被动语态本身就意味着方向反转，与拓扑方向叠加（异或）
    flip = bool(reversed_direction) != (pa["passive"] != pb["passive"])
    if alias_pair and ga in _IDENTITY_GROUPS and gb in _IDENTITY_GROUPS:
        flip = False
    polarity_flip = pa["negated"] != pb["negated"]

    if pa["norm"] == pb["norm"] and not flip and not polarity_flip:
        return _result("identical", 0.0, "谓词归一化后完全一致")

    if ga and gb:
        pair = frozenset({ga, gb})
        if ga == gb:
            if polarity_flip:
                if flip:
                    return _result("divergent", 0.40,
                                   "同一语义组但同时存在否定与方向反转，断言互斥程度中等")
                return _result("negation", 1.00,
                               "同为「%s」语义，一篇肯定一篇否定" % GROUP_LABELS.get(ga, ga))
            if flip:
                if ga in _SYMMETRIC:
                    return _result("synonym", 0.0,
                                   "「%s」为对称关系，方向反转不构成矛盾" % GROUP_LABELS.get(ga, ga))
                return _result("directional", 0.72,
                               "非对称关系「%s」被断言为相反的作用方向" % GROUP_LABELS.get(ga, ga))
            return _result("synonym", 0.05, "同属「%s」语义组的同义表达" % GROUP_LABELS.get(ga, ga))

        if pair in _INVERSE_PAIRS:
            if flip and not polarity_flip:
                return _result("synonym", 0.0, "互为逆关系且方向相反，两条断言实际一致")
            if not flip and not polarity_flip:
                return _result("directional", 0.75, "互为逆关系却断言在同一方向上，层级关系冲突")
            return _result("divergent", 0.45, "逆关系叠加否定，断言方向存在分歧")

        is_antonym = pair in _ANTONYM_PAIRS
        cross_polarity = (ga in _POSITIVE and gb in _NEGATIVE) or (gb in _POSITIVE and ga in _NEGATIVE)
        if is_antonym or cross_polarity:
            if polarity_flip:
                return _result("synonym", 0.10, "反义语义叠加否定后结论趋于一致")
            if flip:
                return _result("divergent", 0.35, "结论方向相反但作用主体不同，属间接分歧")
            sev = 0.95 if is_antonym else 0.85
            return _result("antonym", sev, "「%s」与「%s」是相反结论" % (
                GROUP_LABELS.get(ga, ga), GROUP_LABELS.get(gb, gb)))

        if pair in _COMPATIBLE_PAIRS:
            if polarity_flip:
                return _result("negation", 0.90, "兼容说法之一被否定，构成直接矛盾")
            return _result("synonym", 0.12, "「%s」与「%s」是同一事实的兼容说法" % (
                GROUP_LABELS.get(ga, ga), GROUP_LABELS.get(gb, gb)))

        fam_a, fam_b = _GROUP2FAMILY.get(ga), _GROUP2FAMILY.get(gb)
        if fam_a and fam_a == fam_b:
            return _result("facet", 0.22, "同属「%s」范畴的不同描述侧面" % fam_a)
        if (ga in _TAXONOMY_GROUPS) != (gb in _TAXONOMY_GROUPS):
            # 一方讲"是什么"、一方讲"起什么作用"，两者可同时成立，不构成矛盾
            return _result("facet", 0.25, "分类学断言「%s」与功能性断言「%s」互补，不构成矛盾" % (
                GROUP_LABELS.get(ga, ga), GROUP_LABELS.get(gb, gb)))
        return _result("divergent", 0.45, "分属互不相关的语义范畴（%s / %s）" % (
            GROUP_LABELS.get(ga, ga), GROUP_LABELS.get(gb, gb)))

    # 至少一方未登录：退化到字面相似度
    sim = predicate_similarity(pa["base"], pb["base"])
    if polarity_flip and sim >= 0.5:
        return _result("negation", 0.90, "同一表述被否定，构成直接矛盾")
    if sim >= 0.55:
        return _result("synonym", 0.05, "字面高度相似（相似度 %.2f），判为同义表达" % sim)
    if ga or gb:
        return _result("divergent", 0.40, "一方语义未登录，字面差异较大（相似度 %.2f）" % sim)
    return _result("divergent", 0.35, "双方语义均未登录，字面差异较大（相似度 %.2f）" % sim)


# ============================================================ 断言序列化
def format_assertion(source: str, predicate: str, weight=None, evidence: str = "") -> str:
    """构造入库断言串 "source::谓词[::权重::原文依据]"（写入方使用）。

    "::" 为分隔符，故谓词/依据中的 "::" 会被压成 ":"；依据裁剪到 EVIDENCE_MAX_LEN。
    """
    def _clean(v):
        return re.sub(r"::+", ":", str(v or "").replace("\n", " ").replace("\r", " ")).strip()

    src, pred = _clean(source), _clean(predicate) or "关联"
    if weight is None and not evidence:
        return "%s::%s" % (src, pred)
    try:
        w = "%.3f" % max(0.0, min(1.0, float(weight)))
    except (TypeError, ValueError):
        w = "0.500"
    ev = _clean(evidence)[:EVIDENCE_MAX_LEN]
    return "%s::%s::%s::%s" % (src, pred, w, ev)


def parse_assertion(raw) -> dict:
    """解析断言串 -> {source, predicate, weight, evidence}

    兼容两种格式：旧 "source::谓词"，新 "source::谓词::权重::原文依据"。
    """
    parts = str(raw or "").split("::")
    source = parts[0].strip() if parts else ""
    predicate = parts[1].strip() if len(parts) > 1 else ""
    weight, evidence = None, ""
    if len(parts) > 2:
        tail = parts[2].strip()
        try:
            weight = float(tail)
        except ValueError:
            evidence = "::".join(parts[2:]).strip()
        else:
            if len(parts) > 3:
                evidence = "::".join(parts[3:]).strip()
    return {"source": source, "predicate": predicate or "关联",
            "weight": weight, "evidence": evidence}


# ============================================================ 争议挖掘
def _year(published) -> int:
    m = re.search(r"(19|20)\d{2}", str(published or ""))
    return int(m.group(0)) if m else 0


def _pair_score(severity: float, paper_count: int, weight_gap: float, type_count: int) -> float:
    """争议强度综合评分（0~1）

    severity 为主（语义冲突有多硬），再叠加三项证据强度修正：
      * 论文支持度：2 篇 -> 0.5，4 篇 -> 1.0（log2 增长，避免长尾刷分）
      * 权重落差：两篇对同一关系的置信度差异越大越可疑
      * 冲突类型多样性：同一实体对存在多种冲突类型时更值得关注
    """
    support = min(1.0, math.log(max(2, paper_count), 2) / 2.0)
    score = severity * (0.7 + 0.3 * support)
    score += 0.05 * max(0.0, min(1.0, weight_gap))
    score += 0.04 * max(0, type_count - 1)
    return round(max(0.0, min(1.0, score)), 4)


def mine_pairs(edges, papers=None, min_severity: float = DEFAULT_MIN_SEVERITY,
               entity: str = "", target: str = "", max_conflicts: int = 12) -> list:
    """从候选边挖掘争议记录（核心入口）。

    edges: [{"source": 头实体, "target": 尾实体, "assertions": [...], "weight": 0~1}]
           同一实体对的正反向边会被合并成一条记录（方向本身也是冲突信号）。
    papers: {source: {"title", "published", ...}}，用于补齐论文元数据。
    返回按 score 降序的争议记录列表。
    """
    papers = papers or {}
    ent_f = (entity or "").strip().lower()
    tgt_f = (target or "").strip().lower()

    # 1. 按无向实体对分桶，合并正反向边
    buckets = {}
    for e in edges or []:
        a = str(e.get("source") or "").strip()
        b = str(e.get("target") or "").strip()
        if not a or not b or a == b:
            continue
        key = (a, b) if a <= b else (b, a)
        bucket = buckets.setdefault(key, {"claims": [], "dir_count": {}})
        try:
            edge_w = float(e.get("weight")) if e.get("weight") is not None else None
        except (TypeError, ValueError):
            edge_w = None
        for raw in (e.get("assertions") or []):
            item = parse_assertion(raw)
            if not item["source"]:
                continue
            if item["weight"] is None:
                item["weight"] = edge_w
            item["head"], item["tail"] = a, b
            meta = papers.get(item["source"]) or {}
            item["title"] = meta.get("title") or item["source"]
            item["published"] = meta.get("published") or ""
            item["year"] = _year(item["published"])
            item.update(analyze_predicate(item["predicate"]))
            item.pop("raw", None)
            bucket["claims"].append(item)
            bucket["dir_count"][a] = bucket["dir_count"].get(a, 0) + 1

    records = []
    for (a, b), bucket in buckets.items():
        claims = bucket["claims"]
        if len(claims) < 2:
            continue
        if len({c["source"] for c in claims}) < 2:
            continue  # 同一篇论文内部的措辞差异不算跨论文争议
        if ent_f and ent_f not in (a.lower(), b.lower()):
            continue
        if tgt_f and tgt_f not in (a.lower(), b.lower()):
            continue

        # 2. 规范展示方向：断言更多的方向作为 entity -> target
        head = a if bucket["dir_count"].get(a, 0) >= bucket["dir_count"].get(b, 0) else b
        tail = b if head == a else a
        for c in claims:
            c["direction"] = "forward" if c["head"] == head else "reverse"
            c["claim"] = "%s %s %s" % (c["head"], c["predicate"], c["tail"])

        # 3. 跨论文两两判定（实体互为别名时放宽同一性关系的方向敏感度）
        alias = alias_like(a, b)
        conflicts = []
        for i in range(len(claims)):
            for j in range(i + 1, len(claims)):
                ci, cj = claims[i], claims[j]
                if ci["source"] == cj["source"]:
                    continue
                verdict = classify(ci["predicate"], cj["predicate"],
                                   reversed_direction=ci["direction"] != cj["direction"],
                                   alias_pair=alias)
                if verdict["severity"] <= 0:
                    continue
                conflicts.append({
                    "type": verdict["type"], "label": verdict["label"],
                    "severity": verdict["severity"], "reason": verdict["reason"],
                    "source1": ci["source"], "paper1": ci["title"], "pred1": ci["predicate"],
                    "year1": ci["year"], "evidence1": ci["evidence"], "direction1": ci["direction"],
                    "source2": cj["source"], "paper2": cj["title"], "pred2": cj["predicate"],
                    "year2": cj["year"], "evidence2": cj["evidence"], "direction2": cj["direction"],
                })
        if not conflicts:
            continue

        conflicts.sort(key=lambda c: (_TYPE_RANK.get(c["type"], 0), c["severity"]), reverse=True)
        top = conflicts[0]
        severity = top["severity"]
        if severity < min_severity:
            continue

        weights = [c["weight"] for c in claims if isinstance(c["weight"], (int, float))]
        weight_gap = (max(weights) - min(weights)) if len(weights) >= 2 else 0.0
        types = []
        for c in conflicts:
            if c["type"] not in types:
                types.append(c["type"])
        paper_count = len({c["source"] for c in claims})
        years = sorted({c["year"] for c in claims if c["year"]})
        preds, groups = [], []
        for c in claims:
            if c["predicate"] not in preds:
                preds.append(c["predicate"])
            if c["group"] and c["group"] not in groups:
                groups.append(c["group"])

        real_types = [t for t in types if t in REAL_CONFLICT_TYPES]
        score = _pair_score(severity, paper_count, weight_gap, len(real_types))
        records.append({
            "entity": head, "target": tail, "pair_key": "%s||%s" % (a, b),
            "conflict_type": top["type"], "conflict_label": top["label"],
            "conflict_color": CONFLICT_TYPES[top["type"]]["color"],
            "severity": severity, "score": score,
            "conflict_score": score,          # 兼容旧前端字段
            "reason": top["reason"],
            "paper_count": paper_count, "claim_count": len(claims),
            "predicates": preds, "groups": groups,
            "group_labels": [GROUP_LABELS.get(g, g) for g in groups],
            "conflict_types": types,
            "year_span": [years[0], years[-1]] if years else [],
            "weight_gap": round(weight_gap, 3),
            "alias_pair": alias,
            "has_evidence": any(c["evidence"] for c in claims),
            "claims": sorted(claims, key=lambda c: (-(c["year"] or 0), c["source"])),
            "conflicts": conflicts[:max_conflicts],
            # ---- 兼容旧前端的两方摘要字段 ----
            "pred1": top["pred1"], "paper1": top["paper1"], "source1": top["source1"],
            "pred2": top["pred2"], "paper2": top["paper2"], "source2": top["source2"],
        })

    records.sort(key=lambda r: (r["score"], r["severity"], r["paper_count"]), reverse=True)
    return records


def aggregate_entities(records, limit: int = 20) -> list:
    """按实体聚合争议记录（争议实体榜）"""
    acc = {}
    for r in records:
        for name in (r["entity"], r["target"]):
            slot = acc.setdefault(name, {
                "entity": name, "conflicts": 0, "max_severity": 0.0, "score": 0.0,
                "paper_sources": set(), "types": [], "predicates": [], "targets": []})
            slot["conflicts"] += 1
            slot["max_severity"] = max(slot["max_severity"], r["severity"])
            slot["score"] = max(slot["score"], r["score"])
            slot["paper_sources"].update(c["source"] for c in r["claims"])
            for t in r["conflict_types"]:
                if t not in slot["types"]:
                    slot["types"].append(t)
            for p in r["predicates"]:
                if p not in slot["predicates"]:
                    slot["predicates"].append(p)
            other = r["target"] if name == r["entity"] else r["entity"]
            if other not in slot["targets"]:
                slot["targets"].append(other)
    out = []
    for slot in acc.values():
        slot["paper_count"] = len(slot.pop("paper_sources"))
        slot["top_type"] = slot["types"][0] if slot["types"] else ""
        slot["top_type_label"] = CONFLICT_TYPES.get(slot["top_type"], {}).get("label", "")
        slot["top_type_color"] = CONFLICT_TYPES.get(slot["top_type"], {}).get("color", "#8b8d98")
        slot["max_severity"] = round(slot["max_severity"], 3)
        out.append(slot)
    out.sort(key=lambda s: (s["score"], s["max_severity"], s["conflicts"], s["paper_count"]),
             reverse=True)
    return out[:limit] if limit else out


def summarize(records) -> dict:
    """争议全局概览统计"""
    by_type, entities, sources = {}, set(), set()
    sev_sum = 0.0
    for r in records:
        by_type[r["conflict_type"]] = by_type.get(r["conflict_type"], 0) + 1
        entities.add(r["entity"])
        entities.add(r["target"])
        sources.update(c["source"] for c in r["claims"])
        sev_sum += r["severity"]
    n = len(records)
    return {
        "pairs": n,
        "entities": len(entities),
        "papers": len(sources),
        "avg_severity": round(sev_sum / n, 3) if n else 0.0,
        "max_severity": round(max((r["severity"] for r in records), default=0.0), 3),
        "by_type": [{"type": t, "label": CONFLICT_TYPES.get(t, {}).get("label", t),
                     "color": CONFLICT_TYPES.get(t, {}).get("color", "#8b8d98"), "count": c}
                    for t, c in sorted(by_type.items(), key=lambda kv: -kv[1])],
        "with_evidence": sum(1 for r in records if r["has_evidence"]),
    }


# ============================================================ LLM 分析
def build_analysis_prompt(record: dict) -> str:
    """根据争议记录构造 LLM 分析提示词（要求结构化 JSON 输出）"""
    lines = []
    for i, c in enumerate(record.get("claims", []), 1):
        arrow = "%s -[%s]-> %s" % (c.get("head", ""), c.get("predicate", ""), c.get("tail", ""))
        head = "【论文%d】《%s》%s" % (i, c.get("title") or c.get("source", ""),
                                  ("，%s 年" % c["year"]) if c.get("year") else "")
        lines.append("%s\n  断言：%s\n  语义类别：%s%s%s" % (
            head, arrow, c.get("group_label") or "未分类",
            "（否定式）" if c.get("negated") else "",
            ("\n  原文依据：%s" % c["evidence"]) if c.get("evidence") else ""))
    claims_txt = "\n".join(lines) or "（无可用断言）"

    conflict_txt = "\n".join(
        "- %s：《%s》「%s」 vs 《%s》「%s」（严重度 %.2f，判定依据：%s）" % (
            c["label"], c["paper1"], c["pred1"], c["paper2"], c["pred2"],
            c["severity"], c["reason"])
        for c in record.get("conflicts", [])[:6]) or "（无）"

    return """你是学术争议分析专家。下面是知识图谱从多篇论文中挖掘出的同一实体对的矛盾断言，请判断它是否为真实学术争议并深入分析。

【实体对】{entity} —— {target}
【系统判定】{label}（严重度 {severity:.2f}，涉及 {papers} 篇论文）
【判定依据】{reason}

【各论文断言】
{claims}

【检出的冲突】
{conflicts}

请严格输出一个 JSON 对象（不要输出 markdown 代码块或任何解释文字），字段如下：
{{
  "is_real": true,
  "verdict": "真实争议|术语差异|视角差异|数据噪声",
  "confidence": 0.85,
  "summary": "一句话概括争议焦点",
  "positions": [{{"paper": "论文标题", "stance": "该文立场", "basis": "其依据或前提"}}],
  "root_causes": ["分歧根因，如方法论/数据集/定义边界/评测协议差异"],
  "resolution": "如何验证或调和该争议",
  "future_work": ["值得跟进的研究方向"],
  "risk": "若采信错误一方可能造成的影响"
}}
注意：同义改写、不同侧面描述、抽取噪声都应判 is_real=false，并在 summary 中说明原因。所有文本用中文。""".format(
        entity=record.get("entity", ""), target=record.get("target", ""),
        label=record.get("conflict_label", ""), severity=record.get("severity", 0.0),
        papers=record.get("paper_count", 0), reason=record.get("reason", ""),
        claims=claims_txt, conflicts=conflict_txt)


def parse_analysis(text: str) -> dict:
    """鲁棒解析 LLM 的结构化分析输出；失败时返回 {} 由调用方回退纯文本"""
    import json
    s = str(text or "").strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", s)
    if fence:
        s = fence.group(1).strip()
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return {}
    body = s[start:end + 1]
    try:
        data = json.loads(body)
    except Exception:
        try:
            data = json.loads(re.sub(r",\s*([}\]])", r"\1", body))
        except Exception:
            return {}
    if not isinstance(data, dict):
        return {}
    out = {
        "is_real": bool(data.get("is_real", True)),
        "verdict": str(data.get("verdict", "") or "")[:40],
        "confidence": 0.0,
        "summary": str(data.get("summary", "") or ""),
        "positions": [], "root_causes": [], "future_work": [],
        "resolution": str(data.get("resolution", "") or ""),
        "risk": str(data.get("risk", "") or ""),
    }
    try:
        out["confidence"] = round(max(0.0, min(1.0, float(data.get("confidence", 0)))), 2)
    except (TypeError, ValueError):
        out["confidence"] = 0.0
    for p in (data.get("positions") or [])[:8]:
        if isinstance(p, dict):
            out["positions"].append({"paper": str(p.get("paper", ""))[:200],
                                     "stance": str(p.get("stance", ""))[:500],
                                     "basis": str(p.get("basis", ""))[:500]})
        elif isinstance(p, str):
            out["positions"].append({"paper": "", "stance": p[:500], "basis": ""})
    for key in ("root_causes", "future_work"):
        vals = data.get(key) or []
        if isinstance(vals, str):
            vals = [vals]
        out[key] = [str(v)[:300] for v in vals[:8] if str(v).strip()]
    return out


# ============================================================ 报告导出
def render_markdown(records, title: str = "跨论文争议挖掘报告") -> str:
    """导出 Markdown 争议报告"""
    stat = summarize(records)
    lines = ["# %s" % title, "",
             "- 争议实体对：**%d**，涉及实体：**%d**，涉及论文：**%d**" % (
                 stat["pairs"], stat["entities"], stat["papers"]),
             "- 平均严重度：**%.2f**，最高严重度：**%.2f**" % (
                 stat["avg_severity"], stat["max_severity"]),
             "- 类型分布：" + ("，".join("%s %d" % (t["label"], t["count"])
                                    for t in stat["by_type"]) or "无"),
             ""]
    for i, r in enumerate(records, 1):
        lines.append("## %d. %s <-> %s" % (i, r["entity"], r["target"]))
        lines.append("")
        lines.append("> **%s**｜严重度 %.2f｜综合评分 %.2f｜%d 篇论文" % (
            r["conflict_label"], r["severity"], r["score"], r["paper_count"]))
        lines.append(">")
        lines.append("> 判定依据：%s" % r["reason"])
        lines.append("")
        lines.append("| 论文 | 年份 | 断言 | 语义类别 | 原文依据 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for c in r["claims"]:
            lines.append("| %s | %s | %s %s %s | %s | %s |" % (
                str(c.get("title", "")).replace("|", "/"), c.get("year") or "-",
                c.get("head", ""), c.get("predicate", ""), c.get("tail", ""),
                c.get("group_label") or "未分类",
                str(c.get("evidence", "")).replace("|", "/") or "-"))
        lines.append("")
    return "\n".join(lines)


def render_csv(records) -> str:
    """导出 CSV（UTF-8 BOM 由调用方补，便于 Excel 直接打开）"""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["实体", "目标实体", "冲突类型", "严重度", "综合评分", "论文数",
                "谓词集合", "论文A", "断言A", "论文B", "断言B", "判定依据"])
    for r in records:
        w.writerow([r["entity"], r["target"], r["conflict_label"], r["severity"], r["score"],
                    r["paper_count"], " | ".join(r["predicates"]),
                    r.get("paper1", ""), r.get("pred1", ""),
                    r.get("paper2", ""), r.get("pred2", ""), r["reason"]])
    return buf.getvalue()


def lexicon_info() -> dict:
    """词典规模信息（供前端/概览展示，便于判断覆盖能力）"""
    return {
        "groups": len(_GROUP_DEFS),
        "predicates": len(_PRED2GROUP),
        "antonym_pairs": len(_ANTONYM_PAIRS),
        "inverse_pairs": len(_INVERSE_PAIRS),
        "conflict_types": [dict({"type": t}, **v) for t, v in CONFLICT_TYPES.items()],
        "group_labels": GROUP_LABELS,
    }
