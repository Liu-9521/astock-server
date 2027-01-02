#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期货信息日报：抓取行情策略、产区天气、财经要闻和基本面入口，每天生成页面数据。"""
from __future__ import annotations

import html
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

import requests

BASE = Path(__file__).resolve().parent
OUT_DIR = BASE / "futures_info"
DAILY_DIR = OUT_DIR / "daily"
LATEST = OUT_DIR / "latest.json"
LOCAL_STATE_URL = "http://127.0.0.1:8084/api/state"

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
}
SINA_HEADERS = {**UA, "Referer": "https://finance.sina.com.cn"}
HTML_HEADERS = {
    **UA,
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://www.100ppi.com/",
}
JIN10_HEADERS = {
    **UA,
    "x-app-id": "bVBF4FyRTn5NJF5n",
    "x-version": "1.0.0",
    "Origin": "https://www.jin10.com",
    "Referer": "https://www.jin10.com/",
}

CITIES = [
    ("哈尔滨", "黑龙江", 45.8038, 126.5349),
    ("长春", "吉林", 43.8171, 125.3235),
    ("沈阳", "辽宁", 41.8057, 123.4315),
    ("郑州", "河南", 34.7466, 113.6254),
    ("济南", "山东", 36.6512, 117.1201),
    ("石家庄", "河北", 38.0428, 114.5149),
]

NEWS_KEYWORDS = [
    "玉米", "豆粕", "菜粕", "大豆", "美豆", "粮油", "粮食", "储备", "收储",
    "中储粮", "拍卖", "生猪", "饲料", "USDA", "关税", "期货", "螺纹钢", "钢材",
    "钢铁", "铁矿石", "焦炭", "PVC", "聚氯乙烯", "电石", "烧碱", "小麦", "稻谷",
    "棕榈油", "豆油", "菜籽", "淀粉",
]

FUNDAMENTALS = [
    {
        "title": "玉米",
        "color": "#d9a441",
        "points": [
            "供给：东北/华北产量、产区天气、进口、储备收购与拍卖",
            "需求：生猪存栏、饲料需求、深加工开机和库存",
            "季节性：新粮上市压力、春节前后备货、青黄不接",
            "盘面关注：主力换月、基差、仓单、锦州港/广东港价格",
        ],
    },
    {
        "title": "豆粕 / 菜粕",
        "color": "#4f9d69",
        "points": [
            "成本端：美豆、巴西/阿根廷大豆产量、进口到港与压榨利润",
            "供给：油厂开机率、豆粕/菜粕库存、菜籽进口",
            "需求：生猪和水产养殖、饲料配方替代",
            "关注：USDA 供需报告、大豆到港、油粕比",
        ],
    },
    {
        "title": "螺纹钢 / 黑色",
        "color": "#c05746",
        "points": [
            "供给：高炉/电炉开工、粗钢产量、钢厂利润",
            "需求：地产新开工、基建、制造业用钢、出口",
            "库存：螺纹钢社库/厂库、铁矿港口库存",
            "关注：环保限产、宏观政策、铁矿石和焦炭成本",
        ],
    },
    {
        "title": "PVC / 化工",
        "color": "#5b8def",
        "points": [
            "供给：电石法/乙烯法开工、检修和新增产能",
            "需求：地产型材、管材、出口订单",
            "成本：电石、烧碱、电价、原油与乙烯",
            "关注：厂库/社库、基差、出口和房地产数据",
        ],
    },
]

OFFICIAL_LINKS = [
    {"name": "大连商品交易所", "desc": "合约规则、仓单、持仓、公告", "url": "http://www.dce.com.cn/"},
    {"name": "农业农村部", "desc": "农产品供需形势、月度报告", "url": "http://www.moa.gov.cn/"},
    {"name": "国家粮油信息中心", "desc": "粮油供需与价格信息", "url": "http://www.grain.gov.cn/"},
    {"name": "中储粮", "desc": "收购、拍卖、轮换公告", "url": "https://www.sinograin.com.cn/"},
    {"name": "USDA WASDE", "desc": "全球农产品供需报告", "url": "https://www.usda.gov/oce/commodity/wasde"},
    {"name": "生意社 · 玉米", "desc": "玉米现货与产业链行情", "url": "https://www.100ppi.com/sf/1077.html"},
    {"name": "中央气象台", "desc": "国内天气预报与预警", "url": "https://www.nmc.cn/"},
]


def _get_json(url, params=None, headers=None, timeout=15):
    for i in range(2):
        try:
            r = requests.get(url, params=params, headers=headers or UA, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if i == 1:
                raise
            time.sleep(1)


def fetch_state():
    try:
        d = _get_json(LOCAL_STATE_URL, timeout=12)
        account = d.get("account") or {}
        quotes = []
        for q in d.get("quotes") or []:
            quotes.append({
                "contract": q.get("contract"),
                "name": q.get("name"),
                "main": q.get("main"),
                "price": q.get("price"),
                "chg": q.get("chg"),
                "bias": q.get("bias"),
                "last_signal": q.get("last_signal"),
                "pos_pnl": q.get("pos_pnl"),
                "total_pnl": q.get("total_pnl"),
                "enabled": q.get("enabled"),
                "strategy": q.get("strategy"),
                "period": q.get("period"),
                "params": q.get("params"),
                "stop_win": q.get("stop_win"),
                "stop_loss": q.get("stop_loss"),
            })
        positions = []
        for p in account.get("positions") or []:
            positions.append({
                "label": p.get("label"),
                "main": p.get("main") or p.get("symbol"),
                "symbol": p.get("symbol"),
                "name": p.get("name"),
                "side": p.get("side"),
                "qty": p.get("qty"),
                "open_price": p.get("open_price"),
                "price": p.get("price"),
                "pnl": p.get("pnl"),
                "margin": p.get("margin"),
                "opened": p.get("opened"),
            })
        return {
            "ok": True,
            "strategies": quotes,
            "account": {
                "initial": account.get("initial"),
                "equity": account.get("equity"),
                "realized": account.get("realized"),
                "floating": account.get("floating"),
                "margin": account.get("margin"),
                "available": account.get("available"),
                "risk": account.get("risk"),
                "positions": positions,
            },
            "recent_trades": (d.get("trades") or [])[:8],
        }
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "strategies": [], "account": {}, "recent_trades": []}


def fetch_city(city_row):
    city, province, lat, lon = city_row
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,weather_code",
        "current": "temperature_2m,weather_code",
        "timezone": "Asia/Shanghai",
        "forecast_days": 3,
    }
    try:
        d = _get_json("https://api.open-meteo.com/v1/forecast", params=params, timeout=20)
        daily = d.get("daily") or {}
        days = []
        for i, ds in enumerate(daily.get("time") or []):
            days.append({
                "date": ds,
                "tmax": (daily.get("temperature_2m_max") or [None] * 9)[i],
                "tmin": (daily.get("temperature_2m_min") or [None] * 9)[i],
                "precip": (daily.get("precipitation_sum") or [None] * 9)[i],
                "precip_prob": (daily.get("precipitation_probability_max") or [None] * 9)[i],
                "code": (daily.get("weather_code") or [None] * 9)[i],
            })
        cur = d.get("current") or {}
        return {
            "city": city, "province": province,
            "current_temp": cur.get("temperature_2m"),
            "current_code": cur.get("weather_code"),
            "days": days,
        }
    except Exception as e:
        return {"city": city, "province": province, "error": f"{type(e).__name__}: {e}", "days": []}


def fetch_weather():
    out = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(fetch_city, c) for c in CITIES]
        for f in as_completed(futs):
            out.append(f.result())
    order = {c[0]: i for i, c in enumerate(CITIES)}
    out.sort(key=lambda x: order.get(x.get("city"), 99))
    return out


def _clean_title(s):
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _classify(text):
    text = text or ""
    rules = [
        ("玉米", ("玉米", "淀粉", "中储粮", "收储", "粮食", "粮油")),
        ("豆粕/大豆", ("豆粕", "大豆", "美豆", "豆油", "棕榈油")),
        ("菜粕", ("菜粕", "菜籽")),
        ("黑色", ("螺纹钢", "钢材", "钢铁", "铁矿石", "焦炭", "焦煤")),
        ("化工", ("PVC", "聚氯乙烯", "电石", "烧碱")),
        ("养殖", ("生猪", "养殖", "饲料")),
        ("宏观", ("关税", "期货", "储备", "拍卖", "USDA")),
    ]
    for cat, kws in rules:
        if any(k in text for k in kws):
            return cat
    return ""


def _news_ok(text):
    return any(k.lower() in (text or "").lower() for k in NEWS_KEYWORDS)


def fetch_sina(page=1, lid=2516):
    try:
        d = _get_json(
            "https://feed.mix.sina.com.cn/api/roll/get",
            params={"pageid": 153, "lid": lid, "num": 100, "page": page},
            headers=SINA_HEADERS, timeout=15,
        )
        items = ((d or {}).get("result") or {}).get("data") or []
        out = []
        for it in items:
            title = _clean_title(it.get("title") or "")
            summary = _clean_title(it.get("summary") or it.get("intro") or "")
            text = title + " " + summary
            if not title or not _news_ok(text):
                continue
            ts = it.get("ctime") or it.get("intime") or ""
            if str(ts).isdigit():
                ts = datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
            out.append({
                "title": title, "url": it.get("url") or it.get("wapurl") or "",
                "source": it.get("media_name") or "新浪财经", "time": str(ts),
                "summary": summary[:220], "category": _classify(text), "src": "sina",
            })
        return out
    except Exception:
        return []


def fetch_jin10():
    try:
        d = _get_json(
            "https://flash-api.jin10.com/get_flash_list",
            params={"channel": "-8200", "vip": "1"},
            headers=JIN10_HEADERS, timeout=12,
        )
        out = []
        for it in (d or {}).get("data") or []:
            data = it.get("data") or {}
            content = _clean_title(data.get("content") or data.get("title") or "")
            if not content or not _news_ok(content):
                continue
            out.append({
                "title": content[:180], "url": "https://www.jin10.com/",
                "source": "金十数据", "time": it.get("time") or "",
                "summary": content[:240], "category": _classify(content) or "宏观", "src": "jin10",
            })
        return out
    except Exception:
        return []


def fetch_100ppi():
    out = []
    try:
        for url in ("https://www.100ppi.com/news/list-16-1.html", "https://www.100ppi.com/"):
            try:
                r = requests.get(url, headers=HTML_HEADERS, timeout=15)
                r.raise_for_status()
                r.encoding = r.apparent_encoding or "utf-8"
                html_text = r.text
            except Exception:
                continue
            for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_text, re.S):
                href, raw = m.group(1), m.group(2)
                title = _clean_title(raw)
                if len(title) < 6 or len(title) > 100:
                    continue
                if not _news_ok(title):
                    continue
                dm = re.search(r"(20\d{2})(\d{2})(\d{2})", href)
                if dm:
                    try:
                        dt = datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))
                        if dt < datetime.now() - timedelta(days=40):
                            continue
                    except ValueError:
                        pass
                if href.startswith("/"):
                    href = "https://www.100ppi.com" + href
                elif not href.startswith("http"):
                    href = "https://www.100ppi.com/" + href.lstrip("./")
                out.append({
                    "title": title, "url": href, "source": "生意社",
                    "time": (f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}" if dm else ""),
                    "summary": "", "category": _classify(title) or "行业", "src": "100ppi",
                })
    except Exception:
        pass
    # 只保留每个链接一次
    seen = set()
    uniq = []
    for x in out:
        key = x["url"]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(x)
    return uniq[:30]


def _page_links(url, source_name, limit=24):
    """解析门户首页的新闻链接（只取标题含关键词的条目）。"""
    out = []
    try:
        r = requests.get(url, headers=HTML_HEADERS, timeout=15)
        r.raise_for_status()
        r.encoding = r.apparent_encoding or "utf-8"
        text = r.text
    except Exception:
        return out
    seen = set()
    skip_words = ("查看全部", "APP", "客户端", "登录", "注册", "下载", "导航",
                  "返回", "首页", "行情中心", "期货行情", "更多>>", "广告")
    for m in re.finditer(
            r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', text, re.S):
        href, raw = m.group(1), m.group(2)
        title = _clean_title(raw)
        if len(title) < 8 or len(title) > 110:
            continue
        if any(x in title for x in skip_words):
            continue
        if not _news_ok(title):
            continue
        href = urljoin(url, href)
        if href in seen:
            continue
        seen.add(href)
        out.append({
            "title": title, "url": href, "source": source_name,
            "time": "", "summary": "", "category": _classify(title) or "行业",
            "src": "web",
        })
        if len(out) >= limit:
            break
    return out


def fetch_eastmoney():
    return _page_links("https://futures.eastmoney.com/", "东方财富期货", limit=24)


def fetch_cnfin():
    return _page_links("https://www.cnfin.com/", "中国金融信息网", limit=12)


def build_report():
    now = datetime.now()
    errors = []
    state = fetch_state()
    if not state.get("ok"):
        errors.append(f"行情接口: {state.get('error')}")
    try:
        weather = fetch_weather()
    except Exception as e:
        weather = []
        errors.append(f"天气: {type(e).__name__}: {e}")

    news = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [
            ex.submit(fetch_sina, 1, 2509),
            ex.submit(fetch_sina, 1, 2516),
            ex.submit(fetch_sina, 1, 2517),
            ex.submit(fetch_jin10),
            ex.submit(fetch_100ppi),
            ex.submit(fetch_eastmoney),
            ex.submit(fetch_cnfin),
        ]
        for f in as_completed(futs):
            try:
                news.extend(f.result() or [])
            except Exception:
                pass
    # 去重、按时间倒序，最多 40 条
    seen = set()
    uniq = []
    for n in news:
        title = (n.get("title") or "").strip()
        if not title:
            continue
        key = title[:60]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(n)
    uniq.sort(key=lambda x: x.get("time") or "", reverse=True)
    news = uniq[:40]
    if not news:
        errors.append("新闻: 暂无匹配条目")

    return {
        "date": now.strftime("%Y-%m-%d"),
        "updated": now.strftime("%Y-%m-%d %H:%M:%S"),
        "generated_ts": int(time.time()),
        "state": state,
        "weather": weather,
        "news": news,
        "news_count": len(news),
        "fundamentals": FUNDAMENTALS,
        "official_links": OFFICIAL_LINKS,
        "errors": errors,
    }


def save_report(report):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    DAILY_DIR.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, ensure_ascii=False, indent=1)
    daily = DAILY_DIR / f"{report['date']}.json"
    daily.write_text(text, encoding="utf-8")
    tmp = LATEST.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(LATEST)
    return daily


def main():
    report = build_report()
    daily = save_report(report)
    print(
        f"期货信息日报已生成: {report['date']} "
        f"策略={len(report['state'].get('strategies') or [])} "
        f"天气城市={len(report['weather'])} 新闻={report['news_count']} "
        f"接口错误={len(report['errors'])} -> {daily}"
    )
    for e in report["errors"]:
        print("  WARN:", e)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
