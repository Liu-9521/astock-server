#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期货自动模拟盘（玉米 / 豆粕 / 螺纹钢，主力合约、夜盘、多空、保证金、策略自动交易）。

数据源：
- 实时：新浪 hq.sinajs.cn（nf_C2701 等主力合约，自动识别换月）
- 日线：新浪 InnerFuturesNewService.getDailyKLine

端口 8084，纯标准库，内存约 30~50MB。

自动交易：每个品种绑定策略（双均线 / RSI / 突破），盘中按日线信号自动开平仓。
"""
from __future__ import annotations

import sys as _sys, os as _os
_sys.path.insert(0, _os.path.expanduser("~/.dsh"))
try:
    from secrets_lib import get as _secret
except Exception:
    def _secret(name, default=""):
        return default

import sys
sys.path.insert(0, '/opt/astock')
from db_log import log_trade

import json
import re
import threading
import time
import datetime
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA_FILE = BASE / "futures_data.json"
PORT = 8084
POLL = 10
KLINE_TTL = 300

QUOTE_URL = "https://hq.sinajs.cn/list={codes}"
KLINE_URL = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}=/"
             "InnerFuturesNewService.getDailyKLine?symbol={sym}")
KLINE_MIN_URL = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}=/"
                 "InnerFuturesNewService.getFewMinLine?symbol={sym}&type={period}")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://finance.sina.com.cn",
}

FUTURES = {
    "C": {"sym": "C0", "prefix": "C", "name": "玉米", "mult": 10, "tick": 1,
          "margin": 0.10, "night": ("21:00", "23:00")},
    "M": {"sym": "M0", "prefix": "M", "name": "豆粕", "mult": 10, "tick": 1,
          "margin": 0.10, "night": ("21:00", "23:00")},
    "RB": {"sym": "RB0", "prefix": "RB", "name": "螺纹钢", "mult": 10, "tick": 1,
           "margin": 0.09, "night": ("21:00", "23:00")},
    # 玉米·60分钟（回测最优：3/15 + MA60 过滤 + 最少持10根 + 1% 止损 + 0.6% 移动止损）
    "C_60": {"sym": "C0", "prefix": "C", "name": "玉米", "label": "玉米·60分",
             "mult": 10, "tick": 1, "margin": 0.10, "night": ("21:00", "23:00")},
    # 同一份玉米合约的第二套策略（日线周期），与 30 分钟版并行对照
    "C_DAY": {"sym": "C0", "prefix": "C", "name": "玉米", "label": "玉米·日线",
              "mult": 10, "tick": 1, "margin": 0.10, "night": ("21:00", "23:00")},
    # 同一份豆粕合约的第二套策略（60 分钟周期），与 30 分钟版并行对照
    "M_60": {"sym": "M0", "prefix": "M", "name": "豆粕", "label": "豆粕·60分",
             "mult": 10, "tick": 1, "margin": 0.10, "night": ("21:00", "23:00")},
    # 菜粕·日线：均线/突破在 14 年回测里全亏，唯有 RSI 均值回归稳健
    "RM": {"sym": "RM0", "prefix": "RM", "name": "菜粕", "label": "菜粕·日线",
           "mult": 10, "tick": 1, "margin": 0.10, "night": ("21:00", "23:00")},
    # 菜粕·60分钟：样本仅 8 个月（新浪分钟线最早只到 2026-03），对照观察用
    "RM_60": {"sym": "RM0", "prefix": "RM", "name": "菜粕", "label": "菜粕·60分",
              "mult": 10, "tick": 1, "margin": 0.10, "night": ("21:00", "23:00")},
    # PVC·日线：17 年 4246 根回测，4/15 快线在 0/40/60 三档过滤下都正；
    # 过滤40 + 4%/2% 实盘口径 160 笔 +30483 回撤 -13688
    "V": {"sym": "V0", "prefix": "V", "name": "PVC", "label": "PVC·日线",
          "mult": 5, "tick": 1, "margin": 0.08, "night": ("21:00", "23:00")},
    # PVC·60分钟均线：2026-12-23 从反向网格改为纯 3/15 均线（用户要求）。
    # 回测 V2705 扣 4元/手/边 + 1跳滑点后 +2199，对比原网格 -8492 / 双策略 -364。
    "V_FLIP": {"sym": "V0", "prefix": "V", "name": "PVC", "label": "PVC·60分均线",
               "mult": 5, "tick": 1, "margin": 0.08, "night": ("21:00", "23:00")},
}

MAIN = {}          # 品种 -> (ts, 主力合约代码)，例如 "C" -> (ts, "C2701")
MAIN_TTL = 600     # 主力合约缓存 10 分钟（便于及时检测换月）

STRATEGIES = {
    "ma": {"label": "双均线", "params": {"fast": 5, "slow": 20}},
    "rsi": {"label": "RSI", "params": {"period": 14, "low": 30, "high": 70}},
    "breakout": {"label": "突破", "params": {"n": 20}},
}

STATE = {"quotes": {}, "last_tick": "", "last_error": ""}
MAIN_NAME = {}     # 品种 -> 展示名（带月份），例如 "C" -> "玉米2701"
KLINE = {}      # contract -> (ts, rows)
LOCK = threading.Lock()


# ---------------- 数据 ----------------
def default_data() -> dict:
    return {
        "account": {"initial": 12000.0, "realized": 0.0},
        "positions": {},
        "trades": [],
        "logs": [],
        "strategy": {
            # 玉米·30分钟（原参数）：保留观察，不实际下单
            "C": {"name": "ma", "params": {"fast": 5, "slow": 20}, "period": "30",
                  "enabled": False, "stop_win": 2.0, "stop_loss": 1.0, "filter": 120},
            # 玉米·日线：4 年回测前后段都盈利的参数，实际下单
            "C_DAY": {"name": "ma", "params": {"fast": 3, "slow": 15}, "period": "day",
                      "enabled": True, "stop_win": 3.0, "stop_loss": 1.5},
            "M": {"name": "ma", "params": {"fast": 5, "slow": 20}, "period": "30",
                  "enabled": True, "stop_win": 2.0, "stop_loss": 1.0},
            # 玉米·60分钟：8 个月回测 30 笔 +2040 胜率 60%，带移动止损
            "C_60": {"name": "ma", "params": {"fast": 3, "slow": 15}, "period": "60",
                     "enabled": True, "stop_win": 0.0, "stop_loss": 1.0, "filter": 60,
                     "min_hold": 10, "trail": 0.6, "breakeven": 1.0},
            # 豆粕·60分钟：8 个月回测 42 笔 +3996 胜率 57.1%，三档过滤均为正
            "M_60": {"name": "ma", "params": {"fast": 3, "slow": 15}, "period": "60",
                     "enabled": True, "stop_win": 3.0, "stop_loss": 1.5, "filter": 120,
                     "trail": 0.6, "breakeven": 1.0},
            # 螺纹钢：30 分钟三档过滤全负，日线 5/20 是 +2966，改日线
            "RB": {"name": "ma", "params": {"fast": 5, "slow": 20}, "period": "day",
                   "enabled": True, "stop_win": 2.0, "stop_loss": 1.0},
            # 菜粕·日线 RSI：14 年 3370 根回测 10/14 年盈利；
            # 用高低点触发止损的更严口径仍是 283 笔 胜47% +20744 回撤-5704
            # 长假跳过对它 -41%（均值回归被节前平仓打断），单独关闭
            "RM": {"name": "rsi", "params": {"period": 6, "low": 30, "high": 70},
                   "period": "day", "enabled": True,
                   "stop_win": 3.0, "stop_loss": 2.0, "holiday": False},
            # 菜粕·60分钟：8 个月回测 32 笔 +2543，实盘口径缩到 28 笔 +822（前半段亏）
            "RM_60": {"name": "ma", "params": {"fast": 5, "slow": 10}, "period": "60",
                      "enabled": True, "stop_win": 3.0, "stop_loss": 1.5,
                      "filter": 40, "min_hold": 10, "trail": 0.6, "breakeven": 1.0},
            # PVC·日线：4/15 + MA40 过滤 + 4%/2%；17 年 4246 根实盘口径 160 笔 +30483
            "V": {"name": "ma", "params": {"fast": 4, "slow": 15}, "period": "day",
                  "enabled": True, "stop_win": 4.0, "stop_loss": 2.0, "filter": 40},
            # PVC·60分钟均线：2026-12-23 从反向网格改为纯 3/15 均线（用户要求）。
            # 回测 V2705 扣 4元/手/边 + 1跳滑点后 +2199，对比原网格 -8492 / 双策略 -364。
            "V_FLIP": {"name": "ma", "params": {"fast": 3, "slow": 15}, "period": "60",
                       "enabled": True, "stop_win": 0.0, "stop_loss": 0.0,
                       "filter": 0, "min_hold": 0, "trail": 0.0, "breakeven": 0.0,
                       "flip": 0.0, "holiday": 2},
        },
        # 重点标记：卡片置顶 + 高亮，方便一眼看到主做的品种
        "starred": ["C_DAY", "C_60", "V"],
    }


def load_data() -> dict:
    with LOCK:
        if not DATA_FILE.exists():
            d = default_data()
            DATA_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
            return d
        try:
            d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            d = default_data()
        st = d.setdefault("strategy", {})
        # 老数据迁移：删掉已下架品种（如 AU），补齐新上架品种
        for k in [k for k in st if k not in FUTURES]:
            st.pop(k, None)
        _defaults = default_data()["strategy"]
        for k in FUTURES:
            st.setdefault(k, dict(_defaults.get(k) or _defaults["C"]))
        # 重点标记：首次迁移默认标玉米两套；之后用户自己点星增删
        starred = d.setdefault("starred", ["C_DAY", "C_60", "V"])
        d["starred"] = [k for k in starred if k in FUTURES]
        return d


def save_data(d: dict) -> None:
    with LOCK:
        DATA_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------- 交易日历（长假风控） ----------------
# 期货休市日（周末以外），按国务院节假日通知每年更新一次；周末一律休市，不必列。
HOLIDAYS = {
    "2026-01-01", "2026-01-02",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
    "2026-04-06",
    "2026-05-01", "2026-05-04", "2026-05-05",
    "2026-06-19",
    "2026-09-25",
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
    "2027-01-01",
    "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12",
    "2027-04-05",
    "2027-05-03", "2027-05-04", "2027-05-05",
    "2027-06-09",
    "2027-09-15",
    "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
}


def day_of(row):
    try:
        return datetime.date.fromisoformat(str((row or {}).get("d") or "")[:10])
    except Exception:
        return None


def next_open_gap(day):
    """某交易日收盘后距下一个交易日的日历天数：3=普通周末（周五→周一），>3=长假。"""
    d = day
    for n in range(1, 21):
        d += datetime.timedelta(days=1)
        if d.weekday() < 5 and d.isoformat() not in HOLIDAYS:
            return n
    return 99


def log(d: dict, msg: str) -> None:
    d.setdefault("logs", []).insert(0, {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "msg": msg})
    d["logs"] = d["logs"][:200]


# ---------------- 行情 ----------------
def _get(url: str) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    return urllib.request.urlopen(req, timeout=10).read().decode("gbk", errors="replace")


def candidate_contracts(prefix: str, months: int = 16) -> list:
    """从当月起往后 N 个月的候选合约代码（C2611、C2612 …）。"""
    t = time.localtime()
    out = []
    for i in range(months):
        mm = t.tm_mon + i
        yy = t.tm_year + (mm - 1) // 12
        mm = (mm - 1) % 12 + 1
        out.append(f"{prefix}{yy % 100:02d}{mm:02d}")
    return out


def pick_main(contract: str, force: bool = False) -> str:
    """返回主力合约代码（如 C2701）：候选月份里持仓量最大的那个，缓存 30 分钟。"""
    f = FUTURES.get(contract)
    if not f:
        return contract
    hit = MAIN.get(contract)
    now = time.time()
    if hit and not force and now - hit[0] < MAIN_TTL:
        return hit[1]
    best = hit[1] if hit else f["sym"]
    best_oi = -1.0
    try:
        raw = _get(QUOTE_URL.format(codes=",".join("nf_" + c for c in candidate_contracts(f["prefix"]))))
        for line in raw.splitlines():
            if '="' not in line:
                continue
            code = line.split("=", 1)[0].replace("var hq_str_nf_", "").strip()
            parts = line.split('="', 1)[1].rstrip('";').split(",")
            if len(parts) < 15 or not parts[0].strip():
                continue
            try:
                oi = float(parts[13] or 0)      # 持仓量
            except ValueError:
                continue
            if oi > best_oi:
                best, best_oi = code, oi
    except Exception:
        pass
    MAIN[contract] = (now, best)
    return best


def main_name(contract: str) -> str:
    """带月份的展示名（玉米2701）；取不到时退回品种名。"""
    f = FUTURES.get(contract)
    if not f:
        return contract
    q = STATE["quotes"].get("nf_" + pick_main(contract)) or {}
    nm = (q.get("name") or "").strip()
    if nm and nm != f["name"] + "连续":
        MAIN_NAME[contract] = nm
        return nm
    return MAIN_NAME.get(contract) or f["name"]


def _parse_quote_lines(raw: str) -> dict:
    out = {}
    for line in raw.splitlines():
        if '="' not in line:
            continue
        key = line.split("=", 1)[0].replace("var hq_str_", "").strip()
        body = line.split('="', 1)[1].rstrip('";')
        parts = body.split(",")
        if len(parts) < 11:
            continue
        try:
            # 新浪 nf_ 字段：[2]开 [3]高 [4]低 [5]昨收(期货为空) [6]买 [7]卖
            # [8]最新价 [9]结算 [10]昨结算 [13]持仓量 [14]成交量
            price = (float(parts[8] or 0) or float(parts[7] or 0)
                     or float(parts[6] or 0) or float(parts[2] or 0))
            prev = float(parts[10] or 0) or float(parts[5] or 0) or price
        except ValueError:
            continue
        if price <= 0:
            continue
        out[key] = {
            "name": parts[0], "price": price,
            "open": float(parts[2] or 0), "high": float(parts[3] or 0),
            "low": float(parts[4] or 0), "prev": prev,
            "chg": round((price / prev - 1) * 100, 2) if prev else 0.0,
        }
        if len(parts) > 13:
            try:
                out[key]["oi"] = float(parts[13] or 0)
            except ValueError:
                pass
    return out


def quote_symbol(sym: str) -> dict:
    """拉某个具体合约（如 V2705 / V2709）的实时行情，换月平旧仓时用。"""
    if not sym:
        return {}
    sym = str(sym).replace("nf_", "")
    raw = _get(QUOTE_URL.format(codes="nf_" + sym))
    return _parse_quote_lines(raw).get("nf_" + sym, {})


def fetch_quotes() -> dict:
    codes = ",".join("nf_" + pick_main(k) for k in FUTURES)
    raw = _get(QUOTE_URL.format(codes=codes))
    return _parse_quote_lines(raw)


def _fetch_kline_raw(sym: str, period: str = "day", n: int = 160) -> list:
    if period in ("5", "15", "30", "60"):
        url = KLINE_MIN_URL.format(sym=sym, period=period)
    else:
        url = KLINE_URL.format(sym=sym)
    req = urllib.request.Request(url, headers=HEADERS)
    raw = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="replace")
    m = re.search(r"\((\[.*\])\)", raw, re.S)
    if not m:
        return []
    data = json.loads(m.group(1))
    rows = []
    for r in data[-n:]:
        try:
            rows.append({
                "d": r["d"], "o": float(r["o"]), "h": float(r["h"]),
                "l": float(r["l"]), "c": float(r["c"]),
            })
        except (KeyError, ValueError):
            continue
    return rows


def fetch_kline(contract: str, period: str = "day", n: int = 160) -> list:
    if contract not in FUTURES:
        return []
    # K 线也要用主力合约代码（pick_main），和实时行情 quote_for 保持一致。
    # 用 f["sym"]（如 V0 连续）会拿连续合约的历史，却用主力合约的实时价，
    # 前端再用实时价覆盖最后一根，画出 4884->5072 的假大阳线。
    sym = pick_main(contract)
    return _fetch_kline_raw(sym, period, n)


def get_kline(contract: str, period: str = "day") -> list:
    sym = pick_main(contract)
    key = f"{contract}:{period}:{sym}"
    now = time.time()
    hit = KLINE.get(key)
    if hit and now - hit[0] < KLINE_TTL:
        return hit[1]
    try:
        rows = fetch_kline(contract, period)
    except Exception:
        rows = hit[1] if hit else []
    KLINE[key] = (now, rows)
    return rows


# ---------------- 指标 ----------------
def sma(vals, i, n):
    if i + 1 < n:
        return None
    return sum(vals[i + 1 - n:i + 1]) / n


def rsi_series(closes, period):
    out = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        ch = closes[i] - closes[i - 1]
        gains += max(ch, 0.0)
        losses += max(-ch, 0.0)
    ag, al = gains / period, losses / period
    out[period] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(period + 1, len(closes)):
        ch = closes[i] - closes[i - 1]
        ag = (ag * (period - 1) + max(ch, 0.0)) / period
        al = (al * (period - 1) + max(-ch, 0.0)) / period
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def signal(rows, price, strat, params) -> int:
    """1 多 / -1 空 / 0 无。用日线收盘 + 当前价作为最后一根。"""
    if len(rows) < 30:
        return 0
    closes = [r["c"] for r in rows] + [price]
    n = len(closes)
    if strat == "ma":
        f = max(2, int(params.get("fast", 5)))
        s = max(3, int(params.get("slow", 20)))
        if f >= s:
            return 0
        f0, f1 = sma(closes, n - 2, f), sma(closes, n - 1, f)
        s0, s1 = sma(closes, n - 2, s), sma(closes, n - 1, s)
        if None in (f0, f1, s0, s1):
            return 0
        if f0 <= s0 and f1 > s1:
            return 1
        if f0 >= s0 and f1 < s1:
            return -1
    elif strat == "rsi":
        p = max(2, int(params.get("period", 14)))
        lo, hi = float(params.get("low", 30)), float(params.get("high", 70))
        rs = rsi_series(closes, p)
        if rs[-2] is None or rs[-1] is None:
            return 0
        if rs[-2] >= lo and rs[-1] < lo:
            return 1
        if rs[-2] <= hi and rs[-1] > hi:
            return -1
    elif strat == "breakout":
        k = max(2, int(params.get("n", 20)))
        if n < k + 2:
            return 0
        hh = max(closes[n - 1 - k:n - 1])
        ll = min(closes[n - 1 - k:n - 1])
        if closes[-1] > hh:
            return 1
        if closes[-1] < ll:
            return -1
    return 0


# ---------------- 交易时段 ----------------
def in_session(now=None, contract=None) -> bool:
    """是否在交易时段。

    日盘 09:00-11:30 / 13:30-15:00（所有品种一致）；
    夜盘按品种自己的 night 配置（当前玉米/豆粕/螺纹钢/菜粕/PVC 都是 21:00-23:00）。
    以前这里统一写成「>=21:00 或 <=02:30」，导致 23:00 收盘后仍被当成交易中，
    半夜会凭空开仓（2026-12-14 00:00 PVC 网格就这么开了一手空单）。
    """
    now = now or time.localtime()
    if hasattr(now, "weekday"):
        day_iso = now.strftime("%Y-%m-%d")
        weekday = now.weekday()
    else:
        day_iso = f"{now.tm_year:04d}-{now.tm_mon:02d}-{now.tm_mday:02d}"
        weekday = now.tm_wday
    if weekday >= 5 or day_iso in HOLIDAYS:
        return False
    hm = now.tm_hour * 60 + now.tm_min
    # 日盘
    if (9 * 60 <= hm <= 11 * 60 + 30) or (13 * 60 + 30 <= hm <= 15 * 60):
        return True
    # 夜盘：优先用品种配置，未指定品种时按当前全部品种的 21:00-23:00
    night = None
    if contract and contract in FUTURES:
        night = FUTURES[contract].get("night")
    if not night:
        night = ("21:00", "23:00")
    try:
        a, b = str(night[0]), str(night[1])
        ah, am = int(a.split(":")[0]), int(a.split(":")[1])
        bh, bm = int(b.split(":")[0]), int(b.split(":")[1])
    except Exception:
        return False
    start, end = ah * 60 + am, bh * 60 + bm
    if start <= end:
        return start <= hm <= end
    return hm >= start or hm <= end


# ---------------- 账户 ----------------
def quote_for(contract: str) -> dict:
    if contract not in FUTURES:
        return {}
    return STATE["quotes"].get("nf_" + pick_main(contract), {})


def position_for(d: dict, contract: str):
    for pid, p in d["positions"].items():
        if p["contract"] == contract:
            return pid, p
    return None, None


def account_view(d: dict) -> dict:
    init = float(d["account"]["initial"])
    realized = float(d["account"]["realized"])
    starred = set(d.get("starred") or [])
    pos_list, margin, floating = [], 0.0, 0.0
    for pid, p in d["positions"].items():
        f = FUTURES[p["contract"]]
        q = quote_for(p["contract"])
        price = q.get("price") or p["open_price"]
        m = price * f["mult"] * p["qty"] * f["margin"]
        pnl = (price - p["open_price"]) * f["mult"] * p["qty"] * (1 if p["side"] == "long" else -1)
        margin += m
        floating += pnl
        _st = (d.get("strategy") or {}).get(p["contract"], {})
        pos_list.append({
            "id": pid, "contract": p["contract"],
            "label": f.get("label") or f["name"],
            "main": pick_main(p["contract"]),
            "symbol": p.get("symbol") or pick_main(p["contract"]),
            "period": _st.get("period", "day"),
            "name": q.get("name") or main_name(p["contract"]),
            "side": "多" if p["side"] == "long" else "空",
            "qty": p["qty"], "open_price": p["open_price"], "price": price,
            "pnl": round(pnl, 2), "margin": round(m, 2), "opened": p["opened"],
            "star": p["contract"] in starred,
        })
    equity = init + realized + floating
    avail = equity - margin
    return {
        "initial": init, "equity": round(equity, 2), "realized": round(realized, 2),
        "floating": round(floating, 2), "margin": round(margin, 2),
        "available": round(avail, 2),
        "risk": round((margin / equity * 100) if equity > 0 else 0, 1),
        "positions": pos_list, "session": in_session(),
        "last_tick": STATE["last_tick"], "last_error": STATE["last_error"],
    }


def last_signal(contract: str) -> str:
    """最近一条该品种的信号（成交或开仓日志）。"""
    d = load_data()
    for t in d.get("trades", []):
        if t.get("contract") == contract:
            return f"平{t['side']}@{t['close_price']} {t['t'][11:]}"
    f = FUTURES.get(contract)
    if not f:
        return ""
    for lg in d.get("logs", []):
        msg = lg.get("msg", "")
        if f["name"] in msg and ("开多" in msg or "开空" in msg):
            return msg.replace(f["name"], "").strip()[:26]
    return ""


def held_bars(rows, pos) -> int | None:
    """持仓已经走过的 K 线根数。

    用开仓那根 K 线的时间戳在 rows 里定位，不能用 len(rows) 相减：
    新浪接口返回的是固定根数的滚动窗口，len(rows) 恒定不变。
    返回 None 表示"无法判定/已滚出窗口"，调用方应视为持有足够久（不限制）。
    """
    ob = str(pos.get("open_bar_d") or "")
    if not ob:
        return None
    for i, r in enumerate(rows):
        if str(r.get("d") or "") == ob:
            return len(rows) - 1 - i
    return None


def signal_bias(contract: str) -> str:
    """当前趋势方向（不需要成交就能看）：按均线关系给多/空。"""
    d = load_data()
    st = (d.get("strategy") or {}).get(contract, {})
    q = quote_for(contract)
    px = q.get("price")
    if not px:
        return ""
    try:
        rows = get_kline(contract, st.get("period", "day"))
    except Exception:
        return ""
    if not rows:
        return ""
    name = st.get("name", "ma")
    params = st.get("params") or {}
    closes = [r["c"] for r in rows] + [px]
    if name == "ma":
        f = max(2, int(params.get("fast", 5)))
        s_ = max(3, int(params.get("slow", 20)))
        if len(closes) <= s_:
            return ""
        mf = sum(closes[-f:]) / f
        ms = sum(closes[-s_:]) / s_
        gap = (mf / ms - 1) * 100
        return (f"多头 MA{f}>MA{s_}（{gap:+.2f}%）" if mf > ms
                else f"空头 MA{f}<MA{s_}（{gap:+.2f}%）")
    if name == "breakout":
        k = max(2, int(params.get("n", 20)))
        if len(closes) < k + 2:
            return ""
        hh = max(closes[-k - 1:-1]); ll = min(closes[-k - 1:-1])
        return "突破上沿" if closes[-1] > hh else ("跌破下沿" if closes[-1] < ll else "区间内")
    return ""


def quotes_view() -> list:
    d = load_data()
    starred = set(d.get("starred") or [])
    out = []
    for k, f in FUTURES.items():
        q = quote_for(k)
        st = (d["strategy"] or {}).get(k, {})
        # 该策略的历史成交盈亏 + 当前持仓浮盈
        real = 0.0
        for t in d.get("trades", []):
            if t.get("contract") == k:
                real += float(t.get("pnl") or 0)
        pos_pnl, pos_qty = 0.0, 0
        for p in (d.get("positions") or {}).values():
            if p.get("contract") != k:
                continue
            px = q.get("price") or p["open_price"]
            pos_qty += int(p.get("qty") or 0)
            pos_pnl += (px - p["open_price"]) * f["mult"] * p["qty"] * (
                1 if p["side"] == "long" else -1)
        out.append({
            "contract": k,
            "name": f.get("label") or q.get("name") or main_name(k),
            "main": pick_main(k), "price": q.get("price"), "chg": q.get("chg"),
            "mult": f["mult"], "margin": f["margin"], "night": f["night"],
            "strategy": st.get("name", "ma"), "params": st.get("params", {}), "period": st.get("period", "day"),
            "enabled": st.get("enabled", True),
            "stop_win": st.get("stop_win", 1.5), "stop_loss": st.get("stop_loss", 1.5),
            "filter": st.get("filter", 0),
            "trail": st.get("trail", 0), "breakeven": st.get("breakeven", 1.0),
            "min_hold": st.get("min_hold", 0),
            # flip/holiday 必须回传，否则网页保存时读到 undefined 会把网格配置清成 0
            "flip": st.get("flip", 0), "holiday": st.get("holiday"),
            "realized": round(real, 0), "pos_pnl": round(pos_pnl, 0), "pos_qty": pos_qty,
            "total_pnl": round(real + pos_pnl, 0),
            "last_signal": last_signal(k), "bias": signal_bias(k),
            "star": k in starred,
        })
    # 重点品种排在最前（稳定排序，其余保持 FUTURES 顺序）
    out.sort(key=lambda x: 0 if x["star"] else 1)
    return out



WECOM_URL = ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
             "?key=" + _secret("wecom_webhook_key"))


SEND = "/home/astock/.dsh/profiles/headless/node_modules/.bin/dsh-wechat-send"


def notify_futures(action: str, name: str, contract: str,
                   side: str, qty: int, price: float, pnl: float = None) -> None:
    """期货开/平仓双通道通知（企业微信 + 个人微信，个人微信窗口外静默）。"""
    emoji = "🟢" if action == "开仓" else ("🔄" if action == "换月" else "🔵")
    md = f"**{emoji} {action} {name}（{contract}）**\n{side} {qty} 手 @ {price:.2f}"
    if pnl is not None:
        md += f"\n盈亏 **{pnl:+,.0f} 元**"
    try:
        import requests
        requests.post(WECOM_URL, json={"msgtype": "markdown",
                                      "markdown": {"content": md}}, timeout=20)
    except Exception:
        pass
    try:
        import subprocess as _sp
        plain = f"{emoji} {action} {name}（{contract}）{side} {qty}手 @ {price:.2f}"
        if pnl is not None:
            plain += f"，盈亏 {pnl:+,.0f}"
        _sp.run([SEND, plain], timeout=40,
                capture_output=True, text=True)
    except Exception:
        pass


def open_position(d: dict, contract: str, side: str, qty: int, reason: str = "") -> dict:
    if contract not in FUTURES:
        return {"error": "未知合约"}
    if side not in ("long", "short"):
        return {"error": "方向不对"}
    qty = int(qty or 0)
    if qty <= 0:
        return {"error": "手数不对"}
    q = quote_for(contract)
    price = q.get("price")
    if not price:
        return {"error": "行情未就绪"}
    f = FUTURES[contract]
    need = price * f["mult"] * qty * f["margin"]
    view = account_view(d)
    if need > view["available"]:
        return {"error": f"保证金不足（需要 {need:,.0f}，可用 {view['available']:,.0f}）"}
    pid = f"p{int(time.time() * 1000)}"
    d["positions"][pid] = {
        "contract": contract, "symbol": pick_main(contract), "side": side, "qty": qty,
        "open_price": price, "opened": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    nm = f.get("label") or q.get("name") or main_name(contract)
    log(d, f"{'买入开多' if side == 'long' else '卖出开空'} {nm} {qty} 手 @ {price}{reason}")
    try:
        notify_futures("开仓", nm, pick_main(contract),
                       "买入开多" if side == "long" else "卖出开空", qty, price)
    except Exception:
        pass
    save_data(d)
    return {"ok": True, "id": pid}


def close_position(d: dict, pid: str, reason: str = "") -> dict:
    p = d["positions"].get(pid)
    if not p:
        return {"error": "找不到持仓"}
    f = FUTURES[p["contract"]]
    sym = p.get("symbol") or pick_main(p["contract"])
    q = STATE["quotes"].get("nf_" + sym) or {}
    if not q:
        try:
            q = quote_symbol(sym)
        except Exception:
            q = {}
    if not q:
        q = quote_for(p["contract"])
    price = q.get("price") or p["open_price"]
    pnl = (price - p["open_price"]) * f["mult"] * p["qty"] * (1 if p["side"] == "long" else -1)
    d["account"]["realized"] = float(d["account"]["realized"]) + pnl
    nm = f.get("label") or q.get("name") or main_name(p["contract"])
    d["trades"].insert(0, {
        "t": time.strftime("%Y-%m-%d %H:%M:%S"), "contract": p["contract"],
        "symbol": sym, "name": nm, "side": "多" if p["side"] == "long" else "空",
        "qty": p["qty"], "open_price": p["open_price"], "close_price": price,
        "pnl": round(pnl, 2), "reason": reason,
    })
    d["trades"] = d["trades"][:200]
    d["positions"].pop(pid, None)
    log(d, f"平仓 {nm} {p['qty']} 手 @ {price}，盈亏 {pnl:+,.0f}{reason}")
    try:
        notify_futures("平仓", nm, sym,
                       "多" if p["side"] == "long" else "空",
                       p["qty"], price, pnl)
    except Exception:
        pass
    try:
        log_trade("futures", p["contract"], nm,
                  "sell" if p.get("side") == "long" else "buy",
                  price, p["qty"], pnl=pnl, reason=reason)
    except Exception:
        pass
    save_data(d)
    return {"ok": True, "pnl": round(pnl, 2)}


def _archive_kline(old_sym: str, period: str = "day") -> None:
    """换月时把旧合约 K 线快照存到 kline_history.json，保留旧合约历史。"""
    hp = BASE / "kline_history.json"
    try:
        hist = json.loads(hp.read_text(encoding="utf-8")) if hp.exists() else {}
    except Exception:
        hist = {}
    periods = ["day"]
    if period and period not in periods:
        periods.append(period)
    changed = False
    for per in periods:
        key = f"{old_sym}:{per}"
        if key in hist:
            continue
        try:
            rows = _fetch_kline_raw(old_sym, per, 200)
        except Exception:
            rows = []
        if rows:
            hist[key] = rows
            changed = True
    if changed:
        try:
            hp.write_text(json.dumps(hist, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


def roll_positions(d: dict) -> None:
    """主力合约变更时自动移仓：平旧主力合约、开新主力合约，记录旧合约内容。"""
    for pid, p in list((d.get("positions") or {}).items()):
        contract = p.get("contract")
        if contract not in FUTURES:
            continue
        if not in_session(contract=contract):
            continue
        new_sym = pick_main(contract)
        old_sym = p.get("symbol") or ""
        if not old_sym:
            # 老仓位没有记录合约：先补上当前主力，不触发移仓
            if new_sym:
                p["symbol"] = new_sym
                save_data(d)
            continue
        if old_sym == new_sym:
            continue
        f = FUTURES[contract]
        try:
            oq = STATE["quotes"].get("nf_" + old_sym) or quote_symbol(old_sym)
        except Exception:
            oq = {}
        try:
            nq = STATE["quotes"].get("nf_" + new_sym) or quote_symbol(new_sym)
        except Exception:
            nq = {}
        old_price = float(oq.get("price") or 0)
        new_price = float(nq.get("price") or 0)
        if old_price <= 0 or new_price <= 0:
            continue
        qty = int(p["qty"])
        side = p["side"]
        pnl = (old_price - p["open_price"]) * f["mult"] * qty * (1 if side == "long" else -1)
        d["account"]["realized"] = float(d["account"]["realized"]) + pnl
        nm = f.get("label") or f.get("name")
        now_s = time.strftime("%Y-%m-%d %H:%M:%S")
        side_cn = "多" if side == "long" else "空"
        d["trades"].insert(0, {
            "t": now_s, "contract": contract, "symbol": old_sym, "name": nm,
            "side": side_cn, "qty": qty, "open_price": p["open_price"],
            "close_price": old_price, "pnl": round(pnl, 2),
            "reason": f"主力换月 {old_sym}->{new_sym} 平旧仓",
        })
        d["trades"] = d["trades"][:200]
        new_pid = f"p{int(time.time() * 1000)}"
        d["positions"].pop(pid, None)
        new_pos = {
            "contract": contract, "symbol": new_sym, "side": side, "qty": qty,
            "open_price": new_price, "opened": now_s,
        }
        for k in ("bars_at_open", "last_bar", "last_bar_d", "open_bar_d", "best"):
            if k in p:
                new_pos[k] = p[k]
        if p.get("flip_ref"):
            new_pos["flip_ref"] = float(p["flip_ref"]) * new_price / old_price
        elif (d.get("strategy", {}).get(contract) or {}).get("flip"):
            new_pos["flip_ref"] = new_price
        d["positions"][new_pid] = new_pos
        roll = {
            "t": now_s, "contract": contract, "name": nm,
            "old_symbol": old_sym, "new_symbol": new_sym,
            "side": side_cn, "qty": qty,
            "old_open_price": p["open_price"], "old_close_price": old_price,
            "new_open_price": new_price, "pnl": round(pnl, 2),
            "reason": "主力合约变更",
        }
        d.setdefault("rolls", []).insert(0, roll)
        d["rolls"] = d["rolls"][:200]
        log(d, f"换月移仓 {nm} {old_sym} -> {new_sym}，{side_cn} {qty} 手：旧仓 @{old_price} 平，新仓 @{new_price} 开，盈亏 {pnl:+,.0f}")
        try:
            _archive_kline(old_sym, (d.get("strategy", {}).get(contract) or {}).get("period", "day"))
        except Exception:
            pass
        try:
            notify_futures("换月", nm, f"{old_sym}->{new_sym}", side_cn, qty, new_price, pnl)
        except Exception:
            pass
        save_data(d)


def auto_trade(d: dict) -> None:
    """按策略信号自动开平仓（每个品种最多 1 个持仓）。"""
    if not in_session():
        return
    _today = datetime.date.today()
    if _today.weekday() >= 5 or _today.isoformat() in HOLIDAYS:
        return  # 周末 / 法定节假日不开工（in_session 只看星期，不看节假日）
    try:
        roll_positions(d)
    except Exception:
        pass
    strat_map = d.get("strategy") or {}
    for contract, cfg in strat_map.items():
        if contract not in FUTURES:
            continue
        if not in_session(contract=contract):
            continue
        q = quote_for(contract)
        if not q.get("price"):
            continue
        pid, pos = position_for(d, contract)
        # ---- 止盈 / 止损 / 移动止损 ----
        if pos:
            pnl_pct = (q["price"] - pos["open_price"]) / pos["open_price"] * 100
            if pos["side"] == "short":
                pnl_pct = -pnl_pct
            sw = float(cfg.get("stop_win") or 0)
            sl = float(cfg.get("stop_loss") or 0)
            trail = float(cfg.get("trail") or 0)
            breakeven = float(cfg.get("breakeven") or 1.0)
            # 记录持仓期间出现过的最大浮盈（用于移动止损）
            best = float(pos.get("best") or 0.0)
            if pnl_pct > best:
                best = pnl_pct
                pos["best"] = round(best, 4)
            if sw and pnl_pct >= sw:
                close_position(d, pid, f"（止盈 {pnl_pct:+.2f}%）")
                continue
            # 移动止损：浮盈从最高点回撤 trail 个百分点就平，锁定不低于保本
            if trail and best >= breakeven:
                lock = max(0.0, best - trail)
                if pnl_pct <= lock:
                    close_position(
                        d, pid,
                        f"（移动止损 浮盈曾达 {best:+.2f}%，现 {pnl_pct:+.2f}%）")
                    continue
            if sl and pnl_pct <= -sl:
                close_position(d, pid, f"（止损 {pnl_pct:+.2f}%）")
                continue
        # 策略停用：立即平掉该策略的存量持仓，不留孤儿仓位。
        # 必须排在反向网格之前，否则停用的网格策略仍会先开首仓再被平掉，形成反复开平。
        if not cfg.get("enabled", True):
            if pos:
                close_position(d, pid, "（策略停用自动平仓）")
            continue
        # ---- 长假/周末：节前平仓停手 ----
        # 必须在反向网格之前判断：否则网格平仓后下一轮（10 秒）发现空仓，
        # 会在 flip 块里立刻重开首仓，形成"平仓→开仓→平仓"死循环（2026-11-27 修）。
        halt = False
        hv = cfg.get("holiday")
        if hv is None:
            # 只针对真正长假（跨 4 天以上），普通周末不再强平
            hv = True if cfg.get("period") != "day" else False
        if hv not in (False, None):
            thr = 3 if hv is True else int(hv)
            cut = "14:50" if cfg.get("period") == "day" else "14:30"
            if next_open_gap(_today) > thr and time.strftime("%H:%M") >= cut:
                halt = True
        if halt:
            if pos:
                close_position(d, pid, "（长假前平仓）")
            continue  # 当天剩余时间不再开新仓（含网格首仓）
        # ---- 反向网格：浮亏达 flip% 立即平仓并反向开仓（V_FLIP）----
        # 与回测口径一致：同一根 K 线内最多反手一次（last_bar 记录根数），
        # 平仓与反向开仓都按当前实时价成交，滑点由实盘承担。
        flip = float(cfg.get("flip") or 0)
        if flip and pos:
            # 网格锚点 flip_ref：反手判定的基准价。跳空时锚点重置到跳空后的开盘价，
            # 避免"跳空瞬间在恐慌价反手"（回测：无重锚 +2904/-4452，有重锚 +7161/-2572）。
            ref = float(pos.get("flip_ref") or pos["open_price"])
            bars_f = get_kline(contract, cfg.get("period", "day"))
            cur_bar = str(bars_f[-1].get("d") or "") if bars_f else ""
            if len(bars_f) >= 2 and pos.get("reanchor_bar_d") != cur_bar:
                last_b, prev_b = bars_f[-1], bars_f[-2]
                try:
                    gap_pct = abs(float(last_b["o"]) - float(prev_b["c"])) / float(prev_b["c"]) * 100
                except Exception:
                    gap_pct = 0.0
                line = ref * (1 - flip / 100) if pos["side"] == "long" else ref * (1 + flip / 100)
                crossed = (float(last_b["o"]) < line) if pos["side"] == "long" else (float(last_b["o"]) > line)
                if gap_pct >= 0.5 and crossed:
                    pos["flip_ref"] = float(last_b["o"])
                    pos["reanchor_bar_d"] = cur_bar
                    log(d, f"网格跳空重锚 {contract} {pos['side']} "
                           f"{ref:.1f} -> {float(last_b['o']):.1f}（跳空 {gap_pct:.2f}%）")
                    save_data(d)
                    continue
            fp = (q["price"] - ref) / ref * 100
            if pos["side"] == "short":
                fp = -fp
            if fp <= -flip:
                # 同一根 K 线内最多反手一次。用 K 线时间戳判断，
                # 不用根数：新浪返回的根数常恒定（滚动窗口），用 len 差会永久卡死。
                if pos.get("last_bar_d") != cur_bar:
                    new_side = "short" if pos["side"] == "long" else "long"
                    qty = pos["qty"]
                    close_position(d, pid, f"（反向网格 {fp:+.2f}% 反手）")
                    res = open_position(d, contract, new_side, qty, "（反向网格反手）")
                    if isinstance(res, dict) and res.get("id"):
                        p2 = d["positions"][res["id"]]
                        p2["bars_at_open"] = len(bars_f)
                        p2["last_bar"] = len(bars_f)
                        p2["last_bar_d"] = cur_bar
                        p2["open_bar_d"] = cur_bar
                        p2["flip_ref"] = p2.get("open_price")
                        save_data(d)
                    continue
        elif flip and not pos:
            # 网格空仓：不等金叉死叉，按当前快慢线排列直接开首仓，网格才有起点
            rows_f = get_kline(contract, cfg.get("period", "day"))
            ps = cfg.get("params") or {}
            nf, ns = int(ps.get("fast", 3)), int(ps.get("slow", 15))
            if len(rows_f) >= ns:
                cl = [r["c"] for r in rows_f] + [q["price"]]
                mf = sum(cl[-nf:]) / nf
                ms = sum(cl[-ns:]) / ns
                side = "long" if mf >= ms else "short"
                res = open_position(d, contract, side, 1, "（反向网格首仓）")
                if isinstance(res, dict) and res.get("id"):
                    p2 = d["positions"][res["id"]]
                    p2["bars_at_open"] = len(rows_f)
                    p2["last_bar"] = len(rows_f)
                    p2["last_bar_d"] = str(rows_f[-1].get("d") or "")
                    p2["open_bar_d"] = str(rows_f[-1].get("d") or "")
                    p2["flip_ref"] = p2.get("open_price")
                    save_data(d)
                continue
        rows = get_kline(contract, cfg.get("period", "day"))
        if not rows:
            continue
        pid, pos = position_for(d, contract)
        # ---- 节后首日：只允许反向信号平仓，不反手、不开新仓 ----
        post_holiday = False
        if hv not in (False, None) and len(rows) >= 2:
            thr = 3 if hv is True else int(hv)
            cur_d, prev_d = day_of(rows[-1]), day_of(rows[-2])
            if cur_d and prev_d:
                post_holiday = (cur_d - prev_d).days > thr
        sig = signal(rows, q["price"], cfg.get("name", "ma"), cfg.get("params") or {})
        if not sig:
            continue
        pid, pos = position_for(d, contract)
        # 最少持仓：不足 N 根 K 线时忽略反向信号（不反手、也不新开）。
        # 用 held_bars() 按"开仓 K 线时间戳"算差值；存量持仓无 open_bar_d 时视为已满足。
        mh = int(cfg.get("min_hold") or 0)
        if pos and mh:
            held = held_bars(rows, pos)
            if held is not None and held < mh:
                continue
        # 趋势过滤：价格必须在 MA(N) 同侧，否则本次信号作废。
        # 注意：只约束"新开仓"，不约束平掉已有反向持仓——
        # 否则趋势反转时旧仓只能扛到止损（2026-11-23 豆粕空单即此情况）。
        filt = int(cfg.get("filter") or 0)
        filt_ok = True
        if filt:
            cl = [r["c"] for r in rows] + [q["price"]]
            if len(cl) < filt:
                filt_ok = False
            else:
                mt = sum(cl[-filt:]) / filt
                filt_ok = not ((sig == 1 and q["price"] <= mt)
                               or (sig == -1 and q["price"] >= mt))
        # 反向信号先平仓（不受过滤限制），过滤只决定要不要反手开新仓
        cur_bar = str(rows[-1].get("d") or "")
        if pos and ((sig == 1 and pos["side"] == "short")
                    or (sig == -1 and pos["side"] == "long")):
            if pos.get("last_bar_d") == cur_bar:
                # 同一根 K 线内已经反手过一次，避免 10 秒轮询随价格抖动反复翻向
                continue
            close_position(d, pid, "（策略反手）" if filt_ok
                           else "（策略反手·过滤未开新仓）")
            pid, pos = position_for(d, contract)
        # 节后首日不追：只允许反向信号平仓，不反手、不开新仓
        if post_holiday:
            filt_ok = False
        if not filt_ok:
            continue
        if sig == 1:  # 多头信号
            if not pos:
                res = open_position(d, contract, "long", 1, "（策略自动）")
                if isinstance(res, dict) and res.get("id"):
                    d["positions"][res["id"]]["bars_at_open"] = len(rows)
                    d["positions"][res["id"]]["last_bar"] = len(rows)
                    d["positions"][res["id"]]["last_bar_d"] = cur_bar
                    d["positions"][res["id"]]["open_bar_d"] = cur_bar
                    save_data(d)
        elif sig == -1:  # 空头信号
            if not pos:
                res = open_position(d, contract, "short", 1, "（策略自动）")
                if isinstance(res, dict) and res.get("id"):
                    d["positions"][res["id"]]["bars_at_open"] = len(rows)
                    d["positions"][res["id"]]["last_bar"] = len(rows)
                    d["positions"][res["id"]]["last_bar_d"] = cur_bar
                    d["positions"][res["id"]]["open_bar_d"] = cur_bar
                    save_data(d)


# ---------------- 轮询 ----------------
def tick() -> None:
    try:
        STATE["quotes"] = fetch_quotes()
        STATE["last_tick"] = time.strftime("%Y-%m-%d %H:%M:%S")
        STATE["last_error"] = ""
    except Exception as exc:  # noqa: BLE001
        STATE["last_error"] = f"{type(exc).__name__}: {exc}"
        return
    try:
        d = load_data()
        auto_trade(d)
    except Exception as exc:  # noqa: BLE001
        STATE["last_error"] = f"auto: {exc}"


def loop() -> None:
    while True:
        tick()
        time.sleep(POLL)


# ---------------- HTTP ----------------
def client_ip(handler) -> str:
    peer = handler.client_address[0]
    if peer in ("127.0.0.1", "::1"):
        for h in ("CF-Connecting-IP", "X-Forwarded-For"):
            v = handler.headers.get(h)
            if v:
                return v.split(",")[0].strip()
    return peer


def is_writer(handler) -> bool:
    """内网 / Tailscale 可写；公网只读。"""
    ip = client_ip(handler)
    return ip.startswith(("192.168.", "10.", "172.", "100.", "127."))


RO_SCRIPT = """<script>
window.__RO__ = true;
(function(){
  document.body.classList.add('ro');
  var st = document.createElement('style');
  st.textContent = 'body.ro input,body.ro select:not(#kContract){opacity:.35;filter:grayscale(1);pointer-events:none;color:#8b98a5}body.ro #kContract{opacity:1;filter:none;pointer-events:auto}body.ro .card strong{opacity:.8}';
  document.head.appendChild(st);
  var badge = document.createElement('div');
  badge.id = 'roBadge';
  badge.textContent = '只读模式';
  badge.style.cssText = 'position:fixed;top:12px;right:14px;z-index:999;font-size:12px;color:#f0b429;border:1px solid #7a5c00;background:#2a2200;padding:3px 9px;border-radius:6px';
  document.body.appendChild(badge);
  function roFix(){
    document.querySelectorAll('#openBtn,#resetBtn,[data-save],[data-close]').forEach(function(e){e.remove()});
    document.querySelectorAll('#strategyBox select,#strategyBox input').forEach(function(e){e.remove()});
    document.querySelectorAll('input,select').forEach(function(e){ if(e.id==='kContract') return; if(!e.disabled) e.disabled = true; });
  }
  roFix();
  new MutationObserver(roFix).observe(document.body, {childList:true, subtree:true});
  setInterval(roFix, 800);
})();
</script>"""


PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>期货自动模拟盘</title>
<style>
:root{--bg:#0f1419;--card:#171e26;--line:#243040;--txt:#e6edf3;--dim:#8b98a5;--up:#f6465d;--down:#0ecb81;--acc:#3b82f6;--warn:#d29922}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.6 -apple-system,"Microsoft YaHei",sans-serif}
.wrap{max-width:1000px;margin:0 auto;padding:16px}
h1{font-size:18px;margin:0 0 2px}.sub{color:var(--dim);font-size:12px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:14px}
.sitem.star{border-left:3px solid #f5c518;padding-left:11px;background:linear-gradient(90deg,rgba(245,197,24,.07),transparent 65%)}
.star-t{font-size:15px;cursor:pointer;color:#5a6672;line-height:1;user-select:none;flex:none}
.star-t.on{color:#f5c518}
body.ro .star-t{cursor:default}
tr.starrow td{background:rgba(245,197,24,.05)}
.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:10px}
.m{background:#0d1319;border:1px solid var(--line);border-radius:8px;padding:10px}
.m .k{color:var(--dim);font-size:11px}.m .v{font-size:17px;font-weight:600;margin-top:2px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:7px 6px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{color:var(--dim);font-weight:500;font-size:12px}
input,select{background:#0d1319;border:1px solid var(--line);color:var(--txt);border-radius:6px;padding:7px;font-size:13px;outline:none;width:100%}
button{background:var(--acc);color:#fff;border:0;border-radius:6px;padding:8px 12px;font-size:13px;cursor:pointer}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--txt)}
.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:8px;align-items:end}
.cardhead{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.cardhead b{font-size:15px;font-weight:600;color:#fff}
.cardhead>span{font-size:13px}
.grid4{display:grid;grid-template-columns:repeat(auto-fill,minmax(118px,1fr));gap:10px;align-items:start;margin-bottom:10px}
.grid4>div>label{display:block;font-size:11px;color:var(--dim);margin-bottom:4px;line-height:1.3;white-space:nowrap}
.grid4>div>input,.grid4>div>select{width:100%;box-sizing:border-box}
.grid4>div>div{font-size:13px;padding-top:7px}
.grid4 .btns{display:flex;align-items:flex-end;gap:6px;white-space:nowrap}
.sigline{font-size:12px;color:var(--dim);padding-top:8px;border-top:1px solid var(--line)}
details.offbox .grid4{opacity:.7}
.frow{display:flex;align-items:center;gap:16px;flex-wrap:wrap;margin-bottom:8px}
.fgroup{font-size:11px;color:var(--dim);border:1px solid var(--line);border-radius:4px;padding:1px 7px;white-space:nowrap;flex:none}
.fi{display:inline-flex;align-items:center;gap:6px;white-space:nowrap;flex:none}
.fi>i{font-style:normal;font-size:12px;color:var(--dim)}
.fi>b{font-weight:500;font-size:13px}
.fi>input,.fi>select{width:auto;min-width:72px;max-width:130px;padding:5px 7px;font-size:13px}
.fi>input[data-k="params"]{min-width:150px;max-width:190px}
.frow .fbtn{margin-left:auto;display:flex;gap:6px;flex:none}
details.offbox .frow{opacity:.75}
.up{color:var(--up)}.down{color:var(--down)}
.hint{color:var(--dim);font-size:12px}.flex{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
details.offbox{margin-top:2px;border-top:1px dashed var(--line);padding-top:2px}
details.offbox>summary{cursor:pointer;color:var(--dim);font-size:12px;padding:9px 0;user-select:none;list-style:none}
details.offbox>summary::-webkit-details-marker{display:none}
details.offbox>summary:before{content:'\25B8';display:inline-block;margin-right:6px;transition:transform .15s}
details.offbox[open]>summary:before{content:'\25BE'}
details.offbox .row{opacity:.7}
.logbox{max-height:140px;overflow:auto;font-size:12.5px;color:#a8b6c5}
.pill{font-size:12px;padding:2px 8px;border-radius:999px;border:1px solid var(--line);color:var(--dim)}
.pill.on{color:var(--down);border-color:rgba(14,203,129,.4)}
canvas{width:100%;height:300px;display:block}
</style></head><body>
<div style="position:fixed;top:12px;left:14px;z-index:99;font-size:12.5px">
  <a href="/menu" style="color:#8b98a5;text-decoration:none;border:1px solid #243040;border-radius:6px;padding:4px 10px;background:#171e26">← 返回选择</a>
</div>
<div class="wrap">
<div class="flex" style="justify-content:space-between;align-items:flex-start">
  <div><h1>🛢 期货自动模拟盘</h1><div class="sub">玉米 / 豆粕 / 螺纹钢 · 主力合约 · 夜盘 · 多空 · 保证金 · 策略自动交易</div></div>
  <span class="pill" id="session">—</span>
</div>

<div class="card"><div class="metrics" id="overview"></div>
  <div class="flex" style="justify-content:space-between;margin-top:10px">
    <span class="hint" id="tickInfo">—</span>
    <button class="ghost" id="resetBtn">重置账户</button>
  </div>
</div>

<div class="card">
  <div class="flex" style="justify-content:space-between;margin-bottom:8px">
    <strong>策略（自动交易）</strong>
    <span class="hint">按日线信号自动开平仓，每个品种最多 1 手</span>
  </div>
  <div id="strategyBox"></div>
</div>

<div class="card">
  <div class="flex" style="justify-content:space-between;margin-bottom:8px">
    <strong>K 线</strong>
    <span class="flex" style="gap:6px">
      <select id="kContract" style="width:auto"></select>
      <button class="ghost" id="kDay" style="padding:3px 10px;font-size:12px">日线</button>
      <button class="ghost" id="k15" style="padding:3px 10px;font-size:12px">15分</button>
      <button class="ghost" id="k30" style="padding:3px 10px;font-size:12px">30分</button>
      <button class="ghost" id="k60" style="padding:3px 10px;font-size:12px">60分</button>
    </span>
    <span class="hint" id="kLegend">▲ 买入　▼ 卖出</span>
  </div>
  <canvas id="kline"></canvas>
</div>

<div class="card">
  <strong>持仓</strong>
  <div id="posBox" style="margin-top:8px"></div>
</div>

<div class="card">
  <strong>成交记录</strong>
  <div id="tradeBox" style="margin-top:8px"></div>
</div>

<div class="card">
  <strong>引擎日志</strong>
  <div class="logbox" id="logBox"></div>
</div>
</div>
<script>
const $ = s => document.querySelector(s);
const fmt = (v,d=0) => (v===null||v===undefined||isNaN(v)) ? '-' : Number(v).toFixed(d);
const sign = v => v>=0 ? 'up' : 'down';
let QUOTES = [], KROWS = [], KDATA = null, KZOOM = null;
let KP = localStorage.getItem('fut_kp') || 'day';
let KPRICE = null, KLASTKEY = '';
const NAMES = {ma:'双均线', rsi:'RSI', breakout:'突破'};
const PDEF = {ma:{fast:5,slow:20}, rsi:{period:14,low:30,high:70}, breakout:{n:20}};
const PL = {day:'日线','15':'15分钟','30':'30分钟','60':'60分钟'};

async function load() {
  try {
    const d = await (await fetch('/api/state')).json();
    QUOTES = d.quotes || [];
    const a = d.account || {};
    $('#overview').innerHTML = `
      <div class="m"><div class="k">权益</div><div class="v">${fmt(a.equity,0)}</div></div>
      <div class="m"><div class="k">可用</div><div class="v">${fmt(a.available,0)}</div></div>
      <div class="m"><div class="k">保证金</div><div class="v">${fmt(a.margin,0)}</div></div>
      <div class="m"><div class="k">浮动盈亏</div><div class="v ${sign(a.floating||0)}">${fmt(a.floating,0)}</div></div>
      <div class="m"><div class="k">已实现</div><div class="v ${sign(a.realized||0)}">${fmt(a.realized,0)}</div></div>
      <div class="m"><div class="k">风险度</div><div class="v">${fmt(a.risk,1)}%</div></div>`;
    $('#session').textContent = a.session ? '交易中' : '休市';
    $('#session').className = 'pill ' + (a.session ? 'on' : '');
    $('#tickInfo').textContent = '上次刷新：' + (a.last_tick || '—') + (a.last_error ? ' · 异常：'+a.last_error : '');
    renderStrategy();
    renderPos(a.positions || []);
    renderTrades(d.trades || []);
    $('#logBox').innerHTML = (d.logs||[]).slice(0,50).map(l => `<div><span class="hint">${l.t}</span> ${l.msg}</div>`).join('') || '<div class="hint">暂无</div>';
    if(!$('#kContract').options.length){
      $('#kContract').innerHTML = QUOTES.map(q => {
        const pp = (q.params||{}).fast ? ` MA${q.params.fast}/${q.params.slow}` : '';
        return `<option value="${q.contract}">${q.name}${/\\d{4}/.test(q.name||'') ? '' : '（'+(q.main||'')+'）'}${pp} · ${PL[q.period]||q.period}${q.enabled?'':'（停）'}</option>`;
      }).join('');
      const _kc = localStorage.getItem('fut_kc');
      if(_kc && QUOTES.some(x => x.contract === _kc)) $('#kContract').value = _kc;
      loadKline();
    }
    const curQ = QUOTES.find(x => x.contract === ($('#kContract').value || (QUOTES[0]||{}).contract));
    if(curQ && curQ.price){ KPRICE = curQ.price; if(KROWS.length) drawKline(); }
  } catch (e) { /* ignore */ }
}

function renderStrategy(){
  const ro = window.__RO__ === true;
  const paramsTxt = q => Object.entries(q.params||{}).map(function(kv){return kv[0]+'='+kv[1]}).join(',');
  const head = q => `<div class="cardhead">
        <span class="star-t${q.star?' on':''}" ${ro?'':'data-star="'+q.contract+'"'} title="标记为重点（置顶并高亮）">${q.star?'★':'☆'}</span>
        <b>${q.name}</b>
        <span>${fmt(q.price,2)} <span class="${sign(q.chg)}">${q.chg>0?'+':''}${fmt(q.chg,2)}%</span></span>
        <span class="hint">盈亏 <span class="${sign(q.total_pnl)}">${q.total_pnl>0?'+':''}${fmt(q.total_pnl,0)}</span>${q.pos_qty?` ｜ 持仓 ${q.pos_qty}手 <span class="${sign(q.pos_pnl)}">${q.pos_pnl>0?'+':''}${fmt(q.pos_pnl,0)}</span>`:''}</span>
        <span class="pill ${q.enabled?'on':''}">${q.enabled?'启用':'停用'}</span>
      </div>`;
  const tail = q => `<div class="sigline">最近信号：${q.last_signal||'—'} ｜ 当前：${q.bias||'—'}</div>`;
  const card = q => ro ? `
    <div class="sitem${q.star?' star':''}" style="margin-bottom:14px;padding-bottom:10px;border-bottom:1px solid var(--line)">
      ${head(q)}
      <div class="frow">
        <span class="fgroup">开仓</span>
        <span class="fi"><i>策略</i><b>${NAMES[q.strategy]||q.strategy}</b></span>
        <span class="fi"><i>周期</i><b>${PL[q.period]||'日线'}</b></span>
        <span class="fi"><i>参数</i><b>${paramsTxt(q)}</b></span>
        <span class="fi"><i>过滤MA</i><b>${q.filter||'—'}</b></span>
      </div>
      <div class="frow">
        <span class="fgroup">风控</span>
        <span class="fi"><i>止盈</i><b>${q.stop_win?fmt(q.stop_win,1)+'%':'—'}</b></span>
        <span class="fi"><i>止损</i><b>${q.stop_loss?fmt(q.stop_loss,1)+'%':'—'}</b></span>
        <span class="fi"><i>移动止损</i><b>${q.trail?fmt(q.trail,1)+'%':'—'}</b></span>
        <span class="fi"><i>保本</i><b>${q.trail?fmt(q.breakeven,1)+'%':'—'}</b></span>
        <span class="fi"><i>最少持</i><b>${q.min_hold?q.min_hold+'根':'—'}</b></span>
      </div>
      ${tail(q)}
    </div>` : `
    <div class="sitem${q.star?' star':''}" style="margin-bottom:14px;padding-bottom:10px;border-bottom:1px solid var(--line)">
      ${head(q)}
      <div class="frow">
        <span class="fgroup">开仓</span>
        <label class="fi"><i>策略</i>
          <select data-ct="${q.contract}" data-k="strategy">
            ${Object.entries(NAMES).map(([k,v])=>`<option value="${k}" ${k===q.strategy?'selected':''}>${v}</option>`).join('')}
          </select></label>
        <label class="fi"><i>周期</i>
          <select data-ct="${q.contract}" data-k="period">
            <option value="day" ${q.period==='day'?'selected':''}>日线</option>
            <option value="60" ${q.period==='60'?'selected':''}>60分钟</option>
            <option value="30" ${q.period==='30'?'selected':''}>30分钟</option>
            <option value="15" ${q.period==='15'?'selected':''}>15分钟</option>
          </select></label>
        <label class="fi"><i>参数</i>
          <input data-ct="${q.contract}" data-k="params" value="${paramsTxt(q)}"></label>
        <label class="fi"><i>过滤MA</i>
          <input data-ct="${q.contract}" data-k="filter" type="number" step="10" value="${q.filter||0}"></label>
      </div>
      <div class="frow">
        <span class="fgroup">风控</span>
        <label class="fi"><i>止盈%</i>
          <input data-ct="${q.contract}" data-k="stop_win" type="number" step="0.1" value="${q.stop_win||0}"></label>
        <label class="fi"><i>止损%</i>
          <input data-ct="${q.contract}" data-k="stop_loss" type="number" step="0.1" value="${q.stop_loss||0}"></label>
        <label class="fi"><i>移动止损%</i>
          <input data-ct="${q.contract}" data-k="trail" type="number" step="0.1" value="${q.trail||0}"></label>
        <label class="fi"><i>保本%</i>
          <input data-ct="${q.contract}" data-k="breakeven" type="number" step="0.1" value="${q.breakeven||0}"></label>
        <label class="fi"><i>最少持</i>
          <input data-ct="${q.contract}" data-k="min_hold" type="number" step="1" value="${q.min_hold||0}" style="min-width:56px;max-width:64px"></label>
        <label class="fi"><i>网格反手%</i>
          <input data-ct="${q.contract}" data-k="flip" type="number" step="0.1" value="${q.flip||0}" style="min-width:56px;max-width:64px" title="0=不启用网格；非0时浮亏达该百分比即平仓反向"></label>
      </div>
      <div class="frow">
        <span class="fgroup">状态</span>
        <label class="fi"><input type="checkbox" data-ct="${q.contract}" data-k="enabled" ${q.enabled?'checked':''} style="width:auto;min-width:0"><i>启用</i></label>
        <span class="fbtn"><button class="ghost" data-save="${q.contract}">保存</button><button class="ghost" data-off="${q.contract}" ${q.enabled?'':'disabled'}>停用</button></span>
      </div>
      ${tail(q)}
    </div>`;
  // 重点品种置顶（后端已排序，这里再稳一次，防止只读模式拿到旧缓存）
  const sorted = QUOTES.slice().sort(function(a,b){ return (b.star?1:0)-(a.star?1:0); });
  const onQ = sorted.filter(function(q){return q.enabled;});
  const offQ = sorted.filter(function(q){return !q.enabled;});
  $('#strategyBox').innerHTML = onQ.map(card).join('') +
    (offQ.length ? '<details class="offbox"><summary>已停用 ' + offQ.length + ' 套策略 · 点开可查看参数或重新启用</summary>' + offQ.map(card).join('') + '</details>' : '');
  if(ro) return;
  document.querySelectorAll('[data-star]').forEach(el => el.onclick = async () => {
    await fetch('/api/star', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({contract: el.dataset.star})});
    load();
  });
  document.querySelectorAll('[data-save]').forEach(b => b.onclick = async () => {
    const ct = b.dataset.save;
    const get = k => document.querySelector(`[data-ct="${ct}"][data-k="${k}"]`);
    const params = {};
    (get('params').value||'').split(',').forEach(seg => {
      const [k,v] = seg.split('=');
      if(k && v !== undefined && !isNaN(Number(v))) params[k.trim()] = Number(v);
    });
    const body = {
      contract: ct,
      name: get('strategy').value,
      params,
      period: get('period').value,
      stop_win: Number(get('stop_win').value) || 0,
      stop_loss: Number(get('stop_loss').value) || 0,
      filter: Number(get('filter').value) || 0,
      trail: Number(get('trail').value) || 0,
      breakeven: Number(get('breakeven').value) || 0,
      min_hold: Number(get('min_hold').value) || 0,
      flip: Number(get('flip').value) || 0,
      enabled: get('enabled').checked
    };
    await fetch('/api/strategy', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
    load();
  });
  document.querySelectorAll('[data-off]').forEach(b => b.onclick = async () => {
    const ct = b.dataset.off;
    const get = k => document.querySelector(`[data-ct="${ct}"][data-k="${k}"]`);
    const params = {};
    (get('params').value||'').split(',').forEach(seg => {
      const [k,v] = seg.split('=');
      if(k && v !== undefined && !isNaN(Number(v))) params[k.trim()] = Number(v);
    });
    await fetch('/api/strategy', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({contract: ct, name: get('strategy').value, params, period: get('period').value,
        stop_win: Number(get('stop_win').value)||0, stop_loss: Number(get('stop_loss').value)||0,
        filter: Number(get('filter').value)||0,
        trail: Number(get('trail').value)||0, breakeven: Number(get('breakeven').value)||0,
        min_hold: Number(get('min_hold').value)||0,
        flip: Number(get('flip').value)||0,
        enabled: false})});
    load();
  });
}

function renderPos(list) {
  if (!list.length) { $('#posBox').innerHTML = '<div class="hint" style="padding:10px">无持仓</div>'; return; }
  $('#posBox').innerHTML = `<table><thead><tr><th>策略</th><th>方向</th><th>手数</th><th>开仓价</th><th>现价</th><th>浮动盈亏</th><th>保证金</th><th>操作</th></tr></thead><tbody>${
    list.map(p => `<tr class="${p.star?'starrow':''}">
      <td><b>${p.star?'<span style="color:#f5c518;margin-right:4px">★</span>':''}${p.label||p.name}</b><span class="hint"> · ${p.symbol||p.main||''}@${fmt(p.open_price,2)}</span></td><td class="${p.side==='多'?'up':'down'}">${p.side}</td><td>${p.qty}</td>
      <td>${fmt(p.open_price,2)}</td><td>${fmt(p.price,2)}</td>
      <td class="${sign(p.pnl)}">${fmt(p.pnl,0)}</td><td>${fmt(p.margin,0)}</td>
      <td><button class="ghost" data-close="${p.id}">平仓</button></td></tr>`).join('')
  }</tbody></table>`;
  document.querySelectorAll('[data-close]').forEach(b => b.onclick = async () => {
    if (!confirm('确定平仓？')) return;
    await fetch('/api/close', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({id: b.dataset.close})});
    load();
  });
}

function renderTrades(list) {
  if (!list.length) { $('#tradeBox').innerHTML = '<div class="hint" style="padding:10px">还没有成交</div>'; return; }
  $('#tradeBox').innerHTML = `<table><thead><tr><th>时间</th><th>品种</th><th>方向</th><th>手数</th><th>开仓价</th><th>平仓价</th><th>盈亏</th></tr></thead><tbody>${
    list.slice(0,30).map(t => { const _q = (window.QUOTES||[]).find(x=>x.contract===t.contract)||{}; return `<tr><td class="hint">${t.t}</td><td>${_q.name||t.name}</td>
      <td class="${t.side==='多'?'up':'down'}">${t.side}</td><td>${t.qty}</td>
      <td>${fmt(t.open_price,2)}</td><td>${fmt(t.close_price,2)}</td>
      <td class="${sign(t.pnl)}">${fmt(t.pnl,0)}</td></tr>`}).join('')
  }</tbody></table>`;
}

async function loadKline(){
  const ct = $('#kContract').value || ((QUOTES[0]||{}).contract || 'C');
  const key = ct + ':' + KP;
  const changed = key !== KLASTKEY; KLASTKEY = key;
  const r = await fetch('/api/kline?contract=' + ct + '&period=' + KP);
  const d = await r.json();
  KDATA = d; KROWS = d.rows || []; KPRICE = d.price || null;
  if(changed) KZOOM = null;
  drawKline();
}

function drawKline(){
  const cv = $('#kline'), dpr = window.devicePixelRatio||1;
  const w = cv.clientWidth, h = cv.clientHeight;
  cv.width = w*dpr; cv.height = h*dpr;
  const ctx = cv.getContext('2d');
  ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,w,h);
  const all = KROWS;
  if(all.length < 2){ ctx.fillStyle='#8b98a5'; ctx.font='13px sans-serif'; ctx.fillText('数据不足', 12, 24); return; }
  if(!KZOOM || KZOOM.b >= all.length) KZOOM = {a:0, b:all.length-1};
  let zs = Math.max(0, Math.min(KZOOM.a, all.length-2));
  let ze = Math.max(zs+1, Math.min(KZOOM.b, all.length-1));
  KZOOM = {a:zs, b:ze};
  const rows = all.slice(zs, ze+1);
  // 用实时价刷新最后一根（K 线数据源只给已收盘的 bar）
  if(KPRICE && rows.length){
    const lr = rows[rows.length-1];
    rows[rows.length-1] = Object.assign({}, lr, {
      c: KPRICE,
      h: Math.max(lr.h, KPRICE),
      l: Math.min(lr.l, KPRICE)
    });
  }
  const pad={l:56,r:58,t:14,b:22};
  const W=w-pad.l-pad.r, H=h-pad.t-pad.b;
  let lo=Math.min(...rows.map(r=>r.l)), hi=Math.max(...rows.map(r=>r.h));
  const p2=(hi-lo)*0.08||1; lo-=p2; hi+=p2;
  const X=i=>pad.l+i/(rows.length-1)*W;
  const Y=v=>pad.t+(1-(v-lo)/(hi-lo))*H;
  ctx.strokeStyle='#1e293b'; ctx.fillStyle='#8b98a5'; ctx.font='11px sans-serif';
  for(let g=0;g<=4;g++){
    const y=pad.t+H*g/4;
    ctx.beginPath(); ctx.moveTo(pad.l,y); ctx.lineTo(pad.l+W,y); ctx.stroke();
    ctx.fillText((hi-(hi-lo)*g/4).toFixed(0),4,y+4);
  }
  ctx.fillText(rows[0].d, pad.l, h-6);
  ctx.fillText(rows[rows.length-1].d, pad.l+W-70, h-6);
  const bw = Math.max(1.2, W/rows.length*0.62);
  rows.forEach((r,i)=>{
    const up = r.c >= r.o;
    const color = up ? '#f6465d' : '#0ecb81';
    const x = X(i);
    ctx.strokeStyle = color; ctx.fillStyle = color; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(x, Y(r.h)); ctx.lineTo(x, Y(r.l)); ctx.stroke();
    const y1 = Y(Math.max(r.o,r.c)), y2 = Y(Math.min(r.o,r.c));
    ctx.fillRect(x-bw/2, y1, bw, Math.max(1, y2-y1));
  });
  const ma = (n, color, dash) => {
    ctx.save();
    ctx.strokeStyle=color; ctx.lineWidth=dash?1:1.2;
    if(dash) ctx.setLineDash([5,4]);
    ctx.beginPath();
    let started=false;
    rows.forEach((r,i)=>{
      if(i+1<n) return;
      let sum=0; for(let k=i+1-n;k<=i;k++) sum+=rows[k].c;
      const v=sum/n;
      if(!started){ ctx.moveTo(X(i),Y(v)); started=true; } else ctx.lineTo(X(i),Y(v));
    });
    ctx.stroke();
    ctx.restore();
  };
  const kq = QUOTES.find(x => x.contract === ($('#kContract').value || '')) || {};
  const pf = (kq.params || {}).fast || 5, ps = (kq.params || {}).slow || 20;
  const pfl = kq.filter || 0;
  ma(pf,'#e3b341'); ma(ps,'#a371f7');
  if(pfl) ma(pfl,'#6b7280',true);
  const _lg = $('#kLegend');
  if(_lg) _lg.textContent = `▲ 买入　▼ 卖出　黄=MA${pf}　紫=MA${ps}` + (pfl ? `　灰虚线=MA${pfl}` : '');
  // 当前价浮标（右侧最新价线）
  const lastBar = rows[rows.length-1];
  const cur = lastBar.c;
  const upNow = rows.length > 1 ? cur >= rows[rows.length-2].c : true;
  const fbCol = upNow ? '#f6465d' : '#0ecb81';
  const fy = Math.max(pad.t, Math.min(pad.t+H, Y(cur)));
  ctx.save();
  ctx.strokeStyle = fbCol; ctx.lineWidth = 1; ctx.setLineDash([4,3]);
  ctx.beginPath(); ctx.moveTo(pad.l, fy); ctx.lineTo(pad.l+W, fy); ctx.stroke();
  ctx.setLineDash([]);
  const label = cur.toFixed(cur >= 1000 ? 0 : 2);
  ctx.font = '11px sans-serif';
  const tw = Math.max(46, ctx.measureText(label).width + 10);
  ctx.fillStyle = fbCol;
  ctx.fillRect(pad.l+W+3, fy-8, tw, 16);
  ctx.fillStyle = '#fff';
  ctx.fillText(label, pad.l+W+8, fy+4);
  ctx.restore();
  // 买卖箭头（成交记录按日期匹配）
  if(KDATA && KDATA.trades){
    const idx = {}; rows.forEach((r,i)=>idx[KP==='60' ? r.d.slice(0,13) : r.d] = i);
    KDATA.trades.forEach(t=>{
      const i = idx[KP==='60' ? (t.t||'').slice(0,13) : (t.t||'').slice(0,10)];
      if(i === undefined) return;
      const x = X(i);
      const buy = t.side === '多';
      const y = buy ? Y(rows[i].l)+12 : Y(rows[i].h)-12;
      ctx.beginPath();
      if(buy){ ctx.moveTo(x, y-7); ctx.lineTo(x-5, y+2); ctx.lineTo(x+5, y+2); }
      else { ctx.moveTo(x, y+7); ctx.lineTo(x-5, y-2); ctx.lineTo(x+5, y-2); }
      ctx.closePath(); ctx.fillStyle = buy ? '#f6465d' : '#0ecb81';
      ctx.fill();
    });
  }
}

$('#kContract').onchange = () => { localStorage.setItem('fut_kc', $('#kContract').value); loadKline(); };
$('#kDay').onclick = () => { KP = 'day'; localStorage.setItem('fut_kp','day'); loadKline(); };
$('#k15').onclick = () => { KP = '15'; localStorage.setItem('fut_kp','15'); loadKline(); };
$('#k30').onclick = () => { KP = '30'; localStorage.setItem('fut_kp','30'); loadKline(); };
$('#k60').onclick = () => { KP = '60'; localStorage.setItem('fut_kp','60'); loadKline(); };

/* K 线缩放：滚轮 / 双指 / 拖动 / 双击复位 */
function klineZoom(center, factor){
  const all = KROWS;
  if(all.length < 5 || !KZOOM) return;
  const len = KZOOM.b - KZOOM.a + 1;
  const newLen = Math.max(10, Math.min(all.length, Math.round(len * factor)));
  if(newLen === len) return;
  const ratio = (center - KZOOM.a) / Math.max(1, len - 1);
  let a = Math.round(center - ratio * (newLen - 1));
  let b = a + newLen - 1;
  if(a < 0){ a = 0; b = newLen - 1; }
  if(b > all.length - 1){ b = all.length - 1; a = b - newLen + 1; }
  KZOOM = {a, b};
  drawKline();
}
function klinePan(delta){
  const all = KROWS;
  if(all.length < 5 || !KZOOM) return;
  const len = KZOOM.b - KZOOM.a + 1;
  let a = KZOOM.a + delta, b = KZOOM.b + delta;
  if(a < 0){ a = 0; b = len - 1; }
  if(b > all.length - 1){ b = all.length - 1; a = b - len + 1; }
  KZOOM = {a, b};
  drawKline();
}
(function(){
  const cv = $('#kline');
  if(!cv) return;
  cv.style.cursor = 'grab';
  cv.title = '滚轮/双指缩放，拖动平移，双击复位';
  cv.addEventListener('wheel', e => {
    if(!KROWS.length || !KZOOM) return;
    e.preventDefault();
    const rect = cv.getBoundingClientRect();
    const x = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    klineZoom(KZOOM.a + x * (KZOOM.b - KZOOM.a), e.deltaY > 0 ? 1.25 : 0.8);
  }, {passive:false});
  let drag = null;
  cv.addEventListener('mousedown', e => { drag = e.clientX; cv.style.cursor='grabbing'; });
  window.addEventListener('mousemove', e => {
    if(drag === null) return;
    const rect = cv.getBoundingClientRect();
    const perPx = (KZOOM.b - KZOOM.a) / Math.max(1, rect.width);
    const dx = e.clientX - drag; drag = e.clientX;
    klinePan(-dx * perPx);
  });
  window.addEventListener('mouseup', () => { drag = null; cv.style.cursor='grab'; });
  let touch = null;
  cv.addEventListener('touchstart', e => {
    if(e.touches.length === 1) touch = {mode:'pan', x:e.touches[0].clientX};
    else if(e.touches.length === 2) touch = {mode:'pinch', d:Math.hypot(
      e.touches[0].clientX-e.touches[1].clientX, e.touches[0].clientY-e.touches[1].clientY)};
  }, {passive:true});
  cv.addEventListener('touchmove', e => {
    if(!touch || !KROWS.length || !KZOOM) return;
    if(touch.mode === 'pan' && e.touches.length === 1){
      e.preventDefault();
      const rect = cv.getBoundingClientRect();
      const perPx = (KZOOM.b - KZOOM.a) / Math.max(1, rect.width);
      const dx = e.touches[0].clientX - touch.x; touch.x = e.touches[0].clientX;
      klinePan(-dx * perPx);
    } else if(touch.mode === 'pinch' && e.touches.length === 2){
      e.preventDefault();
      const d = Math.hypot(e.touches[0].clientX-e.touches[1].clientX, e.touches[0].clientY-e.touches[1].clientY);
      if(touch.d > 0) klineZoom((KZOOM.a + KZOOM.b) / 2, touch.d / d);
      touch.d = d;
    }
  }, {passive:false});
  cv.addEventListener('touchend', () => { touch = null; });
  cv.addEventListener('dblclick', () => {
    if(!KROWS.length) return;
    KZOOM = {a:0, b:KROWS.length - 1};
    drawKline();
  });
})();
$('#resetBtn').onclick = async () => {
  if (!confirm('重置会清空持仓和成交，确定？')) return;
  await fetch('/api/reset', {method:'POST'});
  load();
};
load();
setInterval(load, 5000);
setInterval(loadKline, 60000);
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "FuturesSim/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            page = PAGE
            if not is_writer(self):
                page = page.replace("</body>", RO_SCRIPT + "</body>")
            return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
        if u.path == "/api/state":
            d = load_data()
            return self._json({
                "account": account_view(d), "quotes": quotes_view(),
                "trades": d.get("trades", []), "logs": d.get("logs", []),
                "rolls": d.get("rolls", []),
            })
        if u.path == "/api/kline":
            contract = (q.get("contract") or ["AU"])[0]
            period = (q.get("period") or ["day"])[0]
            rows = get_kline(contract, period) if contract in FUTURES else []
            d = load_data()
            trades = [t for t in d.get("trades", []) if t.get("contract") == contract]
            return self._json({"contract": contract, "period": period, "rows": rows,
                               "price": quote_for(contract).get("price") if contract in FUTURES else None,
                               "trades": trades[:80]})
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not is_writer(self):
            return self._json({"error": "只读模式，仅内网可操作"}, 403)
        body = self._body()
        d = load_data()
        if u.path == "/api/star":
            ct = str(body.get("contract") or "")
            if ct not in FUTURES:
                return self._json({"error": "未知合约"}, 400)
            lst = d.setdefault("starred", [])
            if ct in lst:
                lst.remove(ct)
                log(d, f"{FUTURES[ct]['name']} 取消重点标记")
            else:
                lst.append(ct)
                log(d, f"{FUTURES[ct]['name']} 标记为重点")
            save_data(d)
            return self._json({"ok": True, "starred": lst})
        if u.path == "/api/strategy":
            ct = str(body.get("contract") or "")
            if ct not in FUTURES:
                return self._json({"error": "未知合约"}, 400)
            name = str(body.get("name") or "ma")
            if name not in STRATEGIES:
                return self._json({"error": "未知策略"}, 400)
            params = body.get("params") or dict(STRATEGIES[name]["params"])
            # 以现有配置为基底再覆盖表单字段：flip / holiday 等不在表单里的键必须保留，
            # 否则在网页上点一次"保存/停用"就会把网格策略的 flip 抹掉，变成普通均线策略。
            cfg_new = dict(d["strategy"].get(ct) or {})
            cfg_new.update({
                "name": name, "params": params,
                "period": str(body.get("period") or "day"),
                "enabled": bool(body.get("enabled", True)),
                "stop_win": float(body.get("stop_win") or 0),
                "stop_loss": float(body.get("stop_loss") or 0),
                "filter": int(body.get("filter") or 0),
                "trail": float(body.get("trail") or 0),
                "breakeven": float(body.get("breakeven") or 1.0),
                "min_hold": int(body.get("min_hold") or 0),
            })
            if body.get("flip") is not None:
                cfg_new["flip"] = float(body.get("flip") or 0)
            d["strategy"][ct] = cfg_new
            log(d, f"{FUTURES[ct]['name']} 策略改为 {STRATEGIES[name]['label']} {params}")
            save_data(d)
            return self._json({"ok": True})
        if u.path == "/api/close":
            return self._json(close_position(d, str(body.get("id") or "")))
        if u.path == "/api/reset":
            cur = load_data()
            d = default_data()
            d["account"]["initial"] = float(cur["account"]["initial"])
            log(d, "账户已重置")
            save_data(d)
            return self._json({"ok": True})
        return self._json({"error": "not found"}, 404)


def main():
    tick()
    threading.Thread(target=loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"futures sim on http://0.0.0.0:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
