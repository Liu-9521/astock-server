#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""今日涨停股票与行业板块统计（新浪公开行情，无需登录）。

输出按行业分组、按涨停家数倒序；供选股页第三个 Tab 和推送使用。
"""
from __future__ import annotations

import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import sqlite3

import requests

from fetch_meta import ensure_meta

BASE = Path(__file__).resolve().parent
DB = BASE / "screener.db"
LIST_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            "Market_Center.getHQNodeData")
H = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Referer": "https://finance.sina.com.cn",
}
CACHE_TTL = 60
_CACHE = {"ts": 0.0, "data": None}
_LOCK = threading.Lock()
_DB_LOCK = threading.Lock()
LIMITUP_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS limitup_history ("
    "date TEXT NOT NULL, ts TEXT NOT NULL, code TEXT NOT NULL, symbol TEXT, "
    "name TEXT, price REAL, pct REAL, sector TEXT, PRIMARY KEY (date, code))"
)


def _limit_pct(code: str, name: str) -> float:
    if code.startswith(("300", "301", "688", "689")):
        return 20.0
    if code.startswith(("8", "4", "92")):
        return 30.0
    return 10.0


def _limit_price(prev: float, pct: float) -> float:
    return float((Decimal(str(prev)) * (Decimal(100) + Decimal(str(pct))) / Decimal(100)
                  ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _is_limit_up(row: dict) -> bool:
    name = str(row.get("name") or "")
    code = str(row.get("code") or "")
    try:
        prev = float(row.get("settlement") or 0)
        trade = float(row.get("trade") or 0)
    except Exception:
        return False
    if prev <= 0 or trade <= 0:
        return False
    # 新股上市初期没有涨跌幅限制（N 首日 / C 前 5 日创业板科创板），不算涨停
    if name.startswith(("N", "C")):
        return False
    pct = _limit_pct(code, name)
    limit = _limit_price(prev, pct)
    return trade >= limit - 0.005


def _fetch_rows():
    rows = []
    for page in range(1, 31):
        arr = None
        for attempt in range(3):
            try:
                r = requests.get(LIST_URL, headers=H, timeout=15, params={
                    "page": page, "num": 100, "sort": "changepercent", "asc": 0, "node": "hs_a"})
                arr = r.json()
                break
            except Exception:
                time.sleep(0.5 * (attempt + 1))
        if not isinstance(arr, list) or not arr:
            break
        rows.extend(arr)
        try:
            min_chg = min(float(x.get("changepercent") or 0) for x in arr)
        except Exception:
            min_chg = 0
        # 涨停最少 +5%（ST），按涨幅倒序排，低于 4.5% 后面的不用看
        if len(arr) < 100 or min_chg < 4.5:
            break
    return rows


def _compute():
    rows = _fetch_rows()
    ups = [r for r in rows if _is_limit_up(r)]
    by_code = {str(r["code"]): r for r in ups}

    meta = {}
    if by_code:
        con = sqlite3.connect(DB, timeout=30)
        try:
            meta = ensure_meta(con, list(by_code.keys()), workers=6, log=lambda *a, **k: None)
        finally:
            con.close()

    stocks = []
    sector_stocks = {}
    cnt = Counter()
    for code, row in by_code.items():
        name = str(row.get("name") or "")
        sector = (meta.get(code) or {}).get("industry") or "未分类"
        try:
            price = float(row.get("trade") or 0)
            pct = float(row.get("changepercent") or 0)
        except Exception:
            price = 0.0
            pct = 0.0
        item = {"code": code, "symbol": row.get("symbol"), "name": name,
                "price": price, "pct": pct, "sector": sector}
        stocks.append(item)
        sector_stocks.setdefault(sector, []).append(item)
        cnt[sector] += 1

    stocks.sort(key=lambda x: -x["pct"])
    sectors = []
    for sector, c in cnt.most_common():
        arr = sorted(sector_stocks[sector], key=lambda x: (-x["pct"], x["code"]))
        sectors.append({"sector": sector, "count": c, "stocks": arr})
    return {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(stocks),
        "sectors": sectors,
        "stocks": stocks,
    }


def _ensure_limitup_table(con):
    con.execute(LIMITUP_TABLE_SQL)


def _save_limitup(data):
    stocks = data.get("stocks") or []
    date = str(data.get("date") or "")
    if not date or not stocks:
        return
    ts = str(data.get("ts") or "")
    try:
        with _DB_LOCK:
            con = sqlite3.connect(str(DB), timeout=30)
            try:
                con.execute("PRAGMA busy_timeout=30000")
                _ensure_limitup_table(con)
                con.execute("DELETE FROM limitup_history WHERE date=?", (date,))
                con.executemany(
                    "INSERT OR REPLACE INTO limitup_history"
                    "(date, ts, code, symbol, name, price, pct, sector) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (date, ts, str(s.get("code") or ""), s.get("symbol"), s.get("name"),
                         float(s.get("price") or 0), float(s.get("pct") or 0), s.get("sector") or "未分类")
                        for s in stocks if s.get("code")
                    ],
                )
                con.commit()
            finally:
                con.close()
    except Exception as exc:  # noqa: BLE001
        print(f"limitup_history 写入失败：{exc}", flush=True)


def _load_limitup():
    """读取最新一天的涨停快照（来自 SQLite）。"""
    try:
        if not DB.exists():
            return None
        with _DB_LOCK:
            con = sqlite3.connect(str(DB), timeout=30)
            try:
                con.execute("PRAGMA busy_timeout=30000")
                _ensure_limitup_table(con)
                row = con.execute("SELECT date FROM limitup_history ORDER BY date DESC LIMIT 1").fetchone()
                if not row:
                    return None
                date = str(row[0])
                rows = con.execute(
                    "SELECT ts, code, symbol, name, price, pct, sector FROM limitup_history "
                    "WHERE date=? ORDER BY pct DESC, code ASC",
                    (date,),
                ).fetchall()
            finally:
                con.close()
    except Exception as exc:  # noqa: BLE001
        print(f"limitup_history 读取失败：{exc}", flush=True)
        return None
    if not rows:
        return None
    ts = str(rows[0][0] or date)
    stocks = []
    sector_stocks = {}
    cnt = Counter()
    for _ts, code, symbol, name, price, pct, sector in rows:
        sector = sector or "未分类"
        item = {
            "code": code,
            "symbol": symbol,
            "name": name or "",
            "price": float(price or 0),
            "pct": float(pct or 0),
            "sector": sector,
        }
        stocks.append(item)
        sector_stocks.setdefault(sector, []).append(item)
        cnt[sector] += 1
    sectors = []
    for sector, c in cnt.most_common():
        arr = sorted(sector_stocks[sector], key=lambda x: (-x["pct"], x["code"]))
        sectors.append({"sector": sector, "count": c, "stocks": arr})
    return {
        "date": date,
        "ts": ts,
        "count": len(stocks),
        "sectors": sectors,
        "stocks": stocks,
    }


def get_limit_up(force: bool = False) -> dict:
    # 查询优先读数据库快照，只有每日收盘任务 force=True 时才重新抓取新浪
    if not force:
        loaded = _load_limitup()
        if loaded is not None:
            with _LOCK:
                _CACHE["ts"] = time.time()
                _CACHE["data"] = loaded
            return loaded
    data = _compute()
    _save_limitup(data)
    with _LOCK:
        _CACHE["ts"] = time.time()
        _CACHE["data"] = data
    return data


if __name__ == "__main__":
    import json
    d = get_limit_up()
    print(json.dumps({"date": d["date"], "count": d["count"],
                      "top": [{"sector": s["sector"], "count": s["count"]} for s in d["sectors"][:15]]},
                     ensure_ascii=False, indent=2))
    print("\n明细:")
    for s in d["sectors"][:15]:
        print(f"  {s['sector']}×{s['count']}: " +
              " ".join(f"{x['name']}({x['code']} {x['pct']:+.1f}%)" for x in s["stocks"][:8]))
