"""网页面板（aiohttp）。默认只监听 127.0.0.1。

- 没配 `web.token`：只能看（而且只允许监听本机地址），暂停 / 平仓 / 解锁这些写操作一律 403。
- 配了 `web.token`：看和写都要带 token（请求头 `X-Token`，页面上输入一次存在浏览器里）。
"""
from __future__ import annotations

import hmac
import json
import logging
from typing import Any, Callable, Optional

from aiohttp import web

from .config import WebConfig
from .engine import Engine

log = logging.getLogger("hedgebot.web")

LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")

PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lighter ↔ Entropy 对冲</title>
<style>
:root{color-scheme:dark}
body{margin:0;background:#0e1116;color:#d6dbe3;font:13px/1.5 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
header{padding:10px 16px;background:#151a22;border-bottom:1px solid #232a35;display:flex;gap:14px;align-items:center;flex-wrap:wrap}
h1{font-size:15px;margin:0}h2{font-size:13px;margin:18px 16px 6px;color:#8b98ab;font-weight:600}
.tag{padding:1px 8px;border-radius:10px;font-size:12px;background:#243042}
.live{background:#7a1f1f;color:#ffd7d7}.paper{background:#1f4d7a;color:#d7ecff}.ok{color:#5fd38d}.bad{color:#ff7b72}.dim{color:#7d8896}
.warn{background:#4d3b12;color:#ffe2a3;padding:6px 16px}
table{border-collapse:collapse;margin:0 16px;width:calc(100% - 32px)}
th,td{padding:4px 8px;border-bottom:1px solid #1e2530;text-align:right;white-space:nowrap}
th{color:#8b98ab;font-weight:500;position:sticky;top:0;background:#0e1116}
td:first-child,th:first-child{text-align:left}td.l,th.l{text-align:left;white-space:normal}
button{background:#243042;color:#d6dbe3;border:1px solid #33415a;border-radius:4px;padding:3px 10px;cursor:pointer;font-size:12px}
button:hover{background:#2f3f58}button.danger{border-color:#7a2f2f}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px;margin:10px 16px}
.card{background:#151a22;border:1px solid #232a35;border-radius:6px;padding:8px 10px}
.card b{display:block;font-size:16px;margin-top:2px}.card span{color:#8b98ab;font-size:12px}
.scroll{overflow-x:auto}#msg{margin-left:auto;color:#ffe2a3}
</style></head><body>
<header><h1>Lighter ↔ Entropy 对冲</h1><span id="mode" class="tag"></span><span id="state"></span>
<button onclick="act('pause')">暂停开仓</button><button onclick="act('resume')">恢复开仓</button>
<button onclick="setToken()">填 token</button><span id="msg"></span></header>
<div id="blocked"></div>
<div class="grid" id="cards"></div>
<h2>持仓</h2><div class="scroll"><table id="pos"></table></div>
<h2>合约（同步样本上的最新一次计算，单位 bp）</h2><div class="scroll"><table id="syms"></table></div>
<h2>最近周期</h2><div class="scroll"><table id="recent"></table></div>
<h2>异常 / 提醒</h2><div class="scroll"><table id="alerts"></table></div>
<h2>连接与账户</h2><pre id="raw" style="margin:0 16px 30px;color:#8b98ab;white-space:pre-wrap"></pre>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const n=(v,d=2)=>v===null||v===undefined||v===''?'<span class="dim">–</span>':Number(v).toFixed(d);
const sg=(v,d=2)=>v===null||v===undefined||v===''?'<span class="dim">–</span>':`<span class="${v>0?'ok':v<0?'bad':''}">${v>0?'+':''}${Number(v).toFixed(d)}</span>`;
const DIR={long_lt:'多Lighter/空Entropy',long_hl:'多Entropy/空Lighter'};
function hdr(){const t=localStorage.getItem('hedge_token');return t?{'X-Token':t}:{}}
function setToken(){const t=prompt('web.token（config.yaml 里配的）：',localStorage.getItem('hedge_token')||'');if(t!==null){localStorage.setItem('hedge_token',t.trim());load()}}
async function act(name,symbol){
  if(name==='close'&&!confirm(`确定按现在的盘口立即平掉 ${symbol}？`))return;
  const r=await fetch('/api/'+name+(symbol?'?symbol='+encodeURIComponent(symbol):''),{method:'POST',headers:hdr()});
  const j=await r.json().catch(()=>({message:'HTTP '+r.status}));$('msg').textContent=j.message||j.error||'';load()}
function view(s,dir){const v=(s.last.views||[]).find(x=>x.direction===dir);return v||{}}
async function load(){
  let d;try{const r=await fetch('/api/status',{headers:hdr()});if(r.status===403){$('msg').textContent='需要 token：点「填 token」';return}d=await r.json()}catch(e){$('msg').textContent='连不上机器人';return}
  $('mode').textContent=d.mode==='live'?'实盘':'纸面';$('mode').className='tag '+d.mode;
  $('state').innerHTML=`${esc(d.now)} · 美股 ${esc(d.session)} · 运行 ${(d.uptime_sec/60).toFixed(0)} 分钟`;
  $('blocked').innerHTML=d.blocked?`<div class="warn">现在不开新仓：${esc(d.blocked)}</div>`:'';
  const t=d.totals,sy=d.symbols,sum=k=>sy.reduce((a,s)=>a+(s[k]||0),0);
  $('cards').innerHTML=[
    ['累计净利 (USD)',sg(t.net_usd,4)],['今天净利 (UTC日)',sg(d.daily.net_usd,4)],['完成周期',t.cycles+(t.win_rate!==null?` · 胜率 ${(t.win_rate*100).toFixed(0)}%`:'')],
    ['手续费合计',n(t.fee_usd,4)],['成交额 Entropy',n(t.volume_entropy_usd,0)],['成交额 Lighter',n(t.volume_lighter_usd,0)],
    ['同步样本',sum('synced')],['过门槛 / 滞后假信号 / 发单',`${sum('raw')} / ${sum('phantom')} / ${sum('fired')}`],
    ['Entropy 推送延迟 P50/P90',`${d.hl_lag_ms.p50} / ${d.hl_lag_ms.p90} ms`],['异常 / 两腿都没成交',`${t.abnormal} / ${t.misses}`]
  ].map(([a,b])=>`<div class="card"><span>${a}</span><b>${b}</b></div>`).join('');
  const ps=sy.filter(s=>s.position);
  $('pos').innerHTML='<tr><th>合约</th><th class="l">方向</th><th>数量 E/L</th><th>名义</th><th>开仓价 E</th><th>开仓价 L</th><th>发现价差</th><th>成交价差</th><th>现在平掉净 bp</th><th>净 USD</th><th>持有</th><th></th></tr>'+
    (ps.length?ps.map(s=>{const p=s.position,m=p.mark||{};return `<tr><td>${esc(s.symbol)}${p.adopted?' <span class="dim">接管</span>':''}</td><td class="l">${DIR[p.direction]}</td><td>${esc(p.qty_hl)} / ${esc(p.qty_lt)}</td><td>${n(p.notional)}</td><td>${p.hl_px}</td><td>${p.lt_px}</td><td>${n(p.signal_entry_bp)}</td><td>${n(p.fill_entry_bp)}</td><td>${sg(m.net_bp)}</td><td>${sg(m.net_usd,4)}</td><td>${(p.held_sec/60).toFixed(1)} 分</td><td><button class="danger" onclick="act('close','${esc(s.symbol)}')">立即平仓</button></td></tr>`}).join(''):'<tr><td colspan="12" class="dim">没有持仓</td></tr>');
  $('syms').innerHTML='<tr><th>合约</th><th>基差</th><th>正常基差</th><th>多L空E 价差</th><th>回正常净</th><th>多E空L 价差</th><th>回正常净</th><th>往返费</th><th>同步样本</th><th>过门槛/假</th><th>行情 E/L</th><th>上次同步</th><th class="l">状态</th></tr>'+
    sy.map(s=>{const a=view(s,'long_lt'),b=view(s,'long_hl'),bl=s.baseline;
      const st=s.lock?`<span class="bad">锁：${esc(s.lock)}</span> <button onclick="act('unlock','${esc(s.symbol)}')">解锁</button>`:s.busy?'下单中':s.position?'持仓':s.last.note?`<span class="dim">${esc(s.last.note)}</span>`:(bl.ready?'':`<span class="dim">攒正常基差 ${bl.count} 条 / ${bl.span_sec}s</span>`);
      return `<tr><td>${esc(s.symbol)}</td><td>${sg(s.last.basis_bp)}</td><td>${n(bl.median)}</td><td>${sg(a.entry_bp)}</td><td>${sg(a.net_normal_bp)}</td><td>${sg(b.entry_bp)}</td><td>${sg(b.net_normal_bp)}</td><td>${n(s.fee_rt_bp)}</td><td>${s.synced}</td><td>${s.raw}/${s.phantom}</td><td>${s.updates.hl}/${s.updates.lt}</td><td>${s.sync_age_sec===null?'–':s.sync_age_sec+'s'}</td><td class="l">${st}</td></tr>`}).join('');
  $('recent').innerHTML='<tr><th>平仓时间(北京)</th><th>合约</th><th class="l">方向</th><th>名义</th><th>发现价差</th><th>成交价差</th><th>开仓损耗</th><th>价差盈亏</th><th>手续费</th><th>净 USD</th><th>净 bp</th><th>持有秒</th><th class="l">原因</th></tr>'+
    (d.recent.length?d.recent.map(r=>`<tr><td>${esc(r.closed_at)}</td><td>${esc(r.symbol)}</td><td class="l">${DIR[r.direction]||''}</td><td>${n(r.notional_usd)}</td><td>${n(r.signal_entry_bp)}</td><td>${n(r.fill_entry_bp)}</td><td>${n(r.open_slip_bp)}</td><td>${sg(r.gross_usd,4)}</td><td>${n(r.fee_usd,4)}${r.fee_estimated?'*':''}</td><td>${sg(r.net_usd,4)}</td><td>${sg(r.net_bp)}</td><td>${r.hold_sec}</td><td class="l">${esc(r.close_reason)} ${esc(r.note)}</td></tr>`).join(''):'<tr><td colspan="13" class="dim">还没有完成的周期</td></tr>');
  $('alerts').innerHTML=d.alerts.length?d.alerts.map(a=>`<tr><td>${esc(a.at)}</td><td>${esc(a.symbol)}</td><td class="l">${esc(a.text)}</td></tr>`).join(''):'<tr><td class="dim">没有</td></tr>';
  $('raw').textContent=JSON.stringify({feeds:d.feeds,brokers:d.brokers,balances:d.balances,daily:d.daily,sync_ms:d.sync_ms,lag_guard:d.lag_guard,entry_mode:d.entry_mode},null,1);
}
load();setInterval(load,2000);
</script></body></html>
"""


def _json(data: Any, status: int = 200) -> web.Response:
    return web.Response(text=json.dumps(data, ensure_ascii=False, default=str), status=status,
                        content_type="application/json")


class WebPanel:
    def __init__(self, cfg: WebConfig, engine: Engine):
        self.cfg = cfg
        self.engine = engine
        self._runner: Optional[web.AppRunner] = None

    def _token_ok(self, request: web.Request) -> bool:
        given = request.headers.get("X-Token") or request.query.get("token") or ""
        return bool(self.cfg.token) and hmac.compare_digest(given.encode(), self.cfg.token.encode())

    def _can_read(self, request: web.Request) -> bool:
        return not self.cfg.token or self._token_ok(request)

    async def _page(self, request: web.Request) -> web.Response:
        return web.Response(text=PAGE, content_type="text/html")

    async def _status(self, request: web.Request) -> web.Response:
        if not self._can_read(request):
            return _json({"error": "需要 token"}, 403)
        return _json(self.engine.status())

    def _write(self, handler: Callable[[web.Request], Any]):
        async def wrapped(request: web.Request) -> web.Response:
            if not self.cfg.token:
                return _json({"error": "没配 web.token，写操作关闭。在 config.yaml 的 web.token 里设一个再重启。"}, 403)
            if not self._token_ok(request):
                return _json({"error": "token 不对"}, 403)
            result = handler(request)
            if hasattr(result, "__await__"):
                result = await result
            return _json({"message": result})
        return wrapped

    def _pause(self, request: web.Request) -> str:
        self.engine.pause("面板上手动暂停")
        return "已暂停开新仓（已有仓位照常管）"

    def _resume(self, request: web.Request) -> str:
        self.engine.resume()
        return "已恢复开仓"

    async def _unlock(self, request: web.Request) -> str:
        return await self.engine.unlock(request.query.get("symbol", "").upper())

    def _close(self, request: web.Request) -> str:
        return self.engine.close_now(request.query.get("symbol", "").upper())

    async def start(self) -> None:
        if not self.cfg.token and self.cfg.host not in LOCAL_HOSTS:
            log.error("web.host=%s 不是本机地址，又没配 web.token：面板不启动（谁都能看到你的持仓）。"
                      "配上 web.token，或把 host 改回 127.0.0.1 用 SSH 隧道看。", self.cfg.host)
            return
        app = web.Application()
        app.add_routes([
            web.get("/", self._page), web.get("/api/status", self._status),
            web.post("/api/pause", self._write(self._pause)), web.post("/api/resume", self._write(self._resume)),
            web.post("/api/unlock", self._write(self._unlock)), web.post("/api/close", self._write(self._close)),
        ])
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.cfg.host, self.cfg.port)
        await site.start()
        log.info("面板：http://%s:%d/%s", self.cfg.host, self.cfg.port,
                 "" if self.cfg.token else "（没配 token：只读）")

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
