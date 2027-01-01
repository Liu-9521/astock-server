#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选股 → 行情监控 联动

规则：
  · 每日选股完成后，取「多头排列且分数 ≥ MIN_SCORE」里**分数最高的 TOP_N 只**
    重建监控的「选股池」分组（只进前 30，不再无限膨胀）
  · 选股池里不再属于这 30 只的，全部移除
  · 其它分组（持仓池、手动加的）一律不动
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

CONFIG = Path("/opt/astock/config.json")
RESULT = Path("/home/astock/.dsh/dsh_wechat/quant/screener_result.json")
GROUP = "选股池"
MIN_SCORE = 85          # 加入监控的最低分：强买点 + 较好
TOP_N = 30              # 选股池最多保留多少只（按分数取前 N）
KEEP_MANUAL = True      # 非「选股池」分组不动


def to_sym(code: str) -> str:
    """600519 → sh600519；000001 → sz000001；920006 → bj920006"""
    code = str(code).strip()
    if code[:2] in ("sh", "sz", "bj"):
        return code
    if code.startswith("920") or code.startswith(("4", "8")):
        return "bj" + code
    if code.startswith(("5", "6", "9")):
        return "sh" + code
    return "sz" + code


def is_trading_day(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        return now.strftime("%Y-%m-%d") not in {str(h) for h in (cfg.get("holidays") or [])}
    except Exception:
        return True


def main() -> None:
    if not is_trading_day():
        print("非交易日，跳过选股池同步")
        return
    if not RESULT.exists():
        print("没有选股结果，跳过")
        return
    res = json.loads(RESULT.read_text(encoding="utf-8"))
    allrows = res.get("all") or res.get("top") or []
    qualified = {to_sym(r["code"]): r for r in allrows}

    # 按分数降序，取前 TOP_N 只（同分按代码排，保证顺序稳定）
    ranked = sorted(qualified.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
    target = [(sym, r) for sym, r in ranked if r["score"] >= MIN_SCORE][:TOP_N]
    target_syms = {sym for sym, _ in target}
    if not target:
        print("本次没有达到分数线的股票，保持原样")
        return

    raw = CONFIG.read_text(encoding="utf-8")
    cfg = json.loads(raw)
    wl = cfg.setdefault("watchlist", [])
    before = len(wl)

    old_group = {w.get("code"): w for w in wl if w.get("group") == GROUP}
    removed = [f"{c} {old_group[c].get('name', '')}" for c in old_group if c not in target_syms]
    added = [f"{sym} {r['name']} {r['score']}分" for sym, r in target if sym not in old_group]

    # 重建：非选股池的原样保留（持仓池、手动的都不动），选股池 = 分数前 TOP_N
    keep = [w for w in wl if w.get("group") != GROUP]
    keep += [{"code": sym, "name": r["name"], "group": GROUP} for sym, r in target]

    if keep == wl:
        print(f"无变化（监控池 {before} 只，选股池 {len(target)} 只）")
        return

    cfg["watchlist"] = keep
    bak = Path(str(CONFIG) + f".bak.sync.{datetime.now():%Y%m%d_%H%M%S}")
    shutil.copy(CONFIG, bak)
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"监控池 {before} → {len(keep)} 只（选股池按分数保留前 {len(target)}）")
    if added:
        print(f"  加入 {len(added)} 只：")
        for a in added:
            print("    +", a)
    if removed:
        print(f"  移除 {len(removed)} 只（掉出前 {TOP_N} 或 MA 排列已破）：")
        for r in removed:
            print("    -", r)

    # 不重启服务：astock-monitor 每轮轮询检测 config.json 变更后热重载，
    # astock-web 每次请求都读 config.json。


if __name__ == "__main__":
    main()
