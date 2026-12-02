const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const ASR_PRESETS = {
  siliconflow: { base_url: 'https://api.siliconflow.cn/v1', model: 'FunAudioLLM/SenseVoiceSmall' },
  groq: { base_url: 'https://api.groq.com/openai/v1', model: 'whisper-large-v3-turbo' },
  openai: { base_url: 'https://api.openai.com/v1', model: 'whisper-1' },
};
const LLM_PRESETS = {
  deepseek: { base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat' },
  siliconflow: { base_url: 'https://api.siliconflow.cn/v1', model: 'deepseek-ai/DeepSeek-V3' },
  moonshot: { base_url: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k' },
  openai: { base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini' },
};

let currentJob = null;
let pollTimer = null;
let lastStatus = '';
let lastStats = {};
let lastConfig = null;
let mdCache = '';
let segmentsCache = [];

/* ---------------------------------------------------------------- 工具 */
function fmtTs(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const p = (n) => String(n).padStart(2, '0');
  return h ? `${p(h)}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
}
function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const m = Math.round(sec / 60);
  return m >= 60 ? `${Math.floor(m / 60)} 小时 ${m % 60} 分` : `${m} 分钟`;
}
function toast(msg) {
  const el = $('#toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove('show'), 2200);
}
async function api(path, opts = {}) {
  let res = null;
  const init = { ...opts, headers: { ...credHeaders(), ...(opts.headers || {}) } };
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      res = await fetch(path, init);
      break;
    } catch (_) {
      if (attempt < 2) await new Promise((r) => setTimeout(r, 400 * (attempt + 1)));
    }
  }
  if (!res) {
    throw new Error('本地服务没有响应。请双击 start.bat 启动，然后刷新本页。');
  }
  let data = {};
  try { data = await res.json(); } catch (_) { /* ignore */ }
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || data.message || `请求失败（${res.status}）`);
  }
  return data;
}

let healthTimer = null;
function watchHealth() {
  if (healthTimer) return;
  healthTimer = setInterval(async () => {
    try {
      const r = await fetch('/api/health', { cache: 'no-store' });
      if (!r.ok) return;
      clearInterval(healthTimer);
      healthTimer = null;
      setOffline(false);
      $('#error-box').classList.add('hidden');
      if (currentJob) {
        clearInterval(pollTimer);
        pollTimer = setInterval(poll, 1200);
        poll();
      }
    } catch (_) { /* 服务还没回来，继续等 */ }
  }, 3000);
}
function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

/* ---------------------------------------------------------------- BYOK
   Key 只存在访问者自己的浏览器里，随请求头发送；服务端只在内存里用一次。 */
const CRED_KEY = 'podnote_creds';

function getCreds() {
  try {
    return JSON.parse(localStorage.getItem(CRED_KEY) || '{}') || {};
  } catch (_) {
    return {};
  }
}

function setCreds(patch) {
  const next = { ...getCreds(), ...patch };
  localStorage.setItem(CRED_KEY, JSON.stringify(next));
  return next;
}

/** 每个浏览器一个匿名 ID，用于让自己的记录彼此隔离 */
function clientId() {
  let id = localStorage.getItem('podnote_cid');
  if (!id) {
    id = 'c' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
    localStorage.setItem('podnote_cid', id);
  }
  return id;
}

function credHeaders() {
  const c = getCreds();
  const h = { 'X-PN-Client': clientId() };
  const llm = c.llm || {};
  if (llm.key) {
    h['X-PN-LLM-Key'] = llm.key;
    if (llm.base) h['X-PN-LLM-Base'] = llm.base;
    if (llm.model) h['X-PN-LLM-Model'] = llm.model;
  }
  const a = c.asr || {};
  if (a.key) {
    h['X-PN-ASR-Key'] = a.key;
    if (a.base) h['X-PN-ASR-Base'] = a.base;
    if (a.model) h['X-PN-ASR-Model'] = a.model;
    if (a.lang) h['X-PN-ASR-Lang'] = a.lang;
  }
  return h;
}

/* ---------------------------------------------------------------- 启动任务 */
async function startFromUrl() {
  const url = $('#url').value.trim();
  if (!url) { toast('先粘贴一个小宇宙单集链接'); $('#url').focus(); return; }
  setBusy(true);
  try {
    const data = await api('/api/jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
    });
    openJob(data.id);
  } catch (e) {
    toast(e.message);
    setBusy(false);
  }
}

async function startFromFile(file) {
  if (!file) return;
  if (file.size > 400 * 1024 * 1024) { toast('文件超过 400MB'); return; }
  setBusy(true);
  const fd = new FormData();
  fd.append('file', file, file.name);
  toast('正在上传音频…');
  try {
    const data = await api('/api/jobs', { method: 'POST', body: fd });
    openJob(data.id);
  } catch (e) {
    toast(e.message);
    setBusy(false);
  }
}

function setBusy(busy) {
  $('#btn-start').disabled = busy;
  $('#btn-start').textContent = busy ? '处理中…' : '开始转写';
}

/* ---------------------------------------------------------------- 任务轮询 */
async function openJob(id) {
  currentJob = id;
  localStorage.setItem('podnote_job', id);
  $('#home').classList.add('hidden');
  $('#job').classList.remove('hidden');
  $('#result').classList.add('hidden');
  $('#error-box').classList.add('hidden');
  $('#progress-box').classList.remove('hidden');
  mdCache = '';
  lastStatus = '';
  segmentsCache = [];
  $('#player').classList.add('hidden');
  await poll();
  clearInterval(pollTimer);
  if (!['done', 'error', 'canceled'].includes(lastStatus)) {
    pollTimer = setInterval(poll, 1200);
  }
}

function setOffline(on) {
  $('#offline').classList.toggle('hidden', !on);
}

async function poll() {
  if (!currentJob) return;
  let data;
  try {
    data = await api(`/api/jobs/${currentJob}`);
    setOffline(false);
  } catch (e) {
    clearInterval(pollTimer);
    setBusy(false);
    if (String(e.message).includes('任务不存在')) {
      // 本地上次记录的任务已被清理，静默回到首页
      localStorage.removeItem('podnote_job');
      currentJob = null;
      $('#job').classList.add('hidden');
      $('#home').classList.remove('hidden');
      $('#player').classList.add('hidden');
      return;
    }
    setOffline(true);
    showError(e.message);
    watchHealth();
    return;
  }
  const job = data.job;
  lastStatus = job.status;
  renderHead(job);
  renderProgress(job);
  if (job.status === 'running' || job.status === 'queued') {
    $('#progress-box').classList.remove('hidden');
  }
  if (job.status === 'done') {
    clearInterval(pollTimer);
    setBusy(false);
    $('#progress-box').classList.add('hidden');
    renderResult(job);
  } else if (job.status === 'error' || job.status === 'canceled') {
    clearInterval(pollTimer);
    setBusy(false);
    $('#progress-box').classList.add('hidden');
    showError(job.error || '任务失败');
  }
}

function showError(msg) {
  const box = $('#error-box');
  box.textContent = msg;
  box.classList.remove('hidden');
}

function renderHead(job) {
  const ep = job.episode || {};
  $('#job-title').textContent = ep.title || '正在准备…';
  const bits = [];
  if (ep.podcast) bits.push(ep.podcast);
  if (ep.duration) bits.push(fmtDur(ep.duration));
  if (ep.pub_date) bits.push(String(ep.pub_date).slice(0, 10));
  if (job.stats && job.stats.segment_count) bits.push(`${job.stats.segment_count} 句`);
  $('#job-sub').textContent = bits.join(' · ');
  const cover = $('#job-cover');
  if (ep.cover) cover.style.backgroundImage = `url("${ep.cover}")`; else cover.style.backgroundImage = '';
  const tagBox = $('#job-tags');
  tagBox.innerHTML = '';
  ((job.summary || {}).tags || []).slice(0, 8).forEach((t) => tagBox.appendChild(el('span', 'tag', t)));
}

function renderProgress(job) {
  const pct = Math.round((job.progress || 0) * 100);
  $('#step-name').textContent = job.step_label || job.status;
  $('#pct').textContent = `${pct}%`;
  $('#bar').style.width = `${pct}%`;
  let msg = job.message || '';
  if (job.status === 'running' && job.progress > 0.03 && job.created) {
    const elapsed = Date.now() / 1000 - job.created;
    if (elapsed > 20) {
      const eta = job.progress > 0.05 ? (elapsed / job.progress) * (1 - job.progress) : 0;
      msg += `　·　已用时 ${fmtClock(elapsed)}`;
      if (eta > 15) msg += `，预计还需 ${fmtClock(eta)}`;
    }
  }
  $('#progress-msg').textContent = msg;
  const logs = (job.logs || []).map((l) => `[${l.t.slice(11)}] ${l.msg}`).join('\n');
  $('#logs').textContent = logs || '（暂无）';
}

function fmtClock(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec} 秒`;
  const m = Math.floor(sec / 60), s = sec % 60;
  if (m < 60) return `${m} 分 ${s} 秒`;
  return `${Math.floor(m / 60)} 小时 ${m % 60} 分`;
}

/* ---------------------------------------------------------------- 结果渲染 */
function renderResult(job) {
  $('#result').classList.remove('hidden');
  segmentsCache = job.segments || [];
  lastStats = job.stats || {};
  renderSummary(job.summary || {}, job.warning || '');
  renderTranscript(segmentsCache);
  const p = $('#player');
  if (job.audio_url) {
    p.src = job.audio_url + '?cid=' + encodeURIComponent(clientId());
    p.classList.remove('hidden');
  } else {
    p.classList.add('hidden');
  }
  showTab('summary');
}

const MM_PALETTE = ['#f2542d', '#0f9d8f', '#3b7ddd', '#8b5cf6', '#c9820c', '#d6367b'];

function renderSummary(s, warning) {
  const box = $('#tab-summary');
  box.innerHTML = '';
  if (warning) {
    const w = el('div', 'banner banner-warn');
    w.appendChild(document.createTextNode(warning + ' '));
    const btn = el('button', 'link', '去设置 →');
    btn.onclick = () => {
      loadConfig();
      $('#settings').classList.remove('hidden');
    };
    w.appendChild(btn);
    if (currentJob && segmentsCache.length) {
      const again = el('button', 'link', '　只补总结（不用重新转写）');
      again.onclick = async () => {
        try {
          await api(`/api/jobs/${currentJob}/resummarize`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}',
          });
          toast('正在补做总结…');
          clearInterval(pollTimer);
          pollTimer = setInterval(poll, 1200);
        } catch (e) {
          toast(e.message);
        }
      };
      w.appendChild(again);
    }
    box.appendChild(w);
  }

  const hasTree = (s.branches || []).length > 0;
  if (!hasTree && !s.thesis) {
    box.appendChild(el('div', 'empty', '这一集还没有生成知识结构。'));
    return;
  }

  // 顶部：核心问题 + 一句话结论
  const hero = el('div', 'mm-hero');
  const q = el('div', 'mm-question');
  const qmark = el('span', 'mm-q-mark', '核心问题');
  q.appendChild(qmark);
  q.appendChild(document.createTextNode(s.core_question || '这一期在讲什么'));
  hero.appendChild(q);
  if (s.thesis) hero.appendChild(el('div', 'mm-thesis', s.thesis));
  box.appendChild(hero);

  if (hasTree) buildMindMapBlock(box, s);

  // 旧格式的笔记（没有导图结构）仍能看，并提示可以重新生成
  if (!hasTree && (s.key_points || []).length) {
    box.appendChild(el('div', 'mm-note', '这是旧版总结。点下方「只补总结」可重新生成知识结构导图。'));
    const ul = el('ul', 'insight-list');
    s.key_points.forEach((p) => {
      const li = el('li');
      li.appendChild(el('strong', '', p.title || ''));
      if (p.detail) li.appendChild(document.createTextNode('：' + p.detail));
      ul.appendChild(li);
    });
    box.appendChild(ul);
  }

  if ((s.insights || []).length) {
    const t = el('div', 'sec-title', '值得记住的洞见');
    box.appendChild(t);
    const ul = el('ol', 'insight-list');
    s.insights.forEach((x) => ul.appendChild(el('li', '', x)));
    box.appendChild(ul);
  }

  if ((s.anchors || []).length) {
    box.appendChild(el('div', 'sec-title', '记忆锚点'));
    const wrap = el('div', 'anchor-wrap');
    s.anchors.forEach((a) => wrap.appendChild(el('span', 'anchor-chip', a)));
    box.appendChild(wrap);
  }

  if ((s.questions || []).length) {
    box.appendChild(el('div', 'sec-title', '延伸问题'));
    const ul = el('ul', 'question-list');
    s.questions.forEach((x) => ul.appendChild(el('li', '', x)));
    box.appendChild(ul);
  }

  if (s.condensed) {
    box.appendChild(el('div', 'mm-note', '这期节目很长，结构由分段阅读后归并而成。'));
  }

  const a = lastStats.asr_usage || {};
  const t = lastStats.tokens || {};
  const parts = [];
  if (a.chunks) parts.push(`云端转写 ${a.chunks} 段音频（约 ${Math.round((a.seconds || 0) / 60)} 分钟）`);
  else if (lastStats.asr_mode === 'local') parts.push('本地转写（不消耗额度）');
  if (t.calls) parts.push(`总结 ${num(t.prompt_tokens)} 输入 + ${num(t.completion_tokens)} 输出 token（${t.calls} 次调用）`);
  if (parts.length) box.appendChild(el('div', 'cost-line', '本次消耗：' + parts.join(' · ')));
}

function num(n) {
  return (n || 0).toLocaleString('en-US');
}

/* ---------------------------------------------------------------- 思维导图 */

function buildMindMapBlock(parent, s) {
  const wrap = el('div', 'mm-block');
  parent.appendChild(wrap);  // 先挂载，否则节点测不出高度
  const bar = el('div', 'mm-bar');
  bar.appendChild(el('span', 'mm-bar-title', '知识结构'));

  const view = el('div', 'mm-views');
  const bMap = el('button', 'mm-btn active', '导图');
  const bList = el('button', 'mm-btn', '大纲');
  view.append(bMap, bList);
  bar.appendChild(view);

  const zoom = el('div', 'mm-zoom');
  const zOut = el('button', 'mm-btn', '−');
  const zPct = el('span', 'mm-pct', '100%');
  const zIn = el('button', 'mm-btn', '+');
  const zFit = el('button', 'mm-btn', '适应');
  zoom.append(zOut, zPct, zIn, zFit);
  bar.appendChild(zoom);

  const expBtn = el('button', 'mm-btn mm-exp', '下载图片');
  bar.appendChild(expBtn);
  wrap.appendChild(bar);

  const mapHost = el('div', 'mm-wrap');
  const listHost = el('div', 'mm-list hidden');
  wrap.append(mapHost, listHost);

  let api = null;
  try {
    api = renderMindMap(mapHost, s, {
      onScale: (k) => { zPct.textContent = Math.round(k * 100) + '%'; },
    });
  } catch (err) {
    console.error(err);
    mapHost.appendChild(el('div', 'empty', '导图渲染失败，可切到大纲查看。'));
  }
  renderOutline(listHost, s);

  expBtn.onclick = (e) => {
    e.stopPropagation();
    exportMapImage(s, api);
  };

  zOut.onclick = () => api && api.zoom(-0.1);
  zIn.onclick = () => api && api.zoom(0.1);
  zFit.onclick = () => api && api.fit();

  bMap.onclick = () => {
    bMap.classList.add('active');
    bList.classList.remove('active');
    mapHost.classList.remove('hidden');
    listHost.classList.add('hidden');
  };
  bList.onclick = () => {
    bList.classList.add('active');
    bMap.classList.remove('active');
    listHost.classList.remove('hidden');
    mapHost.classList.add('hidden');
  };
  return wrap;
}

function renderMindMap(host, s, opts = {}) {
  const W = { 0: 216, 1: 204, 2: 252, 3: 230 };
  const GAPX = 62;
  const GAPY = 14;

  const viewport = el('div', 'mm-viewport');
  const canvas = el('div', 'mm-canvas');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', 'mm-links');
  canvas.appendChild(svg);
  viewport.appendChild(canvas);
  host.appendChild(viewport);  // 必须先挂到文档上，否则 offsetHeight 全是 0

  const mk = (label, detail, level, branch) => {
    const node = { label, detail, level, branch, children: [], x: 0, y: 0, w: W[level] || 220, h: 0, sub: 0 };
    const d = el('div', `mm-node lv${level}`);
    if (branch >= 0) d.style.setProperty('--c', MM_PALETTE[branch % MM_PALETTE.length]);
    d.appendChild(el('div', 'mm-label', label));
    if (detail) d.appendChild(el('div', 'mm-detail', detail));
    d.style.width = node.w + 'px';
    node.el = d;
    canvas.appendChild(d);
    return node;
  };

  const root = mk(s.core_question || '本期知识结构', '', 0, -1);
  (s.branches || []).forEach((b, i) => {
    const bn = mk(b.label, b.detail, 1, i);
    (b.children || []).forEach((c) => {
      const cn = mk(c.label, c.detail, 2, i);
      (c.children || []).forEach((g) => cn.children.push(mk(g.label, g.detail, 3, i)));
      bn.children.push(cn);
    });
    root.children.push(bn);
  });

  const all = [];
  (function walk(n) { all.push(n); n.children.forEach(walk); })(root);
  all.forEach((n) => { n.h = n.el.offsetHeight || 38; });

  (function calc(n) {
    if (!n.children.length) { n.sub = n.h; return n.sub; }
    let sum = 0;
    n.children.forEach((c, i) => { sum += calc(c) + (i ? GAPY : 0); });
    n.sub = Math.max(n.h, sum);
    return n.sub;
  })(root);

  (function place(n, x, top) {
    n.x = x;
    n.y = top + (n.sub - n.h) / 2;
    if (!n.children.length) return;
    const total = n.children.reduce((a, c, i) => a + c.sub + (i ? GAPY : 0), 0);
    let cy = top + (n.sub - total) / 2;
    n.children.forEach((c) => {
      place(c, x + n.w + GAPX, cy);
      cy += c.sub + GAPY;
    });
  })(root, 0, 0);

  const maxX = Math.max(...all.map((n) => n.x + n.w)) + 2;
  const maxY = root.sub + 2;
  canvas.style.width = maxX + 'px';
  canvas.style.height = maxY + 'px';
  svg.setAttribute('width', maxX);
  svg.setAttribute('height', maxY);
  svg.setAttribute('viewBox', `0 0 ${maxX} ${maxY}`);
  all.forEach((n) => { n.el.style.left = n.x + 'px'; n.el.style.top = n.y + 'px'; });

  all.forEach((p) => {
    p.children.forEach((c) => {
      const x1 = p.x + p.w;
      const y1 = p.y + p.h / 2;
      const x2 = c.x;
      const y2 = c.y + c.h / 2;
      const dx = Math.max(24, (x2 - x1) * 0.5);
      const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`);
      path.setAttribute('class', 'mm-link');
      path.setAttribute('stroke', MM_PALETTE[(c.branch >= 0 ? c.branch : 0) % MM_PALETTE.length]);
      svg.appendChild(path);
    });
  });

  // 连线动画
  svg.querySelectorAll('path').forEach((p, i) => {
    const len = p.getTotalLength ? p.getTotalLength() : 200;
    p.style.strokeDasharray = len;
    p.style.strokeDashoffset = len;
    p.style.animation = `mm-draw .5s ease-out ${Math.min(i * 0.014, 0.5)}s forwards`;
  });

  let scale = 1;
  const apply = (k) => {
    scale = Math.min(1.6, Math.max(0.35, k));
    canvas.style.zoom = scale;
    if (opts.onScale) opts.onScale(scale);
  };
  const fit = () => {
    const avail = viewport.clientWidth - 20;
    apply(Math.min(1, avail / maxX));
  };
  requestAnimationFrame(fit);

  // 拖拽平移
  let dragging = false, sx = 0, sy = 0, sl = 0, st = 0;
  viewport.addEventListener('mousedown', (e) => {
    dragging = true;
    sx = e.pageX; sy = e.pageY;
    sl = viewport.scrollLeft; st = viewport.scrollTop;
    viewport.classList.add('dragging');
  });
  window.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    viewport.scrollLeft = sl - (e.pageX - sx);
    viewport.scrollTop = st - (e.pageY - sy);
  });
  window.addEventListener('mouseup', () => {
    dragging = false;
    viewport.classList.remove('dragging');
  });

  return {
    zoom: (d) => apply(scale + d),
    fit,
    data: { root, all, width: maxX, height: maxY },
  };
}

/* ---------------------------------------------------------------- 导图导出 */

const MM_STYLE = {
  0: { padX: 17, padY: 13, fs: 14.5, lh: 21, dfs: 12, dlh: 17, weight: 650, radius: 14 },
  1: { padX: 13, padY: 10, fs: 13.5, lh: 20, dfs: 11.8, dlh: 16.5, weight: 650, radius: 10 },
  2: { padX: 11, padY: 7, fs: 12.6, lh: 18, dfs: 11.4, dlh: 16, weight: 600, radius: 8 },
  3: { padX: 11, padY: 7, fs: 11.8, lh: 17, dfs: 11, dlh: 15, weight: 500, radius: 8 },
};
const MM_FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif";

let _measureCtx = null;
function wrapLines(text, maxWidth, font) {
  if (!_measureCtx) _measureCtx = document.createElement('canvas').getContext('2d');
  _measureCtx.font = font;
  const lines = [];
  let line = '';
  Array.from(text || '').forEach((ch) => {
    const test = line + ch;
    if (_measureCtx.measureText(test).width > maxWidth && line) {
      lines.push(line);
      line = ch;
    } else {
      line = test;
    }
  });
  if (line) lines.push(line);
  return lines;
}

function escXml(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function buildMapSVG(map, dark) {
  const pad = 26;
  const W = Math.ceil(map.width) + pad * 2;
  const H = Math.ceil(map.height) + pad * 2;
  const c = dark
    ? { bg: '#0f1115', card: '#171a20', line: '#2b313a', ink: '#eef0f4', muted: '#9aa3b0' }
    : { bg: '#f6f7f9', card: '#ffffff', line: '#e3e6ec', ink: '#15181d', muted: '#6b7280' };

  const out = [];
  out.push(`<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" font-family="${MM_FONT}">`);
  out.push('<defs><linearGradient id="mmg" x1="0" y1="0" x2="1" y2="1">'
    + '<stop offset="0" stop-color="#ff7a45"/><stop offset="1" stop-color="#f2542d"/></linearGradient></defs>');
  out.push(`<rect width="${W}" height="${H}" fill="${c.bg}"/>`);
  out.push(`<g transform="translate(${pad},${pad})">`);

  const walk = (n) => {
    n.children.forEach((ch) => {
      const x1 = n.x + n.w;
      const y1 = n.y + n.h / 2;
      const x2 = ch.x;
      const y2 = ch.y + ch.h / 2;
      const dx = Math.max(24, (x2 - x1) * 0.5);
      const color = MM_PALETTE[(ch.branch >= 0 ? ch.branch : 0) % MM_PALETTE.length];
      out.push(`<path d="M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}" fill="none" `
        + `stroke="${color}" stroke-width="1.6" opacity="0.55" stroke-linecap="round"/>`);
      walk(ch);
    });
  };
  walk(map.root);

  map.all.forEach((n) => {
    const st = MM_STYLE[n.level] || MM_STYLE[2];
    const accent = n.branch >= 0 ? MM_PALETTE[n.branch % MM_PALETTE.length] : '';
    const innerW = n.w - st.padX * 2 - (n.level === 1 || n.level === 2 || n.level === 3 ? 4 : 0);
    const boldFont = `${st.weight >= 600 ? '600' : '400'} ${st.fs}px ${MM_FONT}`;
    const labelLines = wrapLines(n.label, innerW, boldFont).slice(0, 3);
    const maxTextH = n.h - st.padY * 2;
    let detailLines = [];
    if (n.detail) {
      const room = maxTextH - labelLines.length * st.lh - 4;
      const maxLines = Math.max(0, Math.floor(room / st.dlh));
      if (maxLines > 0) detailLines = wrapLines(n.detail, innerW, `400 ${st.dfs}px ${MM_FONT}`).slice(0, maxLines);
    }

    const rx = st.radius;
    if (n.level === 0) {
      out.push(`<rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="${rx}" fill="url(#mmg)"/>`);
    } else {
      out.push(`<rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="${rx}" `
        + `fill="${n.level === 3 ? 'none' : c.card}" stroke="${c.line}" stroke-width="1"/>`);
      out.push(`<rect x="${n.x}" y="${n.y + 1}" width="3" height="${Math.max(4, n.h - 2)}" rx="1.5" fill="${accent}"/>`);
    }

    const textColor = n.level === 0 ? '#ffffff' : (n.level === 3 ? c.muted : c.ink);
    let ty = n.y + st.padY + st.fs * 0.95;
    labelLines.forEach((ln) => {
      out.push(`<text x="${n.x + st.padX}" y="${ty}" font-size="${st.fs}" font-weight="${st.weight}" fill="${textColor}">${escXml(ln)}</text>`);
      ty += st.lh;
    });
    if (detailLines.length) {
      ty += 2;
      const dc = n.level === 0 ? 'rgba(255,255,255,0.88)' : c.muted;
      detailLines.forEach((ln) => {
        out.push(`<text x="${n.x + st.padX}" y="${ty}" font-size="${st.dfs}" fill="${dc}">${escXml(ln)}</text>`);
        ty += st.dlh;
      });
    }
  });

  out.push('</g></svg>');
  return out.join('');
}

function downloadBlob(blob, name) {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1500);
}

function safeFile(s) {
  return (s || 'podcast').replace(/[\\/:*?"<>|\r\n]+/g, '_').slice(0, 60);
}

function exportMapImage(s, api) {
  if (!api || !api.data || !api.data.all || !api.data.all.length) {
    toast('导图还没渲染好，稍等一下');
    return;
  }
  const dark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  const svg = buildMapSVG(api.data, dark);
  const name = safeFile(s.core_question || s.thesis || '播客笔记') + '-知识结构';
  const url = URL.createObjectURL(new Blob([svg], { type: 'image/svg+xml;charset=utf-8' }));
  const img = new Image();
  img.onload = () => {
    const scale = 2;
    const cv = document.createElement('canvas');
    cv.width = img.width * scale;
    cv.height = img.height * scale;
    const ctx = cv.getContext('2d');
    ctx.scale(scale, scale);
    ctx.drawImage(img, 0, 0);
    cv.toBlob((blob) => {
      if (blob) {
        downloadBlob(blob, name + '.png');
        toast('图片已保存');
      } else {
        toast('图片生成失败，请重试');
      }
      URL.revokeObjectURL(url);
    }, 'image/png');
  };
  img.onerror = () => {
    toast('图片生成失败，请重试');
    URL.revokeObjectURL(url);
  };
  img.src = url;
}

function renderOutline(host, s) {  const ul = el('ul', 'mm-outline');
  (s.branches || []).forEach((b) => {
    const li = el('li', 'mm-o-l1');
    li.appendChild(el('div', 'mm-o-label', b.label));
    if (b.detail) li.appendChild(el('div', 'mm-o-detail', b.detail));
    if ((b.children || []).length) {
      const sub = el('ul', 'mm-o-sub');
      b.children.forEach((c) => {
        const sli = el('li');
        sli.appendChild(el('span', 'mm-o-c-label', c.label));
        if (c.detail) sli.appendChild(el('span', 'mm-o-c-detail', '：' + c.detail));
        sub.appendChild(sli);
      });
      li.appendChild(sub);
    }
    ul.appendChild(li);
  });
  host.appendChild(ul);
}

function tsButton(ts) {
  const b = el('button', 'ts', fmtTs(ts));
  b.onclick = (e) => { e.stopPropagation(); seek(ts); };
  return b;
}

function seek(ts) {
  const p = $('#player');
  if (!p.src) return;
  p.classList.remove('hidden');
  p.currentTime = Math.max(0, ts - 0.2);
  p.play().catch(() => {});
}

function renderTranscript(segments) {
  const box = $('#tab-transcript');
  box.innerHTML = '';
  if (!segments.length) { box.appendChild(el('div', 'empty', '暂无逐字稿')); return; }
  segments.forEach((s, i) => {
    const line = el('div', 'tr-line');
    line.dataset.i = i;
    const ts = el('span', 'tr-ts', fmtTs(s.start));
    ts.onclick = () => seek(s.start);
    line.appendChild(ts);
    line.appendChild(el('span', 'tr-text', s.text));
    box.appendChild(line);
  });
}

function showTab(name) {
  $$('.tab').forEach((t) => t.classList.toggle('active', t.dataset.tab === name));
  ['summary', 'transcript', 'markdown'].forEach((k) => {
    $(`#tab-${k}`).classList.toggle('hidden', k !== name);
  });
  document.querySelector('.tab-body').classList.toggle('tall', name === 'summary');
  if (name === 'markdown') loadMarkdown();
}

async function loadMarkdown() {
  if (!currentJob) return;
  if (!mdCache) {
    try {
      const res = await fetch(`/api/jobs/${currentJob}/export?format=md&cid=${encodeURIComponent(clientId())}`);
      mdCache = await res.text();
    } catch (_) {
      mdCache = '（读取失败）';
    }
  }
  $('#md-preview').textContent = mdCache;
}

/* ---------------------------------------------------------------- 设置 */
async function loadConfig() {
  try {
    const data = await api('/api/config');
    const cfg = data.config;
    const shared = cfg._shared || {};
    const creds = getCreds();
    const ca = creds.asr || {};
    $('#asr-mode').value = cfg.asr.mode;
    $('#asr-base').value = ca.base || cfg.asr.cloud.base_url || '';
    $('#asr-model').value = ca.model || cfg.asr.cloud.model || '';
    $('#asr-lang').value = cfg.asr.cloud.language || 'zh';
    $('#asr-chunk').value = cfg.asr.cloud.chunk_seconds || 600;
    $('#asr-key').value = '';
    $('#asr-key').placeholder = ca.key
      ? '已保存在本浏览器，留空则不修改'
      : (cfg._has_asr_key ? '服务器已配置（自用模式）' : '未配置（留空则用本地模型）');
    $('#loc-model').value = cfg.asr.local.model || 'small';
    $('#loc-lang').value = cfg.asr.local.language || 'zh';
    $('#loc-hf').value = cfg.asr.local.hf_endpoint || '';
    const cl = creds.llm || {};
    $('#llm-base').value = cl.base || cfg.llm.base_url || '';
    $('#llm-model').value = cl.model || cfg.llm.model || '';
    $('#llm-key').value = '';
    $('#llm-key').placeholder = cl.key
      ? '已保存在本浏览器，留空则不修改'
      : (cfg._has_llm_key ? '服务器已配置（自用模式）' : '必填，用于生成要点总结');

    if (shared.asr) {
      $('#asr-key-field').classList.add('hidden');
      $('#asr-key-note').classList.remove('hidden');
      ['#asr-base', '#asr-model', '#asr-preset', '#asr-mode'].forEach((s) => { $(s).disabled = true; });
      $('#asr-mode').value = 'cloud';
    }
    if (shared.llm) {
      $('#llm-key-field').classList.add('hidden');
      $('#llm-key-note').classList.remove('hidden');
      ['#llm-base', '#llm-model', '#llm-preset'].forEach((s) => { $(s).disabled = true; });
    }
    lastConfig = cfg;
    renderSetup(cfg.capabilities || {});
  } catch (e) {
    toast(e.message);
  }
}

/* ---------- 转写引擎就绪状态 ---------- */
let setupTimer = null;

function renderSetup(caps) {
  const ready = !!(caps.local_asr || caps.cloud_asr);
  $('#setup-panel').classList.toggle('hidden', ready);
  if (ready && setupTimer) {
    clearInterval(setupTimer);
    setupTimer = null;
  }
}

async function installEngine() {
  const btn = $('#btn-install-engine');
  btn.disabled = true;
  btn.textContent = '正在安装…';
  $('#setup-status').textContent = '正在下载依赖（约 300MB），保持网络畅通即可，可以先离开这个页面。';
  try {
    await api('/api/setup/engine', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    watchSetup();
  } catch (e) {
    toast(e.message);
    btn.disabled = false;
    btn.textContent = '安装本地引擎（约 300MB）';
  }
}

function watchSetup() {
  if (setupTimer) clearInterval(setupTimer);
  const btn = $('#btn-install-engine');
  setupTimer = setInterval(async () => {
    try {
      const d = await api('/api/setup/engine');
      const s = d.setup;
      const lastLine = (s.tail || '').trim().split('\n').pop() || '';
      $('#setup-status').textContent = s.running
        ? '安装中… ' + lastLine
        : (s.ok ? '安装完成。首次转写会自动下载语音模型（约 480MB）。' : '安装失败：' + (s.error || '未知错误'));
      if (!s.running) {
        clearInterval(setupTimer);
        setupTimer = null;
        btn.disabled = false;
        btn.textContent = s.ok ? '已安装' : '重试安装';
        if (s.ok) {
          $('#setup-panel').classList.add('hidden');
          toast('本地转写引擎已就绪');
          loadConfig();
        }
      }
    } catch (_) {
      /* 服务短暂无响应时继续轮询 */
    }
  }, 2000);
}

/* ---------- 首次配置 ---------- */
const OB_PRESETS = {
  deepseek: { base: 'https://api.deepseek.com/v1', model: 'deepseek-chat', name: 'DeepSeek' },
  siliconflow: { base: 'https://api.siliconflow.cn/v1', model: 'deepseek-ai/DeepSeek-V3', name: '硅基流动' },
  moonshot: { base: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k', name: 'Kimi' },
};
let obProvider = 'deepseek';

function setupOnboarding() {
  $('#ob-providers').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    $$('#ob-providers .chip').forEach((c) => c.classList.remove('active'));
    chip.classList.add('active');
    obProvider = chip.dataset.p;
  });
  $('#ob-skip').onclick = () => {
    localStorage.setItem('podnote_onboarded', '1');
    $('#onboard').classList.add('hidden');
  };
  $('#ob-save').onclick = async () => {
    const key = $('#ob-key').value.trim();
    const preset = OB_PRESETS[obProvider];
    if (!key) { toast('请粘贴 API Key'); return; }
    if (!key.startsWith('sk-')) { toast('Key 一般以 sk- 开头，请确认复制完整'); return; }
    const btn = $('#ob-save');
    btn.disabled = true;
    btn.textContent = '测试中…';
    try {
      // 先用这份 Key 测一次，通过才存进浏览器
      await api('/api/test/llm', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-PN-LLM-Key': key,
          'X-PN-LLM-Base': preset.base,
          'X-PN-LLM-Model': preset.model,
        },
        body: '{}',
      });
      setCreds({ llm: { key, base: preset.base, model: preset.model } });
      localStorage.setItem('podnote_onboarded', '1');
      $('#onboard').classList.add('hidden');
      toast('配置成功，可以开始用了');
      loadConfig();
    } catch (e) {
      toast('连接失败：' + e.message);
    } finally {
      btn.disabled = false;
      btn.textContent = '保存并测试';
    }
  };
  $('#ob-key').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') $('#ob-save').click();
  });
}

function maybeShowOnboarding() {
  const cfg = lastConfig || {};
  const shared = cfg._shared || {};
  const creds = getCreds();
  if (shared.llm || (creds.llm && creds.llm.key) || cfg._has_llm_key) return;
  if (localStorage.getItem('podnote_onboarded') === '1') return;
  setTimeout(() => {
    $('#onboard').classList.remove('hidden');
    $('#ob-key').focus();
  }, 600);
}

function formCreds() {
  const cur = getCreds();
  const out = { llm: { ...(cur.llm || {}) }, asr: { ...(cur.asr || {}) } };
  out.llm.base = $('#llm-base').value.trim();
  out.llm.model = $('#llm-model').value.trim();
  const lk = $('#llm-key').value.trim();
  if (lk) out.llm.key = lk;
  out.asr.base = $('#asr-base').value.trim();
  out.asr.model = $('#asr-model').value.trim();
  out.asr.lang = $('#asr-lang').value.trim() || 'zh';
  const ak = $('#asr-key').value.trim();
  if (ak) out.asr.key = ak;
  return out;
}

function credHeadersFromForm() {
  const c = formCreds();
  const h = {};
  if (c.llm.key) {
    h['X-PN-LLM-Key'] = c.llm.key;
    if (c.llm.base) h['X-PN-LLM-Base'] = c.llm.base;
    if (c.llm.model) h['X-PN-LLM-Model'] = c.llm.model;
  }
  if (c.asr.key) {
    h['X-PN-ASR-Key'] = c.asr.key;
    if (c.asr.base) h['X-PN-ASR-Base'] = c.asr.base;
    if (c.asr.model) h['X-PN-ASR-Model'] = c.asr.model;
    if (c.asr.lang) h['X-PN-ASR-Lang'] = c.asr.lang;
  }
  return h;
}

/** 只有非敏感设置才存服务端 */
function settingsPatch() {
  return {
    asr: {
      mode: $('#asr-mode').value,
      cloud: {
        language: $('#asr-lang').value.trim() || 'zh',
        chunk_seconds: parseInt($('#asr-chunk').value, 10) || 600,
      },
      local: {
        model: $('#loc-model').value,
        language: $('#loc-lang').value,
        hf_endpoint: $('#loc-hf').value.trim() || 'https://hf-mirror.com',
      },
    },
  };
}

async function saveSettings() {
  try {
    setCreds(formCreds());
    await api('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(settingsPatch()),
    });
    toast('设置已保存');
    $('#settings').classList.add('hidden');
    loadConfig();
  } catch (e) {
    toast(e.message);
  }
}

async function testConnection(kind) {
  const btn = kind === 'asr' ? $('#btn-test-asr') : $('#btn-test-llm');
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '测试中…';
  try {
    const data = await api(`/api/test/${kind}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...credHeadersFromForm() },
      body: '{}',
    });
    toast(data.message || (data.ok ? '连接正常' : '连接失败'));
  } catch (e) {
    toast(e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

/* ---------------------------------------------------------------- 历史 */
async function openHistory() {
  $('#history').classList.remove('hidden');
  const list = $('#history-list');
  list.innerHTML = '<div class="empty">加载中…</div>';
  try {
    const data = await api('/api/history');
    list.innerHTML = '';
    if (!data.items.length) { list.appendChild(el('div', 'empty', '还没有历史记录')); return; }
    data.items.forEach((it) => {
      const row = el('div', 'h-item');
      const cover = el('div', 'h-cover');
      if (it.cover) cover.style.backgroundImage = `url("${it.cover}")`;
      row.appendChild(cover);
      const body = el('div');
      body.style.flex = '1';
      body.style.minWidth = '0';
      body.appendChild(el('div', 'h-title', it.title || '未命名'));
      const sub = [it.podcast, it.created_text].filter(Boolean).join(' · ');
      body.appendChild(el('div', 'h-sub', sub));
      row.appendChild(body);
      const badge = el('span', `h-badge${it.status === 'error' ? ' err' : ''}`,
        { done: '已完成', error: '失败', running: '进行中', canceled: '已取消', queued: '排队' }[it.status] || it.status);
      row.appendChild(badge);
      const del = el('button', 'h-del', '×');
      del.title = '删除这条记录';
      del.onclick = async (e) => {
        e.stopPropagation();
        try {
          await api(`/api/jobs/${it.id}`, { method: 'DELETE' });
          row.remove();
          if (currentJob === it.id) {
            currentJob = null;
            localStorage.removeItem('podnote_job');
          }
        } catch (err) {
          toast(err.message);
        }
      };
      row.appendChild(del);
      row.onclick = () => {
        $('#history').classList.add('hidden');
        openJob(it.id);
      };
      list.appendChild(row);
    });
  } catch (e) {
    list.innerHTML = '';
    list.appendChild(el('div', 'empty', e.message));
  }
}

/* ---------------------------------------------------------------- 绑定 */
function bind() {
  setupOnboarding();
  $('#btn-install-engine').onclick = installEngine;
  $('#btn-cloud-asr').onclick = () => {
    loadConfig();
    $('#settings').classList.remove('hidden');
  };
  $('#btn-start').onclick = startFromUrl;
  $('#url').addEventListener('keydown', (e) => { if (e.key === 'Enter') startFromUrl(); });
  $('#btn-pick').onclick = (e) => { e.stopPropagation(); $('#file').click(); };
  $('#file').onchange = (e) => { if (e.target.files[0]) startFromFile(e.target.files[0]); e.target.value = ''; };
  $('#btn-new').onclick = () => {
    clearInterval(pollTimer);
    currentJob = null;
    localStorage.removeItem('podnote_job');
    setBusy(false);
    $('#job').classList.add('hidden');
    $('#home').classList.remove('hidden');
    $('#player').classList.add('hidden');
    $('#url').value = '';
    $('#url').focus();
  };

  const drop = $('#drop');
  ['dragenter', 'dragover'].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault();
    drop.classList.add('over');
  }));
  ['dragleave', 'drop'].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault();
    drop.classList.remove('over');
  }));
  drop.addEventListener('drop', (e) => {
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) startFromFile(f);
  });

  $$('.tab').forEach((t) => { t.onclick = () => showTab(t.dataset.tab); });

  $('#btn-copy').onclick = async () => {
    const text = await (await fetch(`/api/jobs/${currentJob}/export?format=md&cid=${encodeURIComponent(clientId())}`)).text();
    try {
      await navigator.clipboard.writeText(text);
      toast('已复制 Markdown');
    } catch (_) {
      toast('浏览器不允许自动复制，请用「下载 .md」');
    }
  };
  $('#btn-download').onclick = () => {
    if (currentJob) window.location.href = `/api/jobs/${currentJob}/export?format=md&cid=${encodeURIComponent(clientId())}`;
  };

  $('#btn-settings').onclick = () => { loadConfig(); $('#settings').classList.remove('hidden'); };
  $('#btn-history').onclick = openHistory;
  $$('[data-close]').forEach((n) => n.addEventListener('click', () => {
    n.closest('.drawer-wrap').classList.add('hidden');
  }));
  $('#btn-save').onclick = saveSettings;
  $('#btn-test-asr').onclick = () => testConnection('asr');
  $('#btn-test-llm').onclick = () => testConnection('llm');

  $('#asr-preset').onchange = (e) => {
    const p = ASR_PRESETS[e.target.value];
    if (!p) return;
    $('#asr-base').value = p.base_url;
    $('#asr-model').value = p.model;
  };
  $('#llm-preset').onchange = (e) => {
    const p = LLM_PRESETS[e.target.value];
    if (!p) return;
    $('#llm-base').value = p.base_url;
    $('#llm-model').value = p.model;
  };

  // 点击时间戳跳转时高亮当前句
  const player = $('#player');
  player.addEventListener('timeupdate', () => {
    if (!segmentsCache.length) return;
    const t = player.currentTime;
    let idx = -1;
    for (let i = 0; i < segmentsCache.length; i++) {
      if (segmentsCache[i].start <= t) idx = i; else break;
    }
    const lines = $$('#tab-transcript .tr-line');
    if (idx >= 0 && lines[idx] && !lines[idx].classList.contains('active')) {
      $$('#tab-transcript .tr-line.active').forEach((n) => n.classList.remove('active'));
      lines[idx].classList.add('active');
    }
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') $$('.drawer-wrap:not(.hidden)').forEach((n) => n.classList.add('hidden'));
  });
}

/* ---------------------------------------------------------------- 初始化 */
(async function init() {
  bind();
  // 直接双击 index.html 打开时，页面能显示但所有接口都会失败，先拦下来给出明确指引
  if (location.protocol === 'file:') {
    const box = $('#offline');
    box.innerHTML = '⚠️ 你是直接双击打开了 index.html。请回到文件夹，双击 <b>start.bat</b>，用自动打开的那个地址访问。';
    box.classList.remove('hidden');
    $('#btn-start').disabled = true;
    return;
  }
  let online = true;
  try {
    await api('/api/health');
    setOffline(false);
  } catch (_) {
    online = false;
    setOffline(true);
    watchHealth();
  }
  await loadConfig();
  maybeShowOnboarding();
  const params = new URLSearchParams(location.search);
  const jobId = params.get('job') || localStorage.getItem('podnote_job');
  if (online && jobId) {
    try {
      await openJob(jobId);
    } catch (_) {
      /* 恢复失败就留在首页 */
    }
  }
})();
