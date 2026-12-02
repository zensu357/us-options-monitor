"""波动率指数与 SPX/NVDA 日线采集:Yahoo chart API + CBOE 官方历史 CSV 双源融合。"""

import datetime
from zoneinfo import ZoneInfo

from . import cboe, config, net, store

BASE_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
ET = ZoneInfo("America/New_York")


def fetch_history(symbol, years=2):
    """返回 list[(date, close)],剔除停牌/空值。

    用 period1/period2 分段拉取:Yahoo 对 range=max 会静默降级为季度线,
    period+interval=1d 才能拿到全部日线。
    """
    import time as _time

    now = int(_time.time())
    start = now - years * 365 * 86400
    step = 3 * 365 * 86400
    out = {}
    last_res = None
    while start < now:
        end = min(start + step, now)
        url = (f"{BASE_URL.format(symbol.replace('^', '%5E'))}"
               f"?period1={start}&period2={end}&interval=1d")
        try:
            d = net.get_json(url, headers=net.YAHOO_HEADERS)
            res = d["chart"]["result"][0]
        except Exception as e:  # noqa: BLE001 - 单段失败跳过(如 DSPX 上线前的区间 400)
            print(f"  [yahoo] {symbol} 分段 {end - start} 跳过: {e}")
            start = end
            continue
        last_res = res
        ts = res.get("timestamp") or []
        closes = res["indicators"]["quote"][0].get("close") or []
        for t, c in zip(ts, closes):
            if c is None:
                continue
            day = datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).astimezone(ET).date()
            out[day.isoformat()] = float(c)
        start = end
    # meta 里兜底取最新价(个别指数历史极短时)
    if not out and last_res is not None:
        price = last_res["meta"].get("regularMarketPrice")
        rmt = last_res["meta"].get("regularMarketTime")
        if price:
            if rmt:
                day = datetime.datetime.fromtimestamp(
                    rmt, tz=datetime.timezone.utc).astimezone(ET).date()
            else:
                day = datetime.datetime.now(ET).date()
            out[day.isoformat()] = float(price)
    return sorted(out.items())


def collect(years=2, symbols=None, include_cboe=True):
    """抓全部指数历史并字段级合入 vol_indexes.csv(宽表,date 为键)。

    Yahoo 负责 ^GSPC / NVDA 与刚收盘时的当日 bar;
    CBOE 官方 daily_prices CSV 校准并补全 7 个波动率指数(含 VIXEQ 全历史
    与盘后发布的 SKEW),彻底消除单源缺失。
    """
    symbols = symbols or config.YAHOO_SYMBOLS
    tables = {}
    for sym, col in symbols.items():
        try:
            rows = fetch_history(sym, years=years)
        except Exception as e:  # noqa: BLE001 - 单符号失败不阻塞整体
            print(f"  [yahoo] {sym} 失败: {e}")
            continue
        for day, c in rows:
            tables.setdefault(day, {})[col] = c
        print(f"  [yahoo] {sym:<8} -> {col:<6} {len(rows)} rows")

    if include_cboe and symbols is config.YAHOO_SYMBOLS:
        existing_days = {r["date"] for r in store.read("vol_indexes") if r.get("date")}
        cutoff = (datetime.datetime.now(ET).date()
                  - datetime.timedelta(days=years * 365 + 7)).isoformat()
        min_date = min(existing_days) if existing_days else cutoff
        allowed_days = existing_days | set(tables.keys())
        print("[collect] CBOE 官方波动率日线 CSV(补全 VIXEQ 全历史 & 校准官方收盘价)…")
        for fname, (col, value_col) in config.CBOE_HISTORY_FILES.items():
            try:
                rows = cboe.fetch_index_history(fname, value_col, min_date=min_date)
            except Exception as e:  # noqa: BLE001 - 单文件失败不阻塞整体
                print(f"  [cboe-csv] {fname} 失败: {e}")
                continue
            applied = 0
            for day, val in rows:
                # 补齐本地既有历史日期,以及本次窗口内的新日期
                if day in allowed_days or day >= cutoff:
                    tables.setdefault(day, {})[col] = val
                    applied += 1
            print(f"  [cboe-csv] {fname:<20} -> {col:<6} {applied} rows")

    records = [{"date": day, **vals} for day, vals in sorted(tables.items())]
    n = store.upsert("vol_indexes", records, merge=True)
    print(f"  [collect] vol_indexes.csv 合计 {n} 行")
    return records
