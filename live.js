/* ============================================================
 * live.js — 前端自动刷新与降级
 *
 *  · 通过 server.py 提供的 /api/snapshot 取最新快照（同源，无跨域问题）
 *  · 服务不可用 / 直接双击 index.html（file://）→ 自动降级为 data.js 静态快照
 *  · 只把「服务端确实重算过的字段」写回页面；题材/角色/分歧等
 *    仍为演示结构，页面顶部状态条会明确标注，不制造「全部实时」的错觉
 * ============================================================ */
(function () {
  'use strict';

  var POLL_MS = 5000;      // 前端问服务端的间隔（只读内存，很轻）
  var API = '/api/snapshot';
  var REFRESH_API = '/api/refresh';
  var paused = false;
  var lastStamp = '';
  var timer = null;

  // 形态三：GitHub Pages 静态托管（数据由 Actions 每日抓取后写进 data.js）
  // 此时没有 /api/*，不应该显示「离线 / 故障」，而应显示「每日更新」
  var META = (window.DASH_DATA && window.DASH_DATA.meta) || {};
  var DAILY_MODE = META.updateMode === 'github-daily';

  /* ---------- 样式（自注入，保持 index.html 独立可用） ---------- */
  var css = document.createElement('style');
  css.textContent = [
    '.livebar{display:flex;flex-wrap:wrap;align-items:center;gap:9px;',
    'background:var(--panel);border:1px solid var(--line);border-radius:9px;',
    'padding:9px 13px;margin-bottom:8px;font-size:12px;color:var(--sub)}',
    '.livebar b{color:var(--txt);font-weight:600}',
    '.lvdot{width:8px;height:8px;border-radius:50%;background:var(--dim);flex:none;',
    'box-shadow:0 0 0 3px rgba(255,255,255,.04)}',
    '.lvdot.on{background:var(--down);animation:lvpulse 2s infinite}',
    '.lvdot.warn{background:var(--warn)}.lvdot.off{background:var(--dim)}',
    '@keyframes lvpulse{0%,100%{opacity:1}50%{opacity:.35}}',
    '.lvsep{color:var(--line)}.lvspacer{flex:1}',
    '.lvwarn{color:var(--warn);font-size:11.5px}',
    '.lvbtn{padding:4px 10px;font-size:11.5px;border-radius:5px;border:1px solid var(--line);',
    'background:var(--panel2);color:var(--sub);cursor:pointer}',
    '.lvbtn:hover{color:var(--txt);border-color:var(--info)}',
    '.livenote{font-size:11.3px;color:var(--dim);margin:-2px 0 16px;padding-left:3px}',
    '.badge.live{color:var(--down);border-color:rgba(24,185,129,.4);background:rgba(24,185,129,.09)}'
  ].join('');
  document.head.appendChild(css);

  /* ---------- 状态条 ---------- */
  var bar = document.createElement('div');
  bar.className = 'livebar';
  bar.innerHTML =
    '<span class="lvdot off" id="lvDot"></span><b id="lvTitle">自动刷新</b>' +
    '<span class="lvsep">|</span><span>数据源 <b id="lvSrc">—</b></span>' +
    '<span>最后更新 <b id="lvLast">—</b></span>' +
    '<span>下次 <b id="lvNext">—</b></span>' +
    '<span class="lvwarn" id="lvWarn"></span><span class="lvspacer"></span>' +
    '<button class="lvbtn" id="lvToggle">暂停</button>' +
    '<button class="lvbtn" id="lvNow">立即刷新</button>';
  var anchor = document.querySelector('.alertbar');
  if (anchor && anchor.parentNode) anchor.parentNode.insertBefore(bar, anchor.nextSibling);

  var note = document.createElement('div');
  note.className = 'livenote';
  note.id = 'lvNote';
  note.textContent = '自动刷新：四池宽度与题材/龙头由本机盘中轮询重算；M1 情绪周期与回测为本机上次量化结果，不随盘中刷新；前端只回写市场指标卡，题材/龙头卡片不随轮询变动。';
  if (bar.parentNode) bar.parentNode.insertBefore(note, bar.nextSibling);

  var $ = function (s) { return document.querySelector(s); };
  var dot = $('#lvDot'), title = $('#lvTitle'), src = $('#lvSrc'),
      last = $('#lvLast'), next = $('#lvNext'), warn = $('#lvWarn');

  function setStatus(kind, text, w) {
    dot.className = 'lvdot ' + kind;
    title.textContent = text;
    warn.textContent = w || '';
  }

  /* ---------- 把服务端数据写回已渲染的 DOM ---------- */
  function apply(d) {
    if (!d || !d.meta) return;

    // 顶部徽章
    var bs = $('#bStatus');
    if (bs) {
      bs.textContent = d.meta.statusLabel || '—';
      bs.className = 'badge ' + (d.meta.verified ? 'live' : 'demo');
    }
    var an = $('#alertNote');
    if (an && d.meta.note) an.textContent = d.meta.note + ' ';
    var bd = $('#bSrc');
    if (bd && d.meta.dataSource) bd.textContent = '来源：' + d.meta.dataSource;
    var fm = $('#footMeta');
    if (fm) fm.textContent = '快照生成：' + (d.meta.generatedAt || '—') + ' ｜ 状态：' + (d.meta.statusLabel || '—');

    var c = d.cycle || {};
    // hero
    if (typeof c.score === 'number') {
      var n = $('#scoreNum'), r = $('#ring');
      if (n) { n.textContent = c.score; n.style.color = c.score < 35 ? '#18b981' : c.score < 65 ? '#f5a524' : '#ff4d5e'; }
      if (r) {
        r.setAttribute('stroke-dashoffset', 314 - 314 * c.score / 100);
        r.setAttribute('stroke', c.score < 35 ? '#18b981' : c.score < 65 ? '#f5a524' : '#ff4d5e');
      }
    }
    if (c.state) { var s = $('#cState'); if (s) s.textContent = c.state; }
    if (typeof c.position === 'number') { var p = $('#cPos'); if (p) p.textContent = '建议仓位 ' + c.position + '%'; }
    if (c.action) { var a = $('#cAct'); if (a) a.textContent = c.action; }
    if (c.headline) { var h = $('#cHead'); if (h) h.innerHTML = c.headline.replace(/「([^」]+)」/g, '<b>「$1」</b>'); }

    // 指标卡：按 k 精确匹配，避免错位
    var cards = {};
    document.querySelectorAll('#metrics .card').forEach(function (el) {
      var k = el.querySelector('.k'); if (k) cards[k.textContent.trim()] = el;
    });
    (c.metrics || []).forEach(function (m) {
      var el = cards[m.k]; if (!el) return;
      el.className = 'card ' + (m.tone || 'flat');
      var v = el.querySelector('.v'); if (v) v.innerHTML = String(m.v) + '<small>' + (m.unit || '') + '</small>';
      var raw = el.querySelector('.raw'); if (raw) raw.textContent = m.raw || '';
      var nt = el.querySelector('.note'); if (nt) nt.textContent = m.note || '';
    });

    // 连板梯队：保留演示里的名称（服务端 ladder 的 names 为 —）
    if (c.ladder && c.ladder.length) {
      var oldNames = {};
      document.querySelectorAll('#ladder .lrow').forEach(function (r) {
        var bl = r.querySelector('.bl'), nm = r.querySelector('.nm');
        if (bl && nm) oldNames[bl.textContent.trim()] = nm.textContent;
      });
      var maxCnt = Math.max.apply(null, c.ladder.map(function (x) { return x.count; })) || 1;
      var host = $('#ladder'); if (!host) return;
      host.innerHTML = '';
      c.ladder.forEach(function (r) {
        var row = document.createElement('div'); row.className = 'lrow';
        var nm = (r.names && r.names !== '—') ? r.names : (oldNames[r.label] || '—');
        row.innerHTML = '<div class="bl">' + r.label + '</div>' +
          '<div class="bar" style="width:' + Math.max(3, r.count / maxCnt * 62) + '%"></div>' +
          '<div class="cnt">' + r.count + ' 家</div><div class="nm">' + nm + '</div>';
        host.appendChild(row);
      });
    }
  }

  /* ---------- 服务状态显示 ---------- */
  var nextAt = null;
  function showServer(j) {
    src.textContent = j.source || '—';
    last.textContent = j.lastSuccess || '尚未成功';
    nextAt = j.nextAt || null;
    if (j.mode === 'mock') {
      setStatus('on', '自动刷新 · MOCK', '模拟数据，仅验证刷新链路，不是行情');
    } else if (j.stale) {
      setStatus('warn', '自动刷新 · 降级', '数据源暂不可用，显示上次成功快照');
    } else {
      setStatus('on', '自动刷新 · 已连接', '');
    }
    if (j.lastError) warn.textContent += (warn.textContent ? ' ｜ ' : '') + j.lastError.slice(0, 70);
  }

  function tickCountdown() {
    if (!nextAt) { next.textContent = DAILY_MODE ? '每日 15:35' : '—'; return; }
    var s = Math.max(0, Math.ceil(nextAt - Date.now() / 1000));
    next.textContent = s + 's';
  }

  /* ---------- 每日快照模式（GitHub Pages / 本地文件） ---------- */
  function showDaily(fromFile) {
    nextAt = null;
    if (timer) { clearInterval(timer); timer = null; }
    src.textContent = fromFile ? 'data.js（Actions 生成）' : 'GitHub Actions · 每日抓取';
    last.textContent = META.generatedAt || '—';
    setStatus('on', '每日更新快照',
      fromFile ? '本地打开：数据为最近一次自动抓取结果'
               : '每个交易日 15:35 自动重算，不含盘中实时');
    if (next) next.textContent = '每日 15:35';
    var b1 = $('#lvNow');
    if (b1) { b1.textContent = '每日自动'; b1.disabled = true; }
    var b2 = $('#lvToggle');
    if (b2) { b2.textContent = '—'; b2.disabled = true; }
    note.textContent = '每日快照：四池宽度、题材、龙头由 GitHub Actions 每交易日收盘后重算；'
      + 'M1 情绪周期与回测为本机量化结果；次日计划观察池仍为人工样板。';
  }
  setInterval(tickCountdown, 1000);

  /* ---------- 轮询 ---------- */
  function poll() {
    if (paused) return;
    fetch(API, { cache: 'no-store' })
      .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
      .then(function (j) {
        showServer(j);
        tickCountdown();
        var stamp = (j.lastSuccess || '') + '#' + j.refreshCount;
        if (stamp !== lastStamp) { lastStamp = stamp; apply(j.data); }
      })
      .catch(function () {
        if (DAILY_MODE) { showDaily(false); return; }   // 静态托管：不是故障，是设计
        nextAt = null;
        src.textContent = '本地静态快照 (data.js)';
        last.textContent = '—';
        setStatus('off', '离线快照', '未检测到本地服务；运行 python server.py 即可自动刷新');
      });
  }

  /* ---------- 交互 ---------- */
  $('#lvToggle').onclick = function () {
    paused = !paused;
    this.textContent = paused ? '继续' : '暂停';
    setStatus(paused ? 'off' : 'on', paused ? '自动刷新 · 已暂停' : '自动刷新', paused ? '已暂停，点击「继续」恢复' : '');
    if (!paused) poll();
  };
  $('#lvNow').onclick = function () {
    var btn = this; btn.textContent = '刷新中…'; btn.disabled = true;
    fetch(REFRESH_API, { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (j) { showServer(j); apply(j.data); lastStamp = (j.lastSuccess || '') + '#' + j.refreshCount; })
      .catch(function () { setStatus('off', '离线快照', '立即刷新需要本地服务在运行'); })
      .finally(function () { btn.textContent = '立即刷新'; btn.disabled = false; });
  };

  /* ---------- 启动 ---------- */
  if (location.protocol === 'file:') {
    if (DAILY_MODE) {
      showDaily(true);
    } else {
      src.textContent = '本地静态快照 (data.js)';
      setStatus('off', '离线快照', '直接双击打开时无法自动刷新；运行 python server.py 后访问 http://127.0.0.1:8765');
      $('#lvNow').disabled = true;
    }
  } else {
    poll();
    timer = setInterval(poll, POLL_MS);
  }
})();
