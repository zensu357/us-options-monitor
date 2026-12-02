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
import json
from zoneinfo import ZoneInfo

import requests

from . import cboe, config, net, stress, store
from .cboe import fetch_chain, parse_chain, trade_day_from_quote_ts
from .gex import chain_metrics

ET = ZoneInfo("America/New_York")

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
]

RESET_SIGNAL_NAMES = [
    "R1_GEX重置回拉", "R2_VVIX降温", "R3_倒挂解除", "R4_离散止血",
]


def _fmt(v, spec=".2f", missing="--"):
    return format(v, spec) if v is not None else missing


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


# ---------------------------------------------------------------- 推送
def _send_mail(subject, body):
    """SMTP 发信(零依赖 smtplib)。

    环境变量:USOPTMON_SMTP_HOST / USOPTMON_SMTP_PORT(465=SSL,587=STARTTLS)
    / USOPTMON_SMTP_USER / USOPTMON_SMTP_PASS(授权码,非登录密码)
    / USOPTMON_MAIL_TO(逗号分隔多收件人)。
    """
    import os
    import smtplib
    from email.header import Header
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


def _notify(message, channel, url):
    if not channel:
        return
    if channel == "mail":
        lines = [ln for ln in message.splitlines() if ln.strip()]
        detail = lines[1] if len(lines) > 1 else "状态更新"
        _send_mail(f"[期权修复盯盘] {detail}"[:78], message)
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
               force_notify=False):
    now = datetime.datetime.now()
    et_now = datetime.datetime.now(ET)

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
    if use_basket:
        from . import yahoo_options
        basket_m = yahoo_options.collect_basket(day=et_now.date())

    # 3) 快照与信号
    snap = stress.build_snapshot(vol_row, spx_m, basket_m)
    if chain_day:
        day_iso = chain_day
    elif vol_quote_ts and _trade_day(vol_quote_ts):
        day_iso = _trade_day(vol_quote_ts)
    elif et_now.weekday() < 5:
        day_iso = et_now.date().isoformat()
    else:
        spx_days = [r["date"] for r in store.read("vol_indexes") if r.get("spx")]
        day_iso = max(spx_days) if spx_days else et_now.date().isoformat()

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

    # 5) 组装完整原始值状态板(控制台与推送共用,每项皆可复核)
    opex = _next_opex(et_now.date())
    days_to_opex = (opex - et_now.date()).days
    gex_line = f"GEX {_fmt(snap.get('spxGex'), '+.2f')}B"
    if snap.get("callGex") is not None and snap.get("putGex") is not None:
        gex_line += f" (C {snap['callGex']:.2f} - P {snap['putGex']:.2f})"
    nd_line = f"NetDelta {_fmt(snap.get('netDelta'), '+.1f')}"
    if snap.get("deltaCallB") is not None and snap.get("deltaPutB") is not None:
        nd_line += f" (C ${snap['deltaCallB']:.1f}B vs P ${snap['deltaPutB']:.1f}B)"

    unobs_note = f"(缺测:{','.join(unobserved)})" if unobserved else ""
    board_lines = []
    for name, it in zip(RESET_SIGNAL_NAMES, reset):
        if not it["available"]:
            icon = "? "
        elif it["triggered"]:
            icon = "✅"
        else:
            icon = "· "
        board_lines.append(f"[{icon}] {name:<14} {it['detail']}")

    summary_lines = [
        f"交易日 {day_iso} ({chain_note} | 指数源 {src_note})",
        (f"SPX {_fmt(snap.get('spx'))} | VIX {_fmt(snap.get('vix'))} | VVIX {_fmt(snap.get('vvix'))} | "
         f"VIX9D {_fmt(snap.get('vix9d'))} | VIX3M(VXV) {_fmt(snap.get('vix3m'))} | VIXEQ {_fmt(snap.get('vixeq'))}"),
        (f"VIX/VXV {_fmt(snap.get('vixvxv'), '.4f')} ({_fmt(snap.get('vix'))}/{_fmt(snap.get('vix3m'))}) | "
         f"VIX9D/VIX {_fmt(snap.get('vix9dvix'), '.4f')} ({_fmt(snap.get('vix9d'))}/{_fmt(snap.get('vix'))}) | "
         f"VIXEQ/VIX {_fmt(snap.get('vixeqVix'), '.4f')} ({_fmt(snap.get('vixeq'))}/{_fmt(snap.get('vix'))})"),
        f"{gex_line} | {nd_line}",
        f"修复确认 {reset_hits}/4{unobs_note} · 风险面 {risk_hits}/4 · 距下次月度 OPEX {opex.isoformat()} 还有 {days_to_opex} 天(日历减压阀)",
        *board_lines,
    ]
    board = "\n".join(summary_lines)

    print(f"\n=== [watch] {ts} ===")
    for ln in summary_lines:
        print(f"  {ln}")
    if alert_rows:
        print(f"  >>> {len(alert_rows)} 条告警 -> state/alerts.csv")
    else:
        print("  (状态无翻转,无新告警)")

    # 6) 推送
    if notify_channel and alert_rows:
        msg = (f"[期权修复盯盘 {ts}]\n"
               + "\n".join(r[4] for r in alert_rows) + "\n" + board)
        _notify(msg, notify_channel, notify_url)
    elif notify_channel and force_notify:
        # --test:无翻转也发一条状态板,验证推送通路
        _notify(f"[期权修复盯盘·通路测试 {ts}]\n(无新翻转,此为状态板)\n{board}",
                notify_channel, notify_url)
    return {"reset_hits": reset_hits, "effective_hits": effective_hits,
            "risk_hits": risk_hits, "signals": signals,
            "unobserved": unobserved, "alerts": alert_rows, "snapshot": snap}
