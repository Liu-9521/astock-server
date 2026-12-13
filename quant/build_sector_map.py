# -*- coding: utf-8 -*-
"""
构建「股票代码 -> 行业板块」映射，存进 screener.db 的 sector 表。

数据源：新浪行业分类
  1) http://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php  -> 49 个板块 key + 名称
  2) Market_Center.getHQNodeData?node=<key>&page=N&num=100   -> 板块成分股
"""
import re
import json
import sqlite3
import time
import requests

DB = "/home/astock/.dsh/dsh_wechat/quant/screener.db"
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
HY_URL = "http://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php"
NODE_URL = "http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"


def log(m):
    print(m, flush=True)


def fetch_sectors():
    """返回 [(key, 板块名, 成分数), ...]"""
    r = requests.get(HY_URL, headers=H, timeout=20)
    r.encoding = "gbk"
    m = re.search(r"=\s*(\{.*\})", r.text, re.S)
    if not m:
        raise RuntimeError("newSinaHy.php 解析失败")
    d = json.loads(m.group(1))
    out = []
    for key, val in d.items():
        parts = val.split(",")
        if len(parts) < 3:
            continue
        name = parts[1].strip()
        try:
            cnt = int(parts[2])
        except Exception:
            cnt = 0
        out.append((key, name, cnt))
    return out


def fetch_members(key, max_pages=20):
    out = []
    for pg in range(1, max_pages + 1):
        p = {"page": pg, "num": 100, "sort": "symbol", "asc": 1,
             "node": key, "symbol": "", "_s_r_a": "page"}
        try:
            d = requests.get(NODE_URL, params=p, headers=H, timeout=20).json()
        except Exception:
            break
        if not isinstance(d, list) or not d:
            break
        for x in d:
            sym = str(x.get("symbol") or "")
            code = str(x.get("code") or "")
            if not code and len(sym) >= 8:
                code = sym[2:]
            if code:
                out.append((code, sym, str(x.get("name") or "")))
        if len(d) < 100:
            break
    return out


def main():
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE IF NOT EXISTS sector (
        code TEXT PRIMARY KEY,
        symbol TEXT,
        name TEXT,
        sector TEXT,
        ts TEXT
    )""")
    con.commit()

    sectors = fetch_sectors()
    log(f"板块目录 {len(sectors)} 个")

    # 成分数小的先处理：小板块更精确，先到先得
    sectors.sort(key=lambda x: x[2])

    total_new = 0
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    for i, (key, name, cnt) in enumerate(sectors, 1):
        members = fetch_members(key)
        added = 0
        for code, sym, nm in members:
            cur = con.execute("INSERT OR IGNORE INTO sector(code,symbol,name,sector,ts) VALUES(?,?,?,?,?)",
                              (code, sym, nm, name, ts))
            added += cur.rowcount
        total_new += added
        log(f"  [{i:2d}/{len(sectors)}] {name:<10} 成分 {len(members):>4}  新增 {added:>4}  累计 {total_new}")
        time.sleep(0.15)
    con.commit()

    n_total = con.execute("SELECT COUNT(*) FROM sector").fetchone()[0]
    n_by_sector = con.execute("SELECT sector, COUNT(*) FROM sector GROUP BY sector ORDER BY 2 DESC").fetchall()
    log("")
    log(f"映射表共 {n_total} 只")
    log("板块分布 Top15:")
    for s, c in n_by_sector[:15]:
        log(f"  {s:<10} {c:>4}")
    con.close()


if __name__ == "__main__":
    main()
