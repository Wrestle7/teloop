import {api} from './console-ui.js';
import {startTasks, openTasks} from './tasks.js';
const $ = selector => document.querySelector(selector);
const id = () => crypto.randomUUID().replaceAll('-', '');
const base = '/api/conversations';
const box = $('#composer textarea'), feed = $('#feed');
let cid, items = [], watching, busyKey, attachment = '', serial = 0;
let configured = false, workspace = '', currentDraft, reviewing = false;
const drafts = new Map();

function notice(text) { $('#notice').textContent = text; }
function error(e) { if (e.name !== 'AbortError') notice(e.message); }

async function request(path, options = {}) {
  const res = await fetch(path, {...options, redirect:'error'});
  if (!res.ok) {
    if (res.status === 401 && cid) window.dispatchEvent(new Event('session-expired'));
    const info = await res.json().catch(() => ({}));
    const err = new Error(typeof info.detail === 'string' ? info.detail : '请求失败，请检查消息长度和本机服务。');
    err.status = res.status;
    throw err;
  }
  return res;
}

function busy(key) {
  busyKey = key;
  $('#stop').hidden = !key;
  $('#send').hidden = !!key;
  $('#mode').disabled = !!key;
  $('#revoke').disabled = !!key;
  $('#summary').hidden = !!key || !currentDraft;
  if (key) $('#proposal').close();
  else approval(null);
  $('#hint').textContent = key ? '正在回复，可继续输入草稿' : '';
  updateSend();
}

function post(path, body) {
  return request(base + '/' + cid + '/' + path, {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
  });
}

function approval(value) {
  $('#approval').hidden = !value;
  if (busyKey) $('#hint').textContent = value ? '等待你的确认 · 未同意前不会执行' : '正在回复，可继续输入草稿';
  if (!value) return;
  $('#proposal').close();
  $('#task-panel').close();
  context(false);
  $('#ask').textContent = value.kind === 'project' ? '目录访问授权' : '确认执行测试';
  $('#allow').textContent = value.kind === 'project' ? '允许本次会话访问' : '运行这次测试';
  $('#detail').textContent = value.detail;
  const version = serial;
  for (const button of [$('#allow'), $('#deny')]) {
    button.disabled = false;
    button.onclick = async () => {
      if (version !== serial) return;
      $('#allow').disabled = $('#deny').disabled = true;
      try {
        await post('decision', {nonce:value.nonce, allow:button.id === 'allow'});
      } catch (e) {
        if (version === serial) {
          $('#allow').disabled = $('#deny').disabled = false;
          error(e);
        }
      }
    };
  }
  $('#bottom').scrollTop = 0;
}

async function updateDraft() {
  const version = serial;
  const data = await (await request(base + '/' + cid + '/draft')).json();
  if (version !== serial) return;
  access(data.granted);
  currentDraft = data.draft;
  $('#proposal').close();
  $('#summary').hidden = !!busyKey || !currentDraft;
  $('#diff').replaceChildren();
  if (!currentDraft) return;
  const {paths, test} = currentDraft;
  $('#draftTitle').textContent = '待写回 · ' + (paths.length === 1 ? paths[0] : paths.length + ' 个文件');
  $('#testState').textContent = test || '未测试';
  $('#testState').classList.toggle('passed', !!test?.endsWith(' · 退出码 0'));
  $('#reviewState').textContent = test || '此版本未测试';
  $('#reviewState').classList.toggle('passed', !!test?.endsWith(' · 退出码 0'));
  $('#reviewTitle').textContent = '审阅修改 · ' + paths.length + ' 个文件';
  $('#destination').textContent = '写回到 ' + workspace;
  $('#apply').disabled = true;
}

const narrowReview = matchMedia('(max-width:980px)');
function showReview() {
  $('#task-panel').close();
  const panel = $('#proposal');
  if (narrowReview.matches) panel.showModal();
  else panel.show();
}
narrowReview.addEventListener('change', () => {
  if (!$('#proposal').open) return;
  $('#proposal').close();
  showReview();
});

$('#summary').onclick = () => {
  if (!currentDraft || busyKey) return;
  context(false);
  if ($('#diff').childNodes.length) return showReview();
  const fragment = document.createDocumentFragment();
  for (const line of currentDraft.diff.split('\n')) {
    const span = document.createElement('span');
    if (line.startsWith('+++ ') || line.startsWith('--- ')) span.className = 'diff-file';
    else if (line.startsWith('@@ ')) span.className = 'hunk';
    else if (line.startsWith('+')) span.className = 'addition';
    else if (line.startsWith('-')) span.className = 'deletion';
    span.textContent = line || ' ';
    fragment.append(span);
  }
  $('#diff').append(fragment);
  $('#apply').disabled = false;
  showReview();
};
$('#closeReview').onclick = () => $('#proposal').close();
$('#proposal').onclose = () => { if (!busyKey && !$('dialog[open]')) box.focus(); };

async function review(apply) {
  if (!currentDraft || busyKey || reviewing) return;
  if (!apply && !confirm('放弃这份草稿？原文件将保持不变。')) return;
  const version = serial;
  reviewing = true;
  $('#discard').disabled = $('#apply').disabled = true;
  try {
    const result = await (await post('draft', {apply, version:currentDraft.version})).json();
    if (version === serial) {
      await select(cid);
      if (serial === version + 1) notice(result.label);
    }
  } catch (e) {
    if (version === serial) { $('#proposal').close(); error(e); }
  } finally {
    reviewing = false;
    updateSend();
    $('#discard').disabled = false;
    $('#apply').disabled = !$('#diff').childNodes.length;
  }
}
$('#apply').onclick = () => review(true);
$('#discard').onclick = () => review(false);
function access(granted) {
  $('#revoke').hidden = !granted;
  $('#context').classList.toggle('active', granted);
  $('#permission').textContent = granted ? '已允许本次对话访问。运行测试和写回仍需确认。' : '尚未授权。首次访问这个目录时会询问你。';
}

function context(open) {
  $('#info').hidden = !open;
  $('#context').setAttribute('aria-expanded', String(open));
  if (!open) $('#info details').open = false;
}
$('#context').onclick = () => context($('#info').hidden);
document.addEventListener('pointerdown', e => {
  if (!e.target.closest('#info,#context')) context(false);
});
document.addEventListener('keydown', e => {
  if (e.isComposing || $('dialog:modal')) return;
  if (e.key === 'Escape') {
    if (!$('#info').hidden) { context(false); $('#context').focus(); }
    else if ($('#task-panel').open) $('#task-panel').close();
    else $('#proposal').close();
    return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    $('#menu').click();
  }
});
$('#revoke').onclick = async () => {
  const version = serial;
  try {
    await post('revoke', {});
    if (version === serial) { notice('已收回目录授权。'); await updateDraft(); }
  } catch (e) { error(e); }
};

function sidebar() {
  const nav = $('nav');
  nav.replaceChildren();
  const q = $('#search').value.trim().toLowerCase();
  let group;
  const today = new Date();
  const yesterday = new Date();
  yesterday.setDate(yesterday.getDate() - 1);
  for (const row of items.filter(r => r.title.toLowerCase().includes(q))) {
    const date = new Date(row.updated / 1e6);
    const day = date.toDateString();
    const label = day === today.toDateString() ? '今天' : day === yesterday.toDateString() ? '昨天' : '更早';
    if (group !== label) {
      const name = document.createElement('small');
      name.textContent = group = label;
      nav.append(name);
    }
    const button = document.createElement('button');
    const title = document.createElement('span'), time = document.createElement('time');
    title.textContent = row.title;
    time.textContent = label === '今天' ? date.toLocaleTimeString('zh-CN', {hour:'2-digit', minute:'2-digit'}) :
      (date.getMonth()+1) + '/' + date.getDate();
    button.append(title, time);
    button.title = row.title;
    button.classList.toggle('chosen', cid === row.id);
    button.onclick = () => select(row.id).catch(error);
    nav.append(button);
  }
  $('#title').textContent = items.find(r => r.id === cid)?.title || '新对话';
  $('#resume').hidden = !items.length;
  $('#resume b').textContent = items[0]?.title || '';
  $('#resume').title = items[0]?.title || '';
}

async function refresh() {
  const data = await (await request(base)).json();
  items = data.items;
  $('#model').textContent = data.model;
  workspace = data.workspace;
  $('#workspace').title = $('#directory').textContent = workspace;
  $('#folder').textContent = workspace.split(/[\\/]/).filter(Boolean).pop() || '本机';
  $('#workspace').textContent = $('#folder').textContent;
  configured = data.configured;
  sidebar();
}

function empty(value) {
  $('#intro').hidden = !value;
  box.placeholder = value ? '说说你的想法，或交给我一件事…' : '继续聊，或告诉我下一步要做什么…';
  document.body.classList.toggle('empty', value);
  updateSend();
}

function updateSend() {
  $('#send').disabled = !box.value.trim() || box.readOnly || !configured || reviewing;
  $('#starters').hidden = !!(box.value || attachment);
  $('#starters button:last-child').hidden = $('#mode').value === 'chat';
}
box.oninput = updateSend;
$('#starters').onclick = e => {
  const button = e.target.closest('button');
  if (!button) return;
  box.value = button.dataset.prompt;
  updateSend();
  box.focus();
  box.setSelectionRange(box.value.length, box.value.length);
};
$('#resume').onclick = () => { if (items.length) select(items[0].id).catch(error); };

function avatar() {
  const mark = $('.brand svg').cloneNode(true);
  mark.classList.add('avatar');
  return mark;
}

function bubble(role, text) {
  empty(false);
  const node = document.createElement('article');
  node.className = role;
  node.textContent = text;
  if (role === 'assistant') node.prepend(avatar());
  $('#messages').append(node);
  return node;
}

function openSteps(node) {
  return {
    expanded: !!node.querySelector('.steps[open]'),
    output: [...node.querySelectorAll('.step details')].map(item => item.open)
  };
}

function steps(node, events, previous) {
  if (!events?.length) return;
  const details = document.createElement('details'), summary = document.createElement('summary');
  details.className = 'steps';
  details.open = previous.expanded;
  let log = 0;
  details.classList.toggle('failed', events.some(item => !item.ok));
  const latest = events.at(-1);
  const result = events.findLast(event => !event.ok) || latest;
  summary.textContent = result.label + (events.length > 1 ? ' · ' + events.length + ' 项操作' : '');
  details.append(summary);
  for (const event of events) {
    const p = document.createElement('div');
    p.className = 'step';
    p.classList.toggle('failed', !event.ok);
    p.textContent = event.label;
    details.append(p);
    if (event.output) {
      const pre = document.createElement('pre');
      pre.textContent = event.output;
      const output = document.createElement('details'), label = document.createElement('summary');
      output.open = !!previous.output[log++];
      label.textContent = '查看输出';
      output.append(label, pre);
      p.append(output);
    }
  }
  node.append(details);
}

function formatted(row) {
  const body = document.createElement('div');
  body.className = 'reply';
  if (!row.formatted) {
    body.textContent = row.answer;
    return body;
  }
  // Markdown 由本地解析器生成。仅将允许的排版元素和普通网页链接放到当前页面。
  const template = document.createElement('template');
  template.innerHTML = row.formatted;
  const tags = new Set('P BR H1 H2 H3 H4 H5 H6 STRONG EM PRE CODE BLOCKQUOTE UL OL LI HR TABLE THEAD TR TH TD TBODY A'.split(' '));
  for (const element of template.content.querySelectorAll('*')) {
    if (!tags.has(element.tagName)) {
      element.replaceWith(document.createTextNode(element.textContent));
      continue;
    }
    const href = element.getAttribute('href');
    for (const attr of element.getAttributeNames()) element.removeAttribute(attr);
    if (element.tagName === 'A' && /^https?:\/\//i.test(href)) {
      element.href = href;
      element.target = '_blank';
      element.rel = 'noopener noreferrer';
    }
  }
  body.append(template.content);
  for (const table of body.querySelectorAll('table')) {
    const headers = [...table.querySelectorAll('th')].map(th => th.textContent.trim());
    if (!headers.length || headers.some(title => !title || title.length > 10)) continue;
    table.classList.add('stackable');
    for (const td of table.querySelectorAll('td')) td.dataset.label = headers[td.cellIndex];
  }
  return body;
}

function answer(node, row) {
  const previous = openSteps(node);
  node.replaceChildren(avatar());
  node.append(formatted(row));
  steps(node, row.events, previous);
  if (row.reason) {
    const note = document.createElement('small');
    note.textContent = row.reason;
    node.append(note);
  }
}

let following = true;
function bottom() { feed.scrollTop = feed.scrollHeight; checkScroll(); }
function checkScroll() {
  following = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 100;
  $('#jump').hidden = following;
}
feed.addEventListener('scroll', checkScroll);
new ResizeObserver(() => { if (following) bottom(); else checkScroll(); }).observe(feed);
$('#jump').onclick = () => { bottom(); box.focus(); };

async function watch(version, key, node) {
  busy(key);
  watching = new AbortController();
  let pending = '', text = '';
  const actions = [];
  try {
    const res = await request(base + '/' + cid + '/events?key=' + key, {signal: watching.signal});
    const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
    while (version === serial) {
      const {value, done} = await reader.read();
      if (version !== serial) return;
      if (done) throw new Error('连接已中断，重新打开这段对话可查看进度。');
      pending += value;
      const lines = pending.split('\n');
      pending = lines.pop();
      for (const line of lines) {
        const event = JSON.parse(line);
        const follow = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 100;
        if ('end' in event) {
          if (!event.end) throw new Error('未取得消息，请检查历史记录。');
          answer(node, event.end);
          if (follow) bottom();
          await updateDraft();
          return;
        }
        if ('approval' in event) {
          approval(event.approval);
          if (node.lastChild.nodeType === Node.TEXT_NODE && !text)
            node.lastChild.textContent = event.approval ? '等待确认…' : '正在处理…';
          continue;
        }
        if (event.action) {
          actions.push(event.action);
          const previous = openSteps(node);
          node.replaceChildren(avatar());
          steps(node, actions, previous);
          node.append(document.createTextNode('正在处理…'));
          text = '';
        } else if (event.delta) {
          text += event.delta;
          node.lastChild.textContent = text;
        }
        if (follow) bottom();
      }
    }
  } finally {
    if (version === serial) {
      const follow = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 100;
      busy(null);
      if (follow) bottom();
    }
  }
}

function setFile(content) {
  attachment = content;
  $('#file').hidden = !content;
  $('#file').textContent = content ? content.trim().split('\n')[0] + '　×' : '';
  updateSend();
}

async function select(next) {
  const version = ++serial;
  watching?.abort();
  if (cid) drafts.set(document.body.classList.contains('empty') ? 'new' : cid, [box.value, attachment]);
  cid = next || id();
  sessionStorage.setItem('conversation', cid);
  $('#drawer').close();
  context(false);
  access(false);
  $('#proposal').close();
  $('#jump').hidden = true;
  currentDraft = null;
  approval(null);
  const [draft, file] = drafts.get(next || 'new') || ['', ''];
  box.value = draft;
  setFile(file);
  $('#messages').replaceChildren();
  empty(!next);
  box.readOnly = false;
  sidebar();
  busy(null);
  notice(configured ? '' : '尚未配置模型密钥，请检查 .env 后重启。');
  box.focus();
  if (!next) return;
  box.readOnly = true;
  let rows;
  try {
    [rows] = await Promise.all([request(base + '/' + cid).then(r => r.json()), updateDraft()]);
  } finally {
    if (version === serial) { box.readOnly = false; updateSend(); }
  }
  if (version !== serial) return;
  empty(!rows.length);
  for (const row of rows) {
    bubble('user', row.question);
    const node = bubble('assistant', '正在回复…');
    if (row.status === 'running') watch(version, row.key, node).catch(error);
    else answer(node, row);
  }
  bottom();
}

$('#composer').onsubmit = async e => {
  e.preventDefault();
  const input = box.value.trim(), text = input + attachment;
  if (!cid || busyKey || reviewing || !input || box.readOnly) return;
  if (text.length > 24000) return notice('消息和附件合计最多 24000 字符。');
  const version = serial, key = id();
  const oldFile = attachment;
  if (document.body.classList.contains('empty')) drafts.delete('new');
  notice('');
  busy(key);
  box.value = '';
  setFile('');
  box.focus();
  const user = bubble('user', text), node = bubble('assistant', '正在回复…');
  bottom();
  let sent = false;
  try {
    await post('messages', {text, key, mode:$('#mode').value});
    sent = true;
    await refresh();
    if (version === serial) await watch(version, key, node);
  } catch (err) {
    if (version !== serial) return;
    if (!sent) {
      user.remove();
      node.remove();
      empty(!$('#messages').childElementCount);
      if (!box.value) box.value = input;
      if (!attachment) setFile(oldFile);
    }
    busy(null);
    error(err);
  }
};

box.onkeydown = e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    if (!busyKey) $('#composer').requestSubmit();
  }
};
$('#new').onclick = () => {
  box.readOnly = false;
  $('#search').value = '';
  select(null).catch(error);
};
$('#menu').onclick = () => {
  context(false);
  $('#search').value = '';
  sidebar();
  $('#drawer').showModal();
  $('#search').focus();
  refresh().catch(error);
};
$('#close').onclick = () => $('#drawer').close();
$('#drawer').onclick = e => { if (e.clientX > $('#drawer').getBoundingClientRect().right) $('#drawer').close(); };
$('#search').oninput = sidebar;
$('#stop').onclick = async () => {
  try {
    const res = await request(base + '/' + cid + '/stop?key=' + busyKey, {method:'POST'});
    if (!(await res.json()).stopping) notice('此回复已结束，或由另一终端执行，请在原终端停止。');
  } catch (err) { error(err); }
};
$('#attach').onclick = () => $('#picker').click();
$('#file').onclick = () => { setFile(''); notice(''); };
$('#picker').onchange = async e => {
  const file = e.target.files[0], version = serial;
  e.target.value = '';
  if (!file) return;
  if (file.size > 24000 || /^\.|[.](pem|key|pfx)$/i.test(file.name)) return notice('请使用小于 24 KB 的普通文本文件。');
  try {
    const content = new TextDecoder('utf-8', {fatal:true}).decode(await file.arrayBuffer());
    if (version !== serial) return;
    if (content.includes('\0')) throw new Error();
    setFile('\n\n附件 ' + file.name + '\n' + content);
    notice('发送时将附上完整文件内容。');
    box.focus();
  } catch { notice('请选择 UTF-8 文本文件。'); }
};
$('#mode').onchange = () => {
  if ($('#mode').value === 'background') {
    $('#mode').value = sessionStorage.getItem('mode') || 'auto';
    if (attachment) return notice('后台运行只接收任务说明和项目内容，请先移除附件。');
    if (box.value.length > 4000) return notice('后台任务说明最多 4000 字。');
    context(false);
    const initial = box.value, version = serial;
    openTasks(initial, () => {
      if (serial === version && box.value === initial) {
        box.value = '';
        updateSend();
      }
    });
    return;
  }
  sessionStorage.setItem('mode', $('#mode').value);
  updateSend();
  $('#hint').textContent = {auto:'首次访问目录时会询问，修改先保存到草稿。', read:'可读取和搜索，不能编辑或执行测试。', chat:'只发送对话和附件，不调用工具。'}[$('#mode').value];
  box.focus();
};

const pairing = $('#pairing');
pairing.oncancel = e => e.preventDefault();
$('#pair-command').textContent = 'teloop managed --url ' + location.origin + ' pair';
function showPair(message) {
  $('#pair-error').hidden = !message;
  $('#pair-error').textContent = message;
  if (!pairing.open) pairing.showModal();
  $('#pair-code').focus();
}
window.addEventListener('session-expired', () => {
  sessionStorage.setItem('expired','1');
  location.reload();
});
$('#logout').onclick = async () => {
  try {
    await api('/session',{method:'DELETE'});
    sessionStorage.removeItem('conversation');
    location.replace('/');
  } catch (err) { error(err); }
};
$('#pair-form').onsubmit = async e => {
  e.preventDefault();
  const code = $('#pair-code').value.trim();
  $('#pair-code').value = '';
  $('#pair-submit').disabled = true;
  try {
    await api('/session',{body:{code}});
    await enter();
  } catch (err) { showPair(err.message); }
  finally { $('#pair-submit').disabled = false; }
};
async function enter() {
  $('#mode').value = sessionStorage.getItem('mode') || 'auto';
  await refresh();
  pairing.close();
  $('main').inert = false;
  startTasks();
  const last = sessionStorage.getItem('conversation');
  await select(items.some(r => r.id === last) ? last : null);
  box.focus();
}
async function init() {
  const code = location.hash.slice(1);
  history.replaceState(null, '', '/');
  const expired = sessionStorage.getItem('expired');
  sessionStorage.removeItem('expired');
  try {
    if (code) await api('/session',{body:{code}});
    await enter();
  } catch (err) {
    if (code && err.status === 401) {
      try { await enter(); return; }
      catch (retry) { if (retry.status !== 401) throw retry; }
    }
    showPair(expired ? '登录已失效，请重新连接。' : (!code && err.status === 401 ? '' : err.message));
  }
}
init().catch(err => showPair(err.message));
