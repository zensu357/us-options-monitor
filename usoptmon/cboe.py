"""CBOE 官方免费数据源:delayed quotes 期权链/实时指数 + 官方日线历史 CSV。"""

import csv
import datetime
import io
import json
import re
from zoneinfo import ZoneInfo

from . import config, net, store

CHAIN_URL = "https://cdn-api.cboe.com/api/global/delayed_quotes/options/_{}.json"
QUOTE_URL = "https://cdn-api.cboe.com/api/global/delayed_quotes/quotes/{}.json"
HISTORY_URL = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/{}"
ET = ZoneInfo("America/New_York")

SYM_RE = re.compile(r"^([A-Z0-9]+?)(\d{6})([CP])(\d{8})$")


def trade_day_from_quote_ts(ts_str):
    """CBOE 快照时间戳(UTC, YYYY-MM-DD HH:MM:SS) → 美东交易日 ISO 字符串。"""
    if not ts_str:
        return None
    try:
        dt = datetime.datetime.strptime(ts_str.strip(), "%Y-%m-%d %H:%M:%S")
        dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(ET).date().isoformat()
    except Exception:  # noqa: BLE001
        return None


def fetch_index_quote(cboe_symbol):
    """抓取 CBOE delayed quotes 单个指数报价(如 _VIX / _VIX9D / _VIX3M / _VIXEQ)。

    返回 (price: float | None, quote_ts: str)。不返回估算值。
    """
    url = QUOTE_URL.format(cboe_symbol)
    payload = net.get_json(url, headers=net.CBOE_HEADERS)
    data = payload.get("data") or {}
    raw_price = data.get("current_price")
    if raw_price is None:
        raw_price = data.get("close")
    price = float(raw_price) if raw_price not in (None, "") else None
    return price, payload.get("timestamp") or ""


def _parse_cboe_date(s):
    s = (s or "").strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def fetch_index_history(filename, value_col, min_date=None):
    """抓取 CBOE 官方日线历史 CSV,返回 list[(iso_date, close)]。"""
    url = HISTORY_URL.format(filename)
    raw = net.get_bytes(url, headers=net.CBOE_HEADERS).decode("utf-8-sig", "ignore")
    reader = csv.DictReader(io.StringIO(raw))
    out = {}
    for row in reader:
        day = _parse_cboe_date(row.get("DATE") or row.get("Date"))
        if not day or (min_date and day < min_date):
            continue
        val_s = row.get(value_col)
        if val_s in (None, "", "NaN", "nan"):
            continue
        try:
            v = float(val_s)
        except ValueError:
            continue
        out[day] = v
    return sorted(out.items())


def fetch_chain(symbol):
    """下载期权链 JSON(带完整浏览器头)。"""
    url = CHAIN_URL.format(symbol)
    raw = net.get_bytes(url, headers=net.CBOE_HEADERS)
    return json.loads(raw)


def parse_chain(data):
    """把链 JSON 解析为规整的期权行列表 + 标的快照。

    期权行: dict(expiry, cp, strike, gamma, delta, oi, volume, iv, bid, ask)
    仅保留 gamma/delta 有效且 (oi>0 或 volume>0) 的合约。
    """
    root = data["data"]
    spot = float(root.get("current_price") or 0)
    rows = []
    for o in root["options"]:
        oi = o.get("open_interest") or 0
        vol = o.get("volume") or 0
        if oi <= 0 and vol <= 0:
            continue
        m = SYM_RE.match(o["option"])
        if not m:
            continue
        gamma = o.get("gamma") or 0
        delta = o.get("delta") or 0
        if gamma == 0 and delta == 0:
            continue
        _, ymd, cp, k = m.groups()
        rows.append({
            "expiry": f"20{ymd[:2]}-{ymd[2:4]}-{ymd[4:6]}",
            "cp": cp,
            "strike": int(k) / 1000.0,
            "gamma": float(gamma),
            "delta": float(delta),
            "oi": float(oi),
            "volume": float(vol),
            "iv": float(o.get("iv") or 0),
            "bid": float(o.get("bid") or 0),
            "ask": float(o.get("ask") or 0),
        })
    snapshot = {
        "spot": spot,
        "spx_iv30": float(root.get("iv30") or 0),
        "quote_ts": data.get("timestamp") or "",
    }
    return rows, snapshot


def save_raw(symbol, payload, day):
    d = config.RAW / day.isoformat()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{symbol}.json", "w", encoding="utf-8") as f:
        json.dump(payload, f)


def collect_chains(symbols, day=None, keep_raw=True):
    """抓指定符号的链,计算链级指标并 upsert 进 chain_metrics.csv。

    防串日守卫:若 CBOE 链快照所属美东工作日与目标 day 不一致(例如次日盘前
    跑延迟 EOD),绝不用隔夜/次日链覆盖前一日的收盘数据。
    """
    from . import gex

    day = day or datetime.date.today()
    day_iso = day.isoformat()
    existing_keys = {(r.get("date"), r.get("symbol")) for r in store.read("chain_metrics")}
    out = {}
    metrics_rows = []
    for i, sym in enumerate(symbols):
        if i:
            import time
            time.sleep(3)  # Cloudflare 频控:链与链之间留间隔
        try:
            payload = fetch_chain(sym)
            rows, snap = parse_chain(payload)
        except Exception as e:  # noqa: BLE001
            print(f"  [cboe] {sym} 失败: {e}")
            continue

        quote_ts = snap.get("quote_ts") or ""
        quote_day = trade_day_from_quote_ts(quote_ts)
        if quote_day and quote_day != day_iso:
            qd = datetime.date.fromisoformat(quote_day)
            if qd.weekday() < 5:
                print(f"  [cboe] {sym} 跳过写入:链快照美东日 {quote_day} != 目标交易日 {day_iso}"
                      f"(quote_ts={quote_ts},防跨日/盘前覆盖收盘数据)")
                continue
            if (day_iso, sym) in existing_keys:
                print(f"  [cboe] {sym} 跳过写入:周末快照({quote_day})且 {day_iso} 已有记录")
                continue

        out[sym] = (rows, snap)
        if keep_raw:
            save_raw(sym, payload, day)
        m = gex.chain_metrics(rows, snap["spot"])
        m["date"] = day_iso
        m["symbol"] = sym
        m["quote_ts"] = quote_ts
        metrics_rows.append(m)
        gex_s = f"{m['gex_b']:+.1f}B" if m.get("gex_b") is not None else "--B"
        nd_s = f"{m['netdelta_proxy']:+.1f}" if m.get("netdelta_proxy") is not None else "--"
        pc_s = f"{m['pc_vol']:.3f}" if m.get("pc_vol") is not None else "--"
        print(f"  [cboe] {sym:<5} {len(rows):>6} 合约  spot={snap['spot']:.2f}  "
              f"GEX={gex_s}  NetDelta={nd_s}  P/C(vol)={pc_s}  ts={quote_ts}")
    if metrics_rows:
        store.upsert("chain_metrics", metrics_rows, key=("date", "symbol"))
    store.prune_raw(config.KEEP_RAW_DAYS)
    return out
