'use strict';
const paths = {
 screen:'M4 4h16a1 1 0 0 1 1 1v11H3V5a1 1 0 0 1 1-1ZM1 19h22',
 sessions:'M3 4h18v16H3zM3 9h18m-13 4 2 2-2 2m5 0h3',
 team:'M13 8a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0ZM2 20c0-7 15-7 15 0M16 5c4 .2 4 6 0 6m2 4q4 1 4 5',
 usage:'M5 19v-6m7 6V5m7 14V9',
 next:'m9 6 6 6-6 6',back:'m15 6-6 6 6 6',
 shield:'M12 2 4 5v6c0 5 4 9 8 11 4-2 8-6 8-11V5Zm-4 10 3 3 5-6',
 reset:'M3 11a9 9 0 1 1 2 7M3 4v7h7',
 wait:'M12 2 2 20h20ZM12 9v4m0 3v.2',
 check:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Zm-13 0 3 3 5-6',
 running:'M12 3a9 9 0 1 1-9 9M3 8l1-2m3-2 1-.5',
 clock:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 7v5l3 2',
 lock:'M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3',
 idle:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Z',
 codex:'m8 5-6 7 6 7m8-14 6 7-6 7m-3-15-2 16',
 agy:'M2 18C7 17 8 5 12 5s5 12 10 13M8 15q4-6 8 0',
 claude:Array.from({length:12},(_,i)=>'M12 12l'+9*Math.cos(i*Math.PI/6)+' '+9*Math.sin(i*Math.PI/6)).join('')
};

// Keep any ephemeral token or one-time pair code out of the address bar immediately.
const rawHash = location.hash.slice(1);
history.replaceState(null, '', '/');
const initialPairCode = rawHash.startsWith('pair=') ? rawHash.slice(5) : '';
const token = rawHash.startsWith('pair=') ? '' : rawHash;

const updatedLine = document.querySelector('#updated');
const alertLine = document.querySelector('#alert');
const gateSection = document.querySelector('#gate');
const mainEl = document.querySelector('main');
const navEl = document.querySelector('nav');
const installBtn = document.querySelector('#install');

const tabs = ['sessions', 'team', 'usage'];
let selected = 'sessions', period = '5h', data, stopped = false, timer = 0, lastAlert = '', gen = 0;
let sessionFilter = 'all', sessionQuery = '';
let installPrompt = null;
const details = new Map();
const drafts = new Map();
const sendFeedback = new Map();
const sending = new Set();
const openDetails = new Set();
const approvalFeedback = new Map();
const deciding = new Set();

if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
window.addEventListener('beforeinstallprompt', event => {
  event.preventDefault();
  installPrompt = event;
  installBtn.hidden = false;
});
window.addEventListener('appinstalled', () => {
  installPrompt = null;
  installBtn.hidden = true;
});
installBtn.addEventListener('click', async () => {
  if (!installPrompt) return;
  const promptEvent = installPrompt;
  installPrompt = null;
  installBtn.hidden = true;
  try {
    await promptEvent.prompt();
  } catch {}
});

function node(tag, cls, ...children) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  el.append(...children);
  return el;
}
const div = (cls, ...children) => node('div', cls, ...children);
const span = (cls, ...children) => node('span', cls, ...children);
const text = value => node('p', 'sub', value);
const box = (key, ...rows) => {
  const el = div('box', ...rows);
  el.dataset.box = key;
  return el;
};
const title = value => node('h1', '', value);
const count = (n, label) => n + ' ' + label + (n === 1 ? '' : 's');
const heading = (label, n = '') => node('h2', 'section', label, span('count', String(n)));
const note = value => div('note', icon('shield'), value);
const copy = (label, meta) => span('copy', node('b', '', label), span('meta', meta));
const capital = str => str.charAt(0).toUpperCase() + str.slice(1);
const facts = rows => div('box facts', ...rows.map(([key,value]) =>
  div('fact', key, node('strong', '', String(value)))));

function button(key, cls, ...children) {
  const b = node('button', cls, ...children);
  b.type = 'button';
  b.dataset.key = key;
  return b;
}
function svg(tag, attrs) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  return el;
}
function icon(name, size=19) {
  const out = svg('svg', {width:size, height:size, viewBox:'0 0 24 24', fill:'none',
    stroke:'currentColor', 'stroke-linecap':'round','stroke-linejoin':'round',
    'stroke-width':name === 'claude' ? 2.6 : 1.8, 'aria-hidden':true});
  out.append(svg('path', {d:paths[name]}));
  return out;
}
function colour(agent) {
  const id = agent.replace(/^demo-/, '');
  if (id === 'demo' || id === 'claude') return 'claude';
  if (id === 'codex') return 'codex';
  if (id === 'antigravity' || id === 'agy') return 'agy';
  return 'generic';
}
function avatar(agent) {
  const id = colour(agent);
  return span('avatar '+id, icon(id === 'generic' ? 'screen' : id, 22));
}
function age(seconds, coarse = false) {
  if (!Number.isFinite(seconds) || seconds < 0) return 'Unknown';
  if (seconds < 60) return coarse ? '<1m' : Math.floor(seconds) + 's';
  if (seconds < 3600) return Math.floor(seconds / 60) + 'm';
  if (seconds < 86400) return Math.floor(seconds / 3600) + 'h ' + Math.floor(seconds % 3600 / 60) + 'm';
  return Math.floor(seconds / 86400) + 'd ' + Math.floor(seconds % 86400 / 3600) + 'h';
}
function trace(values) {
  const chart = svg('svg', {width:48,height:24,class:'trace',role:'img',
    'aria-label':'Tool calls over the last 16 minutes'});
  const max = Math.max(...values, 1);
  values.forEach((v, i) => {
    const height = 2 + 20 * v / max;
    chart.append(svg('rect', {x:3*i,y:(24-height)/2,width:2,height,rx:1,fill:'currentColor'}));
  });
  return chart;
}
function state(s) {
  if (s.state === 'waiting') return capital(s.reason || 'waiting');
  return s.state === 'busy' ? 'Running' : capital(s.state);
}
function sessionName(s) {
  // The per-run alias stays the same when the session changes state.
  const peers = data.sessions.filter(other =>
    other.project === s.project && other.name === s.name && other.id !== s.id);
  if (!peers.length) return s.project;
  let size = 4;
  while (peers.some(other => other.id.startsWith(s.id.slice(0,size)))) size++;
  return s.project+' · '+s.id.slice(0,size);
}
function sessionTitle(s) {
  if (data.control && s.title) return s.title;
  return sessionName(s);
}
function matchesFilter(s) {
  if (sessionFilter === 'waiting' && s.state !== 'waiting') return false;
  if (sessionFilter === 'busy' && s.state !== 'busy') return false;
  if (sessionFilter === 'idle' && ['waiting', 'busy'].includes(s.state)) return false;
  const q = sessionQuery.trim().toLowerCase();
  if (!q) return true;
  const hay = [s.title, s.project, s.name, s.branch, s.waiting_on]
    .filter(Boolean).join(' ').toLowerCase();
  return hay.includes(q);
}
function filterChips(allRows) {
  const waitingN = allRows.filter(s => s.state === 'waiting').length;
  const busyN = allRows.filter(s => s.state === 'busy').length;
  const idleN = allRows.filter(s => !['waiting', 'busy'].includes(s.state)).length;
  return [
    ['all', 'All', allRows.length],
    ['waiting', 'Needs you', waitingN],
    ['busy', 'Running', busyN],
    ['idle', 'Idle', idleN],
  ];
}
function sessionFilterBar(allRows) {
  const wrap = div('filter-bar');
  wrap.dataset.sessionFilter = '1';
  const chips = div('filter-chips');
  for (const [key, label, n] of filterChips(allRows)) {
    const textLabel = n > 0 && key !== 'all' ? label + ' ' + n : label;
    const b = button('filter:' + key, 'chip', textLabel);
    b.setAttribute('aria-pressed', String(sessionFilter === key));
    chips.append(b);
  }
  const searchWrap = div('search-wrap');
  const input = document.createElement('input');
  input.type = 'search';
  input.className = 'filter-input';
  input.placeholder = 'Filter by name, folder, branch…';
  input.setAttribute('aria-label', 'Filter sessions');
  input.autocomplete = 'off';
  input.spellcheck = false;
  input.value = sessionQuery;
  const clearBtn = node('button', 'search-clear', 'Clear');
  clearBtn.type = 'button';
  clearBtn.hidden = !sessionQuery;
  input.addEventListener('input', () => {
    sessionQuery = input.value;
    clearBtn.hidden = !sessionQuery;
    render();
  });
  clearBtn.addEventListener('click', () => {
    sessionQuery = '';
    input.value = '';
    clearBtn.hidden = true;
    render();
    input.focus();
  });
  searchWrap.append(input, clearBtn);
  wrap.append(chips, searchWrap);
  return wrap;
}
function patchFilterBar(el, allRows) {
  const chipData = filterChips(allRows);
  for (const [key, label, n] of chipData) {
    const b = el.querySelector('[data-key="filter:' + key + '"]');
    if (!b) continue;
    const textLabel = n > 0 && key !== 'all' ? label + ' ' + n : label;
    if (b.textContent !== textLabel) b.textContent = textLabel;
    b.setAttribute('aria-pressed', String(sessionFilter === key));
  }
  const input = el.querySelector('.filter-input');
  const clearBtn = el.querySelector('.search-clear');
  if (input && input.value !== sessionQuery && document.activeElement !== input) {
    input.value = sessionQuery;
  }
  if (clearBtn) clearBtn.hidden = !sessionQuery;
}
function sessions() {
  const allRows = data.sessions;
  const rows = allRows.filter(matchesFilter);
  const filtering = sessionFilter !== 'all' || sessionQuery.trim() !== '';
  const summary = filtering
    ? 'Showing ' + rows.length + ' of ' + count(allRows.length, 'session')
    : count(allRows.length, 'session') + ' across ' +
      count(new Set(allRows.map(s=>s.agent)).size, 'provider');
  const nodes = [title('Sessions'), text(summary)];
  if (allRows.length) nodes.push(sessionFilterBar(allRows));
  if (!allRows.length) {
    nodes.push(note('No live sessions detected.'));
    return nodes;
  }
  if (!rows.length) {
    const clear = button('filter:reset', 'back', 'Clear filter');
    nodes.push(note('No sessions match this filter.'), clear);
    return nodes;
  }
  for (const [label, key, cls] of [['Needs you','waiting','hi'],['Running','busy','signal'],['Other sessions','other','']]) {
    const group = rows.filter(s => (['waiting','busy'].includes(s.state) ? s.state : 'other') === key);
    if (!group.length) continue;
    const h = heading(label, group.length);
    if (key === 'waiting') h.classList.add('attention');
    nodes.push(h, box('sessions:'+key, ...group.map(s => {
      const hasTitle = Boolean(data.control && s.title);
      const parts = [];
      if (hasTitle && s.project && s.project.toLowerCase() !== s.title.toLowerCase()) {
        parts.push(s.project+' · ');
      }
      parts.push(s.name+' · ', span(cls, state(s)));
      if (data.control && s.branch) parts.push(' · '+s.branch);
      const meta = span('', ...parts);
      const rowTitle = sessionTitle(s);
      const detail = data.control && s.state === 'waiting' && s.waiting_on
        ? span('meta ask-preview', s.waiting_on)
        : null;
      const copyNode = detail
        ? span('copy', node('b', '', rowTitle), span('meta', meta), detail)
        : copy(rowTitle, meta);
      const info = s.state === 'busy' && s.activity.some(Boolean) ? trace(s.activity) :
        span('small',s.since ? age(data.at-s.since, true) : '—');
      return button(s.id, 'row', avatar(s.agent), copyNode, info, icon('next',16));
    })));
  }
  return nodes;
}
function renderInline(str) {
  const frag = document.createDocumentFragment();
  const re = /`([^`\n]+)`|\*\*([^*\n]+)\*\*|\*([^*\s](?:[^*\n]*[^*\s])?)\*/g;
  let last = 0, m;
  while ((m = re.exec(str)) !== null) {
    if (m.index > last) frag.append(document.createTextNode(str.slice(last, m.index)));
    if (m[1] !== undefined) frag.append(node('code', 'md-inline', m[1]));
    else if (m[2] !== undefined) frag.append(node('strong', '', m[2]));
    else if (m[3] !== undefined) frag.append(node('em', '', m[3]));
    last = re.lastIndex;
  }
  if (last < str.length) frag.append(document.createTextNode(str.slice(last)));
  return frag;
}
function mdFence(line) { return line.match(/^(`{3,})([^\s`]*)\s*$/); }
function mdHeading(line) { return line.match(/^(#{1,4})\s+(\S.*)$/); }
function mdQuote(line) { return /^>\s?/.test(line); }
function mdUl(line) { return /^\s*[-*•]\s+/.test(line); }
function mdOl(line) { return /^\s*\d+[.)]\s+/.test(line); }
function mdBlockStart(line) {
  return Boolean(mdFence(line) || mdHeading(line) || mdQuote(line) || mdUl(line) || mdOl(line));
}
function renderMarkdown(raw, cls = 'box reply-md') {
  const out = div(cls);
  const lines = String(raw || '').split('\n');
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    const fence = mdFence(line);
    if (fence) {
      const fenceLen = fence[1].length;
      const closeRe = new RegExp('^`{' + fenceLen + ',}\\s*$');
      i++;
      const codeLines = [];
      while (i < lines.length && !closeRe.test(lines[i])) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      out.append(node('pre', 'md-code', node('code', '', codeLines.join('\n'))));
      continue;
    }
    const h = mdHeading(line);
    if (h) {
      out.append(node(h[1].length <= 2 ? 'h3' : 'h4', 'md-h', renderInline(h[2])));
      i++;
      continue;
    }
    if (mdQuote(line)) {
      const q = node('blockquote', 'md-quote');
      const qLines = [];
      while (i < lines.length && mdQuote(lines[i])) {
        qLines.push(lines[i].replace(/^>\s?/, ''));
        i++;
      }
      qLines.forEach((ql, idx) => {
        if (idx > 0) q.append(document.createElement('br'));
        q.append(renderInline(ql));
      });
      out.append(q);
      continue;
    }
    if (mdUl(line)) {
      const ul = node('ul', 'md-list');
      while (i < lines.length && mdUl(lines[i])) {
        ul.append(node('li', '', renderInline(lines[i].replace(/^\s*[-*•]\s+/, ''))));
        i++;
      }
      out.append(ul);
      continue;
    }
    if (mdOl(line)) {
      const ol = node('ol', 'md-list');
      while (i < lines.length && mdOl(lines[i])) {
        ol.append(node('li', '', renderInline(lines[i].replace(/^\s*\d+[.)]\s+/, ''))));
        i++;
      }
      out.append(ol);
      continue;
    }
    const p = node('p', 'md-p');
    let first = true;
    while (i < lines.length && lines[i].trim() && (first || !mdBlockStart(lines[i]))) {
      if (!first) p.append(document.createElement('br'));
      p.append(renderInline(lines[i]));
      first = false;
      i++;
    }
    out.append(p);
  }
  return out;
}
async function copyText(str, btn) {
  let ok = false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(str);
      ok = true;
    }
  } catch {}
  if (!ok) {
    try {
      const ta = document.createElement('textarea');
      ta.value = str;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.append(ta);
      ta.select();
      ok = document.execCommand('copy');
      ta.remove();
    } catch {}
  }
  clearTimeout(btn._copyTimer);
  btn.textContent = ok ? 'Copied' : 'Copy failed';
  btn._copyTimer = setTimeout(() => { btn.textContent = 'Copy'; }, 1600);
}
function collapsible(key, label, countText, bodyNode) {
  const det = document.createElement('details');
  det.className = 'box fold';
  det.dataset.fold = key;
  det.open = openDetails.has(key);
  det.addEventListener('toggle', () => {
    if (det.open) openDetails.add(key);
    else openDetails.delete(key);
  });
  const sum = node('summary', 'fold-head', label, span('count', String(countText)));
  det.append(sum, bodyNode);
  return det;
}
function composerStatus(s) {
  const fb = sendFeedback.get(s.id);
  if (fb) return fb;
  if (sending.has(s.id)) return {text: 'Sending…', cls: 'signal'};
  if (s.can_send) return {text: 'Ready to send', cls: 'ok'};
  return {text: s.send_reason || 'Session is not ready for input.', cls: 'muted'};
}
async function sendReply(sessionId, instanceId, textarea, btn, statusEl) {
  const submitted = textarea.value;
  const textVal = submitted.trim();
  if (!textVal || sending.has(sessionId)) return;
  sending.add(sessionId);
  sendFeedback.delete(sessionId);
  btn.disabled = true;
  statusEl.textContent = 'Sending…';
  statusEl.className = 'compose-status signal';
  try {
    const res = await fetch('/api/send', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      body: JSON.stringify({session_id: sessionId, instance: instanceId, message: textVal}),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok || !body.ok) {
      const msg = body.reason || body.error || 'Could not deliver message.';
      sendFeedback.set(sessionId, {text: msg, cls: 'hi'});
      statusEl.textContent = msg;
      statusEl.className = 'compose-status hi';
      return;
    }
    // Never wipe newer text typed while the request was in flight.
    if (textarea.value === submitted) {
      drafts.delete(sessionId);
      textarea.value = '';
    }
    sendFeedback.set(sessionId, {text: 'Message sent.', cls: 'ok'});
    statusEl.textContent = 'Message sent.';
    statusEl.className = 'compose-status ok';
    setTimeout(() => {
      if (sendFeedback.get(sessionId)?.text === 'Message sent.') sendFeedback.delete(sessionId);
      refresh();
    }, 800);
  } catch {
    const msg = 'Cannot reach Caseback on your computer.';
    sendFeedback.set(sessionId, {text: msg, cls: 'hi'});
    statusEl.textContent = msg;
    statusEl.className = 'compose-status hi';
  } finally {
    sending.delete(sessionId);
    const live = data?.sessions.find(item => item.id === sessionId);
    btn.disabled = !live?.can_send || live.instance !== instanceId;
  }
}
function composer(s) {
  const wrap = div('composer');
  const label = node('label', 'field-label', 'Message');
  label.htmlFor = 'compose-' + s.id;
  const st = composerStatus(s);
  const statusEl = node('p', 'compose-status ' + st.cls, st.text);
  statusEl.id = 'compose-status-' + s.id;
  statusEl.setAttribute('role', 'status');
  const ta = document.createElement('textarea');
  ta.id = 'compose-' + s.id;
  ta.className = 'compose-input';
  ta.rows = 3;
  ta.placeholder = 'Reply to this session…';
  ta.setAttribute('aria-describedby', statusEl.id);
  ta.value = drafts.get(s.id) || '';
  ta.addEventListener('input', () => {
    drafts.set(s.id, ta.value);
    if (sendFeedback.has(s.id)) sendFeedback.delete(s.id);
  });
  const btn = node('button', 'primary-btn compose-send', 'Send message');
  btn.type = 'button';
  btn.disabled = !s.can_send || sending.has(s.id);
  btn.addEventListener('click', () => sendReply(s.id, s.instance || '', ta, btn, statusEl));
  ta.addEventListener('keydown', e => {
    if ((e.metaKey || e.ctrlKey) && e.key === 'Enter' && !btn.disabled) btn.click();
  });
  wrap.append(label, ta, statusEl, btn);
  return wrap;
}
function patchComposer(el, s) {
  if (!s) return;
  const st = composerStatus(s);
  const statusEl = el.querySelector('.compose-status');
  const btn = el.querySelector('.compose-send');
  if (statusEl) {
    if (statusEl.textContent !== st.text) statusEl.textContent = st.text;
    const nextCls = 'compose-status ' + st.cls;
    if (statusEl.className !== nextCls) statusEl.className = nextCls;
  }
  if (btn) btn.disabled = !s.can_send || sending.has(s.id);
}
function sessionDetail(id) {
  const s = data.sessions.find(item => item.id === id);
  if (!s) return [note('This session is no longer visible.')];
  const hasTitle = Boolean(data.control && s.title);
  const rows = [];
  if (hasTitle && s.project) rows.push(['Project', s.project]);
  rows.push(['Provider',s.name],['State',state(s)],['Time in state',s.since ? age(data.at-s.since) : 'Unknown']);
  if (data.control) {
    if (s.model) rows.push(['Model', s.model]);
    if (s.branch) rows.push(['Branch', s.branch]);
    if (s.context_window > 0 && s.context_tokens > 0) {
      rows.push(['Context', Math.round(100 * s.context_tokens / s.context_window) + '%']);
    }
  }
  const headingNode = title(sessionTitle(s));
  if (hasTitle) headingNode.classList.add('detail-title');
  const topNodes = [headingNode, heading('Session status'), facts(rows)];
  if (s.state === 'waiting') {
    if (data.control && s.waiting_on) {
      topNodes.push(div('note asking', icon('wait'), div('asking-copy', node('b', '', 'Waiting on you'), node('p', '', s.waiting_on))));
    } else if (s.reason === 'permission' && colour(s.agent) === 'codex') {
      topNodes.push(note('Possible permission request inferred from a shell call. Check the original session before acting.'));
    } else {
      topNodes.push(note(data.control
        ? 'Respond to this prompt in the original terminal session.'
        : 'Open the original session to respond. Remote is read only.'));
    }
  }
  if (data.control && s.loop) {
    topNodes.push(div('note asking', icon('wait'), div('asking-copy',
      node('b', '', 'Repeating failure (' + s.loop.count + '×)'),
      node('p', '', s.loop.call))));
  }
  if (data.control && s.state === 'busy' && s.last_action) {
    topNodes.push(div('note', icon('running'), s.last_action));
  }
  if (data.control) {
    if (s.last_prompt) {
      topNodes.push(heading('Last prompt'), div('box prompt-box', node('p', 'prompt-text', s.last_prompt)));
    }
    const replyText = s.last_response || s.recap;
    if (replyText) {
      const copyBtn = node('button', 'copy-btn', 'Copy');
      copyBtn.type = 'button';
      copyBtn.addEventListener('click', () => {
        const live = data?.sessions.find(item => item.id === s.id);
        const latest = live ? (live.last_response || live.recap || '') : replyText;
        copyText(latest, copyBtn);
      });
      const replyHead = node('div', 'section-row', heading('Latest reply'), copyBtn);
      topNodes.push(replyHead, renderMarkdown(replyText));
    }
    const topSlot = div('detail-slot', ...topNodes);
    topSlot.dataset.slot = 'detail-top:' + s.id;
    // Anchor composer at a fixed sibling index so content changes above never move/blur textarea.
    const composeSlot = div('detail-slot', heading('Send a message'), composer(s));
    composeSlot.dataset.composer = s.id + ':' + (s.instance || '');
    const bottomNodes = [];
    if (s.recent && s.recent.length) {
      const list = div('activity-list', ...s.recent.map(ev => div('activity-row',
        span('activity-kind ' + (ev.kind === 'error' ? 'hi' : ''), ev.kind),
        span('activity-text', ev.text),
        span('small', ev.at ? age(data.at - ev.at, true) : ''))));
      bottomNodes.push(collapsible(s.id + ':recent', 'Recent activity', s.recent.length, list));
    }
    if (s.files && s.files.length) {
      const list = div('file-list', ...s.files.map(f => node('div', 'file-row', f)));
      bottomNodes.push(collapsible(s.id + ':files', 'Edited files', s.files.length, list));
    }
    if (s.team) bottomNodes.push(button('team','back','View teams',icon('next')));
    const bottomSlot = div('detail-slot', ...bottomNodes);
    bottomSlot.dataset.slot = 'detail-bottom:' + s.id;
    return [topSlot, composeSlot, bottomSlot];
  }
  if (s.team) topNodes.push(button('team','back','View teams',icon('next')));
  return topNodes;
}

async function submitApproval(teamId, req, decision, statusEl) {
  if (deciding.has(req.id)) return;
  deciding.add(req.id);
  approvalFeedback.delete(req.id);
  statusEl.textContent = decision === 'approved' ? 'Approving…' : 'Denying…';
  statusEl.className = 'compose-status signal';
  render();
  try {
    const res = await fetch('/api/approval', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      body: JSON.stringify({
        approval_id: req.id,
        fingerprint: req.fingerprint,
        decision,
      }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok || !body.ok) {
      const msg = body.reason || body.error || 'Could not record approval decision.';
      approvalFeedback.set(req.id, {text: msg, cls: 'hi'});
      return;
    }
    approvalFeedback.delete(req.id);
    details.delete('team');
    await refresh();
  } catch {
    approvalFeedback.set(req.id, {text: 'Cannot reach Caseback on your computer.', cls: 'hi'});
  } finally {
    deciding.delete(req.id);
    render();
  }
}

function teams() {
  const nodes = [title('Teams')];
  if (!data.teams.length) nodes.push(note('No active teams detected. Teams appear here when their sessions are visible in tmux.'));
  for (const t of data.teams) {
    const active = t.tasks.filter(task => task.state !== 'cancelled');
    const done = active.filter(task=>task.state === 'done').length;
    const feature = div('feature',div('eyebrow','Project board'),node('h2','',t.project),
      text(t.lead+' leads · '+count(t.members,'teammate')));
    if (active.length) {
      const steps = active.map(task => node('i',task.state === 'done' ? 'done' : task.state === 'running' ? 'active' : ''));
      feature.append(div('steps',...steps),div('identity progress',done+' of '+active.length+' tasks done',
        node('b','',Math.round(100*done/active.length)+'%')));
    }
    nodes.push(feature);
    let readOnlyPending = false;
    for (const req of t.requests) {
      const meta = req.provider+' · '+req.role+' · '+(req.read_only ? 'Read only' : 'Write access');
      if (data.control && req.id) {
        nodes.push(button('approval:'+t.id+':'+req.id, 'row request hi', icon('shield'),
          copy('Delegation pending · Review', meta), icon('next', 16)));
      } else {
        readOnlyPending = true;
        nodes.push(div('row request hi',icon('shield'),copy('Delegation pending', meta)));
      }
    }
    if (readOnlyPending) nodes.push(text('Review and decide in the terminal dashboard.'));
    nodes.push(heading('Saved tasks',t.tasks.length));
    if (!t.tasks.length) nodes.push(text('No saved tasks yet.'));
    else {
      const list = box('tasks:'+t.id, ...t.tasks.map(taskRow.bind(null,t)));
      list.classList.add('tasks');
      nodes.push(list, node('p','footnote','Saved states; open the terminal dashboard for live status.'));
    }
  }
  return nodes;
}
function approvalStatus(req) {
  if (deciding.has(req.id)) return {text: 'Recording decision…', cls: 'signal'};
  const fb = approvalFeedback.get(req.id);
  if (fb) return fb;
  if (req.prompt_truncated) {
    return {
      text: 'This prompt is too long to review fully on Remote. Approve in the terminal dashboard, or deny here.',
      cls: 'hi',
    };
  }
  return {text: 'Review the task prompt before approving.', cls: 'muted'};
}
function patchApprovalBox(el, req) {
  if (!req) return;
  const st = approvalStatus(req);
  const statusEl = el.querySelector('.compose-status');
  if (statusEl) {
    if (statusEl.textContent !== st.text) statusEl.textContent = st.text;
    const nextCls = 'compose-status ' + st.cls;
    if (statusEl.className !== nextCls) statusEl.className = nextCls;
  }
  const busy = deciding.has(req.id);
  const approveBtn = el.querySelector('.approve-btn');
  const denyBtn = el.querySelector('.deny-btn');
  if (approveBtn) approveBtn.disabled = busy || Boolean(req.prompt_truncated);
  if (denyBtn) denyBtn.disabled = busy;
}
function approvalDetail(key) {
  const parts = key.split(':');
  const teamId = parts[1], reqId = parts[2];
  const t = data.teams.find(team => team.id === teamId);
  const req = t?.requests.find(item => item.id === reqId);
  if (!t || !req) return [note('This approval request is no longer pending.')];
  const rows = [
    ['Project', t.project],
    ['Provider', req.provider],
    ['Role', req.role],
    ['Access', req.read_only ? 'Read only' : 'Write access (worktree)'],
  ];
  if (req.model) rows.push(['Model', req.model]);
  if (req.effort) rows.push(['Effort', req.effort]);
  if (req.cwd) rows.push(['Directory', req.cwd]);
  if (req.worktree) rows.push(['Worktree', req.worktree]);
  if (req.branch) rows.push(['Branch', req.branch]);
  if (req.expires_at) {
    const left = req.expires_at - data.at;
    rows.push(['Expires', left > 0 ? 'in ' + age(left) : 'Expired']);
  }
  const nodes = [title('Delegation approval'), heading('Request details'), facts(rows)];
  if (req.reason) nodes.push(div('note', icon('shield'), req.reason));
  if (req.prompt) {
    nodes.push(heading('Task prompt'), renderMarkdown(req.prompt));
  }
  const st = approvalStatus(req);
  const busy = deciding.has(req.id);
  const statusEl = node('p', 'compose-status ' + st.cls, st.text);
  statusEl.setAttribute('role', 'status');
  const approveBtn = node('button', 'primary-btn approve-btn', 'Approve launch');
  approveBtn.type = 'button';
  approveBtn.disabled = busy || Boolean(req.prompt_truncated);
  approveBtn.addEventListener('click', () => submitApproval(teamId, req, 'approved', statusEl));
  const denyBtn = node('button', 'danger-btn deny-btn', 'Deny');
  denyBtn.type = 'button';
  denyBtn.disabled = busy;
  denyBtn.addEventListener('click', () => submitApproval(teamId, req, 'denied', statusEl));
  const actions = div('approval-box', statusEl, div('approval-actions', approveBtn, denyBtn));
  actions.dataset.approvalKey = teamId + ':' + req.id + ':' + req.fingerprint;
  nodes.push(heading('Decision'), actions);
  return nodes;
}
function taskRow(t, task) {
  const glyph = {done:'check',running:'running',blocked:'lock',failed:'wait'}[task.state] || 'idle';
  const style = {done:'ok',running:'signal',failed:'hi'}[task.state] || 'chev';
  return button(t.id+':'+task.id,'row',span(style,icon(glyph,18)),
    copy('#'+task.id+' · '+task.role,capital(task.state)),icon('next',16));
}
function teamDetail(key) {
  if (key.startsWith('approval:')) return approvalDetail(key);
  return taskDetail(key);
}
function taskDetail(key) {
  const [teamId,id] = key.split(':');
  const t = data.teams.find(team=>team.id === teamId);
  const task = t?.tasks.find(row=>String(row.id) === id);
  if (!task) return [note('This task is no longer visible.')];
  const deps = t.tasks.filter(row=>task.after.includes(row.id));
  return [title('#'+task.id+' · '+task.role),heading(t.project),facts([['Saved state',capital(task.state)]]),
    heading('Dependencies',deps.length),deps.length ? box('deps:'+key, ...deps.map(taskRow.bind(null,t))) : text('No prerequisites.')];
}

function resetTime(w) {
  if (!w.reset) return 'Reset unknown';
  return w.reset <= data.at ? 'Reset due' : 'Resets in '+age(w.reset-data.at, true);
}
const percent = v => Number.isFinite(v) ? Math.round(v)+'%' : 'Unknown';
function usage() {
  const nodes = [title('Usage'),text('Share of each allowance used')];
  const labels = [...new Set(data.limits.flatMap(a => a.windows.map(w => w.label)))];
  if (!labels.length) return [...nodes,note('No cached usage limits available.')];
  if (!labels.includes(period)) period = labels[0];
  const switches = div('switch');
  for (const label of labels) {
    const b = button('period:'+label,'',label === 'week' ? 'Weekly' : label === '5h' ? '5 hours' : label);
    b.setAttribute('aria-pressed',String(label===period));
    switches.append(b);
  }
  nodes.push(switches);
  const shown = data.limits.flatMap(a=>a.windows.filter(w=>w.label===period).map(w=>({a,w})));
  const chart = svg('svg',{viewBox:'0 0 240 188','aria-hidden':true});
  const rows = shown.map(({a,w},i)=>{
    const cls = colour(a.agent);
    if (shown.length <= 3 && Number.isFinite(w.used)) {
      const attrs = {cx:120,cy:104,r:95-i*18,pathLength:100,fill:'none','stroke-width':11,
        'stroke-linecap':'round',transform:'rotate(135 120 104)'};
      chart.append(svg('circle',{...attrs,class:'track','stroke-dasharray':'75 100'}));
      if (w.used > 0) chart.append(svg('circle',{...attrs,class:cls,
        'stroke-dasharray':.75*Math.min(100,w.used)+' 100'}));
    }
    return button('provider:'+a.agent,'row '+cls,avatar(a.agent),
      copy(a.name,[a.plan,resetTime(w)].filter(Boolean).join(' · ')),
      span('num',percent(w.used)),icon('next',16));
  });
  if (chart.childElementCount) nodes.push(div('meter',chart,
    div('centre',node('strong','',period === 'week' ? '7d' : period),'window')));
  const list = box('usage:'+period, ...rows);
  list.classList.add('usage');
  nodes.push(list,node('p','footnote','Cached reports only. Select a provider to see its last update and all windows.'));
  return nodes;
}
function providerDetail(key) {
  const a = data.limits.find(l=>key==='provider:'+l.agent);
  if (!a) return [note('This report is no longer available.')];
  const nodes = [title(a.name),text(a.captured ? 'Reported '+age(data.at-a.captured)+' ago' : 'Report time unknown')];
  for (const w of a.windows) {
    nodes.push(heading(w.label),facts([['Used',percent(w.used)],
      ['Remaining',percent(w.used===null ? null : Math.max(0,100-w.used))],['Reset',resetTime(w)]]));
  }
  return nodes;
}

const renderers = {sessions,team:teams,usage};
const drill = {sessions:sessionDetail,team:teamDetail,usage:providerDetail};
for (const tab of tabs) navEl.append(button(tab,'tab',icon(tab,22),tab==='team'?'Teams':capital(tab)));

function patchBox(oldBox, newBox) {
  const existing = new Map();
  for (const row of oldBox.children) {
    if (row.dataset.key) existing.set(row.dataset.key, row);
  }
  const desired = Array.from(newBox.children);
  desired.forEach((nextRow, i) => {
    const key = nextRow.dataset.key;
    const prev = key ? existing.get(key) : null;
    if (prev && prev.isEqualNode(nextRow)) {
      if (oldBox.children[i] !== prev) oldBox.insertBefore(prev, oldBox.children[i] || null);
    } else if (prev) {
      prev.replaceWith(nextRow);
      if (oldBox.children[i] !== nextRow) oldBox.insertBefore(nextRow, oldBox.children[i] || null);
    } else {
      oldBox.insertBefore(nextRow, oldBox.children[i] || null);
    }
  });
  while (oldBox.children.length > desired.length) oldBox.lastChild.remove();
}

function showGate(mode, ...children) {
  if (gateSection.dataset.mode === mode && !gateSection.hidden && mode !== 'pair') return;
  gateSection.dataset.mode = mode;
  gateSection.replaceChildren(...children);
  gateSection.hidden = false;
  mainEl.hidden = true;
  navEl.hidden = true;
}
function hideGate() {
  delete gateSection.dataset.mode;
  gateSection.hidden = true;
  gateSection.replaceChildren();
  mainEl.hidden = false;
  navEl.hidden = false;
}

function guessLabel() {
  const ua = navigator.userAgent || '';
  if (/Android/i.test(ua)) return 'Android phone';
  if (/iPhone/i.test(ua)) return 'iPhone';
  if (/iPad/i.test(ua)) return 'iPad';
  return 'Browser';
}

function pairErrorText(code) {
  if (code === 'expired') return 'That pairing code expired. Restart caseback remote --pair for a new one.';
  if (code === 'used') return 'That pairing code has already been used.';
  if (code === 'locked') return 'Too many incorrect attempts. Restart caseback remote --pair.';
  if (code === 'pairing_disabled') return 'Pairing is not enabled on this run. Start caseback remote --pair.';
  return 'Invalid pairing code. Check the 8-character code in your terminal.';
}

async function submitPair(code, label, errorNode) {
  try {
    const res = await fetch('/api/pair', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      body: JSON.stringify({code, label}),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok || !body.ok) {
      const msg = pairErrorText(body.error);
      if (errorNode) errorNode.textContent = msg;
      else showPairForm(msg);
      return false;
    }
    stopped = false;
    hideGate();
    setAlert('');
    refresh();
    return true;
  } catch {
    const msg = 'Cannot reach Caseback on your computer.';
    if (errorNode) errorNode.textContent = msg;
    else showOffline();
    return false;
  }
}

function showPairForm(errorMsg = '', prefill = '', hintMsg = '') {
  const card = div('gate-card');
  const h = node('h1', '', 'Pair this device');
  const p = text(hintMsg || 'Enter the one-time code shown by caseback remote --pair on your computer.');
  const codeLabel = node('label', 'field-label', 'Pairing code');
  codeLabel.htmlFor = 'pair-code';
  const codeInput = document.createElement('input');
  codeInput.id = 'pair-code';
  codeInput.type = 'text';
  codeInput.autocomplete = 'one-time-code';
  codeInput.autocapitalize = 'characters';
  codeInput.setAttribute('autocorrect', 'off');
  codeInput.spellcheck = false;
  codeInput.placeholder = 'XXXX-XXXX';
  codeInput.maxLength = 12;
  codeInput.value = prefill;
  codeInput.className = 'code-input';

  const nameLabel = node('label', 'field-label', 'Device name');
  nameLabel.htmlFor = 'pair-label';
  const nameInput = document.createElement('input');
  nameInput.id = 'pair-label';
  nameInput.type = 'text';
  nameInput.maxLength = 40;
  nameInput.value = guessLabel();

  const err = node('p', 'gate-error', errorMsg);
  err.setAttribute('role', 'alert');

  const submit = node('button', 'primary-btn', 'Pair device');
  submit.type = 'button';
  submit.addEventListener('click', async () => {
    const val = codeInput.value.trim();
    if (!val) {
      err.textContent = 'Enter the 8-character pairing code.';
      codeInput.focus();
      return;
    }
    submit.disabled = true;
    err.textContent = '';
    const ok = await submitPair(val, nameInput.value.trim(), err);
    if (!ok) submit.disabled = false;
  });
  codeInput.addEventListener('keydown', e => {
    if (e.key === 'Enter') submit.click();
  });

  card.append(h, p, codeLabel, codeInput, nameLabel, nameInput, err, submit);
  showGate('pair', card);
}

function showOffline() {
  const card = div('gate-card');
  const retry = node('button', 'primary-btn', 'Retry now');
  retry.type = 'button';
  retry.addEventListener('click', () => {
    stopped = false;
    setAlert('Reconnecting…');
    refresh();
  });
  card.append(
    title('Waiting for Caseback'),
    text('Caseback Remote isn’t reachable right now. Start it on your computer and make sure your tunnel or Tailscale is connected.'),
    retry
  );
  showGate('offline', card);
}

function showUnpaired() {
  const card = div('gate-card');
  const retry = node('button', 'primary-btn', 'Check again');
  retry.type = 'button';
  retry.addEventListener('click', () => {
    stopped = false;
    refresh();
  });
  card.append(
    title('Device not paired'),
    text('Open the full private link printed by caseback remote, or run caseback remote --pair on your computer and tap Check again.'),
    retry
  );
  showGate('unpaired', card);
}

function patchFold(oldFold, nextFold) {
  const oldCount = oldFold.querySelector('.fold-head .count');
  const nextCount = nextFold.querySelector('.fold-head .count');
  if (oldCount && nextCount && oldCount.textContent !== nextCount.textContent) {
    oldCount.textContent = nextCount.textContent;
  }
  const oldBody = oldFold.children[1];
  const nextBody = nextFold.children[1];
  if (oldBody && nextBody && !oldBody.isEqualNode(nextBody)) {
    oldBody.replaceWith(nextBody);
  }
}
function reconcileChildren(container, nodes) {
  const liveComposer = container.querySelector(':scope > [data-composer]');
  const liveFilter = container.querySelector(':scope > [data-session-filter]');
  const liveApproval = container.querySelector(':scope > [data-approval-key]');
  nodes.forEach((child, i) => {
    const old = container.children[i];
    if (child.dataset.composer && liveComposer && liveComposer.dataset.composer === child.dataset.composer) {
      const sid = child.dataset.composer.split(':', 1)[0];
      patchComposer(liveComposer, data.sessions.find(item => item.id === sid));
      if (old !== liveComposer) container.insertBefore(liveComposer, old || null);
    } else if (child.dataset.sessionFilter && liveFilter) {
      patchFilterBar(liveFilter, data.sessions);
      if (old !== liveFilter) container.insertBefore(liveFilter, old || null);
    } else if (child.dataset.approvalKey && liveApproval && liveApproval.dataset.approvalKey === child.dataset.approvalKey) {
      const [tid, rid] = child.dataset.approvalKey.split(':');
      const team = data.teams.find(item => item.id === tid);
      patchApprovalBox(liveApproval, team?.requests.find(r => r.id === rid));
      if (old !== liveApproval) container.insertBefore(liveApproval, old || null);
    } else if (!old) {
      container.append(child);
    } else if (old.dataset.slot && old.dataset.slot === child.dataset.slot) {
      reconcileChildren(old, Array.from(child.children));
    } else if (old.dataset.fold && old.dataset.fold === child.dataset.fold) {
      patchFold(old, child);
    } else if (old.dataset.box && old.dataset.box === child.dataset.box) {
      patchBox(old, child);
    } else if (!old.isEqualNode(child)) {
      if (old === liveComposer || old === liveFilter || old === liveApproval) {
        container.insertBefore(child, old);
      } else {
        old.replaceWith(child);
      }
    }
  });
  while (container.children.length > nodes.length) container.lastChild.remove();
}
function render() {
  const pendingTotal = data ? data.teams.reduce((n, t) => n + t.requests.length, 0) : 0;
  for (const tab of tabs) {
    const panel = document.getElementById(tab);
    panel.classList.toggle('selected',tab===selected);
    const navBtn = navEl.querySelector('[data-key="'+tab+'"]');
    navBtn.setAttribute('aria-current',tab===selected?'page':'false');
    if (tab === 'team') navBtn.classList.toggle('has-pending', pendingTotal > 0);
    if (!data) continue;
    const key = details.get(tab);
    const nodes = key ? [button('back','back',icon('back',16),tab==='team'?'Teams':capital(tab)), ...drill[tab](key)] : renderers[tab]();
    const focus = panel.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    reconcileChildren(panel, nodes);
    if (focus) Array.from(panel.querySelectorAll('button')).find(b=>b.dataset.key===focus)?.focus({preventScroll:true});
  }
}
document.addEventListener('click', event => {
  const b = event.target.closest('button');
  if (!b || !b.dataset.key) return;
  const key = b.dataset.key;
  const tab = b.closest('section')?.id;
  if (tabs.includes(key)) {
    selected=key;
    details.delete(key);
  } else if (key==='back') details.delete(tab);
  else if (key.startsWith('period:')) period=key.slice(7);
  else if (key === 'filter:reset') {
    sessionFilter = 'all';
    sessionQuery = '';
  } else if (key.startsWith('filter:')) {
    sessionFilter = key.slice(7);
  } else details.set(tab,key);
  render();
  if (!key.startsWith('period:') && !key.startsWith('filter:')) {
    const target = document.getElementById(tabs.includes(key)?key:tab);
    target.setAttribute('tabindex','-1');
    target.focus({preventScroll:true});
    window.scrollTo(0,0);
  }
});

function setAlert(value) {
  if (value === lastAlert) return;
  lastAlert = value;
  alertLine.textContent = value;
}
function schedule() {
  clearTimeout(timer);
  if (!stopped && !document.hidden) timer = setTimeout(refresh, 3000);
}
const locked = 'Open the full private link printed by caseback remote.';
const blocked = 'Access blocked. Open the exact link printed by caseback remote.';
const validToken = !token || /^[\x21-\x7e]+$/.test(token);

async function refresh() {
  if (stopped) return;
  if (!validToken) {
    stopped = true;
    updatedLine.textContent = '';
    return setAlert(locked);
  }
  const myGen = ++gen;
  const controller = new AbortController();
  const timeout = setTimeout(()=>controller.abort(),15000);
  const opts = token
    ? {headers:{Authorization:'Bearer '+token}, credentials:'omit'}
    : {credentials:'same-origin'};
  try {
    const response = await fetch('/api/snapshot',{...opts, cache:'no-store', redirect:'error', signal:controller.signal});
    if (myGen !== gen) return;
    if (response.status===403) {
      gen++;
      stopped = true;
      for (const tab of tabs) document.getElementById(tab).replaceChildren();
      data=null;
      updatedLine.textContent = '';
      hideGate();
      return setAlert(blocked);
    }
    if (response.status===401) {
      gen++;
      stopped = true;
      for (const tab of tabs) document.getElementById(tab).replaceChildren();
      data=null;
      updatedLine.textContent = '';
      const info = await response.json().catch(() => ({}));
      if (info.pairing) {
        setAlert('');
        showPairForm();
      } else {
        setAlert(locked);
        showUnpaired();
      }
      return;
    }
    if (!response.ok) throw Error();
    const nextData = await response.json();
    if (myGen !== gen) return;
    data = nextData;
    hideGate();
    const modeEl = document.getElementById('mode');
    modeEl.textContent = data.demo ? 'Demo · Read only' : (data.control ? 'Interactive' : 'Read only');
    modeEl.classList.toggle('interactive', Boolean(data.control));
    updatedLine.textContent = 'Updated '+new Date(data.at*1000).toLocaleTimeString();
    setAlert(data.partial ? 'Some data is unavailable.' : '');
    render();
  } catch {
    if (myGen !== gen) return;
    if (data) {
      setAlert('Disconnected. Showing the last snapshot.');
    } else {
      updatedLine.textContent = '';
      setAlert('Cannot reach Caseback. Retrying…');
      showOffline();
    }
  } finally {
    clearTimeout(timeout);
  }
  if (myGen === gen) schedule();
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(timer);
  else if (!stopped) refresh();
});

const isIOS = /iPhone|iPad|iPod/i.test(navigator.userAgent || '');
const isStandalone = Boolean(navigator.standalone) ||
  Boolean(window.matchMedia && window.matchMedia('(display-mode: standalone)').matches);

render();
if (initialPairCode) {
  if (isIOS && !isStandalone) {
    // iOS Home Screen apps use an isolated cookie jar: don't burn the one-time code in Safari.
    updatedLine.textContent = '';
    showPairForm(
      '',
      initialPairCode,
      'On iPhone or iPad, tap Share → Add to Home Screen first, then open Caseback from your Home Screen and enter this code. Or tap Pair device to pair in Safari only.'
    );
  } else {
    updatedLine.textContent = 'Pairing device…';
    submitPair(initialPairCode, guessLabel(), null);
  }
} else {
  refresh();
}
