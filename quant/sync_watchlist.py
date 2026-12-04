#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选股 → 行情监控 联动

规则：
  · 每日选股完成后，把「多头排列且分数 ≥ MIN_SCORE」的股票加入监控自选池（分组：选股池）
  · 已在「选股池」里的股票，如果这次不再满足 MA20>MA60>MA185，就从监控里移除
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


def main() -> None:
    if not RESULT.exists():
        print("没有选股结果，跳过")
        return
    res = json.loads(RESULT.read_text(encoding="utf-8"))
    allrows = res.get("all") or res.get("top") or []
    qualified = {to_sym(r["code"]): r for r in allrows}

    raw = CONFIG.read_text(encoding="utf-8")
    cfg = json.loads(raw)
    wl = cfg.setdefault("watchlist", [])
    before = len(wl)

    # ① 移除：在「选股池」但这次不再合格
    keep, removed = [], []
    for w in wl:
        code = w.get("code", "")
        if w.get("group") == GROUP and code not in qualified:
            removed.append(f"{code} {w.get('name','')}")
        else:
            keep.append(w)

    # ② 加入：分数达标且还没在池里
    have = {w.get("code") for w in keep}
    added = []
    for sym, r in sorted(qualified.items(), key=lambda kv: -kv[1]["score"]):
        if r["score"] >= MIN_SCORE and sym not in have:
            keep.append({"code": sym, "name": r["name"], "group": GROUP})
            have.add(sym)
            added.append(f"{sym} {r['name']} {r['score']}分")

    if keep == wl:
        print(f"无变化（监控池 {before} 只）")
        return

    cfg["watchlist"] = keep
    bak = Path(str(CONFIG) + f".bak.sync.{datetime.now():%Y%m%d_%H%M%S}")
    shutil.copy(CONFIG, bak)
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"监控池 {before} → {len(keep)} 只")
    if added:
        print(f"  加入 {len(added)} 只：")
        for a in added:
            print("    +", a)
    if removed:
        print(f"  移除 {len(removed)} 只（MA 排列已破）：")
        for r in removed:
            print("    -", r)

    # 让 astock-monitor / astock-web 重新读配置
    import subprocess
    for svc in ("astock-monitor", "astock-web"):
        subprocess.run(["sudo", "-n", "systemctl", "restart", svc],
                       capture_output=True, text=True)


if __name__ == "__main__":
    main()
