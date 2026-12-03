"""Bloomberg 字幕全球宏观情绪指标（v2：话题分解版）

核心规则（详见 research/macro-sentiment/README.md）：
1. 把每份字幕切成约 40 词的片段；每个片段先判断“在谈哪个话题”（联储加息、AI监管审查、
   AI周期、增长就业、信用流动性、地缘贸易、财政政治；都不是则归入“市场行情”或“其他”）。
2. 每个片段计算净负面 = 负面词 − 正面/修复词（涨跌方向词只在谈股市的片段里计数；
   AI监管审查片段若出现调查/听证/出口管制等执法动作，另计 0.5 个负面单位）。负面词含 selloff、plunge、fear、worried、
   hawkish…；正面/修复词含 rally、rebound、relief、recover、stabilize、gains…，
   因此暴跌日净负面上升，企稳反弹日下降。
3. 话题贡献 = 该话题片段的净负面之和 / 全部片段数（= 话题热度 × 话题负面度）。
   宏观总指标 = 各话题贡献之和——总指标严格由具体事件分项加总而成。
4. 每档节目内部稳健标准化（同一尺度作用于所有分项，保持可加性），同日按字数加权；
   平滑用级联 EMA（线性运算，平滑后仍满足“总指标 = 分项之和”），只用当日及以前数据。
5. 0-100 线性刻度：50 = 样本常态，±1σ = ±15 点；分项以“对总指数的贡献点数”展示。
6. 日报校准层：字幕语言对“定价强化”（收益率上行、调查升级）反应迟钝。跟进最新情绪时，以每日
   《美股板块轮动观察》“驱动因素变化”一节各驱动的标题与“状态判断”为准，按阶段词打分（升级/扩散/强化/升温/
   积累/转弱 +1，持稳 0，缓和/衰减/已过高点 −1，上限 ±1），每 1 分折合该分项最多 3 点，EMA(3) 平滑；
   只补字幕层近 3 日尚未同向反映的差额，避免与字幕层重复计算。
   每日流程：先写完当天日报，再运行本脚本。
7. 校验（不参与计算）：SPY、QQQ 的 60 日回撤 + 近 5 日跌幅，来自本地 iFinD
   《美股波动率观察.xlsx》。

用法：python scripts/macro_stress_index.py [--tune] [--market-xlsx 路径]
依赖：Python 3.10+，pandas、numpy、openpyxl
输出：research/macro-sentiment/
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "script"
OUT = ROOT / "research" / "macro-sentiment"
# 行情校验表（只读）：可用环境变量 MSI_MARKET_XLSX 或参数 --market-xlsx 指定；找不到时只跳过 SPY 对照与校验
MARKET_XLSX = Path(os.environ.get("MSI_MARKET_XLSX", "E:/学习/经济政治研究/数据库/数据更新/美股波动率观察.xlsx"))
MARKET_CACHE = OUT / "market_spy_qqq_vxx.csv"

WINDOW = 40                 # 片段长度（词）
EMA1, EMA2 = 3, 4           # 主线：级联 EMA（由 --tune 对照市场选定）
FAST1, FAST2 = 2, 2         # 快线：拐点预警
CONFIRM_DAYS = 2
PTS_PER_SD = 15             # 0-100 刻度：±1σ = ±15 点
ALERT_GAP = 8               # 快线反向偏离主线 ≥8 点（约半个标准差）触发拐点预警

# ============================================================== 话题词典（判断“在谈什么”）
# 每项：单词集合 + 词组集合。AI监管审查 需同时命中 AI 锚词 与 监管词。
TOPICS: dict[str, dict] = {
    "fed": {
        "cn": "联储加息",
        "words": {"fed", "fomc", "powell", "warsh", "waller", "hike", "hikes", "hiking", "hawkish", "dovish",
                  "inflation", "inflationary", "cpi", "pce", "yields", "yield", "treasuries", "tightening",
                  "rates"},
        "phrases": {"rate hike", "rate hikes", "rate cut", "rate cuts", "central bank", "basis points",
                    "term premium", "interest rates", "ten year", "two year", "federal reserve"},
    },
    "ai_reg": {
        "cn": "AI监管审查",
        "words": {"investigation", "investigations", "investigating", "investigate", "investigated", "probe",
                  "probes", "hearing", "hearings", "regulation", "regulations", "regulatory", "regulators",
                  "regulator", "sec", "doj", "antitrust", "smuggling", "testimony", "testify", "testifying",
                  "congress", "congressional", "democrats", "democratic", "schumer", "warren", "lutnick",
                  "megaspeed", "reinstated", "reinstate", "reinstatement", "reinstating", "resignation",
                  "resign", "resigned", "fired", "ousted", "audit", "auditor", "auditors", "accounting",
                  "subpoena", "subpoenaed", "scrutiny", "crackdown", "senators", "lawmakers"},
        "phrases": {"export controls", "export control", "national security", "commerce department",
                    "justice department", "entity list", "interim ceo", "step down", "stepped down",
                    "defense authorization"},
        "anchor": {"ai", "nvidia", "nvidia's", "chip", "chips", "chipmaker", "chipmakers", "semiconductor",
                   "semiconductors", "semis", "jensen", "huang", "blackwell", "gpu", "gpus", "h20", "h200"},
    },
    "ai_cycle": {
        "cn": "AI周期",
        "words": {"ai", "nvidia", "nvidia's", "chip", "chips", "chipmaker", "chipmakers", "semiconductor",
                  "semiconductors", "semis", "hyperscaler", "hyperscalers", "capex", "openai", "anthropic",
                  "coreweave", "micron", "sandisk", "amd", "broadcom", "tsmc", "gpu", "gpus", "compute",
                  "oracle", "bubble", "jensen", "huang", "blackwell", "memory"},
        "phrases": {"data center", "data centers", "artificial intelligence", "ai trade"},
    },
    "growth": {
        "cn": "增长就业",
        "words": {"jobs", "payroll", "payrolls", "unemployment", "jobless", "labor", "layoffs", "gdp",
                  "consumer", "consumers", "spending", "recession", "economy", "ism", "pmi", "housing",
                  "wages", "claims", "slowdown", "hiring"},
        "phrases": {"retail sales", "labor market", "economic data", "consumer confidence"},
    },
    "credit": {
        "cn": "信用流动性",
        "words": {"credit", "spreads", "default", "defaults", "liquidity", "funding", "repo", "lenders",
                  "loans", "delinquencies", "delinquency", "downgrade", "downgrades", "bankruptcy",
                  "deleveraging", "leverage", "leveraged", "redemptions"},
        "phrases": {"private credit", "high yield", "margin calls", "margin call", "credit spreads"},
    },
    "geo": {
        "cn": "地缘贸易",
        "words": {"tariff", "tariffs", "china", "chinese", "beijing", "xi", "iran", "israel", "russia",
                  "ukraine", "war", "oil", "crude", "opec", "hormuz", "sanctions", "geopolitical",
                  "geopolitics", "taiwan"},
        "phrases": {"trade war", "middle east", "trade deal"},
    },
    "politics": {
        "cn": "财政政治",
        "words": {"shutdown", "deficit", "deficits", "debt", "budget", "election", "midterm", "midterms",
                  "trump", "president", "administration", "republicans", "republican", "democrats",
                  "democratic", "congress", "senate", "fiscal"},
        "phrases": {"white house", "spending bill", "debt ceiling"},
    },
    "market": {   # 兜底：只在未命中上述话题时使用
        "cn": "市场行情",
        "words": {"stocks", "equities", "equity", "nasdaq", "dow", "market", "markets", "investors",
                  "traders", "selloff", "rally", "s&p", "sp"},
        "phrases": {"s and p", "risk appetite", "the market"},
    },
}
TOPIC_ORDER = ["fed", "ai_reg", "ai_cycle", "growth", "credit", "geo", "politics", "market", "other"]
TOPIC_CN = {k: v["cn"] for k, v in TOPICS.items()} | {"other": "其他"}
TOPIC_COLOR = {"fed": "#e8590c", "ai_reg": "#c2255c", "ai_cycle": "#7048e8", "growth": "#2f9e44",
               "credit": "#1971c2", "geo": "#b08900", "politics": "#0c8599", "market": "#868e96",
               "other": "#ced4da"}

# ============================================================== 情绪词典（判断“好还是坏”）
# 只收“市场行为 + 恐慌/修复”类词。两类词刻意排除：
#  · 长期话题词（concerns、risks、uncertainty、hike、hawkish、recession、crisis…）：它们说明“在谈什么”，
#    在反弹后仍会被反复提起，会让指标在企稳后迟迟降不下来；
#  · 公司层面的泛化褒贬词（strong、positive、solid、beat、weak、missed…）：多指业绩与需求，不是市场情绪。
NEG = {  # 词 -> 权重
    **dict.fromkeys(["selloff", "sell-off", "selloffs", "selling", "falls", "falling", "fell", "drop", "drops",
                     "dropped", "dropping", "decline", "declines", "declined", "declining", "slide", "slid",
                     "sliding", "sink", "sinking", "sank", "losses", "losing", "worst", "fear", "fears", "worry",
                     "worried", "worries", "worrying", "anxiety", "anxious", "nervous", "jitters", "jittery",
                     "turmoil", "pain", "painful", "ugly", "bearish", "downside", "scare", "scared", "correction",
                     "fragile", "vulnerable", "unwind", "unwinding", "deleveraging", "liquidation", "contagion",
                     "slump", "slumped", "tumble", "tumbled", "tumbling"], 1.0),
    **dict.fromkeys(["plunge", "plunged", "plunging", "crash", "crashed", "crashing", "panic", "rout",
                     "capitulation", "carnage", "bloodbath", "brutal", "meltdown", "collapse", "collapsed",
                     "freefall", "devastating", "spooked", "rattled", "chaos", "chaotic"], 2.0),
}
POS = {
    **dict.fromkeys(["rally", "rallies", "rallied", "rallying", "rebound", "rebounds", "rebounded", "rebounding",
                     "bounce", "bounced", "bouncing", "recover", "recovers", "recovered", "recovering",
                     "recovery", "relief", "gain", "gains", "gained", "gaining", "rise", "rises", "rising",
                     "rose", "jump", "jumps", "jumped", "jumping", "climb", "climbs", "climbed", "climbing",
                     "optimism", "optimistic", "bullish", "stabilize", "stabilized", "stabilizing",
                     "stabilization", "steady", "steadied", "calm", "calmer", "bottomed"], 1.0),
    **dict.fromkeys(["surge", "surged", "surging", "soar", "soared", "soaring", "euphoria", "skyrocket",
                     "skyrocketed", "ripping"], 2.0),
}
NEG_PHRASES = {"risk off": 1.5, "risk-off": 1.5, "bear market": 2.0, "sell off": 1.0, "flight to safety": 1.5,
               "safe haven": 1.0, "wiped out": 2.0, "margin call": 1.5, "worst day": 2.0, "worst week": 2.0}
POS_PHRASES = {"best day": 2.0, "best week": 2.0, "relief rally": 2.0, "buy the dip": 1.5,
               "short covering": 1.5, "risk on": 1.5, "risk-on": 1.5, "record high": 1.5, "all-time high": 1.5,
               "all time high": 1.5}
# 方向词：只有在片段谈到股市时才计入（否则 "yields rose"、"oil fell" 会被误判）
DIRECTIONAL = {"falls", "falling", "fell", "drop", "drops", "dropped", "dropping", "decline", "declines",
               "declined", "declining", "slide", "slid", "sliding", "sink", "sinking", "sank", "slump",
               "slumped", "tumble", "tumbled", "tumbling", "plunge", "plunged", "plunging", "gain", "gains",
               "gained", "gaining", "rise", "rises", "rising", "rose", "jump", "jumps", "jumped", "jumping",
               "climb", "climbs", "climbed", "climbing", "surge", "surged", "surging", "soar", "soared",
               "soaring", "skyrocket", "skyrocketed", "losing", "losses"}
EQUITY_ANCHOR = {"stocks", "stock", "shares", "equities", "equity", "s&p", "sp", "nasdaq", "dow", "russell",
                 "index", "indexes", "indices", "futures", "sector", "semis", "nvidia", "tech", "names",
                 "megacap", "megacaps", "chipmakers", "spx", "qqq"}
# 事件型话题：话题本身即利空（调查、听证、出口管制），每个片段额外计入的负面单位
EVENT_WEIGHT = {"ai_reg": 0.5}
# 只有出现真正的监管/执法动作词时才计事件压力；CEO 去留（reinstated、interim ceo）方向不定，不计
REG_ACTION = {"investigation", "investigations", "investigating", "investigate", "investigated", "probe", "probes",
              "hearing", "hearings", "subpoena", "subpoenaed", "sec", "doj", "antitrust", "smuggling", "testimony",
              "testify", "testifying", "audit", "auditor", "auditors", "accounting", "scrutiny", "crackdown",
              "export controls", "export control", "entity list", "justice department", "commerce department"}
NEGATORS = {"not", "no", "never", "isn't", "aren't", "wasn't", "weren't", "don't", "doesn't", "didn't",
            "won't", "without", "nor", "hardly", "lack", "less"}

SHOWS = {"surveillance": "Bloomberg Surveillance", "open_interest": "Open Interest",
         "closing_bell": "Closing Bell", "the_close": "The Close"}
# 收盘节目总结当天完整行情，权重略高；早盘节目多在复述前一日
SHOW_WEIGHT = {"surveillance": 0.8, "open_interest": 0.8, "closing_bell": 1.2, "the_close": 1.2}
DOC_CLIP = 2.5   # 单份字幕得分截尾（σ），防止一档节目（如机器回译质量差的稿件）绑架当天读数


# ============================================================== 解析
def classify_file(name: str):
    low = name.lower()
    if "surveillance" in low:
        show = "surveillance"
    elif "closing bell" in low or "closing_bell" in low:
        show = "closing_bell"
    elif "open interest" in low or "open_interest" in low:
        show = "open_interest"
    elif low.startswith(("the close", "the_close")):
        show = "the_close"
    else:
        return None, None
    found = re.findall(r"(20\d\d)-(\d{1,2})-(\d{1,2})", name)
    if found:
        y, m, d = found[-1]
    else:
        alt = re.search(r"(\d{1,2})[ _](\d{1,2})[ _](20\d\d)", name)
        if not alt:
            return show, None
        m, d, y = alt.groups()
    return show, f"{int(y):04d}-{int(m):02d}-{int(d):02d}"


TS = re.compile(r"\[\d\d:\d\d:\d\d\]")
BRACKET = re.compile(r"\[[a-z ]+\]", re.I)
TOKEN = re.compile(r"[a-z][a-z'\-&]*")


def window_topics(toks: list[str], grams: set[str]) -> list[str]:
    ts = set(toks) | grams
    hits = []
    reg = TOPICS["ai_reg"]
    if ts & reg["anchor"] and (ts & reg["words"] or ts & reg["phrases"]):
        hits.append("ai_reg")
    for k in ("fed", "ai_cycle", "growth", "credit", "geo", "politics"):
        if k == "ai_cycle" and "ai_reg" in hits:
            continue
        if k == "politics" and "ai_reg" in hits:
            continue
        t = TOPICS[k]
        if ts & t["words"] or ts & t["phrases"]:
            hits.append(k)
    if not hits:
        t = TOPICS["market"]
        hits = ["market"] if (ts & t["words"] or ts & t["phrases"]) else ["other"]
    return hits


def window_sentiment(toks: list[str]) -> tuple[float, float, list[str], list[str]]:
    neg = pos = 0.0
    equity = bool(EQUITY_ANCHOR & set(toks))
    nterms, pterms = [], []
    n = len(toks)
    i = 0
    while i < n:
        negated = any(t in NEGATORS for t in toks[max(0, i - 3):i])
        bg = f"{toks[i]} {toks[i + 1]}" if i + 1 < n else ""
        tg = f"{bg} {toks[i + 2]}" if i + 2 < n else ""
        step = 1
        if tg in NEG_PHRASES or tg in POS_PHRASES:
            key, step = tg, 3
        elif bg in NEG_PHRASES or bg in POS_PHRASES:
            key, step = bg, 2
        else:
            key = toks[i]
        if key in DIRECTIONAL and not equity:
            i += step
            continue
        if not negated:
            if key in NEG_PHRASES or key in NEG:
                neg += NEG_PHRASES.get(key, NEG.get(key, 0))
                nterms.append(key)
            elif key in POS_PHRASES or key in POS:
                pos += POS_PHRASES.get(key, POS.get(key, 0))
                pterms.append(key)
        i += step
    return neg, pos, nterms, pterms


def score_document(text: str) -> dict:
    text = BRACKET.sub(" ", TS.sub(" ", text)).replace(">>", " ")
    toks = TOKEN.findall(text.lower().replace("’", "'"))
    contrib = Counter()     # 各话题净负面
    attn = Counter()        # 各话题片段数
    negsum = Counter()
    possum = Counter()
    nterm, pterm = Counter(), Counter()
    nwin = 0
    for s in range(0, len(toks), WINDOW):
        w = toks[s:s + WINDOW]
        if len(w) < 10:
            continue
        nwin += 1
        grams = {f"{a} {b}" for a, b in zip(w, w[1:])} | {f"{a} {b} {c}" for a, b, c in zip(w, w[1:], w[2:])}
        tops = window_topics(w, grams)
        neg, pos, nt, pt = window_sentiment(w)
        action = bool(REG_ACTION & (set(w) | grams))
        share = 1 / len(tops)
        for t in tops:
            ev = EVENT_WEIGHT.get(t, 0.0) if action else 0.0
            contrib[t] += (neg + ev - pos) * share
            negsum[t] += (neg + ev) * share
            possum[t] += pos * share
            attn[t] += share
            for x in nt:
                nterm[(t, x)] += share
            for x in pt:
                pterm[(t, x)] += share
    return {"words": len(toks), "windows": nwin, "contrib": contrib, "attn": attn,
            "neg": negsum, "pos": possum, "nterm": nterm, "pterm": pterm}


def load_documents() -> tuple[pd.DataFrame, dict]:
    rows, terms = [], {}
    for f in sorted(SRC.glob("*.txt")):
        show, date = classify_file(f.name)
        if not show or not date:
            print(f"跳过无法识别的文件: {f.name}", file=sys.stderr)
            continue
        r = score_document(f.read_text(encoding="utf-8", errors="ignore"))
        if r["windows"] < 20:
            print(f"跳过过短字幕: {f.name}", file=sys.stderr)
            continue
        row = {"date": date, "show": show, "file": f.name, "words": r["words"], "windows": r["windows"]}
        for t in TOPIC_ORDER:
            row[f"c_{t}"] = r["contrib"][t] / r["windows"] * 100     # 每百片段净负面
            row[f"a_{t}"] = r["attn"][t] / r["windows"] * 100        # 话题热度（片段占比%）
            row[f"n_{t}"] = r["neg"][t] / r["windows"] * 100
            row[f"p_{t}"] = r["pos"][t] / r["windows"] * 100
        rows.append(row)
        terms[(date, show)] = (r["nterm"], r["pterm"])
    return pd.DataFrame(rows), terms


# ============================================================== 标准化与合成
def document_scores(d: pd.DataFrame) -> pd.DataFrame:
    d = d.copy()
    ccols = [f"c_{t}" for t in TOPIC_ORDER]
    d["total"] = d[ccols].sum(axis=1)
    parts = []
    for _, g in d.groupby("show"):
        g = g.copy()
        mad = (g["total"] - g["total"].median()).abs().median() * 1.4826 or g["total"].std()
        # 每个分项减去本节目中位数，再统一除以“总分”的 MAD：保持 总 = Σ分项
        for t in TOPIC_ORDER:
            g[f"z_{t}"] = (g[f"c_{t}"] - g[f"c_{t}"].median()) / mad
        g["z_total"] = g[[f"z_{t}" for t in TOPIC_ORDER]].sum(axis=1)
        parts.append(g)
    d = pd.concat(parts).sort_values(["date", "show"]).reset_index(drop=True)
    scale = np.where(d["z_total"].abs() > DOC_CLIP, DOC_CLIP / d["z_total"].abs(), 1.0)
    for t in TOPIC_ORDER:   # 等比例缩放各分项，保持可加性
        d[f"z_{t}"] *= scale
    d["z_total"] *= scale
    d["weight"] = np.sqrt(d["words"] / d["words"].median()).clip(0.25, 1.5) * d["show"].map(SHOW_WEIGHT)
    return d


def daily_series(d: pd.DataFrame, terms: dict) -> pd.DataFrame:
    rows = []
    for date, g in d.groupby("date"):
        w = g["weight"].to_numpy()
        row = {"date": pd.Timestamp(date), "n_docs": len(g), "weight": float(w.sum())}
        for t in TOPIC_ORDER:
            for p in ("z", "a", "n", "p"):
                row[f"{p}_{t}"] = float(np.average(g[f"{p}_{t}"], weights=w))
        row["raw"] = sum(row[f"z_{t}"] for t in TOPIC_ORDER)
        nt, pt = Counter(), Counter()
        for s in g["show"]:
            a, b = terms[(date, s)]
            for (t, x), v in a.items():
                nt[x] += v
            for (t, x), v in b.items():
                pt[x] += v
        row["top_neg_terms"] = ", ".join(f"{k}({v:.0f})" for k, v in nt.most_common(5))
        row["top_pos_terms"] = ", ".join(f"{k}({v:.0f})" for k, v in pt.most_common(5))
        rows.append(row)
    out = pd.DataFrame(rows).sort_values("date").reset_index(drop=True)
    # 极端日截尾：按比例缩放各分项，保持可加性
    cap = 3.0 * (out["raw"] - out["raw"].median()).abs().median() * 1.4826
    scale = np.where(out["raw"].abs() > cap, cap / out["raw"].abs(), 1.0)
    for t in TOPIC_ORDER:
        out[f"z_{t}"] *= scale
    out["raw"] = out[[f"z_{t}" for t in TOPIC_ORDER]].sum(axis=1)
    return out


# ============================================================== 平滑
def ema(y, span, weight=None):
    a = 2 / (span + 1)
    wref = np.median(weight) if weight is not None else 1
    out = np.empty(len(y))
    s = y[0]
    for i, v in enumerate(y):
        at = a if weight is None else 1 - (1 - a) ** min(weight[i] / wref, 1.5)
        s = v if i == 0 else s + at * (v - s)
        out[i] = s
    return out


def cascade(y, n1, n2, weight=None):
    return ema(ema(np.asarray(y, float), n1, weight), n2)


def swing_reversals(s, h):
    direction, piv, n = 0, s[0], 0
    for v in s[1:]:
        if direction == 0:
            if abs(v - piv) >= h:
                direction, piv = (1 if v > piv else -1), v
        elif direction == 1:
            if v > piv:
                piv = v
            elif piv - v >= h:
                direction, piv, n = -1, v, n + 1
        else:
            if v < piv:
                piv = v
            elif v - piv >= h:
                direction, piv, n = 1, v, n + 1
    return n


# ============================================================== 行情（仅校验）
def load_market() -> pd.DataFrame | None:
    if MARKET_XLSX.exists():
        try:
            import openpyxl
            wb = openpyxl.load_workbook(MARKET_XLSX, read_only=True, data_only=True)
            cols = {}
            for name in ("SPY", "QQQ", "VXX"):
                rows = [(r[0], r[1]) for r in wb[name].iter_rows(min_row=3, values_only=True)
                        if r[0] is not None and hasattr(r[0], "year") and r[1] is not None]
                cols[name] = pd.Series(dict(rows)).sort_index()
            m = pd.DataFrame(cols)
            m.index = pd.to_datetime(m.index)
            m.index.name = "date"
            m.to_csv(MARKET_CACHE, encoding="utf-8-sig")
        except Exception as e:  # noqa: BLE001
            print(f"读取行情失败，改用缓存：{e}", file=sys.stderr)
    if not MARKET_CACHE.exists():
        return None
    m = pd.read_csv(MARKET_CACHE, index_col=0, parse_dates=True)
    m["spy_ret"] = m["SPY"].pct_change()
    m["spy_dd"] = m["SPY"] / m["SPY"].rolling(60, min_periods=1).max() - 1
    m["qqq_rv10"] = np.log(m["QQQ"]).diff().rolling(10).std() * np.sqrt(252)
    return m


def market_stress(m: pd.DataFrame, dates: pd.Series) -> pd.Series:
    """校验用“市场紧张真值”：SPY、QQQ 各自的 60 日回撤深度与近 5 日跌幅，四项等权（样本内标准化）。
    暴跌时同时上升；企稳反弹时 5 日涨跌先转正、回撤随后收窄。"""
    s = m.loc[m.index >= dates.min() - pd.Timedelta(days=10)]
    z = lambda x: (x - x.mean()) / x.std()
    dd = lambda c: c / c.rolling(60, min_periods=1).max() - 1
    # 纳入 QQQ：10 月、11 月两轮调整都由 AI 科技股主导（10 月 QQQ 回撤 7%，SPY 只有 2%）
    truth = 0.25 * (z(-dd(s["SPY"])) + z(-s["SPY"].pct_change(5)) + z(-dd(s["QQQ"])) + z(-s["QQQ"].pct_change(5)))
    return truth.reindex(pd.to_datetime(dates)).ffill()


def tune(daily: pd.DataFrame, truth: pd.Series) -> pd.DataFrame:
    y, w = daily["raw"].to_numpy(), daily["weight"].to_numpy()
    tv = truth.to_numpy()
    rows = []
    for a, b in ((1, 1), (2, 3), (3, 3), (3, 4), (4, 4), (4, 6), (5, 7)):
        s = y if (a, b) == (1, 1) else cascade(y, a, b, w)
        lagc = {L: np.corrcoef(s[:len(s) - L] if L else s, tv[L:])[0, 1] for L in range(0, 4)}
        rows.append({"方法": "原始日度" if (a, b) == (1, 1) else f"级联EMA({a}->{b})",
                     "与市场紧张同期相关": lagc[0],
                     "指标领先1日相关": lagc[1],
                     "≥10点反转/20日": swing_reversals(s, 10 / PTS_PER_SD * np.std(s)) / len(s) * 20,
                     "日波动/总波动": float(np.std(np.diff(s)) / np.std(s))})
    return pd.DataFrame(rows)



# ============================================================== 日报校准层
# 字幕语言对“定价强化”（如收益率上行、调查升级）反应迟钝，最新情绪以作者每日《美股板块轮动观察》
# “驱动因素变化”一节的阶段判断校准：每个驱动取标题（冒号后）+“状态判断”首句，按阶段词打分。
REPORT_DIR = ROOT / "history" / "daily"
REPORT_RX = re.compile(r"美股板块轮动观察｜(\d{4})\.(\d{1,2})\.(\d{1,2})\.md$")
REPORT_PTS = 3.0            # 每 1 个阶段分 = 该分项 3 点贡献
REPORT_DECAY = 0.7          # 当天没有新日报时，沿用上一份判断并逐日衰减
REPORT_LOOKBACK = 3         # 补差：看字幕层近 3 个交易日已同向变化了多少
REPORT_SPAN = 3             # 日报阶段分再做 EMA(3) 平滑：一次判断变化在 2-3 天内逐步体现，避免单日跳变
DRIVER_MAP = [(r"监管|出口管制|听证", "ai_reg"), (r"加息|联储|利率|货币政策", "fed"),
              (r"AI产业周期|AI周期|AI资本开支", "ai_cycle"), (r"地缘|霍尔木兹|关税|贸易", "geo"),
              (r"信用|流动性", "credit"), (r"增长|就业|衰退", "growth"), (r"财政|选举|政局", "politics")]
STATE_LEX = [  # (正则, 分)；阶段分上限 ±1：最新情绪仍以字幕为准，日报只做方向校准
    (r"实质升级|重新升级|再度升级|全面升级|升级|扩散|共振|重新强化|维持强化|强化|升温|回升|加剧|积累|转弱|恶化", 1.0),
    (r"持稳", 0.0),
    (r"明显缓和|基本消退|结束|缓和|衰减|降温|消退|减弱|回落|收窄|已过|见顶|中止|越过", -1.0),
]
STATE_RX = re.compile("|".join(f"(?:{p})" for p, _ in STATE_LEX))
NEG_PREFIX = re.compile(r"未|没有|尚未|并未|不再|无|难以")   # 阶段词前 5 字内出现即视为否定（如“没有新的升级”）


def score_state(text: str) -> tuple[float, list[str]]:
    hits, words = [], []
    for clause in re.split(r"[，。；,;]", text):
        if "转为" in clause:
            clause = clause.split("转为")[-1]
        for mt in STATE_RX.finditer(clause):
            if NEG_PREFIX.search(clause[max(0, mt.start() - 5):mt.start()]):
                continue
            sc = next(v for p, v in STATE_LEX if re.fullmatch(p, mt.group()))
            hits.append(sc)
            words.append(mt.group())
    return (float(np.clip(np.mean(hits), -1, 1)) if hits else 0.0), words


def load_report_states() -> pd.DataFrame:
    rows = []
    for f in REPORT_DIR.glob("*.md"):
        mt = REPORT_RX.search(f.name)
        if not mt:
            continue
        date = pd.Timestamp(int(mt.group(1)), int(mt.group(2)), int(mt.group(3)))
        text = f.read_text(encoding="utf-8", errors="ignore")
        if "驱动因素变化" not in text:
            continue
        sec = text.split("驱动因素变化", 1)[1].split("**二、", 1)[0]
        for blk in re.split(r"\n(?=\*\*\d+\. )", sec):
            head = re.match(r"\*\*\d+\. ([^*：]+)：([^*]+)\*\*", blk)
            if not head:
                continue
            topic = next((t for p, t in DRIVER_MAP if re.search(p, head.group(1))), None)
            if not topic:
                continue
            st = re.search(r"状态判断：([^。\n]*。?)", blk)
            state_txt = st.group(1) if st else ""
            score, words = score_state(head.group(2) + "。" + state_txt)
            rows.append({"date": date, "topic": topic, "driver": head.group(1), "headline": head.group(2),
                         "state": state_txt, "score": score, "words": "、".join(words)})
    return pd.DataFrame(rows)


def report_layer(dates: pd.Series, states: pd.DataFrame) -> pd.DataFrame:
    """按交易日展开：有日报用当天判断，没有则沿用上一份并按 REPORT_DECAY 衰减；首份带驱动节的日报之前为 0；
    最后做 EMA(REPORT_SPAN) 平滑。"""
    out = pd.DataFrame(0.0, index=pd.to_datetime(dates), columns=TOPIC_ORDER)
    if states.empty:
        return out
    piv = states.groupby(["date", "topic"])["score"].mean().unstack()
    cur = pd.Series(0.0, index=TOPIC_ORDER)
    started = False
    for d in out.index:
        if d in piv.index:
            started = True
            cur = cur * REPORT_DECAY
            for t, v in piv.loc[d].dropna().items():
                cur[t] = v
        elif started:
            cur = cur * REPORT_DECAY
        out.loc[d] = cur.values
    return out.ewm(span=REPORT_SPAN, adjust=False).mean()

# ============================================================== 阶段
def classify_regime(index, chg5):
    """5 日变化 ≥+6 点为升温、≤−6 点为回落；否则按水平分高位(≥70)/平稳(≤30)/中性；需连续 2 日确认。"""
    def cand(lv, ch):
        if ch >= 6:
            return "紧张升温"
        if ch <= -6:
            return "紧张回落"
        if lv >= 70:
            return "高位紧张"
        if lv <= 30:
            return "情绪平稳"
        return "中性"

    out, cur, pend, cnt = [], None, None, 0
    for lv, ch in zip(index, chg5):
        c = cand(lv, 0 if np.isnan(ch) else ch)
        if cur is None:
            cur = c
        elif c != cur:
            cnt = cnt + 1 if c == pend else 1
            pend = c
            if cnt >= CONFIRM_DAYS:
                cur, pend, cnt = c, None, 0
        else:
            pend, cnt = None, 0
        out.append(cur)
    return out


def build(daily: pd.DataFrame) -> pd.DataFrame:
    w = daily["weight"].to_numpy()
    for t in TOPIC_ORDER:
        daily[f"s_{t}"] = cascade(daily[f"z_{t}"].to_numpy(), EMA1, EMA2, w)
    level = daily[[f"s_{t}" for t in TOPIC_ORDER]].sum(axis=1).to_numpy()
    fast = cascade(daily["raw"].to_numpy(), FAST1, FAST2, w)
    sc = float(np.std(level)) or 1.0
    daily["level"] = level
    daily["index"] = np.clip(50 + PTS_PER_SD * level / sc, 0, 100)
    daily["fast_index"] = np.clip(50 + PTS_PER_SD * fast / sc, 0, 100)
    rep = report_layer(daily["date"], load_report_states())
    for t in TOPIC_ORDER:  # 分项：对总指数的贡献点数 = 字幕层 + 日报校准层（Σ贡献 = 指数 − 50，截断前）
        daily[f"txt_{t}"] = PTS_PER_SD * daily[f"s_{t}"] / sc
        # 日报层只补字幕层没反映的部分：日报隐含的变化 R，减去字幕层近 REPORT_LOOKBACK 日已同向变化的幅度
        implied = REPORT_PTS * rep[t].to_numpy()
        moved = daily[f"txt_{t}"].diff(REPORT_LOOKBACK).fillna(0).to_numpy()
        gap = np.where(implied > 0, np.maximum(0, implied - np.maximum(moved, 0)),
                       np.where(implied < 0, np.minimum(0, implied - np.minimum(moved, 0)), 0.0))
        daily[f"repimp_{t}"] = implied
        daily[f"rep_{t}"] = gap
        daily[f"pts_{t}"] = daily[f"txt_{t}"] + daily[f"rep_{t}"]
    adj = daily[[f"rep_{t}" for t in TOPIC_ORDER]].sum(axis=1)
    daily["index"] = np.clip(50 + PTS_PER_SD * level / sc + adj, 0, 100)
    daily["fast_index"] = np.clip(50 + PTS_PER_SD * fast / sc + adj, 0, 100)
    daily["chg_5d"] = daily["index"].diff(5)
    daily["regime"] = classify_regime(daily["index"].to_numpy(), daily["chg_5d"].to_numpy())
    # 拐点预警：主线前 5 日在升（降），快线却反向偏离主线 ≥ ALERT_GAP 点；同一方向只在首日标注
    gap = (daily["fast_index"] - daily["index"]).to_numpy()
    prior = daily["index"].diff(5).shift(1).fillna(0).to_numpy()
    alerts, state = [], 0
    for g, pr in zip(gap, prior):
        sig = -1 if (g <= -ALERT_GAP and pr > 0) else 1 if (g >= ALERT_GAP and pr < 0) else 0
        alerts.append({-1: "回落预警", 1: "升温预警"}.get(sig, "") if sig and sig != state else "")
        state = sig if sig else (0 if abs(g) < ALERT_GAP / 2 else state)
    daily["turn_alert"] = alerts
    return daily


# ============================================================== 图表
REGIME_COLOR = {"紧张升温": "#d9480f", "高位紧张": "#c92a2a", "紧张回落": "#2b8a3e",
                "情绪平稳": "#1971c2", "中性": "#868e96"}


class Axis:
    def __init__(self, dates, W, L, R):
        self.dates = list(dates)
        self.n = len(self.dates)
        self.L, self.W, self.R = L, W, R
        self.step = (W - L - R) / max(self.n - 1, 1)

    def x(self, i):
        return self.L + self.step * i

    def ticks(self, y0, y1, label_y, weekly=True):
        out = []
        last_m = None
        month_starts = {i for i, d in enumerate(self.dates) if i == 0 or d.month != self.dates[i - 1].month}
        for i, d in enumerate(self.dates):
            new_m = d.month != last_m
            last_m = d.month
            week = (weekly and i > 0 and d.weekday() < self.dates[i - 1].weekday()
                    and not any(abs(i - j) <= 2 for j in month_starts))
            if new_m or week:
                cls = "vgrid m" if new_m else "vgrid"
                out.append(f'<line x1="{self.x(i):.1f}" x2="{self.x(i):.1f}" y1="{y0}" y2="{y1}" class="{cls}"/>')
                lab = f"{d.month}月" if new_m else f"{d.month}/{d.day}"
                out.append(f'<text x="{self.x(i):.1f}" y="{label_y}" class="ax{" mb" if new_m else ""}" '
                           f'text-anchor="middle">{lab}</text>')
        return "".join(out)


def svg_main(daily: pd.DataFrame, m: pd.DataFrame | None) -> str:
    W, H, L, R, T, B = 1100, 420, 46, 62, 16, 40
    ax = Axis(daily["date"], W, L, R)
    ys = lambda v: T + (H - T - B) * (1 - v / 100)
    p = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="宏观情绪指数与标普500">']
    regs = daily["regime"].tolist()
    start = 0
    for i in range(1, len(regs) + 1):
        if i == len(regs) or regs[i] != regs[start]:
            x0 = max(L, ax.x(start) - ax.step / 2)
            x1 = min(W - R, ax.x(i - 1) + ax.step / 2)
            p.append(f'<rect x="{x0:.1f}" y="{T}" width="{x1 - x0:.1f}" height="{H - T - B}" '
                     f'fill="{REGIME_COLOR[regs[start]]}" opacity="0.10"/>')
            start = i
    p.append(ax.ticks(T, H - B, H - B + 16))
    for v in (0, 30, 50, 70, 100):
        p.append(f'<line x1="{L}" x2="{W - R}" y1="{ys(v):.1f}" y2="{ys(v):.1f}" class="grid{" mid" if v == 50 else ""}"/>'
                 f'<text x="{L - 6}" y="{ys(v) + 4:.1f}" class="ax" text-anchor="end">{v}</text>')
    if m is not None:
        spy = m["SPY"].reindex(daily["date"]).to_numpy()
        lo, hi = np.nanmin(spy) * 0.99, np.nanmax(spy) * 1.01
        yp = lambda v: T + (H - T - B) * (1 - (v - lo) / (hi - lo))
        for v in np.linspace(lo, hi, 5)[1:-1]:
            p.append(f'<text x="{W - R + 6}" y="{yp(v) + 4:.1f}" class="ax spyax">{v:.0f}</text>')
        p.append(f'<text x="{W - R + 6}" y="{T + 4}" class="ax spyax">SPY</text>')
        pts = " ".join(f"{ax.x(i):.1f},{yp(v):.1f}" for i, v in enumerate(spy) if not np.isnan(v))
        p.append(f'<polyline points="{pts}" class="spy"/>')
    raw = np.clip(50 + PTS_PER_SD * daily["raw"] / np.std(daily["level"]), 0, 100)
    for i, v in enumerate(raw):
        p.append(f'<circle cx="{ax.x(i):.1f}" cy="{ys(v):.1f}" r="2.4" class="rawdot"/>')
    for col, cls in (("fast_index", "fast"), ("index", "main")):
        pts = " ".join(f"{ax.x(i):.1f},{ys(v):.1f}" for i, v in enumerate(daily[col]))
        p.append(f'<polyline points="{pts}" class="{cls}"/>')
    for i, r in daily.iterrows():
        chg = "" if np.isnan(r["chg_5d"]) else f'（5日 {r["chg_5d"]:+.0f}）'
        spy = ""
        if m is not None and r["date"] in m.index:
            spy = f'｜SPY {m.loc[r["date"], "spy_ret"]:+.2%}'
        top = sorted(((r[f"pts_{t}"], TOPIC_CN[t]) for t in TOPIC_ORDER), reverse=True)[:3]
        tip = (f'{r["date"]:%Y-%m-%d}｜指数 {r["index"]:.0f}{chg}｜{r["regime"]}{spy}｜主要推手：'
               + "、".join(f"{n}{v:+.0f}" for v, n in top))
        p.append(f'<rect x="{ax.x(i) - ax.step / 2:.1f}" y="{T}" width="{ax.step:.1f}" height="{H - T - B}" '
                 f'class="hot"><title>{html.escape(tip)}</title></rect>')
    p.append("</svg>")
    return "".join(p)


def svg_stack(daily: pd.DataFrame) -> str:
    """各话题对总指数的贡献（点），堆叠柱：正值向上、负值向下；黑线 = 指数 − 50。"""
    W, H, L, R, T, B = 1100, 330, 46, 62, 12, 40
    ax = Axis(daily["date"], W, L, R)
    pts = daily[[f"pts_{t}" for t in TOPIC_ORDER]].to_numpy()
    up = np.where(pts > 0, pts, 0).sum(1).max()
    dn = np.where(pts < 0, pts, 0).sum(1).min()
    lim = max(up, -dn, 10)
    lim = float(np.ceil(lim / 10) * 10)
    yv = lambda v: T + (H - T - B) * (1 - (v + lim) / (2 * lim))
    p = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="各话题对宏观指数的贡献">']
    p.append(ax.ticks(T, H - B, H - B + 16))
    for v in np.arange(-lim, lim + 1, 10 if lim <= 40 else 20):
        p.append(f'<line x1="{L}" x2="{W - R}" y1="{yv(v):.1f}" y2="{yv(v):.1f}" class="grid{" mid" if v == 0 else ""}"/>'
                 f'<text x="{L - 6}" y="{yv(v) + 4:.1f}" class="ax" text-anchor="end">{v:+.0f}</text>')
    bw = ax.step * 0.72
    for i in range(len(daily)):
        upb, dnb = 0.0, 0.0
        for j, t in enumerate(TOPIC_ORDER):
            v = pts[i, j]
            if v >= 0:
                y0, y1 = yv(upb + v), yv(upb)
                upb += v
            else:
                y0, y1 = yv(dnb), yv(dnb + v)
                dnb += v
            p.append(f'<rect x="{ax.x(i) - bw / 2:.1f}" y="{y0:.1f}" width="{bw:.1f}" height="{max(y1 - y0, 0):.1f}" '
                     f'fill="{TOPIC_COLOR[t]}"><title>{daily["date"][i]:%m-%d} {TOPIC_CN[t]} {v:+.1f}点</title></rect>')
    line = " ".join(f"{ax.x(i):.1f},{yv(v):.1f}" for i, v in enumerate(pts.sum(1)))
    p.append(f'<polyline points="{line}" class="sumline"/>')
    p.append("</svg>")
    return "".join(p)


def svg_topic(daily: pd.DataFrame, t: str, lo: float, hi: float) -> str:
    W, H, L, R, T, B, HB = 520, 214, 34, 30, 10, 30, 40   # HB：底部热度条带高度
    ax = Axis(daily["date"], W, L, R)
    top = H - B - HB - 6
    yv = lambda v: T + (top - T) * (1 - (v - lo) / (hi - lo))
    p = [f'<svg viewBox="0 0 {W} {H}" class="chart">', ax.ticks(T, H - B, H - B + 15)]
    # 话题热度（片段占比，已平滑）：底部灰色柱，独立刻度
    heat = cascade(daily[f"a_{t}"].to_numpy(), EMA1, EMA2)
    hmax = max(float(np.max(heat)), 1.0)
    bw = ax.step * 0.7
    for i, v in enumerate(heat):
        hgt = HB * v / hmax
        p.append(f'<rect x="{ax.x(i) - bw / 2:.1f}" y="{H - B - hgt:.1f}" width="{bw:.1f}" height="{hgt:.1f}" class="heat"/>')
    p.append(f'<text x="{W - R + 4}" y="{H - B - HB + 8:.1f}" class="ax sm">{hmax:.0f}%</text>'
             f'<text x="{W - R + 4}" y="{H - B - 2:.1f}" class="ax sm">热度</text>')
    step = 5 if hi - lo <= 30 else 10
    for v in np.arange(np.ceil(lo / step) * step, hi + 0.1, step):
        p.append(f'<line x1="{L}" x2="{W - R}" y1="{yv(v):.1f}" y2="{yv(v):.1f}" class="grid{" mid" if v == 0 else ""}"/>'
                 f'<text x="{L - 4}" y="{yv(v) + 3:.1f}" class="ax sm" text-anchor="end">{v:+.0f}</text>')
    s = daily[f"pts_{t}"].to_numpy()
    area = (f"{ax.x(0):.1f},{yv(0):.1f} " + " ".join(f"{ax.x(i):.1f},{yv(v):.1f}" for i, v in enumerate(s))
            + f" {ax.x(len(s) - 1):.1f},{yv(0):.1f}")
    p.append(f'<polygon points="{area}" fill="{TOPIC_COLOR[t]}" opacity="0.18"/>')
    p.append(f'<polyline points="{" ".join(f"{ax.x(i):.1f},{yv(v):.1f}" for i, v in enumerate(s))}" '
             f'fill="none" stroke="{TOPIC_COLOR[t]}" stroke-width="2"/>')
    for i, r in daily.iterrows():
        tip = (f'{r["date"]:%m-%d} {TOPIC_CN[t]}：贡献 {r[f"pts_{t}"]:+.1f}点（字幕 {r[f"txt_{t}"]:+.1f}，日报补差 {r[f"rep_{t}"]:+.1f}）'
               f'｜热度 {r[f"a_{t}"]:.0f}%片段'
               f'｜负面 {r[f"n_{t}"]:.0f} / 正面 {r[f"p_{t}"]:.0f}（每百片段）')
        p.append(f'<rect x="{ax.x(i) - ax.step / 2:.1f}" y="{T}" width="{ax.step:.1f}" height="{H - T - B}" '
                 f'class="hot"><title>{html.escape(tip)}</title></rect>')
    p.append("</svg>")
    return "".join(p)


def write_html(daily, val, tuning, m, states=None) -> Path:
    last = daily.iloc[-1]
    report_table = "<p class='note'>暂无带“驱动因素变化”一节的日报。</p>"
    if states is not None and not states.empty:
        recent_dates = sorted(states["date"].unique())[-3:]
        rs = states[states["date"].isin(recent_dates)].sort_values(["date", "topic"], ascending=[False, True])
        trs = "".join(
            f'<tr><td>{r.date:%m-%d}</td><td><i class="dot" style="background:{TOPIC_COLOR[r.topic]}"></i>{TOPIC_CN[r.topic]}</td>'
            f'<td>{html.escape(r.headline)}</td><td class="mut">{html.escape(r.words)}</td><td class="num">{r.score:+.1f}</td></tr>'
            for r in rs.itertuples())
        report_table = ("<table><tr><th>日报</th><th>分项</th><th>作者标题</th><th>识别的阶段词</th><th class='num'>阶段分</th></tr>"
                        f"{trs}</table>")
    allp = daily[[f"pts_{t}" for t in TOPIC_ORDER if t != "other"]]
    hi = float(np.ceil(max(allp.max().max(), 5) / 5) * 5)
    lo = float(np.floor(min(allp.min().min(), -5) / 5) * 5)
    cards = []
    for t in TOPIC_ORDER:
        if t == "other":
            continue
        s = daily[f"pts_{t}"]
        corr = np.corrcoef(s, daily["index"])[0, 1]
        r_last = daily[f"rep_{t}"].iloc[-1]
        rtxt = f"｜其中日报补差 {r_last:+.1f}" if abs(r_last) >= 0.05 else ""
        cards.append(f'<div class="card"><div class="th"><b><i style="background:{TOPIC_COLOR[t]}"></i>{TOPIC_CN[t]}</b>'
                     f'<span>最新 {s.iloc[-1]:+.1f}点（5日 {s.iloc[-1] - s.iloc[-6]:+.1f}）{rtxt}｜与总指数相关 {corr:.2f}</span></div>'
                     f'{svg_topic(daily, t, lo, hi)}</div>')
    legend_topics = "".join(f'<span><i style="background:{TOPIC_COLOR[t]};height:10px"></i>{TOPIC_CN[t]}</span>'
                            for t in TOPIC_ORDER)
    rows = []
    for _, r in daily.tail(15).iloc[::-1].iterrows():
        chg = "" if np.isnan(r["chg_5d"]) else f'{r["chg_5d"]:+.0f}'
        spy = (f'{m.loc[r["date"], "spy_ret"]:+.2%}' if m is not None and r["date"] in m.index else "")
        top = sorted(((r[f"pts_{t}"], TOPIC_CN[t]) for t in TOPIC_ORDER), reverse=True)
        drv = "、".join(f"{n}{v:+.0f}" for v, n in top[:3])
        rel = "、".join(f"{n}{v:+.0f}" for v, n in sorted(top)[:2] if v <= -0.5) or "—"
        alert = f' <em>{r["turn_alert"]}</em>' if r["turn_alert"] else ""
        rows.append(f'<tr><td>{r["date"]:%m-%d}</td><td class="num">{r["index"]:.0f}</td><td class="num">{chg}</td>'
                    f'<td><span class="pill" style="--c:{REGIME_COLOR[r["regime"]]}">{r["regime"]}</span>{alert}</td>'
                    f'<td class="num">{spy}</td><td>{drv}</td><td class="mut">{rel}</td></tr>')
    tune_html = ""
    if tuning is not None:
        head = "".join(f"<th>{c}</th>" for c in tuning.columns)
        body = "".join("<tr>" + "".join(f"<td class='num'>{v:.2f}</td>" if isinstance(v, float) else f"<td>{v}</td>"
                                        for v in r) + "</tr>" for r in tuning.itertuples(index=False))
        tune_html = (f"<h2>平滑参数选择</h2><p class='note'>市场紧张 = SPY、QQQ 的60日回撤深度与近5日跌幅四项等权。"
                     f"主线取级联EMA({EMA1}→{EMA2})：与市场的相关接近最高，同时把大幅反转压到较低水平。</p>"
                     f"<table><tr>{head}</tr>{body}</table>")
    doc = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>全球宏观情绪指数</title>
<style>
:root{{--bg:#fff;--fg:#1c1f23;--mut:#6b7280;--line:#e9ecef;--main:#c92a2a;--fast:#e8590c;--spy:#1c7ed6;--raw:#adb5bd}}
@media (prefers-color-scheme:dark){{:root{{--bg:#16181c;--fg:#e8eaed;--mut:#9aa0a6;--line:#2d3138;--main:#ff6b6b;--fast:#ffa94d;--spy:#4dabf7;--raw:#5c636a}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}}
main{{max-width:1140px;margin:0 auto;padding:26px 20px 60px}} h1{{font-size:24px;margin:0 0 4px}} h2{{font-size:17px;margin:32px 0 6px}}
.note{{color:var(--mut);font-size:13px;margin:2px 0 10px}}
.kpis{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}} .kpi{{border:1px solid var(--line);border-radius:10px;padding:8px 16px;min-width:140px}}
.kpi .v{{font-size:26px;font-weight:650;font-variant-numeric:tabular-nums}} .kpi .l{{color:var(--mut);font-size:12px}}
.chart{{width:100%;height:auto;display:block}} .grid{{stroke:var(--line)}} .grid.mid{{stroke:var(--mut);stroke-dasharray:4 4;opacity:.6}}
.vgrid{{stroke:var(--line)}} .vgrid.m{{stroke:var(--mut);opacity:.5}}
.ax{{fill:var(--mut);font-size:11px}} .ax.sm{{font-size:10px}} .ax.mb{{font-weight:600;fill:var(--fg)}} .spyax{{fill:var(--spy)}}
.main{{fill:none;stroke:var(--main);stroke-width:2.6;stroke-linejoin:round}} .fast{{fill:none;stroke:var(--fast);stroke-width:1.3;stroke-dasharray:3 3}}
.heat{{fill:var(--mut);opacity:.28}} .spy{{fill:none;stroke:var(--spy);stroke-width:1.6;opacity:.75}} .rawdot{{fill:var(--raw)}} .sumline{{fill:none;stroke:var(--fg);stroke-width:1.8}}
.hot{{fill:transparent}} .hot:hover{{fill:var(--fg);opacity:.06}}
.legend{{display:flex;gap:16px;flex-wrap:wrap;font-size:12px;color:var(--mut);margin:4px 0}} .legend i,.th i{{display:inline-block;width:16px;height:3px;vertical-align:middle;margin-right:5px;border-radius:2px}}
.grid2{{display:grid;grid-template-columns:repeat(auto-fill,minmax(500px,1fr));gap:12px}}
.card{{border:1px solid var(--line);border-radius:10px;padding:8px 10px}} .th{{display:flex;justify-content:space-between;gap:8px;font-size:13px;flex-wrap:wrap}}
.th span{{color:var(--mut);font-variant-numeric:tabular-nums}} .th i{{width:10px;height:10px}}
table{{border-collapse:collapse;width:100%;font-size:13px}} th,td{{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left}}
th{{color:var(--mut);font-weight:500}} .num{{text-align:right;font-variant-numeric:tabular-nums}} .mut{{color:var(--mut)}} .dot{{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px;vertical-align:middle}}
.pill{{display:inline-block;padding:0 8px;border-radius:9px;background:color-mix(in srgb,var(--c) 16%,transparent);color:var(--c);font-size:12px}}
em{{font-style:normal;color:var(--fast);font-size:12px;margin-left:6px}}
</style></head><body><main>
<h1>全球宏观情绪指数</h1>
<div class="note">50 = 样本常态，越高越紧张。总指数 = 各话题贡献之和。</div>
<div class="kpis">
<div class="kpi"><div class="l">最新指数（{last["date"]:%m-%d}）</div><div class="v">{last["index"]:.0f}</div></div>
<div class="kpi"><div class="l">5日变化</div><div class="v">{last["chg_5d"]:+.0f}</div></div>
<div class="kpi"><div class="l">当前阶段</div><div class="v" style="font-size:22px;color:{REGIME_COLOR[last["regime"]]}">{last["regime"]}</div></div>
<div class="kpi"><div class="l">与市场紧张度相关</div><div class="v">{val.get("corr_index_vs_market", float("nan")):.2f}</div></div>
</div>
<h2>总指数与标普500</h2>
{svg_main(daily, m)}
<div class="legend"><span><i style="background:var(--main)"></i>宏观情绪指数（级联EMA {EMA1}→{EMA2}）</span><span><i style="background:var(--fast)"></i>快线（拐点预警）</span>
<span><i style="background:var(--raw);width:6px;height:6px"></i>当日原始读数</span><span><i style="background:var(--spy)"></i>SPY收盘（右轴）</span>
<span>背景：{"、".join(f'<b style="color:{c}">{k}</b>' for k, c in REGIME_COLOR.items())}</span></div>
<h2>话题分解：谁在推动宏观紧张情绪</h2>
<div class="note">每根柱 = 当日各话题对指数的贡献（点，已平滑）；正值推高紧张、负值压低紧张；黑线 = 指数 − 50。悬停看数值。</div>
{svg_stack(daily)}
<div class="legend">{legend_topics}</div>
<h2>话题分项</h2>
<div class="note">彩色线 = 该话题对总指数的贡献点数（各分项同一刻度，可直接比较，九项相加 = 总指数 − 50）；底部灰柱 = 话题热度（该话题占全部片段的比例）。贡献 = 热度 × 负面度：话题被热议且语气偏负面时才会推高总指数。悬停看每日数值。</div>
<div class="grid2">{"".join(cards)}</div>
<h2>日报校准：最新驱动阶段判断</h2>
<div class="note">取每日轮动观察报告“驱动因素变化”中各驱动的标题与“状态判断”首句，按阶段词打分（升级/扩散/强化/升温/积累/转弱 +1，持稳 0，缓和/衰减/已过高点 −1；否定说法不计；上限 ±1），每 1 分折合该分项最多 {REPORT_PTS:.0f} 点并经 EMA({REPORT_SPAN}) 平滑。日报层只补字幕层没反映的部分：字幕层近 {REPORT_LOOKBACK} 日已同向变化的幅度先扣除，字幕没动或反向时才全额补上。没有新日报的日子沿用上一份并逐日衰减。</div>
{report_table}
<h2>最近15个交易日</h2>
<table><tr><th>日期</th><th class="num">指数</th><th class="num">5日</th><th>阶段</th><th class="num">SPY</th><th>主要推手（点）</th><th>主要缓和项</th></tr>{"".join(rows)}</table>
{tune_html}
</main></body></html>"""
    path = OUT / "macro_stress_index.html"
    path.write_text(doc, encoding="utf-8")
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tune", action="store_true", help="另外输出平滑参数比较")
    ap.add_argument("--market-xlsx", help="iFinD《美股波动率观察.xlsx》路径（含 SPY、QQQ、VXX 工作表）")
    args = ap.parse_args()
    global MARKET_XLSX
    if args.market_xlsx:
        MARKET_XLSX = Path(args.market_xlsx)
    if not MARKET_XLSX.exists():
        print(f"提示：未找到行情表 {MARKET_XLSX}，将使用缓存或跳过 SPY 对照；指数本身照常计算。", file=sys.stderr)
    OUT.mkdir(parents=True, exist_ok=True)
    docs, terms = load_documents()
    docs = document_scores(docs)
    daily = build(daily_series(docs, terms))
    m = load_market()
    val, tuning = {}, None
    if m is not None:
        truth = market_stress(m, daily["date"])
        daily["market_stress"] = truth.to_numpy()
        daily["spy_ret"] = m["spy_ret"].reindex(daily["date"]).to_numpy()
        ok = ~np.isnan(daily["market_stress"])
        val = {"corr_index_vs_market": float(np.corrcoef(daily["index"][ok], daily["market_stress"][ok])[0, 1]),
               "corr_raw_vs_market": float(np.corrcoef(daily["raw"][ok], daily["market_stress"][ok])[0, 1]),
               "corr_raw_vs_spy_return": float(np.corrcoef(daily["raw"][ok], daily["spy_ret"][ok])[0, 1])}
        for t in TOPIC_ORDER:
            val[f"corr_{t}_vs_index"] = float(np.corrcoef(daily[f"pts_{t}"], daily["index"])[0, 1])
        if args.tune:
            tuning = tune(daily, truth)
            print(tuning.round(3).to_string(index=False))
            tuning.to_csv(OUT / "smoothing_comparison.csv", index=False, encoding="utf-8-sig")
    keep = ["date", "show", "file", "words", "windows", "total", "z_total"] + \
           [f"{p}_{t}" for t in TOPIC_ORDER for p in ("a", "c")]
    docs[keep].to_csv(OUT / "document_scores.csv", index=False, encoding="utf-8-sig", float_format="%.4f")
    daily.to_csv(OUT / "macro_stress_daily.csv", index=False, encoding="utf-8-sig", float_format="%.4f")
    (OUT / "validation.json").write_text(json.dumps(val, ensure_ascii=False, indent=2), encoding="utf-8")
    states = load_report_states()
    if not states.empty:
        states.sort_values(["date", "topic"]).to_csv(OUT / "report_driver_states.csv", index=False, encoding="utf-8-sig")
    path = write_html(daily, val, tuning, m, states)
    print(json.dumps({k: round(v, 3) for k, v in val.items()}, ensure_ascii=False))
    cols = ["date", "raw", "index", "chg_5d", "regime", "turn_alert"] + (["spy_ret", "market_stress"] if m is not None else [])
    print(daily[cols].tail(40).to_string(index=False, float_format=lambda v: f"{v:.2f}"))
    print("HTML:", path)


if __name__ == "__main__":
    main()
