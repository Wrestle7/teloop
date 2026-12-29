import {
  $, action, active, api, badge, block, count, el, label, limitText, note, part, pathFor, short, tone, when,
} from './console-ui.js';
import {Options} from './options.js';
import {RunView, available} from './views.js';
import {Delivery} from './delivery.js';
import {Lessons} from './lessons.js';
import {Subscription} from './subscription.js';

const panel = $('task-panel');
const narrow = matchMedia('(max-width:980px)');
const view = new RunView();
const subscription = new Subscription(render,connection,failed);
const lessons = new Lessons(openRun);
const delivery = new Delivery(() => subscription.connect());
let transferred;
const options = new Options(async result => {
  transferred?.();
  transferred = null;
  showPanel();
  await openRun(result.run_id);
  await list();
}, cap => { $('open-lessons').hidden = !cap.memory.review_available; });
let signedIn = false, current = null, runs = [], filter = 'all', listVersion = 0;
let screen = 0, online = false, transaction = null, focusTitle = false;

function notice(message = '', kind = 'warn') {
  note($('task-notice'),message,'banner ' + kind);
}

function showPanel() {
  $('proposal').close();
  if (!panel.open) narrow.matches ? panel.showModal() : panel.show();
  $('tasks').setAttribute('aria-expanded','true');
}

function detail(show) {
  $('run-drawer').hidden = $('task-heading').hidden = show;
  $('run-space').hidden = $('toggle-list').hidden = !show;
}

panel.onclose = () => {
  if (panel.open) return;
  $('tasks').setAttribute('aria-expanded','false');
  $('archive').open = false;
  delivery.invalidate();
};
narrow.onchange = () => {
  if (panel.open) { panel.close(); showPanel(); }
};
$('toggle-list').onclick = () => {
  clearRun();
  detail(false);
  connection('已连接','good');
  $('run-search').focus();
  list();
};
document.addEventListener('click',event => {
  if (event.target.closest('[data-close]')) event.target.closest('dialog')?.close();
});

function connection(text, css) {
  $('connection').textContent = text;
  $('connection').className = 'connection ' + css;
  online = css === 'good';
  if ((!online && delivery.grant) || (css === 'warn' && delivery.pending)) delivery.invalidate('同步已中断，请重新预演。');
  enableControls();
}

function failed(message, permanent) {
  if (!signedIn) return;
  if (permanent) {
    clearRun();
    connection('无法读取','bad');
  }
  notice(message);
}

function clearRun() {
  screen++;
  current = transaction = null;
  $('confirm-dialog').close();
  subscription.clear();
  view.clear();
  delivery.clear();
  $('run-detail').hidden = true;
  $('archive').open = false;
  $('archive-body').replaceChildren();
  detail(false);
}

$('archive').ontoggle = async () => {
  const run = current;
  const body = $('archive-body');
  body.replaceChildren();
  if (!$('archive').open || run?.source !== 'v1') return;
  body.append(el('small','正在读取本机记录…'));
  const selected = screen;
  try {
    const response = await fetch('/api/v1/runs/' + part(run.run_id), {cache:'no-store',redirect:'error'});
    if (response.status === 401) window.dispatchEvent(new Event('session-expired'));
    if (!response.ok) throw new Error('无法读取本机记录');
    const data = await response.json();
    if (selected !== screen || !$('archive').open) return;
    body.replaceChildren(el('small',[data.repo_path,data.model].filter(Boolean).join(' · ')),
      el('strong','任务说明'),el('p',data.task),el('strong','回答'),
      el('p',data.final_answer || data.error || '没有保存回答。'));
  } catch (error) {
    if (selected === screen && $('archive').open) body.replaceChildren(el('span',error.message,'bad'));
  }
};

function nextStep(run) {
  const actions = {decide:'请审批', resolve:'请核对操作', resume:'可续跑', finalize:'可补交付'};
  const match = run.allowed_actions.find(key => Object.hasOwn(actions,key));
  return match ? actions[match] : '';
}

function listItem(run) {
  const check = run.verification?.public;
  const patch = {ready:'有补丁',no_changes:'无净改动',pending:'交付中',failed:'交付失败',conflict:'产物冲突'};
  const pending = nextStep(run);
  const archive = run.source === 'v1';
  const name = el('strong',archive ? '运行 · ' + run.run_id.slice(-6) : run.repo_alias,'clip');
  name.title = name.textContent;
  const outcome = block('row wrap summary');
  if (check && check !== 'not_run') outcome.append(el('span','公开验收 · ' + label(check),tone(check)));
  if (patch[run.artifact]) outcome.append(el('span',patch[run.artifact],tone(run.artifact)));
  if (run.accepted != null) outcome.append(el('span',run.accepted ? '已验收' : '未验收'));
  if (limitText(run)) outcome.append(el('span',limitText(run),'warn'));
  return [block('row between',name,badge(run.status)),
    block('row wrap between',el('small',when(run.updated_at)),el('small',archive
      ? count(run.budget.steps_used) + ' 步 · ' + count(run.budget.total_tokens) + ' Token'
      : short(run.root_run_id) + ' · 第 ' + run.generation + ' 次')),
    block('row between',outcome,pending ? el('strong',pending,'summary warn') : null)];
}

function drawList() {
  const waiting = runs.filter(run => run.allowed_actions.some(a => ['decide','resolve'].includes(a)));
  const total = runs.filter(active).length;
  $('attention').hidden = !waiting.length && !total;
  $('attention').textContent = waiting.length ? waiting.length + ' 待处理' : total + ' 进行中';
  $('attention').classList.toggle('pending',!!waiting.length);
  const query = $('run-search').value.toLowerCase().trim();
  const visible = runs.filter(run => {
    const title = [run.repo_alias,run.root_run_id,run.run_id].join(' ').toLowerCase();
    const include = {all:true,active:active(run),action:Boolean(nextStep(run)),patch:run.artifact === 'ready',
      failed:['failed','timeout','error'].includes(run.verification?.public)};
    return title.includes(query) && include[filter];
  });
  $('run-count').textContent = count(visible.length) + (runs.length === 100 ? ' / 最近 100' : '');
  const target = $('managed-runs');
  const existing = new Map(Array.from(target.children,item => [item.dataset.root,item]));
  const keep = new Set();
  for (const [index,run] of visible.entries()) {
    const button = existing.get(run.root_run_id) || action('');
    button.dataset.root = run.root_run_id;
    button.dataset.runId = run.run_id;
    button.setAttribute('aria-current',String(run.root_run_id === current?.root_run_id));
    const key = [run.generation,run.status,run.updated_at,run.artifact,run.verification?.public,
      run.accepted,nextStep(run),limitText(run)].join('/');
    if (button.dataset.key !== key) {
      button.dataset.key = key;
      button.replaceChildren(...listItem(run));
    }
    if (target.children[index] !== button) target.insertBefore(button,target.children[index] || null);
    keep.add(button);
  }
  for (const child of existing.values()) if (!keep.has(child)) child.remove();
  if (!visible.length) target.replaceChildren(el('p',runs.length ? '没有匹配的任务。' : '这里会保留后台进度和结果。关闭网页后，只要本机服务仍在运行，任务就能继续。'));
}

async function list() {
  const version = ++listVersion;
  try {
    const data = await api('/runs?limit=100');
    if (version !== listVersion || !signedIn) return;
    runs = data;
    drawList();
    const latest = runs.find(item => item.root_run_id === current?.root_run_id);
    if (latest && current && (latest.run_id !== current.latest_run_id ||
        (current.latest && !active(current) && (latest.state_version !== current.state_version || latest.last_seq > current.last_seq)))) {
      await subscription.connect();
    }
  } catch (error) {
    if (signedIn && version === listVersion) notice(error.message);
  }
}

$('run-search').oninput = drawList;
$('run-filters').onclick = event => {
  if (!event.target.dataset.filter) return;
  filter = event.target.dataset.filter;
  for (const b of $('run-filters').children) b.setAttribute('aria-pressed',String(b.dataset.filter === filter));
  drawList();
};
$('managed-runs').onclick = event => {
  const id = event.target.closest('[data-run-id]')?.dataset.runId;
  if (id) openRun(id);
};
$('refresh-list').onclick = list;
$('refresh-run').onclick = () => subscription.connect();
$('managed-attempt').onchange = event => openRun(event.target.value);
$('show-latest').onclick = () => openRun(current.latest_run_id);

async function openRun(id, focus = true) {
  if (!signedIn || !id) return;
  clearRun();
  notice();
  focusTitle = focus;
  detail(true);
  for (const section of $('run-detail').querySelectorAll('details')) section.open = false;
  $('run-space').scrollTop = 0;
  await subscription.connect(id);
}

function render(run) {
  if (!signedIn || subscription.id !== run.run_id) return;
  if (current && (run.state_version !== current.state_version || current.latest !== run.latest)) $('confirm-dialog').close();
  current = run;
  $('run-detail').hidden = false;
  const latest = run.attempts.at(-1);
  if (latest) {
    const index = runs.findIndex(item => item.root_run_id === latest.root_run_id);
    if (index < 0) runs.unshift(latest);
    else runs[index] = latest;
    drawList();
  }
  view.render(run);
  delivery.render(run);
  enableControls();
  if (focusTitle) {
    $('run-title').focus({preventScroll:true});
    focusTitle = false;
  }
}

function enableControls() {
  const blocked = !online || Boolean(transaction);
  for (const id of ['run-actions','blocker','artifact-controls','write-grant']) $(id).inert = blocked;
  $('accept-confirm').disabled = blocked;
  const timer = $('approval-countdown');
  if (timer && current?.approval) {
    const remaining = Math.max(0,Math.ceil(current.approval.expires_at - Date.now()/1000));
    timer.textContent = remaining ? '还剩 ' + remaining + ' 秒' : '已过期，等待服务确认';
    $('approve').disabled = $('deny-managed').disabled = blocked || !remaining;
  }
}

function confirm(title, detail) {
  const dialog = $('confirm-dialog');
  $('confirm-title').textContent = title;
  $('confirm-detail').textContent = detail;
  $('accept-confirm').textContent = title;
  $('accept-confirm').onclick = () => dialog.close('ok');
  return new Promise(resolve => {
    dialog.returnValue = '';
    dialog.onclose = () => resolve(dialog.returnValue === 'ok');
    dialog.showModal();
  });
}

async function execute(kind, decision) {
  const run = current, selected = screen;
  if (!run || !online || transaction || !available(run,kind)) return;
  const body = {state_version:run.state_version};
  let suffix = '/' + kind, key;
  if (kind === 'decide') {
    if (!run.approval || run.approval.expires_at <= Date.now()/1000) return subscription.connect();
    suffix = '/approvals/' + part(run.approval.approval_id) + '/decision';
    Object.assign(body,{generation:run.generation,allow:decision});
  }
  if (kind === 'resume') key = 'resume-' + run.run_id + '-' + run.state_version;
  if (kind === 'cancel' && !await confirm('确认取消','停止该任务并等待执行收尾。取消后不能续跑。')) return;
  if (kind === 'resolve') {
    if (!run.operation) return;
    const risk = {retry:'保留未知请求的费用，再次调用可能重复计费。授权后仍需主动续跑。',
      discard:'舍弃未决的隔离验收结果。续跑会重新验收并申请新的授权。',terminate:'终止后不能续跑。已发生的外部操作不会被撤销。'};
    if (!await confirm(label(decision),risk[decision])) return;
    suffix = '/operations/' + part(run.operation.id) + '/resolve';
    Object.assign(body,{generation:run.generation,action:decision});
  }
  if (!online || selected !== screen || transaction || current.state_version !== run.state_version || !available(current,kind)) return;
  transaction = kind;
  enableControls();
  notice();
  try {
    const updated = await api(pathFor(run) + suffix,{body,key});
    if (screen !== selected) return;
    if (updated.run_id !== run.run_id) await openRun(updated.run_id);
    else await subscription.connect();
    await list();
  } catch (error) {
    if (screen !== selected) return;
    notice(error.message + (error.status === 409 ? ' 请以最新状态为准。' : ' 请核对结果，不会自动重试。'));
    await subscription.connect();
  } finally {
    if (screen === selected) {
      transaction = null;
      enableControls();
    }
  }
}

$('run-detail').addEventListener('click',event => {
  const id = event.target.closest('button')?.id;
  if (['approve','deny-managed'].includes(id)) execute('decide',id === 'approve');
  if (['cancel-managed','finalize-managed','resume-managed'].includes(id)) execute(id.split('-')[0]);
  if (['retry-operation','discard-operation','terminate-operation'].includes(id)) execute('resolve',id.split('-')[0]);
  if (id === 'extract-lesson' && online) lessons.extract(current);
});

let loading;
export async function openTasks(prompt, onCreated) {
  if (prompt === undefined && panel.open) return panel.close();
  showPanel();
  if (!options.cap) {
    $('new-managed').disabled = $('open-capabilities').disabled = true;
    connection('正在连接','info');
    loading ??= api('/capabilities').finally(() => { loading = null; });
    try {
      const capability = await loading;
      if (!options.cap) options.configure(capability);
      $('new-managed').disabled = $('open-capabilities').disabled = false;
      connection('已连接','good');
      notice();
    } catch (error) {
      connection('连接失败','bad');
      notice(error.message);
      return;
    }
  }
  if (!panel.open) return;
  if (prompt !== undefined) {
    transferred = onCreated;
    $('managed-task').value = prompt;
    $('new-managed').click();
  }
  await list();
}

export function startTasks() {
  signedIn = true;
  $('tasks').onclick = () => openTasks();
  list();
}

async function loadBenchmarks() {
  try {
    const response = await fetch('/api/v1/benchmarks');
    if (!response.ok) throw new Error('无法加载基准题。');
    const entries = await response.json();
    const select = $('benchmark-list');
    select.replaceChildren(new Option('选择题目以填入任务说明',''));
    for (const [index,item] of entries.entries()) select.add(new Option(item.title,String(index)));
    select.onchange = () => {
      const selected = entries[select.value];
      if (!selected) return;
      $('managed-repo').value = selected.repo_path;
      $('managed-task').value = selected.prompt;
      options.update();
    };
    $('benchmarks').hidden = !entries.length;
  } catch (error) {
    notice(error.message);
  }
}
$('benchmarks').onclick = () => {
  $('benchmark-list').hidden = false;
  $('benchmark-list').focus();
};
$('new-dialog').addEventListener('close', () => { transferred = null; });
$('new-managed').addEventListener('click', () => {
  if (!$('benchmark-list').options.length) loadBenchmarks();
});

window.addEventListener('offline', () => {
  if (!signedIn) return;
  subscription.disconnect();
  connection('已断线','warn');
});
window.addEventListener('online', () => {
  if (signedIn) {
    if (subscription.id) subscription.connect();
    else connection('已连接','good');
    list();
  }
});
window.addEventListener('pagehide', () => {
  subscription.disconnect();
  delivery.invalidate();
});
window.addEventListener('pageshow',event => {
  if (event.persisted) location.reload();
});
setInterval(() => {
  if (!signedIn) return;
  if (current?.approval) enableControls();
  delivery.tick();
},1000);
setInterval(() => {
  if (signedIn && navigator.onLine && !document.hidden) list();
},15000);

