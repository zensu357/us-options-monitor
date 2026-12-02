"""极简 CSV 存储:每张表一个文件,按 date 键 upsert。无 pandas 依赖。"""

import csv
import os

from . import config


def _path(name):
    config.DATA.mkdir(parents=True, exist_ok=True)
    return config.DATA / f"{name}.csv"


def read(name):
    """读取整表为 list[dict];不存在返回空列表。"""
    p = _path(name)
    if not p.exists():
        return []
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


PREFERRED = ("date", "symbol")   # 表头固定前两列,避免列顺序随写入路径漂移


def write(name, rows, fieldnames=None):
    if not rows:
        return
    if fieldnames is None:
        # 稳定列序:先 date/symbol,其余按字母序。否则不同调用方 dict
        # 的键顺序不同,表头会逐次旋转(曾导致 date 列跑到第 13 列)。
        keys = set()
        for r in rows:
            keys.update(r.keys())
        head = [k for k in PREFERRED if k in keys]
        fieldnames = head + sorted(keys - set(head))
    with open(_path(name), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def upsert(name, rows, key="date", merge=False):
    """按 key(单列或列元组)合并,排序后整表重写。

    merge=False: 新行整行覆盖旧行(适合整日指标快照);
    merge=True:  字段级合并,仅用新行中的非空字段覆盖旧行(适合多源宽表补齐,
                 防止单源偶发缺失抹空已有列)。
    """
    if not rows:
        return
    if isinstance(key, str):
        keycols = (key,)
        key_of = lambda r: r[key]  # noqa: E731
    else:
        keycols = tuple(key)
        key_of = lambda r: tuple(r[c] for c in keycols)  # noqa: E731
    existing = {key_of(r): r for r in read(name)}
    for r in rows:
        k = key_of(r)
        if merge and k in existing:
            merged_row = dict(existing[k])
            for col, val in r.items():
                if val not in (None, ""):
                    merged_row[col] = val
            existing[k] = merged_row
        else:
            existing[k] = r
    merged = sorted(existing.values(), key=key_of)
    write(name, merged)
    return len(merged)


def prune_raw(keep_days=10):
    """删除 raw/ 下超过 keep_days 的日期目录,控制磁盘占用。"""
    import datetime
    import shutil

    if not config.RAW.exists():
        return
    cutoff = datetime.date.today() - datetime.timedelta(days=keep_days)
    for d in config.RAW.iterdir():
        if d.is_dir():
            try:
                if datetime.date.fromisoformat(d.name) < cutoff:
                    shutil.rmtree(d)
            except ValueError:
                pass
