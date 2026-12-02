"""链级衍生指标:naive GEX / Net Delta 代理 / P/C。

GEX(naive Dollar Gamma per 1% move):
    Σ_calls γ·OI·100·S²·0.01 − Σ_puts γ·OI·100·S²·0.01    → $B
与 SpotGamma 头条口径同公式;dealer 实际持仓方向未知,为推断量。

Net Delta 代理(重标定到 ±100):
    dv = |δ|·vol·100·S
    ratio = 100·(Σ_calls dv − Σ_puts dv) / (Σ_calls dv + Σ_puts dv)
负值 = 看跌侧 delta 成交占优 = 机械卖出对冲压力方向。
"""

CONTRACT = 100.0  # 一张合约 100 份


def _safe_div(a, b):
    return a / b if b else None


def chain_metrics(rows, spot):
    """由链行(见 cboe.parse_chain)计算链级指标,单位 $B / 比率。

    不伪造默认值:无有效合约/标的价时 GEX 置 None;零成交量时
    netdelta_proxy 与 pc_vol 置 None(避免 0.0 误判为 NetDelta 回正)。
    """
    call_gam = put_gam = 0.0
    call_dv = put_dv = 0.0
    call_vol = put_vol = call_oi = put_oi = 0.0
    for r in rows:
        if r["cp"] == "C":
            call_gam += r["gamma"] * r["oi"]
            call_vol += r["volume"]
            call_oi += r["oi"]
            call_dv += abs(r["delta"]) * r["volume"]
        else:
            put_gam += r["gamma"] * r["oi"]
            put_vol += r["volume"]
            put_oi += r["oi"]
            put_dv += abs(r["delta"]) * r["volume"]

    valid_spot = spot is not None and spot > 0
    if valid_spot and rows and (call_oi + put_oi) > 0:
        unit = CONTRACT * spot * spot * 0.01 / 1e9          # 每单位 γ·OI 的 $B
        call_gex_b = round(call_gam * unit, 2)
        put_gex_b = round(put_gam * unit, 2)
        gex_b = round((call_gam - put_gam) * unit, 2)       # $B per 1% move
    else:
        call_gex_b = put_gex_b = gex_b = None

    if valid_spot and (call_dv + put_dv) > 0:
        dv_scale = CONTRACT * spot / 1e9                     # |δ|·vol → $B
        delta_call_b = round(call_dv * dv_scale, 2)
        delta_put_b = round(put_dv * dv_scale, 2)
        netdelta = round(100.0 * (call_dv - put_dv) / (call_dv + put_dv), 1)
    else:
        delta_call_b = delta_put_b = netdelta = None

    pc_vol = _safe_div(put_vol, call_vol)
    pc_oi = _safe_div(put_oi, call_oi)
    return {
        "spot": spot if valid_spot else None,
        "n_contracts": len(rows),
        "gex_b": gex_b,
        "call_gex_b": call_gex_b,
        "put_gex_b": put_gex_b,
        "netdelta_proxy": netdelta,
        "delta_call_b": delta_call_b,
        "delta_put_b": delta_put_b,
        "call_vol": call_vol,
        "put_vol": put_vol,
        "call_oi": call_oi,
        "put_oi": put_oi,
        "pc_vol": round(pc_vol, 4) if pc_vol is not None else None,
        "pc_oi": round(pc_oi, 4) if pc_oi is not None else None,
    }
