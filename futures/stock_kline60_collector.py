#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全市场 A 股 + ETF 60 分钟 K 线采集器。

数据源：新浪 CN_MarketData.getKLineData（scale=60，单次最多 1023 根）
落库：/home/astock/.dsh/dsh_wechat/futures/kline.db 的 bars 表
      bars(symbol, period, dt, o, h, l, c, v)，period='60'
      symbol 用 sh/sz/bj 前缀（如 sh600000），与 ETF 日线/选股库一致。
策略：
  - 股票池：quant/screener.db 的 stock 表（全部 A 股）
  - 基金池：futures/kline.db 中已有日线的 ETF（sh/sz/bj 且 period='day'）
  - 首次/超过 30 天未更新：拉 1023 根（约 8 个月）；日常增量：按缺口拉 20~150 根
  - 主线程写 SQLite，子线程只做网络请求（避免 sqlite 跨线程错误）
定时：cron 每日 15:10（收盘后）运行。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
STOCK_DB = Path("/home/astock/.dsh/dsh_wechat/quant/screener.db")
KLINE_DB = Path("/home/astock/.dsh/dsh_wechat/futures/kline.db")
LOG = BASE / "stock_kline60_collector.log"
CONFIG = Path("/opt/astock/config.json")

URL = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
       "CN_MarketData.getKLineData")
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Referer": "https://finance.sina.com.cn",
}
WORKERS = 8
_log_lock = threading.Lock()


def is_trading_day(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        return now.strftime("%Y-%m-%d") not in {str(h) for h in (cfg.get("holidays") or [])}
    except Exception:
        return True


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    with _log_lock:
        print(line, flush=True)
        try:
            with LOG.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def init_bars_table(con: sqlite3.Connection) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS bars(
        symbol TEXT NOT NULL,
        period TEXT NOT NULL,
        dt     TEXT NOT NULL,
        o REAL, h REAL, l REAL, c REAL,
        v REAL,
        PRIMARY KEY (symbol, period, dt))""")
    cols = {r[1] for r in con.execute("PRAGMA table_info(bars)").fetchall()}
    if "v" not in cols:
        con.execute("ALTER TABLE bars ADD COLUMN v REAL")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.commit()


def load_symbols() -> list[str]:
    symbols: set[str] = set()
    if STOCK_DB.exists():
        try:
            sc = sqlite3.connect(f"file:{STOCK_DB}?mode=ro", uri=True, timeout=30)
            for (sym,) in sc.execute("SELECT DISTINCT symbol FROM stock WHERE symbol IS NOT NULL AND symbol <> ''"):
                s = str(sym).strip().lower()
                if s:
                    symbols.add(s)
            sc.close()
        except Exception as e:
            log(f"读取股票池失败: {e}")
    if KLINE_DB.exists():
        try:
            kc = sqlite3.connect(f"file:{KLINE_DB}?mode=ro", uri=True, timeout=30)
            for (sym,) in kc.execute(
                    "SELECT DISTINCT symbol FROM bars WHERE period='day' "
                    "AND (symbol LIKE 'sh%' OR symbol LIKE 'sz%' OR symbol LIKE 'bj%')"):
                s = str(sym).strip().lower()
                if s:
                    symbols.add(s)
            kc.close()
        except Exception as e:
            log(f"读取 ETF 池失败: {e}")
    return sorted(symbols)


def latest_map(con: sqlite3.Connection) -> dict[str, str]:
    return {str(s): str(d) for s, d in con.execute(
        "SELECT symbol, MAX(dt) FROM bars WHERE period='60' GROUP BY symbol").fetchall()}


def fetch_bars(symbol: str, n: int) -> list[dict]:
    for attempt in range(3):
        try:
            r = requests.get(URL, headers=HEADERS, timeout=25, params={
                "symbol": symbol, "scale": 60, "ma": "no", "datalen": n})
            arr = r.json()
            if isinstance(arr, list):
                arr.sort(key=lambda x: str(x.get("day") or ""))
                return arr
            if arr is None:
                return []
        except Exception:
            pass
        time.sleep(0.5 * (attempt + 1))
    return []


def choose_n(latest: str | None, today: datetime, force_full: bool) -> int:
    if force_full or not latest:
        return 1023
    try:
        d = datetime.strptime(latest[:10], "%Y-%m-%d")
    except Exception:
        return 1023
    gap = (today - d).days
    if gap <= 5:
        return 20
    if gap <= 30:
        return 150
    return 1023


def upsert(con: sqlite3.Connection, symbol: str, arr: list[dict]) -> int:
    rows = []
    for it in arr:
        try:
            dt = str(it.get("day") or "").strip()
            if not dt:
                continue
            rows.append((
                symbol, "60", dt,
                float(it["open"]), float(it["high"]),
                float(it["low"]), float(it["close"]),
                float(it.get("volume") or 0),
            ))
        except Exception:
            continue
    if rows:
        con.executemany(
            "INSERT OR REPLACE INTO bars(symbol,period,dt,o,h,l,c,v) "
            "VALUES(?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="强制每只拉 1023 根")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 只（测试用）")
    ap.add_argument("--workers", type=int, default=WORKERS)
    args = ap.parse_args()
    if not is_trading_day():
        log("非交易日，跳过 60 分钟 K 线采集")
        return 0

    t0 = time.time()
    log(f"===== 全市场 60 分钟 K 线采集开始（full={args.full}, limit={args.limit}, workers={args.workers}）=====")
    symbols = load_symbols()
    if args.limit:
        symbols = symbols[: args.limit]
    if not symbols:
        log("股票池为空，退出")
        return 1
    log(f"股票/ETF 池 {len(symbols)} 只")

    con = sqlite3.connect(KLINE_DB, timeout=60)
    init_bars_table(con)
    latest = latest_map(con)
    today = datetime.now()

    ok = fail = wrote = 0
    done = 0
    chunk_size = 200
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        for start in range(0, len(symbols), chunk_size):
            chunk = symbols[start:start + chunk_size]
            fut_map = {}
            for sym in chunk:
                n = choose_n(latest.get(sym), today, args.full)
                fut_map[ex.submit(fetch_bars, sym, n)] = (sym, n)
            for fut in as_completed(fut_map):
                sym, n = fut_map.pop(fut)
                done += 1
                try:
                    arr = fut.result()
                    if not arr:
                        fail += 1
                    else:
                        w = upsert(con, sym, arr)
                        if w:
                            wrote += w
                            ok += 1
                        else:
                            fail += 1
                except Exception as e:
                    fail += 1
                    if fail <= 5:
                        log(f"  [{sym}] 异常: {e}")
                if done % 100 == 0:
                    con.commit()
                    log(f"  进度 {done}/{len(symbols)} 成功 {ok} 失败 {fail} 写入 {wrote:,} 行 耗时 {time.time()-t0:.0f}s")
            con.commit()
    con.commit()
    try:
        total60 = con.execute("SELECT COUNT(*) FROM bars WHERE period='60'").fetchone()[0]
        stock60 = con.execute(
            "SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(dt), MAX(dt) FROM bars "
            "WHERE period='60' AND (symbol LIKE 'sh%' OR symbol LIKE 'sz%' OR symbol LIKE 'bj%')"
        ).fetchone()
        total_all = con.execute("SELECT COUNT(*) FROM bars").fetchone()[0]
    except Exception:
        total60 = stock60 = total_all = None
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception:
        pass
    con.close()
    log(f"完成：成功 {ok} 失败 {fail} 写入 {wrote:,} 行（股票/ETF 60分总 {stock60[0] if stock60 else 0:,} 行 / {stock60[1] if stock60 else 0} 只，全库60分 {total60}，全库 {total_all}），耗时 {time.time()-t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
