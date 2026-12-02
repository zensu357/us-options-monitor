"""修复信号盯盘(watch):边缘触发的告警 + 可选推送。

与每日报告互补:报告是收盘后全量快照;watch 是盘中/收盘实时巡检——
盯"止跌与重置确认项"四条 + 风险面回撤,状态翻转才告警。

数据源:
  - 波动率/指数(VIX/VIX9D/VIX3M/VVIX/SKEW/DSPX/VIXEQ/SPX):
    优先 CBOE 官方 delayed quotes,单符号失败自动回退 Yahoo chart API。
  - SPX 期权链(GEX / Net Delta):CBOE delayed quotes _SPX.json。

信号定义(与 stress.checklists.reset 一致):
  R1  GEX 收窄至 -30B 以上 且 Net Delta 回正     —— 需 SPX 链
  R2  VVIX < 110(尾部挤兑降温)                —— CBOE/Yahoo 实时
  R3  VIX/VIX3M 与 VIX9D/VIX 双双 <1.00(解除倒挂)—— CBOE/Yahoo 实时
  R4  VIXEQ/VIX >=1.70 且 VIX <25(离散止血)     —— CBOE/Yahoo 实时
复合:R1~R4 同时成立 >=3 条 => "修复确认"强告警。
缺失数据守卫:某项所需数据源未取得(如 --no-chain 或链抓取失败)时,
标记为未观测并保留上次状态,绝不填估算值、绝不误报"回落/失效"。
"""

import csv
import datetime
import html as html_mod
import json
import pathlib
from zoneinfo import ZoneInfo

import requests

from . import cboe, config, net, stress, store
from .cboe import fetch_chain, parse_chain, trade_day_from_quote_ts
from .gex import chain_metrics

ET = ZoneInfo("America/New_York")
CST = ZoneInfo("Asia/Shanghai")
UTC = datetime.timezone.utc

# (vol_col, cboe_quote_symbol, yahoo_symbol)
SPOT_FEEDS = [
    ("vix", "_VIX", "^VIX"),
    ("vix9d", "_VIX9D", "^VIX9D"),
    ("vix3m", "_VIX3M", "^VIX3M"),
    ("vvix", "_VVIX", "^VVIX"),
    ("skew", "_SKEW", "^SKEW"),
    ("dspx", "_DSPX", "^DSPX"),
    ("vixeq", "_VIXEQ", "^VIXEQ"),
    ("spx", "_SPX", "^GSPC"),
    ("nvda", "NVDA", "NVDA"),
]

RESET_SIGNAL_NAMES = [
    "R1_GEX重置回拉", "R2_VVIX降温", "R3_倒挂解除", "R4_离散止血",
]

RESET_SHORT_NAMES = {
    "R1_GEX重置回拉": "R1(GEX)",
    "R2_VVIX降温": "R2(VVIX)",
    "R3_倒挂解除": "R3(倒挂)",
    "R4_离散止血": "R4(离散)",
    "COMPOSITE_修复确认": "修复确认",
}


def _fmt(v, spec=".2f", missing="--"):
    return format(v, spec) if v is not None else missing


def _fnum(v):
    try:
        return float(v) if v not in (None, "", "None") else None
    except (TypeError, ValueError):
        return None


def _fmt_delta(curr, prev, spec="+.2f", pct=False):
    if curr is None or prev is None:
        return ""
    diff = curr - prev
    if pct and prev:
        return f"{diff:{spec}} ({diff / prev:+.2%})"
    return f"{diff:{spec}}"


def _fmt_int_compact(v):
    if v is None:
        return "--"
    if abs(v) >= 1e6:
        return f"{v / 1e6:.2f}M"
    if abs(v) >= 1e3:
        return f"{v / 1e3:.1f}K"
    return f"{v:.0f}"


# ---------------------------------------------------------------- 实时价(双源)
def _yahoo_spot(symbol):
    """Yahoo 实时/最近收盘价(用 5d 避免盘前/休市 range=1d 空 bar)。"""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{symbol.replace('^', '%5E')}?range=5d&interval=1d")
    res = net.get_json(url, headers=net.YAHOO_HEADERS)["chart"]["result"][0]
    price = (res.get("meta") or {}).get("regularMarketPrice")
    if price is not None:
        return float(price)
    closes = res["indicators"]["quote"][0].get("close") or []
    close = next((c for c in reversed(closes) if c is not None), None)
    return float(close) if close is not None else None


def _fetch_vol_spots():
    """抓取全部波动率/指数实时价:优先 CBOE 官方 delayed quotes,失败回退 Yahoo。

    返回 (vol_row: dict, sources: dict[col, str], latest_quote_ts: str)。
    """
    vol_row = {}
    sources = {}
    latest_ts = ""
    for col, cboe_sym, yahoo_sym in SPOT_FEEDS:
        val = None
        src = None
        try:
            val, qts = cboe.fetch_index_quote(cboe_sym)
            if val is not None:
                src = "cboe"
                if qts and qts > latest_ts:
                    latest_ts = qts
        except Exception as e:  # noqa: BLE001
            print(f"  [watch] CBOE {cboe_sym} 失败,回退 Yahoo {yahoo_sym}: {e}")
        if val is None:
            try:
                val = _yahoo_spot(yahoo_sym)
                if val is not None:
                    src = "yahoo"
            except Exception as e:  # noqa: BLE001
                print(f"  [watch] Yahoo {yahoo_sym} 也失败: {e}")
        if val is not None:
            vol_row[col] = val
            sources[col] = src
    return vol_row, sources, latest_ts


def _trade_day(ts_str):
    """CBOE 快照时间戳(UTC)→ 美东交易日,解析失败返回 None。"""
    return trade_day_from_quote_ts(ts_str)


def _next_opex(day):
    """下一个美股月度 OPEX(当月第三个周五;已过则顺延下月)。"""
    def third_friday(y, m):
        d = datetime.date(y, m, 1)
        return d + datetime.timedelta(days=(4 - d.weekday()) % 7 + 14)
    tf = third_friday(day.year, day.month)
    if tf <= day:
        m = day.month + 1
        tf = third_friday(day.year + (m > 12), (m - 1) % 12 + 1)
    return tf


# ---------------------------------------------------------------- 告警状态
def _state_path():
    config.STATE.mkdir(parents=True, exist_ok=True)
    p = config.STATE / "alert_state.json"
    if not p.exists():
        legacy = config.DATA / "alert_state.json"   # 旧位置,迁移一次
        if legacy.exists():
            p.write_text(legacy.read_text(encoding="utf-8"), encoding="utf-8")
    return p


def _load_state():
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"signals": {}, "strong_on": False}


def _save_state(state):
    _state_path().write_text(
        json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def _append_alerts(rows):
    if not rows:
        return
    config.STATE.mkdir(parents=True, exist_ok=True)
    p = config.STATE / "alerts.csv"
    new_file = not p.exists()
    with open(p, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["ts", "trade_day", "signal", "kind", "detail"])
        w.writerows(rows)


# ---------------------------------------------------------------- 历史参照与邮件渲染
def _prev_score_row(day_iso):
    """取严格早于 day_iso 的最近一条收盘评分行,用于对比日变动(Δ)。"""
    rows = [r for r in store.read("scores") if r.get("date") and r["date"] < day_iso]
    return rows[-1] if rows else None


def _lookup_basket(day_iso):
    """返回 (same_day_basket, latest_prev_basket)。

    同交易日已落盘的 __BASKET__(例如 EOD 刚跑完 collect)可直接参与评估;
    非同日绝不混入计算,仅作为邮件里的最近收盘参考附注。
    """
    same_day = None
    prev = None
    for r in store.read("chain_metrics"):
        if r.get("symbol") != "__BASKET__":
            continue
        d = r.get("date") or ""
        if d == day_iso:
            same_day = r
        elif d < day_iso and (prev is None or d > prev.get("date", "")):
            prev = r
    return same_day, prev


def _indicator_sub(key, s):
    """比值/聚合指标的原始值复核明细(缺项不伪造)。"""
    if key == "vixeqVix" and (s.get("vixeq") is not None or s.get("vix") is not None):
        return f"VIXEQ {_fmt(s.get('vixeq'))} / VIX {_fmt(s.get('vix'))}"
    if key == "vixvxv" and (s.get("vix") is not None or s.get("vix3m") is not None):
        return f"VIX {_fmt(s.get('vix'))} / VIX3M {_fmt(s.get('vix3m'))}"
    if key == "vix9dvix" and (s.get("vix9d") is not None or s.get("vix") is not None):
        return f"VIX9D {_fmt(s.get('vix9d'))} / VIX {_fmt(s.get('vix'))}"
    if key == "spxGex" and s.get("callGex") is not None and s.get("putGex") is not None:
        return f"C {s['callGex']:.2f} - P {s['putGex']:.2f}"
    if key == "netDelta" and s.get("deltaCallB") is not None and s.get("deltaPutB") is not None:
        return f"C ${s['deltaCallB']:.1f}B vs P ${s['deltaPutB']:.1f}B"
    return ""


def _fmt_indicator_val(key, val):
    if val is None:
        return "--"
    if key in ("vixeqVix", "vixvxv", "vix9dvix", "pc_eq", "pc_total", "pc_idx"):
        return f"{val:.4f}"
    if key in ("spxGex", "dealerGamma"):
        return f"{val:+.2f}B"
    if key == "netDelta":
        return f"{val:+.1f}"
    return f"{val:.2f}"


def _build_mail_subject(ctx):
    day_short = ctx["day_iso"][5:]  # MM-DD
    stage_cn = {1: "阶段一", 2: "阶段二", 3: "阶段三", 4: "阶段四"}.get(
        ctx["snap"]["regime"]["stage"], f"阶段{ctx['snap']['regime']['stage']}")
    if ctx["snap"]["regime"].get("macroDefense"):
        stage_cn += "升级"
    stress_s = f"压力{ctx['snap']['stress']}" if ctx["snap"].get("stress") is not None else "压力--"
    hits_s = f"修复{ctx['reset_hits']}/4"
    alerts = ctx["alert_rows"]
    if alerts:
        tags = []
        kind_icon = {"new": "🟢", "persist": "🔔", "off": "⚪"}
        for _, _, sig, kind, _ in alerts:
            short = RESET_SHORT_NAMES.get(sig, sig)
            if sig == "COMPOSITE_修复确认":
                tags.append("✅修复确认" if kind == "new" else "⚪修复失效")
            else:
                tags.append(f"{kind_icon.get(kind, '')}{short}")
        event_s = "/".join(tags[:4])
        prefix = "[期权盯盘"
    else:
        event_s = f"VIX {_fmt(ctx['snap'].get('vix'))} · GEX {_fmt(ctx['snap'].get('spxGex'), '+.2f')}B"
        prefix = "[期权盯盘·测试" if ctx["force_notify"] else "[期权盯盘"
    return f"{prefix} {day_short}] {stage_cn} · {stress_s} · {hits_s} · {event_s}"[:110]


def _build_plain_mail(ctx):
    """信息完整的纯文本版邮件(也用于无 HTML 客户端与 webhook 推送)。"""
    s = ctx["snap"]
    prev = ctx["prev_row"] or {}
    prev_day = prev.get("date") or ""
    spx_m = ctx["spx_m"] or {}
    reg = s["regime"]

    def _d(key, prev_key=None, spec="+.2f", pct=False):
        v = s.get(key)
        pv = _fnum(prev.get(prev_key or key))
        ds = _fmt_delta(v, pv, spec=spec, pct=pct)
        return f" ({ds} vs {prev_day[5:]})" if ds and prev_day else ""

    lines = [
        f"========== 美股期权微观结构盯盘 · 交易日 {ctx['day_iso']} ==========",
        f"运行时间: 美东 {ctx['et_str']} | 北京 {ctx['cst_str']} | UTC {ctx['utc_str']}",
        f"判定阶段: {reg['title']}  |  综合压力指数: {s['stress'] if s.get('stress') is not None else '--'}/100{_d('stress', spec='+.0f')}",
        f"修复确认: {ctx['reset_hits']}/4{ctx['unobs_note']}  |  风险面: {ctx['risk_hits']}/4  |  距下次月度 OPEX {ctx['opex_iso']} 还有 {ctx['days_to_opex']} 天",
    ]
    if reg.get("macroDefense"):
        lines.append("⚠️ 已触发【宏观全面防御升级警报】")

    lines.append("")
    if ctx["alert_rows"]:
        lines.append("【一、本次触发告警】")
        for r in ctx["alert_rows"]:
            lines.append(f"  - {r[4]}")
    else:
        lines.append("【一、告警状态】")
        lines.append("  - 本次巡检无信号状态翻转(此为完整状态板)")

    gex_det = f" (C {s['callGex']:.2f} - P {s['putGex']:.2f})" if (
        s.get("callGex") is not None and s.get("putGex") is not None) else ""
    nd_det = f" (C ${s['deltaCallB']:.1f}B vs P ${s['deltaPutB']:.1f}B)" if (
        s.get("deltaCallB") is not None and s.get("deltaPutB") is not None) else ""

    lines += [
        "",
        f"【二、核心指标与原始值(对照上日收盘 {prev_day or '--'})】",
        f"  SPX        : {_fmt(s.get('spx'))}{_d('spx', spec='+.2f', pct=True)}   |   NVDA : {_fmt(s.get('nvda'))}{_d('nvda', spec='+.2f', pct=True)}",
        f"  VIX 30D    : {_fmt(s.get('vix'))}{_d('vix')}   |   VVIX : {_fmt(s.get('vvix'))}{_d('vvix')}",
        f"  VIX / VXV  : {_fmt(s.get('vixvxv'), '.4f')} (VIX {_fmt(s.get('vix'))} / VIX3M {_fmt(s.get('vix3m'))}){_d('vixvxv', spec='+.4f')}",
        f"  VIX9D / VIX: {_fmt(s.get('vix9dvix'), '.4f')} (VIX9D {_fmt(s.get('vix9d'))} / VIX {_fmt(s.get('vix'))}){_d('vix9dvix', spec='+.4f')}",
        f"  VIXEQ / VIX: {_fmt(s.get('vixeqVix'), '.4f')} (VIXEQ {_fmt(s.get('vixeq'))} / VIX {_fmt(s.get('vix'))}){_d('vixeqVix', spec='+.4f')}",
        f"  DSPX / SKEW: DSPX {_fmt(s.get('dspx'))}{_d('dspx')}   |   SKEW : {_fmt(s.get('skew'))}{_d('skew')}",
        f"  SPX GEX    : {_fmt(s.get('spxGex'), '+.2f')}B{gex_det}{_d('spxGex', spec='+.2f')}",
        f"  Net Delta  : {_fmt(s.get('netDelta'), '+.1f')}{nd_det}{_d('netDelta', spec='+.1f')}",
    ]
    if spx_m:
        lines.append(
            f"  SPX 链流量 : 合约 {spx_m.get('n_contracts', '--')} | "
            f"Vol C {_fmt_int_compact(spx_m.get('call_vol'))} / P {_fmt_int_compact(spx_m.get('put_vol'))} "
            f"(P/C {_fmt(spx_m.get('pc_vol'), '.4f')}) | "
            f"OI C {_fmt_int_compact(spx_m.get('call_oi'))} / P {_fmt_int_compact(spx_m.get('put_oi'))} "
            f"(P/C {_fmt(spx_m.get('pc_oi'), '.4f')})"
        )
    if s.get("pc_eq") is not None:
        lines.append(
            f"  个股篮子P/C: 个股 {_fmt(s.get('pc_eq'), '.4f')} | 综合 {_fmt(s.get('pc_total'), '.4f')} ({ctx['basket_note']})"
        )
    elif ctx["prev_basket"]:
        pb = ctx["prev_basket"]
        lines.append(
            f"  个股篮子P/C: 本次未拉取(参考最近收盘 {pb.get('date')}: 个股 {_fmt(_fnum(pb.get('pc_vol')), '.4f')}, 样本 {pb.get('n_symbols')}/10)"
        )

    lines += ["", f"【三、止跌与重置确认项({ctx['reset_hits']}/4)】"]
    for name, it in zip(RESET_SIGNAL_NAMES, s["checklists"]["reset"]):
        icon = "✅" if it["triggered"] else ("? " if not it["available"] else "· ")
        lines.append(f"  [{icon}] {name:<14} | {it['detail']}  ({it['text']})")

    lines += ["", f"【四、风险升级确认项({ctx['risk_hits']}/4)】"]
    for it in s["checklists"]["risk"]:
        icon = "🔴" if it["triggered"] else ("? " if not it["available"] else "· ")
        lines.append(f"  [{icon}] {it['text']} | {it['detail']}")

    dot_map = {"red": "🔴", "amber": "🟡", "green": "🟢", "na": "⚪"}
    lines += ["", "【五、五大维度 14 指标状态灯】"]
    for gtitle, items in stress.INDICATOR_GROUPS:
        lines.append(f"  {gtitle}")
        for key, label, thresh, _note in items:
            st = stress.eval_indicator(key, s)
            val_s = _fmt_indicator_val(key, s.get(key))
            sub = _indicator_sub(key, s)
            sub_s = f" [{sub}]" if sub else ""
            lines.append(f"    {dot_map[st]} {label:<20} {val_s:<9}{sub_s}  | 阈值: {thresh}")

    lines += [
        "",
        "【六、数据源与回测参考】",
        f"  数据来源: {ctx['chain_note']} | 实时指数 {ctx['src_note']}",
        "  历史基率(10年日线): 阶段三恐慌触发后 21 日均值 +4.3%(基线 +1.1%), 胜率 83%, 已实现波动约为基线 2 倍(右侧分批,忌杠杆抄底); SKEW>=160 且 VIX<25 为负向拥挤信号。",
        "  口径声明: GEX 为 naive 口径($B/1%), Net Delta 为重标定代理(±100), 缺测项不填估算值。仅用于研究复盘,不构成投资建议。",
    ]
    return "\n".join(lines)


def _build_html_mail(ctx):
    """内联 CSS 的完整 HTML 仪表盘邮件(零外链,兼容 QQ/Gmail/Apple Mail/移动端)。"""
    e = html_mod.escape
    s = ctx["snap"]
    prev = ctx["prev_row"] or {}
    prev_day = prev.get("date") or ""
    spx_m = ctx["spx_m"] or {}
    reg = s["regime"]

    stage_palette = {
        "red": ("#FEF2F2", "#FECACA", "#B91C1C", "#DC2626"),
        "amber": ("#FFFBEB", "#FDE68A", "#92400E", "#D97706"),
        "green": ("#ECFDF5", "#A7F3D0", "#065F46", "#059669"),
        "blue": ("#EFF6FF", "#BFDBFE", "#1E40AF", "#2563EB"),
    }[reg["color"]]
    stress_v = s.get("stress")
    stress_color = ("#DC2626" if stress_v is not None and stress_v >= 70
                    else "#D97706" if stress_v is not None and stress_v >= 40
                    else "#059669")

    def _delta_html(key, prev_key=None, spec="+.2f", pct=False, invert=False):
        v = s.get(key)
        pv = _fnum(prev.get(prev_key or key))
        ds = _fmt_delta(v, pv, spec=spec, pct=pct)
        if not ds:
            return ""
        diff = v - pv
        if abs(diff) < 1e-9:
            col = "#64748B"
        else:
            # invert=True 表示上升更危险(如 VIX/压力指数)
            bad = diff > 0 if invert else diff < 0
            col = "#DC2626" if bad else "#059669"
        return f'<span style="color:{col};font-size:11px;font-weight:600;margin-left:6px;">{e(ds)}</span>'

    # 告警区块
    if ctx["alert_rows"]:
        alert_items_html = []
        for _, _, sig, kind, detail in ctx["alert_rows"]:
            if sig == "COMPOSITE_修复确认" and kind == "new":
                bg, bd, fg = "#ECFDF5", "#34D399", "#065F46"
            elif kind == "new":
                bg, bd, fg = "#F0FDF4", "#86EFAC", "#166534"
            elif kind == "off":
                bg, bd, fg = "#FFF7ED", "#FDBA74", "#9A3412"
            else:
                bg, bd, fg = "#EFF6FF", "#93C5FD", "#1E40AF"
            alert_items_html.append(
                f'<div style="background:{bg};border-left:4px solid {bd};color:{fg};'
                f'padding:8px 12px;margin:6px 0;border-radius:4px;font-size:13px;font-weight:600;">'
                f'{e(detail)}</div>'
            )
        alerts_block = "".join(alert_items_html)
    else:
        alerts_block = (
            '<div style="background:#F8FAFC;border-left:4px solid #94A3B8;color:#475569;'
            'padding:8px 12px;border-radius:4px;font-size:13px;">'
            '本次巡检无信号状态翻转（通路测试 / 完整状态板）</div>'
        )

    macro_banner = ""
    if reg.get("macroDefense"):
        macro_banner = (
            '<div style="background:#FEF2F2;border:1px solid #FCA5A5;color:#991B1B;'
            'padding:10px 14px;border-radius:6px;margin-bottom:14px;font-size:13px;font-weight:700;">'
            '⚠️ 已触发：宏观全面防御升级警报（指数 P/C ≥1.25 + 个股 P/C ≥0.80，或深度负 Gamma 极值）</div>'
        )

    # 核心指标速览表
    gex_sub = (f"Call +{s['callGex']:.2f}B − Put {s['putGex']:.2f}B"
               if s.get("callGex") is not None and s.get("putGex") is not None else "SPX 期权链 naive 口径")
    nd_sub = (f"Call ${s['deltaCallB']:.1f}B vs Put ${s['deltaPutB']:.1f}B"
              if s.get("deltaCallB") is not None and s.get("deltaPutB") is not None else "重标定代理 ±100")

    vix_vvix_deltas = [x for x in (
        _delta_html("vix", invert=True),
        _delta_html("vvix", invert=True),
    ) if x]
    core_rows = [
        ("SPX 指数", _fmt(s.get("spx")), _delta_html("spx", spec="+.2f", pct=True, invert=False),
         f"NVDA {_fmt(s.get('nvda'))}{_delta_html('nvda', spec='+.2f', pct=True, invert=False)}"),
        ("VIX 30D / VVIX", f"{_fmt(s.get('vix'))} / {_fmt(s.get('vvix'))}",
         " / ".join(vix_vvix_deltas),
         f"DSPX {_fmt(s.get('dspx'))} · SKEW {_fmt(s.get('skew'))}"),
        ("VIX / VXV(=VIX3M)", _fmt(s.get("vixvxv"), ".4f"), _delta_html("vixvxv", spec="+.4f", invert=True),
         f"原始值：VIX {_fmt(s.get('vix'))} / VIX3M {_fmt(s.get('vix3m'))}（红线 >1.00）"),
        ("VIX9D / VIX", _fmt(s.get("vix9dvix"), ".4f"), _delta_html("vix9dvix", spec="+.4f", invert=True),
         f"原始值：VIX9D {_fmt(s.get('vix9d'))} / VIX {_fmt(s.get('vix'))}（红线 >1.00）"),
        ("VIXEQ / VIX", _fmt(s.get("vixeqVix"), ".4f"), _delta_html("vixeqVix", spec="+.4f", invert=False),
         f"原始值：VIXEQ {_fmt(s.get('vixeq'))} / VIX {_fmt(s.get('vix'))}（R4 ≥1.70 且 VIX<25）"),
        ("SPX GEX (naive $B/1%)", f"{_fmt(s.get('spxGex'), '+.2f')}B",
         _delta_html("spxGex", spec="+.2f", invert=False), gex_sub),
        ("Net Delta 代理 (±100)", _fmt(s.get("netDelta"), "+.1f"),
         _delta_html("netDelta", spec="+.1f", invert=False), nd_sub),
    ]
    if spx_m:
        core_rows.append((
            "SPX 链成交与持仓",
            f"P/C(vol) {_fmt(spx_m.get('pc_vol'), '.4f')}",
            f'<span style="color:#64748B;font-size:11px;margin-left:6px;">P/C(OI) {_fmt(spx_m.get("pc_oi"), ".4f")}</span>',
            f"有效合约 {spx_m.get('n_contracts', '--')} · Vol C {_fmt_int_compact(spx_m.get('call_vol'))}/P {_fmt_int_compact(spx_m.get('put_vol'))} · "
            f"OI C {_fmt_int_compact(spx_m.get('call_oi'))}/P {_fmt_int_compact(spx_m.get('put_oi'))}",
        ))
    if s.get("pc_eq") is not None:
        core_rows.append((
            "个股 / 综合 P/C",
            f"{_fmt(s.get('pc_eq'), '.4f')} / {_fmt(s.get('pc_total'), '.4f')}",
            "",
            f"{e(ctx['basket_note'])}（红线：个股 ≥0.80 / 综合 ≥1.25）",
        ))
    elif ctx["prev_basket"]:
        pb = ctx["prev_basket"]
        core_rows.append((
            "个股 / 综合 P/C",
            "-- / --",
            "",
            f"盘中未拉篮子 · 参考最近收盘 {e(str(pb.get('date') or ''))}：个股 {_fmt(_fnum(pb.get('pc_vol')), '.4f')}（{e(str(pb.get('n_symbols') or '--'))}/10 标的）",
        ))

    core_trs = []
    for label, val_s, delta_s, sub_s in core_rows:
        core_trs.append(
            f'<tr>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #E2E8F0;font-size:12px;font-weight:600;color:#334155;white-space:nowrap;">{e(label)}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #E2E8F0;font-size:13px;font-weight:700;color:#0F172A;white-space:nowrap;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;">{e(val_s)}{delta_s}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #E2E8F0;font-size:12px;color:#475569;">{sub_s}</td>'
            f'</tr>'
        )

    # 双向 Checklist HTML
    def _checklist_rows(items, names=None, is_risk=False):
        trs = []
        for idx, it in enumerate(items):
            if not it["available"]:
                badge = '<span style="background:#F1F5F9;color:#64748B;padding:2px 6px;border-radius:4px;font-size:11px;font-weight:600;">? 缺测</span>'
            elif it["triggered"]:
                if is_risk:
                    badge = '<span style="background:#FEE2E2;color:#B91C1C;padding:2px 6px;border-radius:4px;font-size:11px;font-weight:700;">🔴 触发</span>'
                else:
                    badge = '<span style="background:#DCFCE7;color:#166534;padding:2px 6px;border-radius:4px;font-size:11px;font-weight:700;">✅ 满足</span>'
            else:
                badge = '<span style="background:#F8FAFC;color:#64748B;padding:2px 6px;border-radius:4px;font-size:11px;">· 未满足</span>'
            title = f"{names[idx]} · {it['text']}" if names else it["text"]
            trs.append(
                f'<tr>'
                f'<td style="padding:7px 8px;border-bottom:1px solid #F1F5F9;white-space:nowrap;vertical-align:top;">{badge}</td>'
                f'<td style="padding:7px 8px;border-bottom:1px solid #F1F5F9;font-size:12px;color:#1E293B;">'
                f'<div style="font-weight:600;">{e(title)}</div>'
                f'<div style="color:#475569;font-size:11px;margin-top:2px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;">{e(it["detail"])}</div>'
                f'</td></tr>'
            )
        return "".join(trs)

    # 14 指标状态灯表
    dot_colors = {"red": "#DC2626", "amber": "#F59E0B", "green": "#10B981", "na": "#94A3B8"}
    ind_trs = []
    for gtitle, items in stress.INDICATOR_GROUPS:
        ind_trs.append(
            f'<tr><td colspan="4" style="background:#F8FAFC;padding:6px 10px;font-size:12px;'
            f'font-weight:700;color:#334155;border-top:1px solid #CBD5E1;border-bottom:1px solid #E2E8F0;">'
            f'{e(gtitle)}</td></tr>'
        )
        for key, label, thresh, note in items:
            st = stress.eval_indicator(key, s)
            val_s = _fmt_indicator_val(key, s.get(key))
            sub = _indicator_sub(key, s)
            hint = f"{thresh}" + (f" · {note}" if note else "")
            ind_trs.append(
                f'<tr>'
                f'<td style="padding:6px 10px;border-bottom:1px solid #F1F5F9;font-size:12px;color:#0F172A;white-space:nowrap;">'
                f'<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:{dot_colors[st]};margin-right:6px;"></span>'
                f'<strong>{e(label)}</strong></td>'
                f'<td style="padding:6px 10px;border-bottom:1px solid #F1F5F9;font-size:12px;font-weight:700;color:#0F172A;white-space:nowrap;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;">{e(val_s)}</td>'
                f'<td style="padding:6px 10px;border-bottom:1px solid #F1F5F9;font-size:11px;color:#475569;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;">{e(sub or "-")}</td>'
                f'<td style="padding:6px 10px;border-bottom:1px solid #F1F5F9;font-size:11px;color:#64748B;">{e(hint)}</td>'
                f'</tr>'
            )

    prev_caption = f"（Δ 对比上一完整收盘日 {e(prev_day)}）" if prev_day else ""
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8"/></head>
<body style="margin:0;padding:16px;background:#F1F5F9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;color:#0F172A;">
<div style="max-width:760px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:10px;overflow:hidden;">

  <div style="background:#0F172A;color:#F8FAFC;padding:16px 20px;">
    <div style="font-size:11px;letter-spacing:1px;text-transform:uppercase;color:#94A3B8;font-weight:600;">US OPTIONS MICROSTRUCTURE MONITOR</div>
    <div style="font-size:18px;font-weight:700;margin-top:4px;">美股期权微观结构盯盘 · 交易日 {e(ctx['day_iso'])}</div>
    <div style="font-size:12px;color:#CBD5E1;margin-top:6px;">
      美东 {e(ctx['et_str'])} · 北京 {e(ctx['cst_str'])} · UTC {e(ctx['utc_str'])}
    </div>
  </div>

  <div style="padding:16px 20px;">
    {macro_banner}

    <table role="presentation" style="width:100%;border-collapse:separate;border-spacing:8px 0;margin:0 -8px 14px -8px;">
      <tr>
        <td style="width:44%;background:{stage_palette[0]};border:1px solid {stage_palette[1]};border-radius:8px;padding:10px 12px;vertical-align:top;">
          <div style="font-size:11px;color:#64748B;">系统自动判定阶段</div>
          <div style="font-size:14px;font-weight:700;color:{stage_palette[2]};margin-top:4px;">{e(reg['title'])}</div>
        </td>
        <td style="width:24%;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:10px 12px;vertical-align:top;">
          <div style="font-size:11px;color:#64748B;">综合压力指数</div>
          <div style="margin-top:4px;">
            <span style="font-size:20px;font-weight:800;color:{stress_color};">{stress_v if stress_v is not None else '--'}</span>
            <span style="font-size:11px;color:#94A3B8;">/100</span>{_delta_html("stress", spec="+.0f", invert=True)}
          </div>
        </td>
        <td style="width:32%;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:10px 12px;vertical-align:top;">
          <div style="font-size:11px;color:#64748B;">信号汇总 · OPEX 倒计时</div>
          <div style="font-size:13px;font-weight:700;color:#0F172A;margin-top:4px;">修复 {ctx['reset_hits']}/4 · 风险 {ctx['risk_hits']}/4</div>
          <div style="font-size:11px;color:#475569;margin-top:2px;">下次 OPEX {e(ctx['opex_iso'])}（还剩 {ctx['days_to_opex']} 天）</div>
        </td>
      </tr>
    </table>

    <div style="margin-bottom:16px;">
      <div style="font-size:13px;font-weight:700;color:#0F172A;margin-bottom:6px;">一、本次告警事件</div>
      {alerts_block}
    </div>

    <div style="margin-bottom:18px;">
      <div style="font-size:13px;font-weight:700;color:#0F172A;margin-bottom:6px;">二、核心指标与原始复核明细{prev_caption}</div>
      <table style="width:100%;border-collapse:collapse;border:1px solid #E2E8F0;border-radius:6px;">
        <thead>
          <tr style="background:#F8FAFC;text-align:left;">
            <th style="padding:7px 10px;font-size:11px;color:#64748B;border-bottom:1px solid #CBD5E1;">指标</th>
            <th style="padding:7px 10px;font-size:11px;color:#64748B;border-bottom:1px solid #CBD5E1;">当前读数 &amp; 较上日 Δ</th>
            <th style="padding:7px 10px;font-size:11px;color:#64748B;border-bottom:1px solid #CBD5E1;">原始分子分母 / 拆解明细</th>
          </tr>
        </thead>
        <tbody>{"".join(core_trs)}</tbody>
      </table>
    </div>

    <div style="margin-bottom:16px;">
      <div style="font-size:13px;font-weight:700;color:#065F46;margin-bottom:6px;">三、止跌与重置确认项（{ctx['reset_hits']}/4{e(ctx['unobs_note'])}）</div>
      <table style="width:100%;border-collapse:collapse;border:1px solid #A7F3D0;background:#F0FDF4;">
        <tbody>{_checklist_rows(s['checklists']['reset'], RESET_SIGNAL_NAMES, is_risk=False)}</tbody>
      </table>
    </div>

    <div style="margin-bottom:18px;">
      <div style="font-size:13px;font-weight:700;color:#991B1B;margin-bottom:6px;">四、风险升级确认项（{ctx['risk_hits']}/4）</div>
      <table style="width:100%;border-collapse:collapse;border:1px solid #FECACA;background:#FEF2F2;">
        <tbody>{_checklist_rows(s['checklists']['risk'], is_risk=True)}</tbody>
      </table>
    </div>

    <div style="margin-bottom:16px;">
      <div style="font-size:13px;font-weight:700;color:#0F172A;margin-bottom:6px;">五、五大维度 14 指标状态灯</div>
      <table style="width:100%;border-collapse:collapse;border:1px solid #E2E8F0;">
        <thead>
          <tr style="background:#F1F5F9;text-align:left;">
            <th style="padding:6px 10px;font-size:11px;color:#64748B;">指标</th>
            <th style="padding:6px 10px;font-size:11px;color:#64748B;">读数</th>
            <th style="padding:6px 10px;font-size:11px;color:#64748B;">原始值/拆解</th>
            <th style="padding:6px 10px;font-size:11px;color:#64748B;">阈值与口径</th>
          </tr>
        </thead>
        <tbody>{"".join(ind_trs)}</tbody>
      </table>
    </div>

    <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:6px;padding:10px 12px;font-size:11px;color:#475569;line-height:1.6;">
      <div><strong>数据源：</strong>{e(ctx['chain_note'])} ｜ 实时指数：{e(ctx['src_note'])}</div>
      <div><strong>10年回测基率参考：</strong>阶段三恐慌出清触发后 21 交易日均值 +4.3%（基线 +1.1%）、胜率 83%，但同期已实现波动约为基线 2 倍（适合右侧分批，忌杠杆抄底）；SKEW ≥160 且 VIX &lt;25 为负向拥挤信号。</div>
      <div><strong>口径与免责：</strong>GEX 为 naive 口径（Call 正 / Put 负，$B/1% move）；Net Delta 为重标定代理（±100）；缺测数据不填估算值。本邮件仅用于量化研究复盘，不构成任何投资建议。</div>
    </div>
  </div>
</div>
</body>
</html>"""


# ---------------------------------------------------------------- 推送
def _send_mail(subject, body, html_body=None):
    """SMTP 发信(零依赖 smtplib;提供 html_body 时发 multipart/alternative 双版本)。

    环境变量:USOPTMON_SMTP_HOST / USOPTMON_SMTP_PORT(465=SSL,587=STARTTLS)
    / USOPTMON_SMTP_USER / USOPTMON_SMTP_PASS(授权码,非登录密码)
    / USOPTMON_MAIL_TO(逗号分隔多收件人)。
    """
    import os
    import smtplib
    from email.header import Header
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    host = os.environ.get("USOPTMON_SMTP_HOST")
    user = os.environ.get("USOPTMON_SMTP_USER")
    pwd = os.environ.get("USOPTMON_SMTP_PASS")
    to = [x.strip() for x in (os.environ.get("USOPTMON_MAIL_TO") or "").split(",")
          if x.strip()]
    if not (host and user and pwd and to):
        print("  [watch] 邮件未发送:需配置 USOPTMON_SMTP_HOST/USER/PASS/MAIL_TO"
              "(QQ/163 用授权码,Gmail 用应用专用密码)")
        return
    port = int(os.environ.get("USOPTMON_SMTP_PORT") or "465")
    if html_body:
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    else:
        msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = user
    msg["To"] = ",".join(to)
    try:
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            s = smtplib.SMTP(host, port, timeout=15)
            s.starttls()
        with s:
            s.login(user, pwd)
            s.sendmail(user, to, msg.as_string())
        print(f"  [watch] 邮件已发送 -> {', '.join(to)}")
    except Exception as e:  # noqa: BLE001 - 推送失败不阻塞巡检
        print(f"  [watch] 邮件发送失败: {e}")


def _notify(message, channel, url, subject=None, html_body=None):
    if not channel:
        return
    if channel == "mail":
        if not subject:
            lines = [ln for ln in message.splitlines() if ln.strip()]
            detail = lines[1] if len(lines) > 1 else "状态更新"
            subject = f"[期权修复盯盘] {detail}"[:78]
        _send_mail(subject, message, html_body=html_body)
        return
    if not url:
        return
    try:
        if channel == "feishu":
            requests.post(url, timeout=10, json={
                "msg_type": "text", "content": {"text": message}})
        elif channel == "bark":
            if not url.startswith("http"):
                url = f"https://api.day.app/{url}"
            requests.get(f"{url}/{requests.utils.quote(message)}", timeout=10)
        else:  # generic
            requests.post(url, timeout=10, json={"text": message})
    except Exception as e:  # noqa: BLE001 - 推送失败不阻塞巡检
        print(f"  [watch] 推送失败({channel}): {e}")


# ---------------------------------------------------------------- 主巡检
def watch_once(use_chain=True, use_basket=False, notify_channel=None, notify_url=None,
               force_notify=False, preview_mail=None):
    now = datetime.datetime.now()
    utc_now = datetime.datetime.now(UTC)
    et_now = utc_now.astimezone(ET)
    cst_now = utc_now.astimezone(CST)

    # 1) 实时波动率与标的指数(CBOE 官方优先,Yahoo 兜底)
    vol_row, sources, vol_quote_ts = _fetch_vol_spots()
    src_counts = {}
    for src in sources.values():
        src_counts[src] = src_counts.get(src, 0) + 1
    src_note = "/".join(f"{k}:{v}" for k, v in sorted(src_counts.items())) or "无"

    # 2) SPX 期权链(默认开启;仅做实时评估,不覆盖收盘 chain_metrics.csv)
    spx_m = basket_m = None
    chain_note = "未拉链(--no-chain)"
    chain_day = None
    if use_chain:
        try:
            payload = fetch_chain("SPX")
            rows, csnap = parse_chain(payload)
            spx_m = chain_metrics(rows, csnap["spot"])
            qts = csnap.get("quote_ts") or ""
            chain_day = _trade_day(qts)
            spx_m["symbol"] = "SPX"
            spx_m["date"] = chain_day or et_now.date().isoformat()
            spx_m["quote_ts"] = qts
            if vol_row.get("spx") is None and csnap.get("spot"):
                vol_row["spx"] = csnap["spot"]
            ts_part = f" · {qts} UTC" if qts else ""
            chain_note = f"CBOE SPX链 {len(rows)}合约{ts_part}"
        except Exception as e:  # noqa: BLE001
            chain_note = f"SPX链拉取失败({e})"
            print(f"  [watch] SPX 链失败: {e}")

    # 交易日判定(优先链美东日 → 指数报价日 → 美东工作日)
    if chain_day:
        day_iso = chain_day
    elif vol_quote_ts and _trade_day(vol_quote_ts):
        day_iso = _trade_day(vol_quote_ts)
    elif et_now.weekday() < 5:
        day_iso = et_now.date().isoformat()
    else:
        spx_days = [r["date"] for r in store.read("vol_indexes") if r.get("spx")]
        day_iso = max(spx_days) if spx_days else et_now.date().isoformat()

    # 2b) 个股篮子:显式 --basket 实时拉取;否则若当日收盘已入库(如 EOD 后紧接 watch)直接复用
    basket_note = "未拉篮子"
    prev_basket = None
    if use_basket:
        from . import yahoo_options
        basket_m = yahoo_options.collect_basket(day=datetime.date.fromisoformat(day_iso))
        if basket_m:
            basket_note = f"实时篮子 {basket_m.get('n_symbols', '--')}/10"
    else:
        same_day_basket, prev_basket = _lookup_basket(day_iso)
        if same_day_basket:
            basket_m = same_day_basket
            basket_note = f"当日收盘篮子 {basket_m.get('n_symbols', '--')}/10"

    # 3) 快照与信号
    snap = stress.build_snapshot(vol_row, spx_m, basket_m)
    reset = snap["checklists"]["reset"]
    risk_hits = sum(1 for it in snap["checklists"]["risk"] if it["triggered"])
    reset_hits = sum(1 for it in reset if it["available"] and it["triggered"])
    signals = {name: (bool(it["triggered"]) if it["available"] else None)
               for name, it in zip(RESET_SIGNAL_NAMES, reset)}

    # 4) 边缘触发判定(缺失/未观测项保留原状态,绝不误报回落)
    state = _load_state()
    state.setdefault("signals", {})
    alert_rows = []
    unobserved = []
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    for name, it in zip(RESET_SIGNAL_NAMES, reset):
        if not it["available"]:
            unobserved.append(name)
            continue
        on = bool(it["triggered"])
        prev = state["signals"].get(name)
        prev_on = bool(prev and prev.get("on"))
        if on and not prev_on:
            kind, mark = "new", "🟢 新触发"
        elif on and prev_on and (prev.get("last_day") != day_iso):
            kind, mark = "persist", "🔔 持续成立(每日提醒一次)"
        elif (not on) and prev_on:
            kind, mark = "off", "⚪ 回落"
        else:
            continue
        alert_rows.append([ts, day_iso, name, kind, f"{mark} {name} | {it['detail']}"])
        state["signals"][name] = {"on": on, "last_day": day_iso}

    # 复合强告警:已观测项 >=3 则新触发;仅当"观测项 + 未观测项沿用原状态"仍 <3 时才判失效
    effective_hits = sum(
        1 for name, it in zip(RESET_SIGNAL_NAMES, reset)
        if (it["triggered"] if it["available"] else bool((state["signals"].get(name) or {}).get("on")))
    )
    prev_strong = bool(state.get("strong_on"))
    if reset_hits >= 3 and not prev_strong:
        alert_rows.append([
            ts, day_iso, "COMPOSITE_修复确认", "new",
            f"✅ 修复确认 {reset_hits}/4 — 历史基率:触发后 21 日均值 +4.3%、胜率 83%(见 README 回测)",
        ])
        state["strong_on"] = True
    elif effective_hits < 3 and prev_strong:
        alert_rows.append([
            ts, day_iso, "COMPOSITE_修复确认", "off",
            f"修复确认失效({effective_hits}/4 < 3/4)",
        ])
        state["strong_on"] = False
    _save_state(state)
    _append_alerts(alert_rows)

    # 5) 组装完整上下文(控制台摘要 + 纯文本/HTML 完整邮件)
    opex = _next_opex(et_now.date())
    days_to_opex = (opex - et_now.date()).days
    unobs_note = f"(缺测:{','.join(unobserved)})" if unobserved else ""
    ctx = {
        "day_iso": day_iso,
        "et_str": et_now.strftime("%Y-%m-%d %H:%M"),
        "cst_str": cst_now.strftime("%Y-%m-%d %H:%M"),
        "utc_str": utc_now.strftime("%Y-%m-%d %H:%M"),
        "opex_iso": opex.isoformat(),
        "days_to_opex": days_to_opex,
        "chain_note": chain_note,
        "src_note": src_note,
        "basket_note": basket_note,
        "prev_basket": prev_basket,
        "prev_row": _prev_score_row(day_iso),
        "spx_m": spx_m,
        "snap": snap,
        "reset_hits": reset_hits,
        "risk_hits": risk_hits,
        "unobs_note": unobs_note,
        "alert_rows": alert_rows,
        "force_notify": force_notify,
    }
    subject = _build_mail_subject(ctx)
    plain_mail = _build_plain_mail(ctx)
    html_mail = _build_html_mail(ctx)

    if preview_mail:
        p = pathlib.Path(preview_mail)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(html_mail, encoding="utf-8")
        print(f"  [watch] 邮件预览已写入 -> {p}")

    # 控制台紧凑输出
    gex_line = f"GEX {_fmt(snap.get('spxGex'), '+.2f')}B"
    if snap.get("callGex") is not None and snap.get("putGex") is not None:
        gex_line += f" (C {snap['callGex']:.2f} - P {snap['putGex']:.2f})"
    nd_line = f"NetDelta {_fmt(snap.get('netDelta'), '+.1f')}"
    if snap.get("deltaCallB") is not None and snap.get("deltaPutB") is not None:
        nd_line += f" (C ${snap['deltaCallB']:.1f}B vs P ${snap['deltaPutB']:.1f}B)"

    print(f"\n=== [watch] {ts} (ET {ctx['et_str']} | 北京 {ctx['cst_str']}) ===")
    print(f"  交易日 {day_iso} | 阶段: {snap['regime']['title']} | 压力: {snap['stress'] if snap.get('stress') is not None else '--'}/100")
    print(f"  数据: {chain_note} | 指数源 {src_note} | 篮子 {basket_note}")
    print(f"  SPX {_fmt(snap.get('spx'))} | NVDA {_fmt(snap.get('nvda'))} | VIX {_fmt(snap.get('vix'))} | VVIX {_fmt(snap.get('vvix'))} | "
          f"VIX9D {_fmt(snap.get('vix9d'))} | VIX3M(VXV) {_fmt(snap.get('vix3m'))} | VIXEQ {_fmt(snap.get('vixeq'))}")
    print(f"  VIX/VXV {_fmt(snap.get('vixvxv'), '.4f')} ({_fmt(snap.get('vix'))}/{_fmt(snap.get('vix3m'))}) | "
          f"VIX9D/VIX {_fmt(snap.get('vix9dvix'), '.4f')} ({_fmt(snap.get('vix9d'))}/{_fmt(snap.get('vix'))}) | "
          f"VIXEQ/VIX {_fmt(snap.get('vixeqVix'), '.4f')} ({_fmt(snap.get('vixeq'))}/{_fmt(snap.get('vix'))})")
    print(f"  {gex_line} | {nd_line}")
    print(f"  修复确认 {reset_hits}/4{unobs_note} · 风险面 {risk_hits}/4 · 距下次月度 OPEX {opex.isoformat()} 还有 {days_to_opex} 天")
    for name, it in zip(RESET_SIGNAL_NAMES, reset):
        icon = "✅" if it["triggered"] else ("? " if not it["available"] else "· ")
        print(f"  [{icon}] {name:<14} {it['detail']}")
    if alert_rows:
        print(f"  >>> {len(alert_rows)} 条告警 -> state/alerts.csv")
    else:
        print("  (状态无翻转,无新告警)")

    # 6) 推送(邮件走 multipart 纯文本+HTML 双版本;webhook 走完整纯文本)
    if notify_channel and (alert_rows or force_notify):
        _notify(plain_mail, notify_channel, notify_url,
                subject=subject, html_body=html_mail)
    return {"reset_hits": reset_hits, "effective_hits": effective_hits,
            "risk_hits": risk_hits, "signals": signals,
            "unobserved": unobserved, "alerts": alert_rows,
            "snapshot": snap, "subject": subject,
            "plain_mail": plain_mail, "html_mail": html_mail}
