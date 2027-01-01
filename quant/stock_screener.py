#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全市场选股扫描

第一步：拉全部 A 股日线（新浪），本地 SQLite 缓存
第二步：筛选 MA20 > MA60 > MA185（多头排列）
第三步：对合格股票打分（技术面 + 板块共振 + 连续入选 + 量能确认）
第四步：输出 screener_result.json，供网页与推送使用

用法：
  python3 stock_screener.py            # 增量更新 + 选股
  python3 stock_screener.py --full     # 全量重拉（首次或修数据）
  python3 stock_screener.py --top 40   # 输出前 40 只
  python3 stock_screener.py --no-meta  # 跳过行业/主营抓取（调试用）
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import requests

from fetch_meta import ensure_meta

BASE = Path(__file__).resolve().parent
DB = BASE / "screener.db"
OUT = BASE / "screener_result.json"
LOG = BASE / "screener.log"
HIST = BASE / "screener_history.json"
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

# ── 加分规则（技术分之外） ──
SECTOR_MIN = 3        # 同板块至少几只算「板块共振」
STREAK_MIN = 3        # 连续在榜几天算「趋势确认」
VOL_CONFIRM = 1.5     # 当日量 / 20 日均量 超过这个倍数算「量能确认」

HIST_KEEP_DAYS = 60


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


# ────────────────────────── 抓取 ──────────────────────────

def fetch_stock_list() -> list[tuple[str, str, str]]:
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


def fetch_kline60(symbol: str, n: int = 200) -> list:
    """新浪 60 分钟 K 线（scale=60，单位分钟）。"""
    for attempt in range(3):
        try:
            r = requests.get(KLINE_URL, headers=H, timeout=20, params={
                "symbol": symbol, "scale": 60, "ma": "no", "datalen": n})
            arr = r.json()
            if isinstance(arr, list):
                arr.sort(key=lambda x: str(x.get("day") or ""))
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


def eval_60m(arr):
    """60 分钟趋势判断：MA5>MA10>MA20>MA60=多头；MA20>MA60 且站上 MA20=偏多；
    MA20<MA60=空头；其余震荡/数据不足。"""
    closes = []
    for it in arr or []:
        try:
            closes.append(float(it["close"]))
        except Exception:
            continue
    if len(closes) < 60:
        return {"m60_trend": "数据不足", "m60_ma5": None, "m60_ma10": None,
                "m60_ma20": None, "m60_ma60": None, "m60_close": None}
    m5, m10, m20, m60 = ma(closes, 5), ma(closes, 10), ma(closes, 20), ma(closes, 60)
    last = closes[-1]
    if m5 > m10 > m20 > m60:
        trend = "多头"
    elif m20 > m60 and last > m20:
        trend = "偏多"
    elif m20 < m60:
        trend = "空头"
    else:
        trend = "震荡"
    return {"m60_trend": trend, "m60_ma5": round(m5, 2), "m60_ma10": round(m10, 2),
            "m60_ma20": round(m20, 2), "m60_ma60": round(m60, 2),
            "m60_close": round(last, 2)}


def evaluate(code, name, rows):
    """rows: [(date, open, high, low, close, volume)] 升序"""
    if len(rows) < 190:
        return None
    closes = [r[4] for r in rows]
    vols = [r[5] for r in rows]
    highs = [r[2] for r in rows]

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

    # ① 距离 MA20
    d20 = (last - m20) / m20 * 100
    if -3 <= d20 <= 1.5:
        score += 32
        tags.append("贴MA20")
    elif 1.5 < d20 <= 5:
        score += 20
        tags.append("略高MA20")
    elif 5 < d20 <= 10:
        score += 8
        tags.append("偏离MA20")
    elif d20 > 10:
        score -= 6
        tags.append("远离MA20")
    elif -6 < d20 < -3:
        score += 12
        tags.append("回踩MA20")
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
            tags.append(f"RSI{rs:.0f}")
        elif 30 <= rs < 38:
            score += 12
        elif 55 < rs <= 68:
            score += 6
        elif rs > 72:
            score -= 10
            tags.append(f"RSI{rs:.0f}热")
        elif rs < 30:
            score -= 5
            tags.append(f"RSI{rs:.0f}超卖")

    # ④ 量能：5日均量/20日均量（缩量回调好）
    v5 = sum(vols[-5:]) / 5
    v20 = sum(vols[-20:]) / 20
    vr = v5 / v20 if v20 else 1

    # ⑤ 当日量 / 20日均量（量能确认）
    vol_day = vols[-1] / v20 if v20 else 1

    if vr < 0.8:
        score += 15
        tags.append("缩量")
    elif vr < 1.0:
        score += 8
    elif vr > 1.8:
        score += 5 if chg5 > 0 else -8
        tags.append("放量")

    # ⑥ 短期形态
    if chg5 > 0 and last > m20:
        score += 8
        tags.append("5日上涨")
    elif chg5 < -6:
        score -= 6
        tags.append("5日急跌")

    # ⑦ 回撤位置
    h60 = max(highs[-60:])
    dd = (last / h60 - 1) * 100 if h60 else 0
    if -18 <= dd <= -3:
        score += 10
        tags.append("健康回调")
    elif dd > -3:
        score += 3
    elif dd < -25:
        score -= 8
        tags.append("深度回撤")

    # ⑧ 长线支撑
    d185 = (last - m185) / m185 * 100
    if d185 < 5:
        score += 8
        tags.append("近长线支撑")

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
        "vol_day": round(vol_day, 2),
        "chg5": round(chg5, 2),
        "chg20": round(chg20, 2),
        "drawdown60": round(dd, 2),
        "score": int(score),
        "base_score": int(score),
        "tags": tags,
    }


def grade(score):
    if score >= 118:
        return "强买点"
    if score >= 100:
        return "较好"
    if score >= 82:
        return "观察"
    return "趋势在"


# ────────────────────────── 历史（连续入选） ──────────────────────────

def load_hist() -> dict:
    try:
        d = json.loads(HIST.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def streak_of(hist: dict, code: str, today: str) -> int:
    """不含今天的连续在榜天数"""
    dates = sorted([d for d in hist if d < today], reverse=True)
    n = 0
    for d in dates:
        if code in hist.get(d, []):
            n += 1
        else:
            break
    return n


def save_hist(hist: dict, today: str, codes: list) -> None:
    hist[today] = sorted(codes)
    keys = sorted(hist.keys())
    if len(keys) > HIST_KEEP_DAYS:
        for k in keys[:-HIST_KEEP_DAYS]:
            hist.pop(k, None)
    try:
        HIST.write_text(json.dumps(hist, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log(f"  写历史失败: {e}")


# ────────────────────────── 主流程 ──────────────────────────

def main():
    if not is_trading_day():
        print("非交易日，跳过选股扫描")
        return
    args = sys.argv[1:]
    full = "--full" in args
    no_meta = "--no-meta" in args
    topn = 120
    if "--top" in args:
        i = args.index("--top")
        if i + 1 < len(args):
            topn = int(args[i + 1])

    t_start = time.time()
    con = init_db()

    log("拉取股票列表…")
    stocks = fetch_stock_list()
    seen = {}
    for c, n, s in stocks:
        seen[c] = (c, n, s)
    stocks = list(seen.values())
    log(f"  共 {len(stocks)} 只")
    save_stocks(con, stocks)

    pool = [(c, n, s) for c, n, s in stocks if "ST" not in n.upper() and "退" not in n]
    log(f"  排除 ST/退市后 {len(pool)} 只")

    log("更新日线数据…")
    done = fail = 0
    t0 = time.time()

    last_map = dict(con.execute("SELECT code, MAX(date) FROM kline GROUP BY code").fetchall())
    log(f"  已有历史数据的股票 {len(last_map)} 只")

    def work(item):
        code, name, sym = item
        ld = last_map.get(code)
        n = FULL_DAYS if (full or not ld) else INC_DAYS
        return code, fetch_kline(sym, n)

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
                log(f"  {i}/{len(pool)}  成功 {done} 失败 {fail}  已用 {(time.time()-t0)/60:.1f} 分")

    log(f"  日线更新完成：成功 {done}，失败 {fail}，耗时 {(time.time()-t0)/60:.1f} 分")

    log("计算指标并筛选…")
    results = []
    for code, name, sym in pool:
        rows = con.execute(
            "SELECT date,open,high,low,close,volume FROM kline WHERE code=? ORDER BY date", (code,)
        ).fetchall()
        ev = evaluate(code, name, rows)
        if ev:
            results.append(ev)

    log(f"  多头排列 {len(results)} 只")

    # ── 抓行业 / 主营业务 ──
    meta = {}
    if not no_meta and results:
        codes = [r["code"] for r in results]
        try:
            meta = ensure_meta(con, codes, workers=WORKERS, log=log)
        except Exception as e:
            log(f"  抓行业失败（继续）: {type(e).__name__}: {e}")

    # ── 60 分钟级别判断 ──
    if results:
        log("计算60分钟级别判断…")
        t60 = time.time()
        sym_by_code = {c: s for c, n, s in pool}
        by_code = {r["code"]: r for r in results}

        def work60(r):
            return r["code"], eval_60m(fetch_kline60(sym_by_code.get(r["code"], "")))

        done60 = 0
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = [ex.submit(work60, r) for r in results]
            for fu in as_completed(futs):
                try:
                    code, m = fu.result()
                except Exception:
                    continue
                if code in by_code:
                    by_code[code].update(m)
                    done60 += 1
                if done60 and done60 % 100 == 0:
                    log(f"  60分钟 {done60}/{len(results)}  {time.time()-t60:.1f}s")
        log(f"  60分钟判断完成 {done60}/{len(results)} 只，耗时 {time.time()-t60:.1f}s")

    # ── 板块共振 ──
    sector_cnt = Counter()
    for r in results:
        m = meta.get(r["code"]) or {}
        r["sector"] = m.get("industry") or ""
        r["product"] = m.get("product") or ""
        if r["sector"]:
            sector_cnt[r["sector"]] += 1

    # ── 连续入选 ──
    today = datetime.now().strftime("%Y-%m-%d")
    hist = load_hist()

    for r in results:
        bonus = 0
        extra = []

        c = sector_cnt.get(r["sector"], 0) if r["sector"] else 0
        r["sector_count"] = c
        # 板块共振：数量越多越说明是板块行情，但过多代表拥挤，递减给分
        if 3 <= c <= 5:
            bonus += 8
            extra.append(f"板块共振×{c}")
        elif 6 <= c <= 10:
            bonus += 5
            extra.append(f"板块共振×{c}")
        elif c > 10:
            bonus += 2
            extra.append(f"板块拥挤×{c}")

        st = streak_of(hist, r["code"], today) + 1
        r["streak"] = st
        if st >= STREAK_MIN:
            bonus += 8
            extra.append(f"连续{st}天")
        elif st == 2:
            bonus += 4
            extra.append("连续2天")

        if r["vol_day"] >= VOL_CONFIRM:
            bonus += 8
            extra.append(f"量能×{r['vol_day']:.1f}")

        m60 = r.get("m60_trend")
        if m60 == "多头":
            bonus += 10
            extra.append("60分多头")
        elif m60 == "偏多":
            bonus += 5
            extra.append("60分偏多")
        elif m60 == "空头":
            bonus -= 15
            extra.append("60分空头")

        r["bonus"] = bonus
        r["score"] = r["base_score"] + bonus
        r["tags"] = extra + r["tags"]
        r["grade"] = grade(r["score"])

    results.sort(key=lambda x: (-x["score"], -x["base_score"], x["code"]))
    qualified = len(results)
    top = results[:topn]

    # 板块统计（只看合格池）
    sector_top = [{"sector": s, "count": c} for s, c in sector_cnt.most_common(8)]

    # 今日涨停板块（供推送摘要用；页面另有实时接口）
    limitup_top = []
    limitup_count = 0
    try:
        from limitup import get_limit_up
        lu = get_limit_up(force=True)
        limitup_count = int(lu.get("count") or 0)
        limitup_top = [{"sector": s["sector"], "count": s["count"]}
                       for s in (lu.get("sectors") or [])[:8]]
    except Exception as e:
        log(f"  涨停板块统计失败: {type(e).__name__}: {e}")

    out = {
        "date": today,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "scanned": len(pool),
        "qualified": qualified,
        "sector_top": sector_top,
        "limitup_count": limitup_count,
        "limitup_top": limitup_top,
        "top": top,
        "all": results,
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    save_hist(hist, today, [r["code"] for r in results])

    log(f"  已写入 {OUT}")
    log(f"总耗时 {(time.time()-t_start)/60:.1f} 分钟")

    # ── 控制台摘要 ──
    print("\n" + "=" * 96)
    print(f"  选股结果  {today}   扫描 {len(pool)} 只，多头排列 {qualified} 只")
    print("=" * 96)
    if sector_top:
        print("  板块分布: " + "  ".join(f"{x['sector']}×{x['count']}" for x in sector_top[:8]))
        print("-" * 96)
    print(f"{'代码':<8}{'名称':<9}{'板块':<11}{'现价':>8}{'距MA20':>8}{'量能':>6}{'分':>5}{'基础':>5}{'加':>4}  标签")
    print("-" * 96)
    for r in top[:40]:
        nm = r["name"][:8]
        sec = (r.get("sector") or "-")[:10]
        print(f"{r['code']:<8}{nm:<9}{sec:<11}{r['close']:>8.2f}"
              f"{r['dist_ma20']:>7.1f}%{r['vol_day']:>6.2f}{r['score']:>5}"
              f"{r['base_score']:>5}{r['bonus']:>4}  {'/'.join(r['tags'][:3])}")
    print("=" * 96)
    con.close()


if __name__ == "__main__":
    main()
