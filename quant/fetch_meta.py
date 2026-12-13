# -*- coding: utf-8 -*-
"""
给股票补齐「申万行业板块」和「主营业务（对应产品）」。

数据源（都是新浪 F10，不需要登录）：
  行业: http://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpOtherInfo/stockid/<code>/menu_num/2.phtml
  主营: http://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpInfo/stockid/<code>.phtml
"""
import re
import time
import sqlite3
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

DB = "/home/astock/.dsh/dsh_wechat/quant/screener.db"
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

IND_URL = "http://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpOtherInfo/stockid/{}/menu_num/2.phtml"
MAIN_URL = "http://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpInfo/stockid/{}.phtml"

RE_IND = re.compile(r"同行业个股\s+(\S+)\s+点击查看")
RE_MAIN = re.compile(r"主营业务[：:]\s*(.{4,300}?)(?:↑|经营范围|客户服务热线|$)")


def _text(html):
    s = re.sub(r"<script.*?</script>", " ", html or "", flags=re.S)
    s = re.sub(r"<style.*?</style>", " ", s, flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"[\u3000\xa0]+", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _short_main(txt):
    t = _text(txt)
    if not t:
        return ""
    t = t.split("。")[0]
    for pre in ("主营", "主要从事", "公司主要从事", "本集团主要从事"):
        if t.startswith(pre):
            t = t[len(pre):]
            break
    t = re.sub(r"[（(][^）)]*[）)]", "", t).strip(" ，,;；:")
    if len(t) > 26:
        parts = re.split(r"[，,;；、]", t)
        acc = ""
        for p in parts:
            if len(acc) + len(p) > 26:
                break
            acc += (("、" if acc else "") + p)
        t = acc or t[:26]
    return t.strip()


def fetch_one(code):
    ind = ""
    main = ""
    try:
        r = requests.get(IND_URL.format(code), headers=H, timeout=12)
        r.encoding = "gbk"
        m = RE_IND.search(_text(r.text))
        if m:
            ind = m.group(1).strip()
    except Exception:
        pass
    try:
        r = requests.get(MAIN_URL.format(code), headers=H, timeout=12)
        r.encoding = "gbk"
        m = RE_MAIN.search(_text(r.text))
        if m:
            main = _short_main(m.group(1))
    except Exception:
        pass
    return code, ind, main


def ensure_meta(con, codes, workers=6, log=print):
    con.execute("""CREATE TABLE IF NOT EXISTS meta (
        code TEXT PRIMARY KEY, industry TEXT, product TEXT, ts TEXT
    )""")
    con.commit()

    codes = [str(c) for c in codes if c]
    have = {}
    for i in range(0, len(codes), 500):
        chunk = codes[i:i + 500]
        q = "SELECT code, industry, product FROM meta WHERE code IN (%s)" % ",".join("?" * len(chunk))
        for code, ind, prod in con.execute(q, chunk):
            have[code] = {"industry": ind or "", "product": prod or ""}

    missing = [c for c in codes if c not in have or not have[c]["industry"]]
    if not missing:
        log(f"  行业/主营：全部命中缓存（{len(codes)} 只）")
        return have

    log(f"  行业/主营：需抓 {len(missing)} 只（缓存 {len(codes)-len(missing)}）")
    t0 = time.time()
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(fetch_one, c) for c in missing]
        for f in as_completed(futs):
            code, ind, prod = f.result()
            have[code] = {"industry": ind, "product": prod}
            con.execute("INSERT OR REPLACE INTO meta(code,industry,product,ts) VALUES(?,?,?,?)",
                        (code, ind, prod, ts))
            done += 1
            if done % 30 == 0:
                log(f"    {done}/{len(missing)}  {time.time()-t0:.0f}s")
    con.commit()
    log(f"  抓取完成，耗时 {time.time()-t0:.1f}s")
    return have


if __name__ == "__main__":
    import json
    con = sqlite3.connect(DB)
    try:
        d = json.load(open("/home/astock/.dsh/dsh_wechat/quant/screener_result.json", encoding="utf-8"))
        codes = [x["code"] for x in (d.get("top") or [])[:30]]
    except Exception:
        codes = ["600519", "002242", "002945", "601658", "000651"]
    meta = ensure_meta(con, codes)
    print()
    ok = 0
    for c in codes[:30]:
        m = meta.get(c, {})
        if m.get("industry"):
            ok += 1
        print(f"  {c}  {m.get('industry','?'):<12} {m.get('product','?')}")
    print(f"\n  有行业 {ok}/{len(codes)}")
    con.close()
