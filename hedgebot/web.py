"""网页面板（aiohttp）。

安全上做了这些：
- 没登录什么都看不到。密码只存 scrypt 哈希（data/auth.json）；连续输错会被锁，越错锁得越久。
- 会话 cookie：HttpOnly、SameSite=Strict，走 HTTPS 时带 Secure。所有写操作要带自定义请求头（别的网站伪造不了）。
- 页面不引用任何外部资源（没有 CDN），脚本带一次性 nonce，CSP 禁止其它脚本。
- 私钥只进不出：没有任何接口会返回私钥；所有返回的文字出门前再抹一遍。
- 监听非本机地址时必须有 TLS 证书（见 main.py）。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets as pysecrets
import time
from typing import Any, Dict, List, Optional

from aiohttp import web

from .app import App
from .config import ConfigError, load_json, redact, save_json

log = logging.getLogger("hedgebot.web")

COOKIE = "hb_session"
SESSION_TTL = 12 * 3600
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class Auth:
    def __init__(self, path: str):
        self.path = path
        self._data: Dict[str, Any] = {}
        self._mtime = -1.0
        self.sessions: Dict[str, float] = {}
        self._fails: Dict[str, List[float]] = {}
        self._attempts: List[float] = []
        self._reload()

    def _reload(self) -> None:
        """密码文件被 `main.py passwd` 改过就重新读（不用重启）；改过之后旧的登录全部作废。"""
        try:
            mtime = os.stat(self.path).st_mtime
        except OSError:
            mtime = 0.0
        if mtime != self._mtime:
            changed = self._mtime >= 0
            self._mtime = mtime
            self._data = load_json(self.path)
            if changed:
                self.sessions.clear()

    @property
    def configured(self) -> bool:
        self._reload()
        return bool(self._data.get("hash") and self._data.get("salt"))

    @staticmethod
    def _hash(password: str, salt: bytes) -> str:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()

    def set_password(self, password: str) -> None:
        if len(password) < 8:
            raise ConfigError("密码至少 8 位")
        salt = os.urandom(16)
        self._data = {"salt": salt.hex(), "hash": self._hash(password, salt), "set_at": int(time.time())}
        save_json(self.path, self._data)
        try:
            self._mtime = os.stat(self.path).st_mtime
        except OSError:
            pass
        self.sessions.clear()

    def verify(self, password: str) -> bool:
        if not self.configured or not isinstance(password, str) or len(password) > 256:
            return False
        return hmac.compare_digest(self._hash(password, bytes.fromhex(self._data["salt"])), self._data["hash"])

    def locked_for(self, ip: str) -> float:
        """这个 IP 还要等多少秒才能再试。连错 5 次起锁 30 秒，之后每错一次翻倍，最长 15 分钟。"""
        now = time.time()
        recent = [t for t in self._fails.get(ip, []) if now - t < 3600]
        if recent:
            self._fails[ip] = recent
        else:
            self._fails.pop(ip, None)
        if len(recent) < 5:
            return 0.0
        return max(0.0, min(900.0, 30.0 * 2 ** (len(recent) - 5)) - (now - recent[-1]))

    def flooded(self) -> bool:
        """所有来源加起来 10 秒内最多 10 次登录尝试（防止换着 IP 猜、也防止拿登录拖慢程序）。"""
        now = time.time()
        self._attempts = [t for t in self._attempts if now - t < 10]
        if len(self._attempts) >= 10:
            return True
        self._attempts.append(now)
        return False

    def fail(self, ip: str) -> None:
        if len(self._fails) > 5000:
            self._fails.clear()
        self._fails.setdefault(ip, []).append(time.time())

    def open_session(self, ip: str) -> str:
        self._fails.pop(ip, None)
        now = time.time()
        self.sessions = {t: exp for t, exp in self.sessions.items() if exp > now}
        token = pysecrets.token_urlsafe(32)
        self.sessions[token] = now + SESSION_TTL
        return token

    def check(self, token: Optional[str]) -> bool:
        if not token:
            return False
        self._reload()
        expiry = self.sessions.get(token)
        if expiry is None or expiry < time.time():
            self.sessions.pop(token, None)
            return False
        self.sessions[token] = time.time() + SESSION_TTL
        return True

    def close_session(self, token: Optional[str]) -> None:
        if token:
            self.sessions.pop(token, None)


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lighter ↔ Entropy 对冲</title>
<style nonce="__NONCE__">
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#0e1116;color:#d6dbe3;font:13px/1.55 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
h1{font-size:15px;margin:0}h2{font-size:14px;margin:0 0 10px;color:#e8ecf2}h3{font-size:12px;margin:14px 0 6px;color:#8b98ab;font-weight:600}
.hide{display:none!important}.dim{color:#7d8896}.ok{color:#5fd38d}.bad{color:#ff7b72}.grow{flex:1}
header{position:sticky;top:0;z-index:5;padding:10px 16px;background:#151a22;border-bottom:1px solid #232a35;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.tag{padding:2px 10px;border-radius:10px;font-size:12px;background:#243042;white-space:nowrap}
.tag.live{background:#7a1f1f;color:#ffd7d7}.tag.paper{background:#1f4d7a;color:#d7ecff}
.tag.running{background:#1d5a36;color:#d2ffe2}.tag.halted{background:#b3261e;color:#fff}.tag.draining,.tag.flattening{background:#6b4a12;color:#ffe2a3}
button{background:#243042;color:#d6dbe3;border:1px solid #33415a;border-radius:5px;padding:6px 12px;cursor:pointer;font-size:13px}
button:hover{background:#2f3f58}button:disabled{opacity:.4;cursor:not-allowed}
button.primary{background:#1f6f43;border-color:#2a8f58;color:#fff}button.danger{border-color:#a13b3b;color:#ffb4ae}
button.on{background:#2d5d8f;border-color:#4b84bf;color:#fff}
.msg{margin:10px 16px 0;padding:8px 12px;border-radius:6px;background:#17324a;color:#cfe6ff;white-space:pre-wrap}
.msg.bad{background:#4a1d1d;color:#ffd0cc}
.halt{margin:10px 16px 0;padding:12px 14px;border-radius:6px;background:#5c1512;color:#ffe3e0;border:1px solid #b3261e;white-space:pre-wrap}
.warn{margin:10px 16px 0;padding:8px 12px;border-radius:6px;background:#4d3b12;color:#ffe2a3}
main{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;padding:12px 16px 40px;max-width:1500px;margin:0 auto}
@media (max-width:860px){main{grid-template-columns:minmax(0,1fr)}.row,.row3{grid-template-columns:1fr}header{position:static}}
section{background:#151a22;border:1px solid #232a35;border-radius:8px;padding:14px;min-width:0}
section.wide{grid-column:1/-1}
label{display:block;margin:8px 0 3px;color:#aab4c3}
input,select{width:100%;background:#0e1116;color:#e8ecf2;border:1px solid #33415a;border-radius:5px;padding:7px 9px;font-size:13px}
input[type=checkbox]{width:auto;margin-right:6px}
.row{display:grid;grid-template-columns:1fr 1fr;gap:10px}.row3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px}
.note{color:#7d8896;font-size:12px;margin-top:4px}.gap{margin-top:12px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px}
.card{background:#0e1116;border:1px solid #232a35;border-radius:6px;padding:8px 10px}
.card span{color:#8b98ab;font-size:12px}.card b{display:block;font-size:16px;margin-top:2px}
table{border-collapse:collapse;width:100%}
th,td{padding:4px 8px;border-bottom:1px solid #1e2530;text-align:right;white-space:nowrap}
th{color:#8b98ab;font-weight:500}td:first-child,th:first-child{text-align:left}td.l,th.l{text-align:left;white-space:normal}
.scroll{overflow-x:auto}
details summary{cursor:pointer;color:#8b98ab;margin-top:12px}
.box{max-width:340px;margin:14vh auto;background:#151a22;border:1px solid #232a35;border-radius:8px;padding:22px}
.box input{margin:12px 0}.box button{width:100%}
ol{margin:6px 0 0 18px;padding:0;color:#aab4c3}
.kv{display:grid;grid-template-columns:auto 1fr;gap:2px 12px}.kv span:nth-child(odd){color:#8b98ab}
</style></head><body>
<div id="login" class="hide"><div class="box">
<h1>Lighter ↔ Entropy 对冲</h1>
<p class="dim">输入面板密码（安装时终端里打印的那个）</p>
<input id="pw" type="password" autocomplete="current-password" placeholder="面板密码">
<button id="b-login" class="primary">登录</button>
<p id="login-msg" class="bad"></p>
</div></div>

<div id="app" class="hide">
<header>
<h1>Lighter ↔ Entropy 对冲</h1><span id="mode" class="tag"></span><span id="state" class="tag"></span><span id="sub" class="dim"></span>
<span class="grow"></span>
<button data-act="start" class="primary">启动</button>
<button data-act="stop">停止</button>
<button data-act="drain">有序退出</button>
<button data-act="flatten" class="danger">立即全平</button>
<button data-act="recheck">重新核对</button>
</header>
<div id="msg" class="msg hide"></div>
<div id="halt" class="halt hide"></div>
<div id="boot" class="warn hide"></div>
<main>

<section>
<h2>① 账户</h2>
<div><button data-mode="paper">纸面（不下真单）</button> <button data-mode="live">实盘</button></div>
<div class="note">纸面：连真实行情、按真实盘口模拟成交，不需要填任何东西就能跑。</div>
<h3>Entropy（就是 Hyperliquid 上的 io 市场）</h3>
<label>账户地址（你在 Entropy 存钱的钱包地址，0x 开头）</label><input id="c-hl-account" autocomplete="off" spellcheck="false">
<label>API 钱包私钥</label><input id="c-hl-key" type="password" autocomplete="new-password" spellcheck="false">
<div class="note">到 app.hyperliquid.xyz/API 用同一个钱包生成并授权（Authorize）一个 API 钱包，填它的私钥。这把钥匙只能下单、不能提币。<b>不要填主钱包私钥或助记词</b>，填了也不收。</div>
<h3>Lighter（robinhoodchain.lighter.xyz 那一套，主网的不通用）</h3>
<div class="row"><div><label>账户序号</label><input id="c-lt-account" autocomplete="off"></div><div><label>API key 序号</label><input id="c-lt-index" autocomplete="off"></div></div>
<label>API 私钥</label><input id="c-lt-key" type="password" autocomplete="new-password" spellcheck="false">
<div class="note">在 robinhoodchain.lighter.xyz 上建一把 API key（建的时候会给出 key 序号和私钥）。给机器人单独建一把，别和别的程序共用。</div>
<div class="row gap"><div><input id="c-lt-wallet" autocomplete="off" spellcheck="false" placeholder="不知道账户序号？填钱包地址"></div><div><button id="b-lookup">查账户序号</button></div></div>
<div class="gap"><button id="b-creds" class="primary">保存并验证</button> <button data-act="reconnect">重新连接</button></div>
<div class="note">私钥只存在这台服务器上（data/secrets.json，仅本程序可读）。保存之后任何地方都读不回来，这里也不会再显示。</div>
<h3>余额与真实持仓</h3>
<div id="acct" class="kv"></div>
</section>

<section>
<h2>② 策略</h2>
<label>做哪个币（一次只做一个）</label><select data-k="symbol" id="k-symbol"></select>
<div id="sym-info" class="note"></div>
<div class="row">
<div><label>每单利润（bp，1bp = 0.01%）</label><input data-k="profit_bp" inputmode="decimal"></div>
<div><label>单笔金额（美元，每条腿）</label><input data-k="order_usd" inputmode="decimal"></div>
</div>
<div class="note">利润 = 一单从开到平，扣掉两边点差和手续费之后要赚多少。可以填负数：每单认一点成本，换更多成交。</div>
<div class="row">
<div><label>最多几单</label><input data-k="max_units" inputmode="numeric"></div>
<div><label>杠杆</label><input data-k="leverage" inputmode="numeric"></div>
</div>
<div class="note">单数到了上限就只平不开（比如上限 30：到 30 之后只能往 29 走，价差再来也不加）。<span id="margin-info"></span></div>
<label>Entropy 手续费返还（%）</label><input data-k="fee_rebate_pct" inputmode="decimal">
<div class="note">你能拿到的返佣占所付手续费的百分比（比如 80）。返佣是事后发的，这里只是算利润时把它算进去。</div>
<details><summary>高级参数（一般不用动）</summary>
<label>下单方式</label><select data-k="exec_mode"><option value="hl_first">先 Entropy，按它实际成交的量再发 Lighter（默认，不容易单腿）</option><option value="both">两条腿同时发（Entropy 没成交 / 只成交一部分就会单腿；实盘对比没有改善；紧限价勾着时不生效）</option></select>
<label><input type="checkbox" data-k="tight">Entropy 紧限价（Entropy 那张单的限价 = 信号那一刻看到的价：价还在才成交，不在这一单作废，不花钱、不留仓位；开仓平仓都这样，「立即全平」除外。不勾 = Entropy 也用下面的限价保护，保证成交但会丢价）</label>
<label>Entropy 限价余量（bp，0 = 严格按看到的价；填 1 = 允许差 1bp，成交多一点、每条腿多丢最多 1bp）</label><input data-k="hl_tol_bp" inputmode="decimal">
<div class="row">
<div><label>同步窗口（毫秒）</label><input data-k="sync_ms"></div>
<div><label>限价保护（bp，Lighter 腿和立即全平用）</label><input data-k="slippage_bp"></div>
</div>
<label><input type="checkbox" data-k="two_way">两个方向的信号都做（手里有单时，反方向的信号来了就平掉一单，这一单亏着也平；不勾 = 只等手里的单自己够门槛才平，价差不回来会一直卡着）</label>
<label><input type="checkbox" data-k="lag_guard">防假同步（Entropy 行情到手已经慢了 0.2～0.4 秒，按交易所时间戳对齐后信号也成立才下单）</label>
<div class="row">
<div><label>基准样本数（启动先采这么多个）</label><input data-k="baseline_samples"></div>
<div><label>采样间隔（毫秒）</label><input data-k="baseline_interval_ms"></div>
</div>
<div class="row">
<div><label>两单间隔（毫秒）</label><input data-k="cooldown_ms"></div>
<div><label>深度倍数（盘口量 ≥ 下单量 × 它才发）</label><input data-k="depth_factor"></div>
</div>
<div class="row">
<div><label>两腿容差（美元）</label><input data-k="dust_usd"></div>
<div><label>当日亏损上限（美元，0 = 不限）</label><input data-k="max_daily_loss_usd"></div>
</div>
<div class="row">
<div><label>连续被拒几次就停</label><input data-k="max_rejects"></div>
<div><label>价差上限（bp，超过不开）</label><input data-k="max_entry_bp"></div>
</div>
</details>
<div class="gap"><button id="b-save" class="primary">保存参数</button></div>
<h3>怎么用</h3>
<ol><li>想下真单：左边填好两家的凭证，点「保存并验证」，再点「实盘」。只想试试就留在纸面。</li>
<li>选币、填利润 / 单笔金额 / 最多几单，点「保存参数」。</li>
<li>点上面的「启动」。先自动采集基准样本，采够了自己开始。</li>
<li>不想再开了点「有序退出」（只平不开，平完自动停）。出了单腿会自己停下，去交易所把两边弄平，再点「重新核对」。</li></ol>
</section>

<section class="wide">
<h2>③ 现在</h2>
<div id="blocked" class="note"></div>
<div class="cards gap" id="cards"></div>
<h3>行情与信号（只在两家行情同步到达的那一刻计算）</h3>
<div class="scroll"><table id="market"></table></div>
<div id="calib" class="note gap"></div>
</section>

<section class="wide"><h2>手里的单</h2><div class="scroll"><table id="lots"></table></div></section>
<section class="wide"><h2>最近平掉的单</h2><div class="scroll"><table id="recent"></table></div>
<div class="gap"><a id="csv" class="dim" href="/api/trades.csv">下载全部记录（trades.csv）</a></div></section>
<section class="wide"><h2>提醒与异常</h2><div class="scroll"><table id="alerts"></table></div></section>
<section class="wide"><h2>全部币种（帮你挑：成本越低、同步样本越多越好做）</h2><div class="scroll"><table id="overview"></table></div></section>
<section>
<h2>面板</h2>
<div class="row"><div><label>现在的密码</label><input id="p-old" type="password" autocomplete="current-password"></div>
<div><label>新密码（至少 8 位）</label><input id="p-new" type="password" autocomplete="new-password"></div></div>
<div class="gap"><button id="b-pass">改密码</button> <button id="b-logout">退出登录</button></div>
<div id="about" class="note gap"></div>
</section>
</main>
</div>

<script nonce="__NONCE__">
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const blank = v => v === null || v === undefined || v === '' || Number.isNaN(Number(v));
const num = (v, d = 2) => blank(v) ? '<span class="dim">–</span>' : Number(v).toFixed(d);
const sgn = (v, d = 2) => blank(v) ? '<span class="dim">–</span>' : `<span class="${v > 0 ? 'ok' : v < 0 ? 'bad' : ''}">${v > 0 ? '+' : ''}${Number(v).toFixed(d)}</span>`;
const DIR = {long_lt: '多 Lighter / 空 Entropy', long_hl: '多 Entropy / 空 Lighter'};
let S = null;
const filled = {settings: false, creds: false};

async function api(path, body) {
  const opt = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json', 'X-HB': '1'}, body: JSON.stringify(body)};
  const r = await fetch(path, opt);
  let j = {};
  try { j = await r.json(); } catch (e) {}
  if (r.status === 401) { show(false); throw new Error(j.error || '请重新登录'); }
  if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
  return j;
}
function show(authed) { $('login').classList.toggle('hide', authed); $('app').classList.toggle('hide', !authed); }
function say(text, bad) {
  const m = $('msg'); m.textContent = text || ''; m.className = 'msg' + (bad ? ' bad' : '');
  clearTimeout(say.t); say.t = setTimeout(() => m.classList.add('hide'), 20000);
}
async function login() {
  try { await api('/api/login', {password: $('pw').value}); $('pw').value = ''; $('login-msg').textContent = ''; show(true); tick(); }
  catch (e) { $('login-msg').textContent = e.message; }
}
$('b-login').addEventListener('click', login);
$('pw').addEventListener('keydown', e => { if (e.key === 'Enter') login(); });

async function act(name) {
  const e = S && S.engine;
  if (name === 'start' && S && S.mode === 'live' && !confirm('实盘会用真钱下单。确定启动？')) return;
  if (name === 'flatten' && !confirm(`按现在的盘口把手里的 ${e ? e.units : ''} 单全部平掉（不看利润）。确定？`)) return;
  try { const j = await api('/api/action', {name}); say(j.message); } catch (err) { say(err.message, true); }
  tick();
}
document.querySelectorAll('[data-act]').forEach(b => b.addEventListener('click', () => act(b.dataset.act)));
document.querySelectorAll('[data-mode]').forEach(b => b.addEventListener('click', async () => {
  if (b.dataset.mode === 'live' && !confirm('切到实盘：之后点「启动」会用真钱下单。确定？')) return;
  say('正在切换…');
  try { const j = await api('/api/mode', {mode: b.dataset.mode}); say(j.message); } catch (err) { say(err.message, true); }
  tick();
}));
$('b-save').addEventListener('click', async () => {
  const body = {};
  document.querySelectorAll('[data-k]').forEach(el => { body[el.dataset.k] = el.type === 'checkbox' ? el.checked : el.value; });
  try { const j = await api('/api/settings', body); say(j.message); filled.settings = false; } catch (err) { say(err.message, true); }
  tick();
});
$('b-creds').addEventListener('click', async () => {
  const body = {hl_account: $('c-hl-account').value.trim(), hl_api_key: $('c-hl-key').value.trim(),
    lt_account_index: $('c-lt-account').value.trim(), lt_api_key_index: $('c-lt-index').value.trim(), lt_api_key: $('c-lt-key').value.trim()};
  $('b-creds').disabled = true; say('正在保存并验证（要连两家交易所，等几秒）…');
  try { const j = await api('/api/credentials', body); say(j.message, j.ok === false); $('c-hl-key').value = ''; $('c-lt-key').value = ''; filled.creds = false; }
  catch (err) { say(err.message, true); }
  $('b-creds').disabled = false; tick();
});
$('b-lookup').addEventListener('click', async () => {
  try {
    const j = await api('/api/lighter-accounts', {address: $('c-lt-wallet').value.trim()});
    if (j.accounts && j.accounts.length) $('c-lt-account').value = j.accounts[0].index;
    say(j.message, !(j.accounts && j.accounts.length));
  } catch (err) { say(err.message, true); }
});
$('b-pass').addEventListener('click', async () => {
  try { const j = await api('/api/password', {old: $('p-old').value, new: $('p-new').value}); $('p-old').value = ''; $('p-new').value = ''; say(j.message); show(false); }
  catch (err) { say(err.message, true); }
});
$('b-logout').addEventListener('click', async () => { try { await api('/api/logout', {}); } catch (e) {} show(false); });

function fillForms(d) {
  if (!filled.creds) {
    const s = d.secrets;
    $('c-hl-account').value = s.hl_account || '';
    $('c-lt-account').value = s.lt_account_index ?? '';
    $('c-lt-index').value = s.lt_api_key_index ?? '';
    $('c-hl-key').placeholder = s.hl_key_set ? '已保存（留空 = 不改）' : '粘贴 API 钱包私钥';
    $('c-lt-key').placeholder = s.lt_key_set ? '已保存（留空 = 不改）' : '粘贴 Lighter API 私钥';
    filled.creds = true;
  }
  if (!filled.settings && d.symbols.length) {
    $('k-symbol').innerHTML = '<option value="">（先选一个）</option>' + d.symbols.map(x => `<option value="${esc(x)}">${esc(x)}</option>`).join('');
    document.querySelectorAll('[data-k]').forEach(el => {
      const v = d.settings[el.dataset.k];
      if (el.type === 'checkbox') el.checked = !!v; else el.value = v ?? '';
    });
    filled.settings = true;
  }
}
function bal(b) {
  if (!b) return '<span class="dim">–</span>';
  return `可用 ${num(b.shown)} · 权益 ${num(b.equity)}` + (b.note ? ` <span class="dim">（${esc(b.note)}）</span>` : '');
}
function render(d) {
  S = d;
  const e = d.engine;
  $('mode').textContent = d.mode === 'live' ? '实盘' : '纸面'; $('mode').className = 'tag ' + d.mode;
  document.querySelectorAll('[data-mode]').forEach(b => b.classList.toggle('on', b.dataset.mode === d.mode));
  $('boot').classList.toggle('hide', !d.boot_error); $('boot').textContent = d.boot_error || '';
  fillForms(d);
  $('about').textContent = `版本 ${d.version} · 服务器时间（北京）${d.now}`;
  const s = d.settings, sec = d.secrets;
  $('margin-info').textContent = ` 按现在的设置，最多占用保证金约每家 ${(s.max_units * s.order_usd / s.leverage).toFixed(0)} 美元。`;
  // ---- 账户
  const a = (d.live_ok && e && e.balances && e.balances.entropy) ? {ok: true, at: e.balances.at, entropy: e.balances.entropy, lighter: e.balances.lighter} : d.probe;
  const rows = [];
  rows.push(['连接', d.mode === 'live' ? (d.live_ok ? '<span class="ok">实盘已连上</span>' : `<span class="bad">实盘没连上：${esc(d.live_error)}</span>`) : '纸面模式（不下真单）']);
  rows.push(['凭证', sec.complete ? `Entropy ${esc(sec.hl_account.slice(0, 8))}…（API 钱包 ${esc((sec.hl_api_wallet || '').slice(0, 8))}…） · Lighter 账户 ${esc(sec.lt_account_index)} / key ${esc(sec.lt_api_key_index)}` : '<span class="dim">还没填全</span>']);
  if (a && a.at) {
    if (a.error) rows.push(['验证', `<span class="${a.ok ? '' : 'bad'}">${esc(a.error)}</span>`]);
    if (a.entropy) { rows.push(['Entropy', bal(a.entropy)]); rows.push(['Lighter', bal(a.lighter)]); }
    if (a.positions) rows.push(['持仓', esc(a.positions)]);
    rows.push(['读数时间', esc(a.at)]);
  }
  if (e && e.real && e.real.text) {
    rows.push([`${esc(e.real.symbol)} 真实持仓`, esc(e.real.text) + ` <span class="dim">${esc(e.real.at)}</span>`]);
    (e.real.others || []).forEach(o => rows.push([`${esc(o.symbol)}（没在管）`, esc(o.text)]));
  }
  $('acct').innerHTML = rows.map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join('');
  if (!e) { $('state').textContent = '启动中'; $('state').className = 'tag'; return; }
  // ---- 顶部
  const st = e.state, bl = e.baseline || {};
  const warming = st === 'running' && !bl.ready;
  $('state').textContent = warming ? `采样中 ${bl.count || 0}/${bl.need}` : e.state_text;
  $('state').className = 'tag ' + st;
  $('sub').textContent = `${e.symbol || '未选币种'} · ${e.units}/${e.max_units} 单`;
  const dis = (name, off) => { document.querySelectorAll(`[data-act="${name}"]`).forEach(b => b.disabled = off); };
  dis('start', st !== 'stopped'); dis('stop', !(st === 'running' || st === 'draining' || st === 'flattening'));
  dis('drain', !(e.units > 0 && (st === 'running' || st === 'stopped')));
  dis('flatten', !(e.units > 0 && st !== 'halted' && st !== 'flattening'));
  dis('reconnect', d.mode !== 'live');
  const halt = $('halt');
  halt.classList.toggle('hide', st !== 'halted');
  if (st === 'halted') halt.textContent = `异常停机：${e.halt_reason}\n\n脚本已经自己停下，不会再开仓也不会再平仓。\n处理办法：到两家交易所把 ${e.symbol} 两边弄成数量相等、方向相反（或者两边都平掉），然后点上面的「重新核对」。核对通过后再点「启动」。`
    + (e.real && e.real.text ? `\n\n最新读到的真实持仓（${e.real.at}）：${e.real.text}` : '');
  // ---- 现在
  $('blocked').innerHTML = e.blocked ? `现在不开新单：${esc(e.blocked)}` : (e.block_note ? `上一次信号没发单：${esc(e.block_note)}` : '<span class="ok">在等信号</span>');
  const t = e.totals, p = e.position || {}, lat = e.latency, c = e.counters, lt = (e.brokers || {}).lighter || {};
  $('cards').innerHTML = [
    ['手里的单', `${e.units} / ${e.max_units}`], ['方向', p.direction ? DIR[p.direction] : '<span class="dim">空仓</span>'],
    ['数量 Entropy / Lighter', p.qty_hl ? `${esc(p.qty_hl)} / ${esc(p.qty_lt)}` : '<span class="dim">–</span>'],
    ['现在全平的净利 (USD)', sgn(p.net_usd_now, 4)], ['累计净利 (USD)', sgn(t.net_usd, 4)], ['今天净利 (UTC 日)', sgn(e.daily.net_usd, 4)],
    ['平掉的单 / 胜率', `${t.cycles}` + (t.win_rate === null ? '' : ` · ${(t.win_rate * 100).toFixed(0)}%`)],
    ['成交额 Entropy / Lighter', `${num(t.volume_entropy_usd, 0)} / ${num(t.volume_lighter_usd, 0)}`], ['手续费（已扣返还）', num(t.fee_usd, 4)],
    ['信号→发单 (ms)', lat.fire_ms_p50 === null ? '<span class="dim">–</span>' : `${lat.fire_ms_p50} <span class="dim">最慢 ${lat.fire_ms_max}</span>`],
    ['Entropy 行情延迟 P50/P90', `${lat.hl_lag_p50} / ${lat.hl_lag_p90} ms`],
    ['同步样本 / 信号 / 发单', `${c.sync} / ${c.signals} / ${c.fired}`], ['假信号 / 本地检查拦下', `${c.phantom} / ${c.blocked}`],
    ['没成交作废 / 异常停机', `${t.misses} / ${t.halts}`],
  ].concat(lt.rest_limit ? [['Lighter 限频（近 1 分钟）', `请求 ${lt.requests_1m}/${lt.rest_limit} · 下单 ${lt.orders_1m}/${lt.tx_limit}`]] : []).map(([k, v]) => `<div class="card"><span>${k}</span><b>${v}</b></div>`).join('');
  const m = e.market || {}, views = m.views || [];
  const view = dir => views.find(x => x.direction === dir) || {};
  const vl = view('long_lt'), vh = view('long_hl'), cm = m.close_mark || {};
  $('market').innerHTML = `<tr><th>Entropy 买一 / 卖一</th><th>Lighter 买一 / 卖一</th><th>基差 bp</th><th>正常基差</th><th>多L空E 可成交价差</th><th>预计净利</th><th>多E空L 可成交价差</th><th>预计净利</th><th>门槛</th><th>最好那单现在平</th><th>往返手续费</th></tr>`
    + `<tr><td>${m.hl_bid ?? '–'} / ${m.hl_ask ?? '–'}</td><td>${m.lt_bid ?? '–'} / ${m.lt_ask ?? '–'}</td><td>${sgn(m.basis_bp)}</td><td>${bl.ready ? num(bl.median) : `<span class="dim">采样 ${bl.count || 0}/${bl.need}</span>`}</td>`
    + `<td>${sgn(vl.entry_bp)}</td><td>${sgn(vl.net_normal_bp)}</td><td>${sgn(vh.entry_bp)}</td><td>${sgn(vh.net_normal_bp)}</td><td>${num(s.profit_bp)}</td><td>${sgn(cm.net_bp)}</td><td>${num(m.fees_bp)}</td></tr>`;
  const cal = e.calibration || {};
  $('calib').innerHTML = cal.n >= 5
    ? `最近 ${cal.n} 个同步样本上「预计净利」（两个方向里好的那个）的分布：中位 ${num(cal.p50)} · P75 ${num(cal.p75)} · P90 ${num(cal.p90)} · P95 ${num(cal.p95)} · P99 ${num(cal.p99)} · 最大 ${num(cal.max)} bp。按现在的门槛 ${num(s.profit_bp)}bp，有 <b>${cal.hit}</b> 个（${num(cal.hit_pct)}%）够开。${m.note ? '<span class="bad">' + esc(m.note) + '</span>' : ''}`
    : `<span class="dim">同步样本还不够，分布过一会儿出来。${esc(m.note || '')}</span>`;
  // ---- 表
  $('lots').innerHTML = '<tr><th>开仓时间（北京）</th><th>数量 E / L</th><th>开仓价 E</th><th>开仓价 L</th><th>成交价差 bp</th><th>现在平掉净 bp</th><th>净 USD</th><th>持有</th><th class="l"></th></tr>'
    + (e.lots.length ? e.lots.map(l => `<tr><td>${esc(l.opened)}</td><td>${esc(l.qty_hl)} / ${esc(l.qty_lt)}</td><td>${l.hl_px}</td><td>${l.lt_px}</td><td>${num(l.fill_entry_bp)}</td><td>${sgn(l.net_bp)}</td><td>${sgn(l.net_usd, 4)}</td><td>${(l.held_sec / 60).toFixed(1)} 分</td><td class="l dim">${l.adopted ? '接管' : ''}</td></tr>`).join('') : '<tr><td colspan="9" class="dim">没有持仓</td></tr>');
  $('recent').innerHTML = '<tr><th>平仓时间（北京）</th><th>币</th><th class="l">方向</th><th>名义</th><th>发现价差</th><th>成交价差</th><th>开仓损耗</th><th>价差盈亏</th><th>手续费</th><th>净 USD</th><th>净 bp</th><th>持有秒</th><th>信号→发单 ms</th><th class="l">原因</th></tr>'
    + (e.recent.length ? e.recent.map(r => `<tr><td>${esc(r.closed_at)}</td><td>${esc(r.symbol)}</td><td class="l">${DIR[r.direction] || ''}</td><td>${num(r.notional_usd)}</td><td>${num(r.signal_entry_bp)}</td><td>${num(r.fill_entry_bp)}</td><td>${num(r.open_slip_bp)}</td><td>${sgn(Number(r.gross_usd), 4)}</td><td>${num(r.fee_usd, 4)}${Number(r.fee_estimated) ? '*' : ''}</td><td>${sgn(Number(r.net_usd), 4)}</td><td>${sgn(Number(r.net_bp))}</td><td>${esc(r.hold_sec)}</td><td>${esc(r.open_fire_ms ?? '')}</td><td class="l">${esc(r.close_reason)} ${esc(r.note || '')}</td></tr>`).join('') : '<tr><td colspan="14" class="dim">还没有平掉的单</td></tr>');
  $('alerts').innerHTML = e.alerts.length ? e.alerts.map(x => `<tr><td>${esc(x.at)}</td><td class="l ${x.level === 'error' ? 'bad' : ''}">${esc(x.text)}</td></tr>`).join('') : '<tr><td class="dim">没有</td></tr>';
  $('overview').innerHTML = '<tr><th>币</th><th>价格</th><th>Entropy 点差 bp</th><th>Lighter 点差 bp</th><th>往返手续费 bp</th><th>一个来回的成本 bp</th><th>基差中位</th><th>基差波动 σ</th><th>P5 ~ P95</th><th>同步样本 / 分钟</th><th>最小单笔 $</th><th>最大杠杆</th></tr>'
    + e.overview.map(o => { const b = o.basis || {}; return `<tr><td>${esc(o.symbol)}</td><td>${o.price ?? '–'}</td><td>${num(o.spread_e_bp)}</td><td>${num(o.spread_l_bp)}</td><td>${num(o.fee_rt_bp)}</td><td>${num(o.cost_bp)}</td><td>${num(b.median)}</td><td>${num(b.std)}</td><td>${b.count ? num(b.p05) + ' ~ ' + num(b.p95) : '<span class="dim">–</span>'}</td><td>${num(o.sync_per_min, 1)}</td><td>${num(o.min_usd, 0)}</td><td>${o.max_leverage}</td></tr>`; }).join('');
  const cur = e.overview.find(o => o.symbol === s.symbol);
  $('sym-info').textContent = cur ? `${cur.symbol}：一个来回的成本约 ${cur.cost_bp ?? '–'}bp（两家点差 + 手续费），最小单笔约 ${cur.min_usd ?? '–'} 美元，最大杠杆 ${cur.max_leverage}x。` : '';
}
async function tick() {
  try { render(await api('/api/status')); show(true); } catch (e) {}
}
tick(); setInterval(tick, 1500);
</script></body></html>
"""


def _json(data: Any, status: int = 200) -> web.Response:
    return web.Response(text=json.dumps(data, ensure_ascii=False, default=str), status=status,
                        content_type="application/json")


class WebPanel:
    def __init__(self, core: App, auth: Auth, host: str, port: int, ssl_context: Any = None):
        self.core = core
        self.auth = auth
        self.host = host
        self.port = port
        self.ssl_context = ssl_context
        self._runner: Optional[web.AppRunner] = None

    # ---- 中间件：登录、写操作请求头、安全响应头 ----
    @web.middleware
    async def _guard(self, request: web.Request, handler):
        path = request.path
        if path.startswith("/api/"):
            if request.method == "POST" and request.headers.get("X-HB") != "1":
                response: web.StreamResponse = _json({"error": "请求不是从面板发出的"}, 403)
            elif path != "/api/login" and not self.auth.check(request.cookies.get(COOKIE)):
                response = _json({"error": "请先登录"}, 401)
            else:
                try:
                    response = await handler(request)
                except ConfigError as error:
                    response = _json({"error": redact(error, self.core.secrets)}, 400)
                except web.HTTPException:
                    raise
                except Exception as error:  # noqa: BLE001
                    log.exception("面板请求 %s 出错", path)
                    response = _json({"error": f"程序出错（{type(error).__name__}）"}, 500)
        else:
            response = await handler(request)
        response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Server"] = "hedgebot"
        return response

    async def _body(self, request: web.Request) -> Dict[str, Any]:
        try:
            data = await request.json()
        except (ValueError, UnicodeDecodeError):
            raise ConfigError("请求读不懂")
        if not isinstance(data, dict):
            raise ConfigError("请求读不懂")
        return data

    def _say(self, text: Any, **extra: Any) -> web.Response:
        return _json({"message": redact(text, self.core.secrets), **extra})

    # ---- 页面与登录 ----
    async def _page(self, request: web.Request) -> web.Response:
        nonce = pysecrets.token_urlsafe(16)
        response = web.Response(text=PAGE.replace("__NONCE__", nonce), content_type="text/html")
        response.headers["Content-Security-Policy"] = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
            "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        return response

    async def _login(self, request: web.Request) -> web.Response:
        ip = request.remote or "?"
        wait = self.auth.locked_for(ip)
        if wait > 0:
            return _json({"error": f"输错太多次，{wait:.0f} 秒后再试"}, 429)
        if self.auth.flooded():
            return _json({"error": "登录请求太频繁，等 10 秒再试"}, 429)
        body = await self._body(request)
        password = body.get("password")
        ok = await asyncio.get_running_loop().run_in_executor(None, self.auth.verify, password)   # scrypt 不卡行情循环
        if not ok:
            self.auth.fail(ip)
            log.warning("面板登录失败，来自 %s", ip)
            return _json({"error": "密码不对"}, 401)
        response = _json({"message": "ok"})
        response.set_cookie(COOKIE, self.auth.open_session(ip), max_age=SESSION_TTL, httponly=True, samesite="Strict",
                            secure=self.ssl_context is not None, path="/")
        return response

    async def _logout(self, request: web.Request) -> web.Response:
        self.auth.close_session(request.cookies.get(COOKIE))
        response = _json({"message": "已退出"})
        response.del_cookie(COOKIE, path="/")
        return response

    async def _password(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        loop = asyncio.get_running_loop()
        if not await loop.run_in_executor(None, self.auth.verify, body.get("old")):
            raise ConfigError("现在的密码不对")
        await loop.run_in_executor(None, self.auth.set_password, str(body.get("new") or ""))
        return _json({"message": "密码已改，请用新密码重新登录"})

    # ---- 业务 ----
    async def _status(self, request: web.Request) -> web.Response:
        text = json.dumps(self.core.status(), ensure_ascii=False, default=str)
        return web.Response(text=redact(text, self.core.secrets), content_type="application/json")

    async def _settings(self, request: web.Request) -> web.Response:
        return self._say(await self.core.update_settings(await self._body(request)))

    async def _credentials(self, request: web.Request) -> web.Response:
        result = await self.core.save_credentials(await self._body(request))
        return self._say(result["message"], ok=result["ok"])

    async def _lighter_accounts(self, request: web.Request) -> web.Response:
        result = await self.core.lighter_accounts((await self._body(request)).get("address"))
        return self._say(result["message"], accounts=result["accounts"])

    async def _mode(self, request: web.Request) -> web.Response:
        return self._say(await self.core.set_mode(str((await self._body(request)).get("mode") or "")))

    async def _action(self, request: web.Request) -> web.Response:
        return self._say(await self.core.action(str((await self._body(request)).get("name") or "")))

    async def _trades(self, request: web.Request) -> web.StreamResponse:
        path = self.core.store.trades_path
        if not os.path.exists(path):
            return web.Response(text="还没有记录\n", content_type="text/plain", charset="utf-8")
        return web.FileResponse(path, headers={"Content-Disposition": 'attachment; filename="trades.csv"'})

    def build(self) -> web.Application:
        app = web.Application(middlewares=[self._guard], client_max_size=64 * 1024)
        app.add_routes([
            web.get("/", self._page), web.post("/api/login", self._login), web.post("/api/logout", self._logout),
            web.post("/api/password", self._password), web.get("/api/status", self._status),
            web.post("/api/settings", self._settings), web.post("/api/credentials", self._credentials),
            web.post("/api/mode", self._mode), web.post("/api/action", self._action),
            web.post("/api/lighter-accounts", self._lighter_accounts),
            web.get("/api/trades.csv", self._trades),
        ])
        return app

    async def start(self) -> None:
        self._runner = web.AppRunner(self.build(), access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port, ssl_context=self.ssl_context)
        await site.start()
        log.info("面板：%s://%s:%d/", "https" if self.ssl_context else "http", self.host, self.port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
