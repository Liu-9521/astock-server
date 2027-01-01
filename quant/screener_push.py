#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选股结果推送：企业微信 + 个人微信"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
RESULT = BASE / "screener_result.json"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=<WECOM_YOUR_KEY>"
SEND = "/home/astock/.dsh/profiles/headless/node_modules/.bin/dsh-wechat-send"
URL = "http://192.168.0.104:8083/"
TOP_N = 6
CONFIG = Path("/opt/astock/config.json")


def is_trading_day(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        return now.strftime("%Y-%m-%d") not in {str(h) for h in (cfg.get("holidays") or [])}
    except Exception:
        return True


def grade_of(s):
    if s >= 118:
        return "强买点"
    if s >= 100:
        return "较好"
    if s >= 82:
        return "观察"
    return "趋势在"


def build():
    if not RESULT.exists():
        return None
    d = json.loads(RESULT.read_text(encoding="utf-8"))
    top = d.get("top", [])[:TOP_N]
    if not top:
        return None

    lines = [
        f"**📊 选股 {d['date']}**",
        f"扫描 {d['scanned']} 只 · 多头排列（MA20>MA60>MA185）**{d['qualified']}** 只",
    ]
    sec = (d.get("sector_top") or [])[:5]
    if sec:
        lines.append("板块集中：" + "  ".join(f"{x['sector']}×{x['count']}" for x in sec))
    lu = (d.get("limitup_top") or [])[:6]
    if lu:
        lines.append(f"今日涨停 {d.get('limitup_count', 0)} 只：" +
                     "  ".join(f"{x['sector']}×{x['count']}" for x in lu))
    lines.append("")
    for r in top:
        g = grade_of(r["score"])
        sector = r.get("sector") or "未分类"
        product = r.get("product") or ""
        m60 = r.get("m60_trend") or "-"
        lines.append(
            f"> **{r['name']}**（{r['code']}）**{r['score']}分** · {g}\n"
            f"> {sector}{'：' + product if product else ''}\n"
            f"> 现价 {r['close']:.2f} · 距MA20 {r['dist_ma20']:+.1f}% · RSI {r['rsi']} · 60分 {m60}"
        )
    lines.append("")
    lines.append(f"[查看全部]({URL})")

    md = "\n".join(lines)
    plain = (f"📊 选股 {d['date']}　扫描{d['scanned']}只，多头{d['qualified']}只\n"
             + ("板块：" + " ".join(f"{x['sector']}×{x['count']}" for x in sec) + "\n" if sec else "")
             + ("涨停：" + " ".join(f"{x['sector']}×{x['count']}" for x in lu) + "\n" if lu else "")
             + "\n".join(f"{r['name']} {r['code']} [{r.get('sector') or '-'}] {r['close']:.2f} {r['score']}分 60分{r.get('m60_trend') or '-'}"
                         for r in top)
             + f"\n{URL}")
    return md, plain


def push(md, plain):
    try:
        requests.post(WECOM, json={"msgtype": "markdown", "markdown": {"content": md}}, timeout=20)
    except Exception as e:
        print("企业微信失败:", e)
    try:
        r = subprocess.run([SEND, plain], timeout=40, capture_output=True, text=True,
                           env={"HOME": "/home/astock", "DSH_HOME": "/home/astock/.dsh"})
        print(f"个人微信 exit={r.returncode} {r.stdout.strip()[:80]}")
    except Exception as e:
        print("个人微信失败:", e)


if __name__ == "__main__":
    if not is_trading_day():
        print("非交易日，跳过选股推送")
        raise SystemExit(0)
    r = build()
    if r:
        push(*r)
        print("已推送")
    else:
        print("无结果可推送")
