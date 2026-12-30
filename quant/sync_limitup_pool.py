#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日涨停 → 行情监控 联动

规则：
  · 每个交易日收盘后，把「涨停池」分组重建为当日涨停股票
  · 其它分组（自选池、持仓池、选股池）一律不动
  · 非交易日 / 指数当日无 K 线时跳过，不清空旧池
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

QUANT = Path(__file__).resolve().parent
sys.path.insert(0, str(QUANT))
sys.path.insert(0, "/opt/astock")

import limitup  # noqa: E402
import main as mon  # noqa: E402
from sync_watchlist import to_sym  # noqa: E402

CONFIG = Path("/opt/astock/config.json")
GROUP = "涨停池"


def main():
    now = datetime.now()
    raw = CONFIG.read_text(encoding="utf-8")
    cfg = json.loads(raw)

    if not mon.is_trading_day(cfg, now):
        print(f"{now:%Y-%m-%d} 非交易日，跳过涨停池更新")
        return

    # 再用上证指数当日是否有日线确认确实开过盘（覆盖未写进 holidays 的临时休市）
    try:
        idx_bars = mon.fetch_kline("sh000001", 5, "day")
        last_date = idx_bars[-1].date if idx_bars else ""
    except Exception as exc:  # noqa: BLE001
        print(f"获取指数日线失败，跳过：{exc}")
        return
    if last_date != now.strftime("%Y-%m-%d"):
        print(f"指数最新日线为 {last_date or '无'}，今天未开盘或数据未更新，跳过")
        return

    today = now.strftime("%Y-%m-%d")
    lu = limitup.get_limit_up(force=False)
    if (lu.get("date") or "") != today:
        # 选股脚本 15:40 已抓过的话直接复用数据库快照；没有的话这里补抓一次
        lu = limitup.get_limit_up(force=True)
    stocks = lu.get("stocks") or []
    if not stocks:
        print(f"{now:%Y-%m-%d} 涨停池为空（可能接口异常），保持原样")
        return

    entries = []
    seen = set()
    for s in stocks:
        sym = to_sym(str(s.get("symbol") or s.get("code") or "").strip())
        if not sym or sym in seen:
            continue
        seen.add(sym)
        name = str(s.get("name") or "").strip()
        entries.append({"code": sym, "name": name or sym, "group": GROUP})

    wl = cfg.setdefault("watchlist", [])
    keep = [w for w in wl if w.get("group") != GROUP]
    new_wl = keep + entries

    gui = cfg.get("gui")
    if not isinstance(gui, dict):
        gui = {}
        cfg["gui"] = gui
    groups = gui.get("groups")
    if not isinstance(groups, list):
        groups = []
        gui["groups"] = groups
    group_changed = False
    if GROUP not in groups:
        if "选股池" in groups:
            groups.insert(groups.index("选股池") + 1, GROUP)
        else:
            groups.append(GROUP)
        group_changed = True

    if new_wl == wl and not group_changed:
        print(f"涨停池无变化（{len(entries)} 只）")
        return

    cfg["watchlist"] = new_wl
    bak = Path(str(CONFIG) + f".bak.limitup.{now:%Y%m%d_%H%M%S}")
    shutil.copy(CONFIG, bak)
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"涨停池已更新：{len(entries)} 只（监控池 {len(wl)} → {len(new_wl)} 只），备份 {bak.name}")
    for e in entries[:15]:
        print("  +", e["code"], e["name"])
    print("今日涨停数：", lu.get("count"))


if __name__ == "__main__":
    main()
