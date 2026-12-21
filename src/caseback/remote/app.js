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

// Keep the capability in this document only. The fragment never goes to HTTP.
const token = location.hash.slice(1);
history.replaceState(null, '', '/');
const updatedLine = document.querySelector('#updated');
const alertLine = document.querySelector('#alert');
const tabs = ['sessions', 'team', 'usage'];
let selected = 'sessions', period = '5h', data, stopped = false, timer = 0, lastAlert = '';
const details = new Map();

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
function sessions() {
  const rows = data.sessions;
  const nodes = [title('Sessions'),text(count(rows.length,'session') + ' across ' +
    count(new Set(rows.map(s=>s.agent)).size, 'provider'))];
  if (!rows.length) nodes.push(note('No live sessions detected.'));
  for (const [label, key, cls] of [['Needs you','waiting','hi'],['Running','busy','signal'],['Other sessions','other','']]) {
    const group = rows.filter(s => (['waiting','busy'].includes(s.state) ? s.state : 'other') === key);
    if (!group.length) continue;
    const h = heading(label, group.length);
    if (key === 'waiting') h.classList.add('attention');
    nodes.push(h, box('sessions:'+key, ...group.map(s => {
      const meta = span('', s.name+' · ',span(cls,state(s)));
      const info = s.state === 'busy' && s.activity.some(Boolean) ? trace(s.activity) :
        span('small',s.since ? age(data.at-s.since, true) : '—');
      return button(s.id, 'row', avatar(s.agent), copy(sessionName(s),meta),info,icon('next',16));
    })));
  }
  return nodes;
}
function sessionDetail(id) {
  const s = data.sessions.find(item => item.id === id);
  if (!s) return [note('This session is no longer visible.')];
  const rows = [['Provider',s.name],['State',state(s)],['Time in state',s.since ? age(data.at-s.since) : 'Unknown']];
  const nodes = [title(sessionName(s)),heading('Session status'),facts(rows)];
  if (s.state === 'waiting') {
    nodes.push(note(s.reason === 'permission' && colour(s.agent) === 'codex'
      ? 'Possible permission request inferred from a shell call. Check the original session before acting.'
      : 'Open the original session to respond. Remote is read only.'));
  }
  if (s.team) nodes.push(button('team','back','View teams',icon('next')));
  return nodes;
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
    for (const req of t.requests) {
      nodes.push(div('row request hi',icon('shield'),copy('Delegation pending',
        req.provider+' · '+req.role+' · '+(req.read_only ? 'Read only' : 'Write access'))));
    }
    if (t.requests.length) nodes.push(text('Review and decide in the terminal dashboard.'));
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
function taskRow(t, task) {
  const glyph = {done:'check',running:'running',blocked:'lock',failed:'wait'}[task.state] || 'idle';
  const style = {done:'ok',running:'signal',failed:'hi'}[task.state] || 'chev';
  return button(t.id+':'+task.id,'row',span(style,icon(glyph,18)),
    copy('#'+task.id+' · '+task.role,capital(task.state)),icon('next',16));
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
const drill = {sessions:sessionDetail,team:taskDetail,usage:providerDetail};
const nav = document.querySelector('nav');
for (const tab of tabs) nav.append(button(tab,'tab',icon(tab,22),tab==='team'?'Teams':capital(tab)));

function patchBox(oldBox, newBox) {
  // Update rows in place by data-key so screen-reader cursors stay anchored across polls.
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

function render() {
  for (const tab of tabs) {
    const panel = document.getElementById(tab);
    panel.classList.toggle('selected',tab===selected);
    nav.querySelector('[data-key="'+tab+'"]').setAttribute('aria-current',tab===selected?'page':'false');
    if (!data) continue;
    const key = details.get(tab);
    const nodes = key ? [button('back','back',icon('back',16),tab==='team'?'Teams':capital(tab)), ...drill[tab](key)] : renderers[tab]();
    const focus = panel.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    nodes.forEach((child,i)=>{
      const old = panel.children[i];
      if (!old) panel.append(child);
      else if (old.dataset.box && old.dataset.box === child.dataset.box) patchBox(old, child);
      else if (!old.isEqualNode(child)) old.replaceWith(child);
    });
    while(panel.children.length>nodes.length) panel.lastChild.remove();
    if (focus) Array.from(panel.querySelectorAll('button')).find(b=>b.dataset.key===focus)?.focus({preventScroll:true});
  }
}
document.addEventListener('click', event => {
  const b = event.target.closest('button');
  if (!b) return;
  const key = b.dataset.key;
  const tab = b.closest('section')?.id;
  if (tabs.includes(key)) {
    selected=key;
    details.delete(key);
  } else if (key==='back') details.delete(tab);
  else if (key.startsWith('period:')) period=key.slice(7);
  else details.set(tab,key);
  render();
  if (!key.startsWith('period:')) {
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
const validToken = /^[\x21-\x7e]+$/.test(token);

async function refresh() {
  if (stopped) return;
  if (!validToken) {
    stopped = true;
    updatedLine.textContent = '';
    return setAlert(locked);
  }
  const controller = new AbortController();
  const timeout = setTimeout(()=>controller.abort(),15000);
  try {
    const response = await fetch('/api/snapshot',{headers:{Authorization:'Bearer '+token},
      credentials:'omit',cache:'no-store',redirect:'error',signal:controller.signal});
    if (response.status===401 || response.status===403) {
      stopped = true;
      for (const tab of tabs) document.getElementById(tab).replaceChildren();
      data=null;
      updatedLine.textContent = '';
      return setAlert(response.status===403 ? blocked : locked);
    }
    if (!response.ok) throw Error();
    data = await response.json();
    document.getElementById('mode').textContent = data.demo ? 'Demo · Read only' : 'Read only';
    updatedLine.textContent = 'Updated '+new Date(data.at*1000).toLocaleTimeString();
    setAlert(data.partial ? 'Some data is unavailable.' : '');
    render();
  } catch {
    setAlert(data?'Disconnected. Showing the last snapshot.':'Cannot reach Caseback. Retrying…');
  } finally {
    clearTimeout(timeout);
  }
  schedule();
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(timer);
  else if (!stopped) refresh();
});
render();
refresh();
