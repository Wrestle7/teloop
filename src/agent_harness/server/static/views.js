import {
  $, action, badge, block, choices, count, el, facts, label, limitText, money, short, stages, table,
  tone, tools, when, yes,
} from './console-ui.js';
import {mcpStatus} from './options.js';

const stage = node => stages[node] || label(node);
const purpose = value => tools[value] || label(value);
const metric = (name, value, tip) => block('metric', el('small', name), el('strong', value), tip ? el('small',tip) : null);
const ratio = (n, max) => count(n) + (max ? ' / ' + count(max) : '');
const result = value => typeof value === 'boolean' ? value ? 'passed' : 'failed' : value;
const status = item => result(item.status ?? item.passed ?? item.public ?? item.ok);
const unpriced = run => run.effective.pricing_mode === 'unknown' || run.budget.unpriced_requests > 0;

function budget(run) {
  const b = run.budget, c = run.effective;
  const requests = c.request_limit || c.max_requests;
  const left = (used,max) => Number.isFinite(used) && max ? '剩余 ' + count(Math.max(0,max-used)) : '';
  const incomplete = unpriced(run) || b.unknown_requests > 0 || b.missing_usage_requests > 0;
  const remaining = c.max_cost_usd - b.total_cost_usd - (b.reserved_cost_usd || 0);
  const tip = incomplete ? '费用仍有未知部分' : Number.isFinite(remaining) ? '扣除预留后剩余 ' + money(Math.max(0,remaining)) : '';
  return [
    metric('执行步数',ratio(b.steps_used,c.max_steps),left(b.steps_used,c.max_steps)),
    metric('模型请求',ratio(b.physical_requests,requests),b.physical_requests_complete === false ? '记录不完整' : left(b.physical_requests,requests)),
    metric('累计 Token',count(b.total_tokens),b.cached_prompt_tokens != null ? '输入缓存命中 ' + count(b.cached_prompt_tokens) : ''),
    metric(incomplete ? '已知估算费用' : '估算费用',unpriced(run) ? '未知' : money(b.total_cost_usd),tip),
  ];
}

export function available(run, key) {
  return run.latest && run.source === 'v2' && run.allowed_actions.includes(key);
}

function summary(run) {
  if (run.source === 'v1') return '历史任务，只读';
  if (!run.latest) return '历史尝试，只读';
  if (available(run, 'decide')) return '请核对本次执行范围';
  if (available(run, 'resolve')) return '有未确认的操作，暂停自动续跑';
  if (available(run, 'resume')) return '可从最近检查点创建下一次尝试';
  if (available(run, 'finalize')) return '已结束，可离线补交付';
  if (run.apply_result?.result) return label(run.apply_result.result);
  if (run.status === 'finished' && run.accepted === false) return '未通过验收，请核对公开证据';
  if (run.status === 'finished' && run.artifact === 'ready') return '可查看净补丁，写回需另行确认';
  if (run.status === 'running') return '正在隔离副本中执行';
  if (run.status === 'cancelling') return '等待运行与外部操作收尾';
  return limitText(run) || label(run.reason || run.stop_reason || run.artifact || run.status);
}

function config(run) {
  const c = run.effective;
  const close = c.closeout || {};
  const scopes = new Set(c.pytest_scopes || []);
  if (c.auto_approve_pytest) scopes.add('self_test');
  return facts([
    ['根任务', run.root_run_id], ['本次尝试', run.run_id], ['上次尝试', run.parent_run_id],
    ['开始时间', when(run.created_at)], ['更新时间', when(run.updated_at)],
    ['检查点序号', run.checkpoint_seq], ['控制指令序号', run.control_seq],
    ['模式与环境', label(c.mode) + ' · ' + label(c.sandbox_mode)], ['提供方', c.provider],
    ['请求模型', c.model], ['模型来源', label(c.model_source)], ['费率来源', label(c.price_source)],
    ['单次输出上限', c.max_output_tokens], ['总费用上限', money(c.max_cost_usd)],
    ['自动授权', [...scopes].map(purpose).join('、') || '无'], ['受控命令', yes(c.allow_commands)],
    ['只读探索', c.explore_team ? '双路调查' : c.explore_evidence ? '单助手引用' : yes(c.explore)],
    ['独立复核', yes(c.review_diff)], ['折叠早期输出', yes(c.enable_observation_masking)],
    ['任务计划', yes(c.enable_plan_tool)], ['交卷提示', yes(close.hint)],
    ['逐项覆盖', yes(close.coverage)], ['首次编辑后检查', yes(close.early_coverage)],
    ['收尾预算', label(close.budget)], ['公开需求数', c.requirements_count],
    ['需求清单摘要', c.requirements_digest], ['计价摘要', c.pricing_digest],
  ]);
}

function approval(item, pending) {
  const a = item.action;
  const args = a.arguments || {};
  const what = a.tool || a.name || a.kind;
  const fields = Object.entries(args).map(([key, value]) => [
    ({command:'命令', targets:'目标', target:'目标', path:'路径', keyword:'筛选',
      timeout_sec:'超时秒数', timeout_retries:'超时重试', original_tests:'原始测试',
      dependency_baseline:'依赖基线'})[key] || key, Array.isArray(value) ? value.join('、') :
      typeof value === 'boolean' ? yes(value) : String(value),
  ]);
  const title = what === 'run_pytest' ? '运行 pytest' : what;
  const header = block('row wrap between', el('strong', [title, a.purpose && purpose(a.purpose)].filter(Boolean).join(' · ') || '受控操作'),
    badge(item.status));
  const details = el('details');
  details.append(el('summary','版本与授权校验信息'), facts([
    ['尝试', item.generation], ['执行序号', a.operation_index], ['候选摘要', a.candidate_digest],
    ['参数摘要', a.arguments_digest], ['授权范围摘要', item.digest], ['截止时间', when(item.expires_at)],
  ]));
  const body = block('stack', header, facts([
    ...fields, ['工作版本', a.revision], ['处置', item.decision && label(item.decision)],
  ]), details);
  if (pending) {
    const timer = el('span', '', 'warn');
    timer.id = 'approval-countdown';
    body.append(el('small', '只授权这里列出的本次动作。无法核对范围时请拒绝。'),
      block('row wrap', action('批准本次', 'approve', 'primary'), action('拒绝', 'deny-managed'), timer));
  }
  return body;
}

function blocker(run) {
  if (available(run, 'decide') && run.approval) return [approval(run.approval, true)];
  if (!available(run, 'resolve') || !run.operation) return [];
  const op = run.operation;
  const buttons = block('row wrap');
  if (op.kind === 'model') buttons.append(action('同意重试请求', 'retry-operation'));
  if (op.kind === 'test') buttons.append(action('舍弃未决验收', 'discard-operation'));
  buttons.append(action('终止任务', 'terminate-operation', 'danger'));
  return [el('strong', label(op.reason)),
    facts([['操作类别', label(op.kind)], ['操作编号', op.id], ['未知请求', op.retry_request?.join('、')]]),
    el('p', op.kind === 'model' ? '保留未知费用。续跑时会单独计算重试的实际请求。'
      : op.kind === 'test' ? '丢弃结果后需重新执行验收，旧批准失效。' : '请在本机独立确认外部影响，服务不会重复执行。'),
    buttons];
}

function revisionOf(run) {
  const values = [run.changes?.revision, run.verification?.revision, run.evidence.at(-1)?.revision,
    ...run.nodes.map(item => item.revision)].filter(Number.isInteger);
  return values.length ? Math.max(...values) : null;
}

function nodeView(node, revision) {
  const card = block('panel stack',
    block('row wrap between', el('h3', stage(node.node_id)), badge(node.status)),
    facts([
      ['来自尝试', node.generation], ['逻辑步', node.step],
      ['依赖', node.depends_on?.map(stage).join('、') || '无已登记依赖'],
      ['工作版本', node.revision], ['原因', node.reason && label(node.reason)],
      ['物理请求', node.physical_requests], ['累计 Token', node.total_tokens],
      ['有效引用', node.accepted], ['无效引用', node.rejected], ['冲突', node.conflicts],
    ]));
  card.dataset.node = node.node_id;
  for (const ref of node.evidence || []) {
    const old = revision != null && revision !== ref.revision;
    card.append(block('source stack compact', block('row wrap',
      el('strong', ref.node + ' / ' + ref.id), el('small', ref.tool + ' · 版本 ' + ref.revision),
      old && el('span', '旧版引用', 'warn') || null, ref.conflict && el('span', '存在冲突', 'warn') || null),
    el('code', ref.path + '  ' + ref.first + '–' + ref.last),
    el('small', '文件 ' + short(ref.file_digest) + ' · 调用 ' + short(ref.call_digest))));
  }
  return card;
}

function evidenceView(evidence, revision, candidate) {
  const old = evidence.revision !== revision || Boolean(candidate && evidence.candidate_digest && candidate !== evidence.candidate_digest);
  const panel = el('details', null, 'panel');
  panel.dataset.revision = evidence.revision;
  panel.open = !old;
  const publicStatus = result(evidence.public ?? evidence.final_public);
  const title = el('summary', '版本 ' + evidence.revision + (old ? ' · 历史证据，不用于当前判定' : ' · 最近记录'));
  title.append(' ', badge(publicStatus, '公开检查 ' + label(publicStatus)));
  panel.append(title);
  const body = block('stack', facts([
    ['候选摘要', evidence.candidate_digest], ['判定原因', evidence.acceptance_reason && label(evidence.acceptance_reason)],
  ]));
  for (const [scope, check] of Object.entries(evidence.public_checks || {})) {
    body.append(block('row wrap', el('strong', purpose(scope)), badge(status(check)),
      check.reason ? el('small', label(check.reason)) : null));
  }
  const entries = Object.entries(evidence.requirements || {});
  if (!entries.length) body.append(el('small', '本版没有逐项验收记录。'));
  for (const [key, item] of entries) {
    const state = typeof item === 'string' ? item : status(item);
    const stale = (item.revision != null && item.revision !== evidence.revision) ||
      (item.candidate_digest && evidence.candidate_digest && item.candidate_digest !== evidence.candidate_digest);
    const row = block('record', block('row wrap', el('strong', key), badge(state),
      stale ? el('span', '与本版不匹配', 'warn') : null, item.reason ? el('small', label(item.reason)) : null));
    for (const check of item.checks || []) {
      row.append(block('row wrap', el('code', check.node || '公开检查'),
        el('small', '实测 ' + count(check.observed_count) + ' / 预期 ' + count(check.expected_count)),
        el('span', label(check.reason || status(check)), 'secondary')));
    }
    body.append(row);
  }
  panel.append(body);
  return panel;
}

function usage(run) {
  const b = run.budget;
  const check = run.model_check;
  const charge = n => unpriced(run) ? '未知' : money(n);
  const rows = [['本次新增请求', b.delta_requests], ['本次新增 Token', b.delta_tokens],
    ['本次新增费用', charge(b.delta_cost_usd)], ['预留费用', money(b.reserved_cost_usd)],
    ['未决请求', b.unknown_requests], ['缺用量记录', b.missing_usage_requests], ['无费率请求', b.unpriced_requests]];
  if (check) rows.unshift(['请求模型', check.requested_model], ['响应模型', check.served_models.join('、') || '未报告'],
    ['模型不一致', check.mismatches ? badge('failed', check.mismatches + ' 次') : 0], ['模型无法核对', check.unknown]);
  const panel = block('panel stack', facts(rows));
  if (!run.usage.length) return [panel, el('small', '没有逐笔物理请求记录。')];
  // 服务已按根任务和物理请求去重。不同代次不叠加累计预算。
  const groups = new Map();
  const lines = [];
  const generations = new Map(run.attempts.map(item => [item.run_id, item.generation]));
  for (const item of run.usage) {
    const node = item.node_id;
    if (!groups.has(node)) groups.set(node, {sent:0, retries:0, settled:0, unknown:0, tokens:0, cache:0, cost:0});
    const group = groups.get(node);
    const u = item.usage;
    const known = u && u.reported !== false && item.phase === 'settled';
    if (item.sent) group.sent++;
    if (item.sent && (item.retry_of || item.attempt_no > 1)) group.retries++;
    if (known) {
      group.settled++;
      group.tokens += u.total_tokens;
      group.cache += u.cached_prompt_tokens || 0;
      group.cost += u.cost_usd;
    } else if (item.sent && item.phase !== 'released') group.unknown++;
    lines.push([short(item.request_id), generations.get(item.run_id), stage(node), item.step, item.attempt_no,
      item.retry_of ? short(item.retry_of) : '—', label(item.phase), u?.served_model || '—',
      known ? count(u.total_tokens) : '未报告', known ? charge(u.cost_usd) : '未知', money(item.reserve_usd)]);
  }
  const details = el('details');
  details.append(el('summary', '逐笔记录 · ' + lines.length),
    table(['请求','尝试','节点','步','次数','重试来源','阶段','响应模型','Token','估算费用','预留'], lines));
  panel.append(el('small', '截至所选尝试，按物理请求归属统计。用量或费率缺失时只展示已知部分。'),
    table(['节点','已发送','其中重试','有用量','待核对','Token','缓存命中','估算费用'], [...groups].map(([id, g]) =>
      [stage(id),g.sent,g.retries,g.settled,g.unknown,g.settled ? count(g.tokens) : '—',g.settled ? count(g.cache) : '—',
        g.settled ? charge(g.cost) : '—'])), details);
  return [panel];
}

function toolsView(run) {
  const m = run.memory;
  const parts = [el('h3', '项目规则与经验')];
  if (m) parts.push(facts([
    ['项目规则', m.rules_loaded ? '已加载' : '未加载'], ['经验注入', yes(m.lessons_enabled)],
    ['扫描条目', m.scanned], ['入选编号', m.selected.join('、') || '无'], ['冲突数量', m.conflicts],
  ]));
  else parts.push(el('small', '未记录实际加载情况。'));
  const failure = run.evidence.some(ev => ev.candidate_digest && (
    Object.values(ev.public_checks || {}).some(check => check.reason === 'pytest_failed' && check.passed === false &&
      check.exit_code === 1 && check.attempts > 0 && check.candidate_digest === ev.candidate_digest) ||
    Object.values(ev.requirements || {}).some(check => check.reason === 'assertion' && check.status === 'failed' &&
      check.candidate_digest === ev.candidate_digest)));
  if (!$('open-lessons').hidden && run.latest && ['finished','error','cancelled'].includes(run.status) && failure) {
    parts.push(block('row', action('从本次失败提取经验候选', 'extract-lesson')));
  }
  parts.push(el('h3', '只读 MCP'));
  if (!run.mcp_servers?.length) parts.push(el('small', '没有可显示的服务记录。'));
  for (const server of run.mcp_servers || []) parts.push(el('strong', server.id), mcpStatus(server, true));
  return parts;
}

// 只更新数据变化的区域。新增时间线事件不应替换用户正在操作的表单或按钮。
export class RunView {
  constructor() {
    this.keys = new Map();
  }

  update(id, key, build) {
    const value = JSON.stringify(key);
    if (this.keys.get(id) === value) return;
    const target = $(id);
    const focused = target.contains(document.activeElement) && document.activeElement.id;
    target.replaceChildren(...build());
    if (focused) $(focused)?.focus({preventScroll:true});
    this.keys.set(id, value);
  }

  clear() {
    for (const id of this.keys.keys()) $(id).replaceChildren();
    this.keys.clear();
    for (const id of ['run-title','run-context','run-status','next-action','revision','managed-attempt']) $(id).replaceChildren();
  }

  render(run) {
    const legacy = run.source === 'v1';
    const b = run.budget, c = run.effective;
    const actions = run.allowed_actions;
    const revision = revisionOf(run);
    const candidate = run.candidate_digest || run.changes?.candidate_digest;
    const files = run.changes?.files || [];
    $('run-title').textContent = legacy ? '运行 · ' + run.run_id.slice(-6) :
      files.length === 1 ? files[0].path : run.repo_alias;
    $('run-context').textContent = run.run_id + ' · ' + when(run.created_at);
    $('run-status').textContent = label(run.status);
    $('run-status').className = 'badge ' + tone(run.status);
    $('next-action').textContent = summary(run);
    const attempts = run.attempts.map(item => [item.run_id,
      ['尝试 ' + item.generation,label(item.status),limitText(item)].filter(Boolean).join(' · ')]);
    const select = $('managed-attempt');
    if (select.value !== run.run_id || attempts.length !== select.length ||
        attempts.some(([, text], index) => select.options[index].text !== text)) choices(select, attempts, run.run_id);
    $('show-latest').hidden = run.latest;
    $('archive').hidden = !legacy;
    select.hidden = legacy;
    $('usage-panel').hidden = legacy && !run.usage.length;
    for (const id of ['settings','nodes-panel','activity-panel','checks-panel','delivery-panel','tools-panel']) $(id).hidden = legacy;
    this.update('budget', [b,c], () => budget(run));
    this.update('outcome', [run.stop_reason,run.limit_reason,run.reason,run.verification,run.accepted,run.trace_incomplete], () => {
      const items = [];
      const limit = limitText(run);
      if (limit) items.push(el('span',(run.stop_reason ? '停止原因 · ' : '预算保护 · ') + limit,'warn'));
      if (run.stop_reason && !['max_cost','max_steps'].includes(run.stop_reason)) {
        items.push(el('span','停止原因 · ' + label(run.stop_reason)));
      }
      if (run.reason && run.reason !== run.limit_reason && run.reason !== run.stop_reason) items.push(el('span',label(run.reason)));
      for (const [key, name] of [['public','公开'],['hidden','独立终验']]) {
        const value = run.verification?.[key];
        if (value && value !== 'not_applicable') items.push(badge(value, name + ' ' + label(value)));
      }
      if (run.accepted != null) items.push(badge(result(run.accepted), run.accepted ? '已验收' : '未验收'));
      if (run.trace_incomplete) items.push(el('span', '轨迹不完整，以检查点和登记结果为准', 'warn'));
      return items;
    });
    this.update('run-actions', actions, () => [
      ['cancel','取消任务','danger'],['resume','续跑','primary'],['finalize','补交付','primary'],
    ].filter(([key]) => available(run,key)).map(([key,name,css]) => action(name,key+'-managed',css)));
    this.update('blocker', [actions,run.approval,run.operation], () => blocker(run));
    $('blocker').hidden = !$('blocker').childElementCount;
    this.update('usage', [b,run.usage,run.model_check], () => usage(run));
    if (legacy) return;
    this.update('effective', [c,run.updated_at,run.checkpoint_seq,run.control_seq], () => [config(run)]);
    this.update('approval-history', run.approvals, () => run.approvals.map(item => approval(item,false)));
    $('approval-panel').hidden = !run.approvals.length;
    this.update('managed-nodes', [run.nodes,revision], () => run.nodes.length
      ? run.nodes.map(node => nodeView(node, revision)) : [el('p','暂无节点记录。')]);
    $('revision').textContent = revision == null ? '暂无版本' : '最近版本 ' + revision;
    this.update('evidence', [run.evidence,revision,candidate], () => run.evidence.length
      ? [...run.evidence].reverse().map(ev => evidenceView(ev,revision,candidate)) : [el('p','尚无公开验收记录。')]);
    this.update('runtime-tools', [run.memory,run.mcp_servers,run.latest,run.status,run.evidence],
      () => toolsView(run));
  }
}
