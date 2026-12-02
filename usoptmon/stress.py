"""核心逻辑:14 指标状态灯 / 综合压力指数 / regime 状态机 / 双向 checklist。

所有阈值与权重移植自付鹏仪表盘原版;NaN 容错:缺数据的分项跳过并重新归一。
"""

import math

from . import config


def _f(v):
    try:
        v = float(v)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ---------------------------------------------------------------- 14 指标元数据
# (key, 名称, 红线描述) —— status: red / amber / green / na
def eval_indicator(key, s):
    t = config.THRESHOLDS
    if key == "vixeqVix":
        v = _f(s.get("vixeqVix"))
        if v is None:
            return "na"
        return "red" if v < t["vixeq_red_low"] else ("amber" if v < t["vixeq_amber_low"] else "green")
    if key == "dspx":
        v, vix = _f(s.get("dspx")), _f(s.get("vix")) or 0
        if v is None:
            return "na"
        if v < t["dspx_red"] and vix > t["skew_red_vix_gate"]:
            return "red"
        return "amber" if v < t["dspx_amber"] else "green"
    if key == "nvda":
        v = _f(s.get("nvda"))
        if v is None:
            return "na"
        return "red" if v < t["nvda_red"] else ("amber" if v < t["nvda_amber"] else "green")
    if key == "vix":
        v = _f(s.get("vix"))
        if v is None:
            return "na"
        return "red" if v >= t["vix_red"] else ("amber" if v >= t["vix_amber"] else "green")
    if key == "vvix":
        v = _f(s.get("vvix"))
        if v is None:
            return "na"
        return "red" if v >= t["vvix_red"] else ("amber" if v >= t["vvix_amber"] else "green")
    if key in ("vixvxv", "vix9dvix"):
        v = _f(s.get(key))
        if v is None:
            return "na"
        return "red" if v > t["term_red"] else ("amber" if v >= t["term_amber"] else "green")
    if key == "skew":
        v, vix = _f(s.get("skew")), _f(s.get("vix")) or 0
        if v is None:
            return "na"
        if v >= t["skew_amber_high"]:
            return "amber"
        if vix >= t["skew_red_vix_gate"] and v < t["skew_red_below"]:
            return "red"
        return "green"
    if key == "pc_eq":
        v = _f(s.get("pc_eq"))
        if v is None:
            return "na"
        return "red" if v >= t["pc_eq_red"] else ("amber" if v >= t["pc_eq_amber"] else "green")
    if key == "pc_total":
        v = _f(s.get("pc_total"))
        if v is None:
            return "na"
        return "red" if v >= t["pc_total_red"] else ("amber" if v >= t["pc_total_amber"] else "green")
    if key == "pc_idx":
        v = _f(s.get("pc_idx"))
        if v is None:
            return "na"
        return "red" if v >= t["pc_idx_red"] else ("amber" if v >= t["pc_idx_amber"] else "green")
    if key == "spxGex":
        v = _f(s.get("spxGex"))
        if v is None:
            return "na"
        return "red" if v <= t["gex_red"] else ("amber" if v < 0 else "green")
    if key == "dealerGamma":
        # naive 口径下 dealerGamma 与 SPX GEX 同值,$B per 1% move。
        # 不可与 Squeezemetrics 的 -8.6B 底线混用(量纲不同),故用同尺度阈值。
        v = _f(s.get("dealerGamma"))
        if v is None:
            return "na"
        return "red" if v <= t["gex_red"] else ("amber" if v < 0 else "green")
    if key == "netDelta":
        v = _f(s.get("netDelta"))
        if v is None:
            return "na"
        return "red" if v <= t["netdelta_red"] else ("amber" if v < 0 else "green")
    return "na"


# 指标展示顺序与标签(五个维度)
INDICATOR_GROUPS = [
    ("一、离散与相关性", [("vixeqVix", "VIXEQ / VIX", "红线 <1.85(高位断崖回落)", "CBOE 官方日线"),
                     ("dspx", "DSPX 离散度指数", "<35 且 VIX>25 为红(相关性飙升)", ""),
                     ("nvda", "NVDA 风向标", "<148 红 / <160 警戒(上升通道考验)", "")]),
    ("二、波动率与流动性挤兑", [("vix", "VIX 30D", "红线 >28(触发 Vanna)", ""),
                          ("vvix", "VVIX", "红线 >=115(对冲工具挤兑)", "")]),
    ("三、期限结构与偏度", [("vixvxv", "VIX / VIX3M", ">1.00 红(Backwardation)", "VIX3M 即原版 VXV"),
                       ("vix9dvix", "VIX9D / VIX", ">1.00 红(超短端反超)", ""),
                       ("skew", "CBOE SKEW", "160~170 警戒;VIX>=25 且 <150 红", "")]),
    ("四、期权流量 P/C", [("pc_eq", "个股 P/C(篮子)", "红线 >0.80(2022 式去杠杆)", "proxy:10 龙头篮子"),
                      ("pc_total", "综合 P/C", "红线 >1.25(全市场扩散)", "proxy:篮子+SPX 混合口径"),
                      ("pc_idx", "指数 P/C(SPX 链)", "红线 >1.25(宏观全面防御)", "proxy:CBOE 官方口径已失效")]),
    ("五、做市商敞口", [("spxGex", "SPX GEX(naive $B/1%)", "<=-50 红(原版极值 -97~-104)", "proxy:naive 口径"),
                    ("dealerGamma", "Dealer Agg Gamma", "<=-50 红(同 naive 尺度;-8.6B 为他家口径)", "proxy:同 naive 口径"),
                    ("netDelta", "Net Delta Flow(代理)", "<=-40 红(重标定,原版 -60/150)", "proxy:看跌侧 delta 成交占比")]),
]

ALL_KEYS = [k for _, items in INDICATOR_GROUPS for k, _, _, _ in items]


# ---------------------------------------------------------------- 压力指数
def compute_stress(s):
    """原版权重;缺数据的分项按剩余权重归一化到 0-100。"""
    sc, rg = config.STRESS_SCALE, config.STRESS_RANGE
    total_w, acc = 0.0, 0.0

    def add(key):
        nonlocal total_w, acc
        v = _f(s.get(key))
        if v is None:
            return
        lo, hi = rg[key]
        if key in ("spxGex", "dealerGamma", "netDelta", "vixeqVix"):
            # 越负/越低越危险:区间已按危险方向正向化
            x = (hi - v) / (hi - lo)
        else:
            x = (v - lo) / (hi - lo)
        x = _clamp(x, 0.0, 1.0)
        w = sc[key]
        total_w += w
        acc += w * x

    add("vix"); add("vvix"); add("vixvxv"); add("vix9dvix")
    add("spxGex"); add("dealerGamma"); add("netDelta")
    add("vixeqVix")
    add("pc_eq"); add("pc_total"); add("pc_idx")
    if total_w == 0:
        return None
    return round(100.0 * acc / total_w)


# ---------------------------------------------------------------- regime 状态机
def detect_regime(s):
    """原版 if-then 状态机;返回 dict(stage, title, color, macroDefense)。缺数据按不满足处理。"""
    t, r = config.THRESHOLDS, config.REGIME
    g = {k: _f(s.get(k)) for k in
         ("vix", "vvix", "vixvxv", "spxGex", "dealerGamma", "netDelta",
          "skew", "vixeqVix", "pc_eq", "pc_idx")}

    pc_idx, pc_eq = g["pc_idx"], g["pc_eq"]
    macro = False
    if (pc_idx is not None and pc_eq is not None
            and pc_idx >= t["pc_idx_red"] and pc_eq >= t["pc_eq_red"]):
        macro = True
    # 深度负 Gamma 极值(naive 尺度;-8.6B 属他家口径,不可直接比较)
    if g["spxGex"] is not None and g["spxGex"] <= r["gex_extreme"]:
        macro = True

    dg, sg = g["dealerGamma"], g["spxGex"]
    cond_s3_vol = (g["vix"] is not None and g["vix"] >= r["s3_vix_gate"]
                   and (g["vixvxv"] is not None and g["vixvxv"] >= t["term_red"]
                        or g["vvix"] is not None and g["vvix"] >= t["vvix_red"]))
    cond_s3_gamma = sg is not None and sg <= t["gex_red"]
    if cond_s3_vol or cond_s3_gamma:
        title = ("阶段三升级:Vanna 踩踏与宏观全面防御" if macro
                 else "阶段三:负反馈翻转与 Vanna 踩踏加速期")
        return {"stage": 3, "title": title, "color": "red", "macroDefense": macro}

    if (dg is not None and sg is not None and g["vix"] is not None and g["skew"] is not None
            and dg >= r["s1_dealer_gamma"] and sg >= r["s1_gex"]
            and g["vix"] < r["s1_vix"] and g["skew"] < r["s1_skew"]):
        return {"stage": 1, "title": "阶段一:缩圈与离散稳态期",
                "color": "green", "macroDefense": False}

    # 阶段四(严格):全部条件正常化 —— 原版定义
    strict4 = (g["vixvxv"] is not None and g["vvix"] is not None and g["skew"] is not None
               and g["netDelta"] is not None and g["spxGex"] is not None and g["vixeqVix"] is not None
               and g["vixvxv"] < t["term_red"] and g["vvix"] < t["vvix_red"]
               and g["skew"] < r["s4_skew"] and g["netDelta"] >= 0
               and g["spxGex"] < r["s4_gex"] and g["vixeqVix"] < r["s4_vixeq"])
    if strict4:
        return {"stage": 4, "title": "阶段四:极端出清与反向 Vanna 修复期",
                "color": "blue", "macroDefense": False}

    # 阶段四(修复确认旁路):checklist 已 ≥3/4,但相关性等尚未完全正常化
    # (实测 VIXEQ/VIX 2.0113 卡在 2.0 边界时,原状态机落兜底"阶段二",
    #  与"修复确认"邮件自相矛盾)。止血可以先于正常化,故放行并标注缺口。
    ck = checklists(s)
    reset_hits = sum(1 for it in ck["reset"] if it["triggered"])
    if reset_hits >= 3:
        return {"stage": 4,
                "title": f"阶段四:反向 Vanna 修复确认期(修复 {reset_hits}/4)",
                "color": "blue", "macroDefense": False}

    return {"stage": 2, "title": "阶段二:拥挤见顶与先遣撤退期",
            "color": "amber", "macroDefense": False}


def _fmt_num(v, fmt=".2f", missing="--"):
    return format(v, fmt) if v is not None else missing


# ---------------------------------------------------------------- 双向 checklist
def checklists(s):
    t = config.THRESHOLDS
    spx_gex = _f(s.get("spxGex"))
    call_gex = _f(s.get("callGex"))
    put_gex = _f(s.get("putGex"))
    nd = _f(s.get("netDelta"))
    dc = _f(s.get("deltaCallB"))
    dp = _f(s.get("deltaPutB"))
    vix = _f(s.get("vix"))
    vix9d = _f(s.get("vix9d"))
    vix3m = _f(s.get("vix3m"))
    vixeq = _f(s.get("vixeq"))
    vvix = _f(s.get("vvix"))
    vixvxv = _f(s.get("vixvxv"))
    vix9dvix = _f(s.get("vix9dvix"))
    vixeq_vix = _f(s.get("vixeqVix"))
    pc_eq = _f(s.get("pc_eq"))
    pc_total = _f(s.get("pc_total"))
    pc_idx = _f(s.get("pc_idx"))

    gex_part = f"GEX {_fmt_num(spx_gex, '+.2f')}B"
    if call_gex is not None and put_gex is not None:
        gex_part += f" (C {call_gex:.2f} - P {put_gex:.2f})"
    nd_part = f"NetDelta {_fmt_num(nd, '+.1f')}"
    if dc is not None and dp is not None:
        nd_part += f" (C ${dc:.1f}B vs P ${dp:.1f}B)"

    r1_avail = spx_gex is not None and nd is not None
    r2_avail = vvix is not None
    r3_avail = vixvxv is not None and vix9dvix is not None
    r4_avail = vixeq_vix is not None and vix is not None

    risk = [
        ("个股 P/C >=0.80 且综合 P/C >=1.25",
         pc_eq is not None and pc_total is not None,
         pc_eq is not None and pc_total is not None
         and pc_eq >= t["pc_eq_red"] and pc_total >= t["pc_total_red"],
         f"个股 {_fmt_num(pc_eq, '.4f')} / 综合 {_fmt_num(pc_total, '.4f')}"),
        ("指数 P/C 放量站稳 1.25 上方(宏观全面防御)",
         pc_idx is not None,
         pc_idx is not None and pc_idx >= t["pc_idx_red"],
         f"指数 P/C {_fmt_num(pc_idx, '.4f')}"),
        ("SPX GEX 跌破 -100B/1%(深度负 Gamma 极值区)",
         spx_gex is not None,
         spx_gex is not None and spx_gex <= config.REGIME["gex_extreme"],
         gex_part),
        ("VIX>28 且 VIX/VXV>1.00 且 VVIX>=110(Vanna 螺旋强化)",
         vix is not None and vixvxv is not None and vvix is not None,
         vix is not None and vixvxv is not None and vvix is not None
         and vix > t["vix_red"] and vixvxv > t["term_red"] and vvix >= 110,
         f"VIX {_fmt_num(vix)} / VIX/VXV {_fmt_num(vixvxv, '.4f')} / VVIX {_fmt_num(vvix)}"),
    ]
    reset = [
        ("OPEX 重置:GEX 收窄至 -30B 以上且 Net Delta 回正",
         r1_avail,
         r1_avail and spx_gex > -30 and nd >= 0,
         f"{gex_part}; {nd_part}"),
        ("VVIX 回落至 110 下方(尾部挤兑降温)",
         r2_avail,
         r2_avail and vvix < 110,
         f"VVIX {_fmt_num(vvix)}"),
        ("VIX/VXV 与 VIX9D/VIX 双双 <1.00(解除 Vanna 倒挂)",
         r3_avail,
         r3_avail and vixvxv < t["term_red"] and vix9dvix < t["term_red"],
         f"VIX/VXV {_fmt_num(vixvxv, '.4f')} ({_fmt_num(vix)}/{_fmt_num(vix3m)}), "
         f"VIX9D/VIX {_fmt_num(vix9dvix, '.4f')} ({_fmt_num(vix9d)}/{_fmt_num(vix)})"),
        ("VIXEQ/VIX>=1.70 且 VIX<25(离散平仓止血)",
         r4_avail,
         r4_avail and vixeq_vix >= 1.70 and vix < 25,
         f"VIXEQ/VIX {_fmt_num(vixeq_vix, '.4f')} (VIXEQ {_fmt_num(vixeq)} / VIX {_fmt_num(vix)})"),
    ]
    return {
        "risk": [{"text": txt, "available": avail, "triggered": trig, "detail": det}
                 for txt, avail, trig, det in risk],
        "reset": [{"text": txt, "available": avail, "triggered": trig, "detail": det}
                  for txt, avail, trig, det in reset],
    }


# ---------------------------------------------------------------- 组装
def build_snapshot(vol_row, chain_row_spx=None, chain_row_basket=None):
    """把 vol_indexes 行 + chain_metrics 行(spx / 篮子汇总)组装成 14 指标快照。

    同时保留全部原始分子/分母(vix9d/vix3m/vixeq/callGex/putGex/deltaCallB/deltaPutB),
    方便在报告、CSV 与盯盘通知中直接复核。
    """
    s = {}
    for k in ("vix", "vix9d", "vix3m", "vvix", "skew", "dspx", "vixeq", "spx", "nvda"):
        s[k] = _f(vol_row.get(k))
    vix, vix9d, vix3m, vixeq = s["vix"], s["vix9d"], s["vix3m"], s["vixeq"]
    if vix9d is not None and vix:
        s["vix9dvix"] = round(vix9d / vix, 4)
    if vix3m and vix is not None:
        s["vixvxv"] = round(vix / vix3m, 4)
    if vixeq is not None and vix:
        s["vixeqVix"] = round(vixeq / vix, 4)
    if chain_row_spx:
        s["spxGex"] = _f(chain_row_spx.get("gex_b"))
        s["callGex"] = _f(chain_row_spx.get("call_gex_b"))
        s["putGex"] = _f(chain_row_spx.get("put_gex_b"))
        s["dealerGamma"] = s["spxGex"]          # naive 同口径
        s["netDelta"] = _f(chain_row_spx.get("netdelta_proxy"))
        s["deltaCallB"] = _f(chain_row_spx.get("delta_call_b"))
        s["deltaPutB"] = _f(chain_row_spx.get("delta_put_b"))
        s["pc_idx"] = _f(chain_row_spx.get("pc_vol"))
        s["nContracts"] = _f(chain_row_spx.get("n_contracts"))
    if chain_row_basket:
        # 覆盖率守卫:篮子只成功少数符号时,其 P/C 不代表"个股篮子",
        # 宁可置空(判定为 na),也不让残缺样本污染宏观判定。
        n_sym = _f(chain_row_basket.get("n_symbols"))
        if n_sym is None or n_sym >= 6:
            s["pc_eq"] = _f(chain_row_basket.get("pc_vol"))
            if chain_row_spx:
                cv = (_f(chain_row_spx.get("call_vol")) or 0) + (_f(chain_row_basket.get("call_vol")) or 0)
                pv = (_f(chain_row_spx.get("put_vol")) or 0) + (_f(chain_row_basket.get("put_vol")) or 0)
                s["pc_total"] = round(pv / cv, 4) if cv > 0 else None
    s["stress"] = compute_stress(s)
    s["regime"] = detect_regime(s)
    s["checklists"] = checklists(s)
    return s
