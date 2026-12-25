#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选股 + 监控 对外只读页面（8083）

  GET /            页面（两个 Tab：选股 / 监控）
  GET /api/result  选股结果
  GET /api/watchlist  监控行情
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import requests

from limitup import get_limit_up

BASE = Path(__file__).resolve().parent
RESULT = BASE / "screener_result.json"
CONFIG = Path("/opt/astock/config.json")
PORT = int(os.environ.get("SCREENER_PORT", "8083"))

SINA = "https://hq.sinajs.cn/list="
HDR = {"Referer": "https://finance.sina.com.cn",
       "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0"}

PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>选股 · 监控</title>
<style>
:root{--bg:#0f1216;--card:#171c22;--line:#242c36;--txt:#dfe6ee;--dim:#8b98a8;
--up:#f0574a;--down:#3fbf7f;--gold:#d9a441;--blue:#4f8ef7;}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;padding-bottom:40px}
header{padding:16px 16px 0;border-bottom:1px solid var(--line);
position:sticky;top:0;background:rgba(15,18,22,.97);backdrop-filter:blur(8px);z-index:9}
h1{margin:0 0 12px;font-size:17px;font-weight:600;letter-spacing:.3px}
h1 span{color:var(--gold)}
.tabs{display:flex;gap:0}
.tabs button{flex:1;padding:10px 0;border:0;background:transparent;color:var(--dim);
font-size:14px;cursor:pointer;border-bottom:2px solid transparent}
.tabs button.on{color:var(--txt);border-bottom-color:var(--gold);font-weight:600}
.meta{padding:10px 16px 0;font-size:12px;color:var(--dim)}
.meta b{color:var(--txt);font-weight:600}
.filters{display:flex;gap:8px;padding:10px 16px 12px;flex-wrap:wrap}
.filters button{flex:0 0 auto;padding:5px 13px;border-radius:15px;border:1px solid var(--line);
background:var(--card);color:var(--dim);font-size:12px;cursor:pointer}
.filters button.on{background:var(--gold);color:#12151a;border-color:var(--gold);font-weight:600}
.list{padding:6px 10px}
.row{background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:12px 14px;margin-bottom:8px;display:flex;align-items:center;gap:12px}
.left{flex:1;min-width:0}
.name{font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.name small{color:var(--dim);font-weight:400;margin-left:6px;font-size:12px}
.sub{font-size:12px;color:var(--dim);margin-top:3px}
.tags{margin-top:6px;display:flex;gap:5px;flex-wrap:wrap}
.tag{font-size:11px;padding:2px 7px;border-radius:4px;background:#202832;color:#9fb0c4}
.tag.hot{background:rgba(217,164,65,.16);color:var(--gold)}
.right{text-align:right;flex:0 0 auto}
.score{font-size:21px;font-weight:700;line-height:1}
.score.s1{color:var(--down)}.score.s2{color:var(--blue)}.score.s3{color:var(--dim)}
.grade{font-size:11px;color:var(--dim);margin-top:4px}
.pos{color:var(--up)}.neg{color:var(--down)}
.big{font-size:17px;font-weight:700}
.empty{text-align:center;padding:60px 20px;color:var(--dim)}
footer{text-align:center;padding:20px 16px;color:#5b6675;font-size:11px}
.hint{font-size:11px;color:#66707d;padding:0 16px 10px}
.hide{display:none}
.sec-card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-bottom:8px}
.sec-head{display:flex;justify-content:space-between;font-weight:600;font-size:15px}
.sec-head span:last-child{color:var(--gold)}
.sec-stocks{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.stk{font-size:12px;padding:3px 8px;border-radius:5px;background:#202832;color:#9fb0c4}
.stk b{color:var(--up);font-weight:600}
</style>
</head>
<body>
<header>
  <h1>选股 <span>·</span> 监控</h1>
  <div class="tabs">
    <button id="tabS" class="on">📊 选股</button>
    <button id="tabM">👀 监控</button>
    <button id="tabL">🔥 涨停板块</button>
  </div>
</header>

<div id="pageS">
  <div class="meta" id="meta">加载中…</div>
  <div class="filters" id="filters">
    <button class="on" data-f="all">全部</button>
    <button data-f="strong">强买点</button>
    <button data-f="good">较好</button>
    <button data-f="watch">观察</button>
    <button data-f="m60">60分向上</button>
  </div>
  <div class="hint">按「现在是否适合买」打分排序 · 分数高 = 趋势向上且回调到位</div>
  <div class="list" id="list"></div>
</div>

<div id="pageM" class="hide">
  <div class="meta" id="metaM">加载中…</div>
  <div class="hint">选股池由每日扫描自动维护：排列成立加入，排列破了自动移出</div>
  <div class="list" id="listM"></div>
</div>

<div id="pageL" class="hide">
  <div class="meta" id="metaL">加载中…</div>
  <div class="hint">今日涨停股按申万行业分组 · 每 30 秒刷新</div>
  <div class="list" id="listL"></div>
</div>

<footer>数据仅作形态筛选参考，不构成投资建议</footer>

<script>
let DATA = [], FILTER = 'all', MON = [], LIMITUP = null;
const gradeOf = s => s >= 118 ? ['强买点','s1'] : s >= 100 ? ['较好','s2'] : s >= 82 ? ['观察','s3'] : ['趋势在','s3'];
const cls = v => v > 0 ? 'pos' : v < 0 ? 'neg' : '';
const pct = v => (v > 0 ? '+' : '') + v.toFixed(2) + '%';

function renderS(){
  const list = document.getElementById('list');
  const rows = DATA.filter(r => FILTER === 'all' ? true :
    FILTER === 'm60' ? (r.m60_trend === '多头' || r.m60_trend === '偏多') :
    FILTER === 'strong' ? r.score >= 118 : FILTER === 'good' ? (r.score >= 100 && r.score < 118) :
    (r.score >= 82 && r.score < 100));
  if(!rows.length){ list.innerHTML = '<div class="empty">没有符合条件的股票</div>'; return; }
  list.innerHTML = rows.map(r => {
    const [g, c] = gradeOf(r.score);
    const tags = r.tags.map(t => `<span class="tag${t.includes('MA20')||t.includes('缩量')||t.includes('60分多头')?' hot':''}">${t}</span>`).join('');
    return `<div class="row">
      <div class="left">
        <div class="name">${r.name}<small>${r.code}</small></div>
        <div class="sub" style="color:var(--gold)">${r.sector || '未分类'}${r.product ? ' · ' + r.product : ''}</div>
        <div class="sub">现价 <b>${r.close.toFixed(2)}</b> · MA20 ${r.ma20.toFixed(2)}
          · 距MA20 <span class="${cls(r.dist_ma20)}">${r.dist_ma20>0?'+':''}${r.dist_ma20.toFixed(1)}%</span>
          · RSI ${r.rsi ?? '-'}</div>
        <div class="sub">60分钟：<b>${r.m60_trend || '-'}</b>${r.m60_ma20 != null ? ` · MA20 ${Number(r.m60_ma20).toFixed(2)} / MA60 ${Number(r.m60_ma60).toFixed(2)}` : ''}</div>
        <div class="tags">${tags}</div>
      </div>
      <div class="right">
        <div class="score ${c}">${r.score}</div>
        <div class="grade">${g}</div>
        <div class="right" style="font-size:12px;margin-top:3px" class="${cls(r.chg5)}">${pct(r.chg5)}</div>
      </div>
    </div>`;
  }).join('');
}

function renderM(){
  const list = document.getElementById('listM');
  if(!MON.length){ list.innerHTML = '<div class="empty">监控池是空的</div>'; return; }
  list.innerHTML = MON.map(r => `<div class="row">
      <div class="left">
        <div class="name">${r.name}<small>${r.code}</small></div>
        <div class="sub">${r.group || '-'}</div>
      </div>
      <div class="right">
        <div class="big ${cls(r.chg)}">${r.price ? r.price.toFixed(2) : '-'}</div>
        <div class="${cls(r.chg)}" style="font-size:13px">${r.chg ? pct(r.chg) : '—'}</div>
      </div>
    </div>`).join('');
}

function renderL(){
  const list = document.getElementById('listL');
  if(!LIMITUP || !LIMITUP.sectors || !LIMITUP.sectors.length){ list.innerHTML = '<div class="empty">今日没有涨停股</div>'; return; }
  list.innerHTML = LIMITUP.sectors.map(s => `<div class="sec-card">
      <div class="sec-head"><span>${s.sector}</span><span>${s.count} 只</span></div>
      <div class="sec-stocks">${s.stocks.map(x => `<span class="stk">${x.name} <b>${Number(x.pct).toFixed(1)}%</b></span>`).join('')}</div>
    </div>`).join('');
}

function loadS(){
  fetch('api/result').then(r => r.json()).then(d => {
    DATA = d.top || [];
    const sec = (d.sector_top || []).slice(0, 6)
      .map(x => `${x.sector}×${x.count}`).join('  ');
    document.getElementById('meta').innerHTML =
      `<b>${d.date}</b> · 扫描 <b>${d.scanned}</b> 只 · 多头排列 <b>${d.qualified}</b> 只 · ${d.ts.slice(11,16)} 更新`
      + (sec ? `<br><span style="color:var(--gold)">🔥 板块集中：${sec}</span>` : '');
    renderS();
  }).catch(e => document.getElementById('meta').textContent = '加载失败：' + e);
}

function loadM(){
  fetch('api/watchlist').then(r => r.json()).then(d => {
    MON = d.items || [];
    document.getElementById('metaM').innerHTML =
      `监控池 <b>${MON.length}</b> 只 · ${d.ts.slice(11,16)} 刷新`;
    renderM();
  }).catch(e => document.getElementById('metaM').textContent = '加载失败：' + e);
}

function loadL(){
  fetch('api/limitup').then(r => r.json()).then(d => {
    LIMITUP = d;
    document.getElementById('metaL').innerHTML =
      `<b>${d.date}</b> · 今日涨停 <b>${d.count}</b> 只 · 共 <b>${(d.sectors || []).length}</b> 个板块 · ${d.ts.slice(11,16)} 更新`;
    renderL();
  }).catch(e => document.getElementById('metaL').textContent = '加载失败：' + e);
}

document.getElementById('filters').onclick = e => {
  if(e.target.tagName !== 'BUTTON') return;
  [...document.querySelectorAll('#filters button')].forEach(b => b.classList.remove('on'));
  e.target.classList.add('on'); FILTER = e.target.dataset.f; renderS();
};

document.getElementById('tabS').onclick = () => {
  document.getElementById('tabS').classList.add('on');
  document.getElementById('tabM').classList.remove('on');
  document.getElementById('tabL').classList.remove('on');
  document.getElementById('pageS').classList.remove('hide');
  document.getElementById('pageM').classList.add('hide');
  document.getElementById('pageL').classList.add('hide');
  loadS();
};
document.getElementById('tabM').onclick = () => {
  document.getElementById('tabM').classList.add('on');
  document.getElementById('tabS').classList.remove('on');
  document.getElementById('tabL').classList.remove('on');
  document.getElementById('pageM').classList.remove('hide');
  document.getElementById('pageS').classList.add('hide');
  document.getElementById('pageL').classList.add('hide');
  loadM();
};
document.getElementById('tabL').onclick = () => {
  document.getElementById('tabL').classList.add('on');
  document.getElementById('tabS').classList.remove('on');
  document.getElementById('tabM').classList.remove('on');
  document.getElementById('pageL').classList.remove('hide');
  document.getElementById('pageS').classList.add('hide');
  document.getElementById('pageM').classList.add('hide');
  loadL();
};

loadS();
setInterval(() => {
  if(!document.getElementById('pageM').classList.contains('hide')) loadM();
  if(!document.getElementById('pageL').classList.contains('hide')) loadL();
}, 30000);
</script>
</body>
</html>"""


def _watchlist_rows():
    from datetime import datetime
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    wl = [w for w in cfg.get("watchlist", []) if isinstance(w, dict)]
    syms = [w.get("code") for w in wl if w.get("code")]
    quotes = {}
    if syms:
        try:
            r = requests.get(SINA + ",".join(syms), headers=HDR, timeout=8)
            r.encoding = "gbk"
            for line in r.text.split(";"):
                if "=" not in line:
                    continue
                var, val = line.split("=", 1)
                sym = var.split("_")[-1].strip()
                parts = val.strip().strip('"').split(",")
                if len(parts) < 5:
                    continue
                try:
                    prev, cur = float(parts[2]), float(parts[3])
                    quotes[sym] = {"price": cur if cur > 0 else prev,
                                   "chg": ((cur - prev) / prev * 100) if prev and cur > 0 else 0}
                except Exception:
                    continue
        except Exception:
            pass
    items = []
    for w in wl:
        code = w.get("code", "")
        q = quotes.get(code, {})
        items.append({"code": code, "name": w.get("name") or code,
                      "group": w.get("group", ""), "price": q.get("price"),
                      "chg": q.get("chg")})
    return {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "items": items}


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: bytes, ctype: str, code: int = 200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path.endswith("api/result"):
            try:
                data = RESULT.read_bytes() if RESULT.exists() else b'{"top":[]}'
            except Exception:
                data = b'{"top":[]}'
            self._send(data, "application/json; charset=utf-8")
            return
        if path.endswith("api/limitup"):
            try:
                data = json.dumps(get_limit_up(), ensure_ascii=False).encode()
            except Exception as e:
                data = json.dumps({"error": str(e), "count": 0, "sectors": [], "stocks": []},
                                  ensure_ascii=False).encode()
            self._send(data, "application/json; charset=utf-8")
            return
        if path.endswith("api/watchlist"):
            try:
                data = json.dumps(_watchlist_rows(), ensure_ascii=False).encode()
            except Exception as e:
                data = json.dumps({"error": str(e), "items": []}).encode()
            self._send(data, "application/json; charset=utf-8")
            return
        self._send(PAGE.encode(), "text/html; charset=utf-8")

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"stock web on :{PORT}")
    srv.serve_forever()
