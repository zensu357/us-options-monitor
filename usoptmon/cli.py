"""CLI:python3 -m usoptmon <collect|score|report|backtest|run>"""

import argparse
import datetime

from . import backtest, cboe, config, report, stress, store, yahoo


CORE_FIELDS = ("vix", "vvix", "vix9d", "vix3m")


def _core_ok(row):
    """判断某日是否为"完整日线"。Yahoo 在盘中/盘前会返回残缺的当日 bar,
    只含部分指数;这种半成品不能参与评分,否则会污染阶段判定。"""
    return all(row.get(k) not in (None, "") for k in CORE_FIELDS)


def _load_chain_index():
    """把 chain_metrics.csv 索引为 {date: (spx_row, basket_row)}。"""
    idx = {}
    for r in store.read("chain_metrics"):
        d = r.get("date")
        if not d:
            continue
        spx, basket = idx.get(d, (None, None))
        if r.get("symbol") == "SPX":
            spx = r
        elif r.get("symbol") == "__BASKET__":
            basket = r
        idx[d] = (spx, basket)
    return idx


def _latest_trade_day():
    """最新交易日:最近一个"SPX 与核心波动率齐全"的日期。"""
    days = [r["date"] for r in store.read("vol_indexes")
            if r.get("spx") and _core_ok(r)]
    return max(days) if days else datetime.date.today().isoformat()


def cmd_collect(args):
    print("[collect] Yahoo + CBOE 官方波动率指数日线…")
    yahoo.collect(years=args.years)
    if args.light:
        return
    trade_day = datetime.date.fromisoformat(_latest_trade_day())
    print(f"[collect] 数据交易日 = {trade_day}")
    print("[collect] CBOE SPX 期权链(指数链才有公开 ACL)…")
    cboe.collect_chains(["SPX"], day=trade_day, keep_raw=not args.no_raw)
    print("[collect] Yahoo 期权接口:个股篮子 P/C…")
    from . import yahoo_options
    yahoo_options.collect_basket(day=trade_day)


def cmd_score(args):
    vol = store.read("vol_indexes")
    if not vol:
        print("[score] vol_indexes.csv 为空,先运行 collect")
        return
    skipped = [r["date"] for r in vol if not _core_ok(r)]
    vol = [r for r in vol if _core_ok(r)]
    if skipped:
        print(f"[score] 跳过 {len(skipped)} 个残缺日: {', '.join(skipped[-3:])}")
    chain_idx = _load_chain_index()
    spx_chain_days = sum(1 for spx, _ in chain_idx.values() if spx is not None)

    # 1) 全历史逐日打分(保留原始分子/分母,方便直接复核)
    score_cols = (
        "spx", "vix", "vix9d", "vix3m", "vixeq", "vvix",
        "vix9dvix", "vixvxv", "skew", "dspx", "vixeqVix", "nvda",
        "spxGex", "callGex", "putGex", "dealerGamma",
        "netDelta", "deltaCallB", "deltaPutB",
        "pc_eq", "pc_total", "pc_idx",
    )
    score_rows = []
    latest_snap = None
    for r in vol:
        d = r["date"]
        spx_row, basket_row = chain_idx.get(d, (None, None))
        snap = stress.build_snapshot(r, spx_row, basket_row)
        latest_snap = snap
        score_rows.append({
            "date": d,
            "stress": snap["stress"] if snap["stress"] is not None else "",
            "stage": snap["regime"]["stage"],
            "regime_title": snap["regime"]["title"],
            "macro_defense": int(snap["regime"]["macroDefense"]),
            **{k: ("" if snap.get(k) is None else snap.get(k)) for k in score_cols},
            "risk_hits": sum(1 for it in snap["checklists"]["risk"] if it["triggered"]),
            "reset_hits": sum(1 for it in snap["checklists"]["reset"] if it["triggered"]),
        })
    store.write("scores", score_rows)
    print(f"[score] scores.csv 共 {len(score_rows)} 行(SPX 链覆盖 {spx_chain_days} 日)")

    # 2) 最新一日控制台摘要
    latest = score_rows[-1]
    print(f"\n=== {latest['date']} ===")
    print(f"  压力指数: {latest['stress'] if latest['stress'] != '' else '--'}/100   阶段: {latest['regime_title']}")
    print(f"  原始波动率: VIX9D={latest['vix9d'] or '--'} | VIX={latest['vix'] or '--'} | "
          f"VIX3M(VXV)={latest['vix3m'] or '--'} | VIXEQ={latest['vixeq'] or '--'} | VVIX={latest['vvix'] or '--'}")
    for k, label, _t, _n in (it for g in stress.INDICATOR_GROUPS for it in g[1]):
        v = latest.get(k, "")
        print(f"  {label:<26} {v if v != '' else '--'}")
    if latest_snap:
        print(f"  风险触发 {latest['risk_hits']}/4 · 修复触发 {latest['reset_hits']}/4")
        for it in latest_snap["checklists"]["reset"]:
            mark = "✅" if it["triggered"] else ("? " if not it["available"] else "· ")
            print(f"    [{mark}] {it['text']}  | {it['detail']}")


def cmd_report(args):
    vol = {r["date"]: r for r in store.read("vol_indexes") if _core_ok(r)}
    if not vol:
        print("[report] 无完整日线数据,先运行 collect")
        return
    day = args.date or max(vol)
    chain_idx = _load_chain_index()
    spx_row, basket_row = chain_idx.get(day, (None, None))
    snap = stress.build_snapshot(vol[day], spx_row, basket_row)
    quote_ts = (spx_row or {}).get("quote_ts") or ""
    path = report.render(snap, day, quote_ts=quote_ts)
    print(f"[report] {path}")


def _eod_attempt_path():
    config.STATE.mkdir(parents=True, exist_ok=True)
    return config.STATE / "eod_attempts.json"


def _eod_last_attempt():
    import json
    try:
        return json.loads(_eod_attempt_path().read_text(encoding="utf-8")).get("last")
    except Exception:  # noqa: BLE001
        return None


def cmd_need_eod(args):
    """退出码 0 = 需要补跑收盘全量;1 = 不需要。

    判据:美股指数期权已真正收盘(ET 16:20 之后,SPX/VIX 衍生品 16:15 ET 收盘)、
    本地还没有"今天"的完整日线,且今天还没尝试过补跑。

    最后一条很关键:休市日(如感恩节)永远拿不到完整 bar,
    若不加限制,每个巡检槽位都会全量重跑一遍(实测一天 19 次 × 15MB),
    毫无意义。同一天只尝试一次即可。
    """
    from zoneinfo import ZoneInfo

    et = datetime.datetime.now(ZoneInfo("America/New_York"))
    if et.weekday() >= 5:
        print(f"need-eod: no (weekend {et:%Y-%m-%d})")
        return 1
    if (et.hour, et.minute) < (16, 20):
        print(f"need-eod: no (US options session not closed, ET {et:%H:%M} < 16:20)")
        return 1
    today = et.date().isoformat()
    if _eod_last_attempt() == today:
        print(f"need-eod: no (already attempted today {today}, likely a market holiday)")
        return 1
    have = {r["date"] for r in store.read("vol_indexes")
            if r.get("spx") and _core_ok(r)}
    if today in have:
        print(f"need-eod: no (already have {today})")
        return 1
    print(f"need-eod: YES (ET {et:%H:%M}, missing {today})")
    return 0


def cmd_mark_eod(args):
    """记录"今天已尝试过补跑",避免休市日反复全量重跑。"""
    import json
    from zoneinfo import ZoneInfo

    today = datetime.datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    _eod_attempt_path().write_text(
        json.dumps({"last": today,
                    "ts": datetime.datetime.now().isoformat(timespec="seconds")},
                   ensure_ascii=False),
        encoding="utf-8")
    print(f"mark-eod: recorded {today}")
    return 0


def cmd_backtest(args):
    backtest.run()


def cmd_watch(args):
    import os

    from . import watch
    notify = args.notify or os.environ.get("USOPTMON_NOTIFY")
    webhook = args.webhook or os.environ.get("USOPTMON_WEBHOOK")
    watch.watch_once(use_chain=not args.no_chain, use_basket=args.basket,
                     notify_channel=notify, notify_url=webhook,
                     force_notify=args.test, preview_mail=args.preview_mail)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="usoptmon", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("collect", help="采集 Yahoo 指数 + CBOE 期权链")
    p.add_argument("--years", type=int, default=2, help="Yahoo 历史年数(默认 2)")
    p.add_argument("--light", action="store_true", help="仅采指数,跳过期权链")
    p.add_argument("--no-raw", action="store_true", help="不落原始链 JSON(CI 用)")
    p.set_defaults(fn=cmd_collect)

    sub.add_parser("score", help="计算压力指数/regime/checklist 并写 scores.csv").set_defaults(fn=cmd_score)
    p = sub.add_parser("report", help="渲染每日 HTML 报告")
    p.add_argument("--date", default=None, help="报告日期(默认最新)")
    p.set_defaults(fn=cmd_report)
    sub.add_parser("backtest", help="事件研究回测").set_defaults(fn=cmd_backtest)

    p = sub.add_parser("need-eod", help="判断是否需要补跑收盘全量(退出码 0=需要)")
    p.set_defaults(fn=cmd_need_eod)

    p = sub.add_parser("mark-eod", help="记录当日已尝试补跑(休市日限流用)")
    p.set_defaults(fn=cmd_mark_eod)

    p = sub.add_parser("run", help="全流程 collect + score + report")
    p.add_argument("--years", type=int, default=2)
    p.add_argument("--light", action="store_true")
    p.add_argument("--no-raw", action="store_true")
    p.add_argument("--date", default=None, help="报告日期(默认最新)")
    p.set_defaults(fn=None)

    p = sub.add_parser("watch", help="修复信号盯盘(边缘触发告警)")
    p.add_argument("--no-chain", action="store_true", help="跳过 SPX 链(轻量巡检,R1 缺席)")
    p.add_argument("--basket", action="store_true", help="顺带更新篮子 P/C(约 40 个请求)")
    p.add_argument("--notify", default=None, choices=["feishu", "bark", "generic", "mail"])
    p.add_argument("--webhook", default=None, help="webhook 地址(bark 填 key 即可)")
    p.add_argument("--test", action="store_true", help="无翻转也强制发一条状态板(验证通路)")
    p.add_argument("--preview-mail", default=None, help="把渲染好的 HTML 邮件另存到指定路径(本地预览用)")
    p.set_defaults(fn=cmd_watch)

    args = ap.parse_args(argv)
    if args.cmd == "run":
        cmd_collect(args)
        cmd_score(args)
        cmd_report(args)
    elif args.cmd in ("need-eod", "mark-eod"):
        import sys
        sys.exit(args.fn(args))
    else:
        args.fn(args)


if __name__ == "__main__":
    main()
