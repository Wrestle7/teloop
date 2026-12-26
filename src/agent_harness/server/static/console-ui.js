// 服务只投影结构化字段。浏览器也仅把外部值写为文本，不解析用户或工具提供的标记。
export const $ = id => document.getElementById(id);
export const part = value => encodeURIComponent(value);
export const pathFor = run => '/runs/' + part(run.run_id);
export const active = run => ['running', 'waiting_approval', 'cancelling', 'finalizing'].includes(run.status);
export const short = value => String(value || '').slice(0, 12);
export const count = n => Number.isFinite(n) ? n.toLocaleString('zh-CN') : '未记录';
export const money = n => Number.isFinite(n) ? '$' + n.toLocaleString('en-US', {
  minimumFractionDigits: 2, maximumFractionDigits: 8,
}) : '未记录';
const clock = new Intl.DateTimeFormat('zh-CN', {timeStyle: 'medium', hour12: false});
const calendar = new Intl.DateTimeFormat('zh-CN', {dateStyle: 'short', timeStyle: 'medium', hour12: false});
export function when(value, compact = false) {
  const date = new Date(typeof value === 'number' ? value * 1000 : value);
  return Number.isFinite(date.getTime()) ? (compact ? clock : calendar).format(date) : '时间未知';
}

export function el(tag, text, css) {
  const node = document.createElement(tag);
  if (css) node.className = css;
  if (text != null) node.textContent = String(text);
  return node;
}

export function block(css, ...items) {
  const node = el('div', null, css);
  node.append(...items.filter(item => item != null));
  return node;
}

export function note(node, text, css = 'secondary') {
  node.hidden = !text;
  node.textContent = text || '';
  node.className = css;
}

export function action(text, id, css = '') {
  const button = el('button', text, css);
  button.type = 'button';
  if (id) button.id = id;
  return button;
}

export function facts(rows) {
  const dl = el('dl', null, 'properties');
  for (const [key, value] of rows) {
    if (value == null || value === '') continue;
    const dd = el('dd');
    dd.append(value instanceof Node ? value : String(value));
    dl.append(el('dt', key), dd);
  }
  return dl;
}

export function table(labels, rows) {
  const grid = el('table');
  const header = grid.createTHead().insertRow();
  for (const label of labels) {
    const th = el('th', label);
    th.scope = 'col';
    header.append(th);
  }
  const body = grid.createTBody();
  for (const entries of rows) {
    const row = body.insertRow();
    for (const value of entries) row.insertCell().textContent = value;
  }
  const wrapper = block('table-wrap', grid);
  wrapper.tabIndex = 0;
  return wrapper;
}

export function choices(select, items, current) {
  const options = items.map(([value, text, disabled]) => {
    const option = new Option(text, value);
    option.disabled = Boolean(disabled);
    return option;
  });
  select.replaceChildren(...options);
  const chosen = options.find(o => !o.disabled && o.value === current) || options.find(o => !o.disabled);
  select.selectedIndex = chosen ? chosen.index : -1;
}

export const tools = {
  self_test: '自测', submission: '交卷终验', proactive: '主动公开检查', limit: '到限补验',
  requirement_coverage: '必验需求检查', review: '独立复核补验', command: '受控命令',
};
export const stages = {
  main: '主循环', explorer: '单助手', explore_a: '实现调查', explore_b: '行为调查',
  join: '合并调查', review: '独立复核',
};
const limits = {
  request_limit: '剩余物理请求次数不足', cost_limit: '剩余费用不足以预留下一次请求',
  main_reserve: '需为主循环保留预算', input_too_large: '单次请求输入超过上限',
  unknown_price: '缺少费率，无法估算费用', unknown_input_bound: '缺少单次请求输入上界',
  node_step_limit: '节点逻辑步数达到上限', step_limit: '剩余逻辑步数不足',
};
const labels = {
  ...limits,
  running: '运行中', waiting_approval: '等待审批', cancelling: '正在取消', finalizing: '正在交付',
  cancelled: '已取消', needs_reconciliation: '待核对', interrupted: '已中断', finished: '已结束',
  completed: '已完成', error: '执行异常', failed: '失败', skipped: '已跳过', degraded: '部分可用',
  explorer_finished: '调查结束', pending: '待处理', consumed: '已消费', expired: '已过期',
  invalidated: '已失效', approved: '已批准', started: '已执行', denied: '已拒绝', timeout: '超时',
  passed: '通过', verified: '已核实', unverified: '未核实', observed_only: '仅观察',
  not_run: '未执行', not_applicable: '不适用', missing: '缺失', unknown: '未知',
  no_changes: '没有净改动', ready: '补丁可下载', conflict: '存在冲突',
  max_steps: '已达逻辑步数上限', max_cost: '预算限制（具体类别未记录）', verifier_failed: '验收未通过',
  validation_exhausted: '校验重试耗尽', loop_detected: '循环保护停止', cancelled_by_user: '用户取消',
  written: '已写回', after: '工作树已与补丁一致', mixed: '文件状态不一致', drift: '目标已变化',
  needs_review: '请先核对工作树', before: '可以写回', added: '新增', deleted: '删除', modified: '修改',
  eval: '评测', dev: '开发', docker: 'Docker', local: '本机副本',
  local_zero: '本机零费率', priced: '可估算', off: '关闭', fixed: '固定', adaptive: '自适应',
  model_unavailable: '模型未配置', sandbox_unavailable: '执行环境不可用', no_edit: '尚无成功编辑',
  no_eligible_round: '没有可复核的轮次', no_net_changes: '无净修改', no_successful_test: '缺少同版成功自测',
  permission_denied: '未获授权', no_readonly_tools: '无受控只读工具', no_workspace: '缺少工作副本',
  incomplete_diff: '差异不完整', no_review_material: '缺少可复核材料', public_failed: '公开检查未通过',
  requirement_failed: '必验检查未通过', stale_evidence: '证据已过期', no_findings: '未提出问题',
  partial: '部分证据可用', no_valid_citation: '无有效引用', tool_timeout: '工具超时',
  request_unknown: '请求是否计费尚不确定', execution_unconfirmed: '执行结果未知',
  transient_error: '暂时不可用', retry: '授权重试', terminate: '终止任务', discard: '舍弃未决验收',
  reserved: '已预留', sent: '已发出', released: '已释放', settled: '已结算',
  active: '生效中', rejected: '已驳回', deprecated: '已停用',
  not_registered: '未登记', invalid_model: '模型名称无效', missing_key: '未配置模型凭据',
  not_probed: '尚未探测', no_authorized_tools: '无获准工具', command_missing: '找不到启动命令',
  probe_failed: '探测失败', probe_timeout: '探测超时', default: '默认配置', profile: '模型配置',
  environment: '环境变量', env_file: '环境文件', cli: '命令行', request: '本次请求',
  annotate: '标注冲突', suppress: '屏蔽冲突',
  model: '模型请求', test: '隔离验收', external: '外部操作', assertion: '断言失败',
  pytest_failed: '公开断言失败', public: '公开检查', configured: '显式设置',
  official_peak: '官方峰值单价', legacy_default: '旧版预设单价', estimated: '估算',
};
export function label(key) {
  if (key == null || key === '') return '未记录';
  return Object.hasOwn(labels, key) ? labels[key] : String(key);
}
// 旧 stop_reason=max_cost 覆盖多个保护条件。不能用当前余额或重试次数推断当时的原因。
export function limitText(record) {
  if (Object.hasOwn(limits, record.limit_reason)) return limits[record.limit_reason];
  return ['max_cost','max_steps'].includes(record.stop_reason) ? label(record.stop_reason) : '';
}
export function tone(key) {
  if (['verified','passed','finished','ready','written','approved','completed','active'].includes(key)) return 'good';
  if (['denied','failed','error','timeout','drift','mixed','conflict'].includes(key)) return 'bad';
  if (['running','finalizing','sent'].includes(key)) return 'info';
  if (['waiting_approval','interrupted','needs_reconciliation','unknown','degraded','pending'].includes(key)) return 'warn';
  return 'secondary';
}
export const badge = (key, text) => el('span', text || label(key), 'badge ' + tone(key));
export const yes = value => value == null ? '未记录' : value ? '开启' : '关闭';

export class HttpFailure extends Error {
  constructor(status, detail, current) {
    super(detail);
    this.status = status;
    this.current = current;
  }
}

export async function api(path, {body, key, signal, method, text = false} = {}) {
  const headers = {};
  if (key) headers['Idempotency-Key'] = key;
  if (body != null) headers['Content-Type'] = 'application/json';
  let response;
  try {
    response = await fetch('/api/v2' + path, {
      method: method || (body == null ? 'GET' : 'POST'), signal, headers,
      body: body == null ? undefined : JSON.stringify(body),
      credentials: 'same-origin', cache: 'no-store', redirect: 'error', referrerPolicy: 'no-referrer',
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new HttpFailure(0, '无法连接本机服务。请确认服务仍在运行。');
  }
  if (!response.ok) {
    if (response.status === 401 && path !== '/session') window.dispatchEvent(new Event('session-expired'));
    let data = {};
    if (response.headers.get('content-type')?.includes('application/json')) data = await response.json();
    const detail = typeof data.detail === 'string' ? data.detail : '请求未完成，请同步任务状态。';
    throw new HttpFailure(response.status, detail, data.current);
  }
  return text ? response.text() : response.json();
}
