#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全市场选股扫描

第一步：拉全部 A 股日线（新浪），本地 SQLite 缓存
第二步：筛选 MA20 > MA60 > MA185（多头排列）
第三步：对合格股票打分，判断当前是否适合买入
第四步：输出 screener_result.json，供网页与推送使用

用法：
  python3 stock_screener.py            # 增量更新 + 选股
  python3 stock_screener.py --full     # 全量重拉（首次或修数据）
  python3 stock_screener.py --top 40   # 输出前 40 只
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
DB = BASE / "screener.db"
OUT = BASE / "screener_result.json"
LOG = BASE / "screener.log"

H = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Referer": "https://finance.sina.com.cn",
}
LIST_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            "Market_Center.getHQNodeData")
KLINE_URL = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
             "CN_MarketData.getKLineData")

WORKERS = 6
FULL_DAYS = 260
INC_DAYS = 12


def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ────────────────────────── 数据库 ──────────────────────────

def init_db() -> sqlite3.Connection:
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("""CREATE TABLE IF NOT EXISTS stock(
        code TEXT PRIMARY KEY, name TEXT, symbol TEXT, updated TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS kline(
        code TEXT, date TEXT, open REAL, high REAL, low REAL,
        close REAL, volume REAL, PRIMARY KEY(code, date))""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_kline_code ON kline(code)")
    con.commit()
    return con


def save_stocks(con, rows) -> None:
    con.executemany(
        "INSERT INTO stock(code,name,symbol,updated) VALUES(?,?,?,?) "
        "ON CONFLICT(code) DO UPDATE SET name=excluded.name, symbol=excluded.symbol, updated=excluded.updated",
        [(c, n, s, datetime.now().strftime("%Y-%m-%d")) for c, n, s in rows],
    )
    con.commit()


def save_klines(con, code: str, arr) -> int:
    rows = []
    for it in arr:
        try:
            rows.append((code, it["day"][:10], float(it["open"]), float(it["high"]),
                         float(it["low"]), float(it["close"]), float(it["volume"])))
        except Exception:
            continue
    if rows:
        con.executemany(
            "INSERT INTO kline(code,date,open,high,low,close,volume) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(code,date) DO UPDATE SET open=excluded.open, high=excluded.high, "
            "low=excluded.low, close=excluded.close, volume=excluded.volume",
            rows,
        )
        con.commit()
    return len(rows)


def last_date(con, code: str) -> str | None:
    cur = con.execute("SELECT MAX(date) FROM kline WHERE code=?", (code,))
    r = cur.fetchone()
    return r[0] if r else None


# ────────────────────────── 抓取 ──────────────────────────

def fetch_stock_list() -> list[tuple[str, str, str]]:
    """返回 [(code, name, symbol)]，翻页拉全 A 股"""
    rows = []
    for page in range(1, 90):
        ok = False
        for attempt in range(3):
            try:
                r = requests.get(LIST_URL, headers=H, timeout=20, params={
                    "page": page, "num": 100, "sort": "symbol", "asc": 1, "node": "hs_a"})
                arr = r.json()
                if arr is None:
                    return rows
                for it in arr:
                    c = str(it.get("code") or "").strip()
                    n = str(it.get("name") or "").strip()
                    s = str(it.get("symbol") or "").strip()
                    if c and n and s:
                        rows.append((c, n, s))
                ok = True
                break
            except Exception:
                time.sleep(0.8 * (attempt + 1))
        if not ok:
            log(f"  列表第 {page} 页失败，跳过")
        time.sleep(0.04)
    return rows


def fetch_kline(symbol: str, n: int) -> list:
    for attempt in range(3):
        try:
            r = requests.get(KLINE_URL, headers=H, timeout=20, params={
                "symbol": symbol, "scale": 240, "ma": "no", "datalen": n})
            arr = r.json()
            if isinstance(arr, list):
                return arr
        except Exception:
            time.sleep(0.4 * (attempt + 1))
    return []


# ────────────────────────── 指标 ──────────────────────────

def ma(vals, n):
    if len(vals) < n:
        return None
    return sum(vals[-n:]) / n


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(-n, 0):
        d = closes[i] - closes[i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    if losses == 0:
        return 100.0
    rs = gains / losses
    return round(100 - 100 / (1 + rs), 1)


def evaluate(code, name, rows):
    """rows: [(date, open, high, low, close, volume)] 升序"""
    if len(rows) < 190:
        return None
    closes = [r[4] for r in rows]
    vols = [r[5] for r in rows]
    highs = [r[2] for r in rows]
    lows = [r[3] for r in rows]

    m20, m60, m185 = ma(closes, 20), ma(closes, 60), ma(closes, 185)
    if not (m20 and m60 and m185):
        return None
    if not (m20 > m60 > m185):
        return None

    last = closes[-1]
    chg5 = (last / closes[-6] - 1) * 100 if len(closes) > 6 else 0
    chg20 = (last / closes[-21] - 1) * 100 if len(closes) > 21 else 0

    score = 0
    tags = []

    # ① 距离 MA20（越贴近支撑越好）
    d20 = (last - m20) / m20 * 100
    if -3 <= d20 <= 1.5:
        score += 32
        tags.append("贴MA20")
    elif 1.5 < d20 <= 5:
        score += 20
        tags.append("略高于MA20")
    elif 5 < d20 <= 10:
        score += 8
        tags.append("偏离MA20")
    elif d20 > 10:
        score -= 6
        tags.append("远离MA20")
    elif -6 < d20 < -3:
        score += 12
        tags.append("回踩MA20下方")
    else:
        score -= 15
        tags.append("跌破MA20")

    # ② 距离 MA60
    d60 = (last - m60) / m60 * 100
    if -3 <= d60 <= 2:
        score += 22
        tags.append("贴MA60")
    elif 2 < d60 <= 8:
        score += 10
    elif d60 < -3:
        score -= 8
        tags.append("跌破MA60")

    # ③ RSI
    rs = rsi(closes)
    if rs is not None:
        if 38 <= rs <= 55:
            score += 20
            tags.append(f"RSI{rs:.0f}温和")
        elif 30 <= rs < 38:
            score += 12
            tags.append(f"RSI{rs:.0f}偏低")
        elif 55 < rs <= 68:
            score += 6
        elif rs > 72:
            score -= 10
            tags.append(f"RSI{rs:.0f}过热")
        elif rs < 30:
            score -= 5
            tags.append(f"RSI{rs:.0f}超卖")

    # ④ 量能：缩量回调最好
    v5 = sum(vols[-5:]) / 5
    v20 = sum(vols[-20:]) / 20
    vr = v5 / v20 if v20 else 1
    if vr < 0.8:
        score += 15
        tags.append("缩量")
    elif vr < 1.0:
        score += 8
    elif vr > 1.8:
        score += 5 if chg5 > 0 else -8
        tags.append("放量")

    # ⑤ 短期形态
    if chg5 > 0 and last > m20:
        score += 8
        tags.append("5日上涨")
    elif chg5 < -6:
        score -= 6
        tags.append("5日急跌")

    # ⑥ 回撤位置（距 60 日高点）
    h60 = max(highs[-60:])
    dd = (last / h60 - 1) * 100 if h60 else 0
    if -18 <= dd <= -3:
        score += 10
        tags.append("健康回调")
    elif dd > -3:
        score += 3
        tags.append("接近新高")
    elif dd < -25:
        score -= 8
        tags.append("深度回撤")

    # ⑦ 位置：是否在 MA185 附近（长线支撑）
    d185 = (last - m185) / m185 * 100
    if d185 < 5:
        score += 8
        tags.append("贴近长线支撑")

    return {
        "code": code,
        "name": name,
        "close": round(last, 2),
        "ma20": round(m20, 2),
        "ma60": round(m60, 2),
        "ma185": round(m185, 2),
        "dist_ma20": round(d20, 2),
        "dist_ma60": round(d60, 2),
        "dist_ma185": round(d185, 2),
        "rsi": rs,
        "vol_ratio": round(vr, 2),
        "chg5": round(chg5, 2),
        "chg20": round(chg20, 2),
        "drawdown60": round(dd, 2),
        "score": int(score),
        "tags": tags,
    }


def grade(score):
    if score >= 100:
        return "强买点"
    if score >= 85:
        return "较好"
    if score >= 70:
        return "观察"
    return "趋势在"


# ────────────────────────── 主流程 ──────────────────────────

def main():
    args = sys.argv[1:]
    full = "--full" in args
    topn = 120
    if "--top" in args:
        i = args.index("--top")
        if i + 1 < len(args):
            topn = int(args[i + 1])

    t_start = time.time()
    con = init_db()

    log("拉取股票列表…")
    stocks = fetch_stock_list()
    # 去重
    seen = {}
    for c, n, s in stocks:
        seen[c] = (c, n, s)
    stocks = list(seen.values())
    log(f"  共 {len(stocks)} 只")
    save_stocks(con, stocks)

    # 过滤：ST、退市、北交所（可选）
    pool = [(c, n, s) for c, n, s in stocks if "ST" not in n.upper() and "退" not in n]
    log(f"  排除 ST/退市后 {len(pool)} 只")

    log("更新日线数据…")
    done = fail = 0
    t0 = time.time()
    lock_rows = []

    # 主线程先取最后日期：sqlite 连接不能跨线程使用
    last_map = dict(con.execute("SELECT code, MAX(date) FROM kline GROUP BY code").fetchall())
    log(f"  已有历史数据的股票 {len(last_map)} 只")

    def work(item):
        code, name, sym = item
        ld = last_map.get(code)
        if full or not ld:
            n = FULL_DAYS
        else:
            n = INC_DAYS
        arr = fetch_kline(sym, n)
        return code, arr

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(work, it): it for it in pool}
        for i, fu in enumerate(as_completed(futs), 1):
            try:
                code, arr = fu.result()
            except Exception as e:
                fail += 1
                if fail <= 3:
                    log(f"  异常样例: {type(e).__name__}: {e}")
                continue
            if not arr:
                fail += 1
            else:
                save_klines(con, code, arr)
                done += 1
            if i % 500 == 0:
                el = time.time() - t0
                log(f"  {i}/{len(pool)}  成功 {done} 失败 {fail}  已用 {el/60:.1f} 分")

    log(f"  日线更新完成：成功 {done}，失败 {fail}，耗时 {(time.time()-t0)/60:.1f} 分")

    log("计算指标并筛选…")
    results = []
    for code, name, sym in pool:
        cur = con.execute(
            "SELECT date,open,high,low,close,volume FROM kline WHERE code=? ORDER BY date", (code,))
        rows = cur.fetchall()
        ev = evaluate(code, name, rows)
        if ev:
            results.append(ev)

    results.sort(key=lambda x: -x["score"])
    qualified = len(results)
    top = results[:topn]

    out = {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "scanned": len(pool),
        "qualified": qualified,
        "top": top,
        "all": results,          # 全部合格标的，供监控联动使用
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    log(f"  多头排列（MA20>MA60>MA185）合计 {qualified} 只")
    log(f"  已写入 {OUT}")
    log(f"总耗时 {(time.time()-t_start)/60:.1f} 分钟")

    print("\n" + "=" * 72)
    print(f"  选股结果  {out['date']}   扫描 {len(pool)} 只，多头排列 {qualified} 只")
    print("=" * 72)
    print(f"{'代码':<8}{'名称':<10}{'现价':>8}{'MA20':>8}{'距MA20':>8}{'RSI':>6}{'分':>5}  标签")
    print("-" * 72)
    for r in top[:40]:
        nm = r["name"][:8]
        print(f"{r['code']:<8}{nm:<10}{r['close']:>8.2f}{r['ma20']:>8.2f}"
              f"{r['dist_ma20']:>7.1f}%{str(r['rsi'] or '-'):>6}{r['score']:>5}  {'/'.join(r['tags'][:3])}")
    print("=" * 72)


if __name__ == "__main__":
    main()
