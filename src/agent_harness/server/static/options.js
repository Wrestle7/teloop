import {$, api, block, choices, el, facts, label, money, note, tools, yes} from './console-ui.js';

const modes = [
  ['off', '不启用'], ['explore', '单助手'], ['explore_evidence', '单助手与来源核对'], ['explore_team', '双路调查'],
];
const selected = id => Array.from($(id).querySelectorAll('input:checked:enabled'), input => input.value);
const field = id => $('managed-' + id);
const checked = id => field(id).checked;
const number = id => field(id).valueAsNumber;
const value = id => field(id).value;
const command = 'teloop web --repo 别名=项目目录';

function check(value, id, text) {
  const input = el('input');
  input.type = 'checkbox';
  input.value = value;
  input.id = id;
  const wrapper = el('label', null, 'choice');
  wrapper.append(input, text);
  return wrapper;
}

export function mcpStatus(server, runtime = false) {
  const probe = server.probed
    ? (server.available ? '探测成功' : label(server.reason))
    : (server.reason && server.reason !== 'not_probed' ? label(server.reason) : '尚未探测');
  const rows = [
    ['登记', (server.registered ? '已登记' : '未登记') + ' · ' + probe],
    ['允许工具', server.tools?.join('、') || '无'],
  ];
  if (runtime) rows.push(['本次已装配', server.loaded?.join('、') || '无'], ['实际调用', server.called?.join('、') || '无']);
  return facts(rows);
}

function describeProvider(item) {
  return facts([
    ['可用性', item.available ? '可用' : label(item.reason)],
    ['默认模型', item.model || '无'], ['允许模型', item.models.join('、') || '无'],
    ['模型来源', label(item.model_source)], ['费率', label(item.pricing_mode) + ' · ' + label(item.price_source)],
    ['执行环境', item.sandbox_required ? label(item.sandbox_required) : '本机副本或 Docker'],
    ['双路调查', item.collaboration.explore_team.available ? '可用' : label(item.collaboration.explore_team.reason)],
    ['独立复核', item.collaboration.review_diff.available ? '可用' : label(item.collaboration.review_diff.reason)],
  ]);
}

export class Options {
  constructor(onCreated, onCapabilities) {
    this.onCreated = onCreated;
    this.onCapabilities = onCapabilities;
    this.form = $('create-form');
    this.dialog = $('new-dialog');
    $('new-managed').onclick = () => {
      this.update();
      for (const section of this.form.querySelectorAll('details')) section.open = false;
      this.dialog.showModal();
      this.dialog.scrollTop = 0;
      field('task').focus();
    };
    $('open-capabilities').onclick = () => $('capability-dialog').showModal();
    $('probe-capabilities').onclick = $('probe-tools').onclick = event => this.probe(event.currentTarget);
    this.form.oninput = () => this.update();
    field('provider').onchange = () => this.setProvider();
    field('model').onchange = () => this.setModel();
    field('requirements').onchange = () => {
      const hasFile = Boolean(field('requirements').files.length);
      if (hasFile) field('coverage').checked = true;
      this.update();
    };
    this.form.onsubmit = event => {
      event.preventDefault();
      if (!this.busy) void this.submit();
    };
  }

  clear() {
    this.intent = null;
    this.cap = null;
    this.form.reset();
    for (const id of ['managed-provider','managed-model','managed-repo','mcp-options','capability-report']) {
      $(id).replaceChildren();
    }
    note($('create-error'), '');
  }

  configure(cap) {
    this.cap = cap;
    const ready = cap.repositories.some(repo => repo.available);
    $('register-command').hidden = ready;
    $('welcome-detail').textContent = ready
      ? '仅发送这里的说明和所选项目内容。关闭网页后，保持本机服务运行即可。'
      : '没有可用的登记仓库。请在本机启动服务时添加仓库别名，再刷新页面。';
    choices(field('repo'), cap.repositories.map(repo => [
      repo.repo_alias, repo.repo_alias + (repo.available ? '' : ' · 不可用'), !repo.available,
    ]));
    choices(field('provider'), cap.providers.map(p => [
      p.provider, p.provider + (p.available ? '' : ' · ' + label(p.reason)), !p.available,
    ]), cap.default_provider);
    choices(field('sandbox'), cap.sandbox_modes.map(mode => [
      mode, label(mode) + (mode === 'docker' && !cap.docker.available ? ' · 不可用' : ''),
      mode === 'docker' && !cap.docker.available,
    ]), cap.default_sandbox_mode);
    for (const [id, limit] of [['steps','max_steps'],['requests','max_requests'],['cost','max_cost_usd'],['output','max_output_tokens']]) {
      field(id).max = cap.limits[limit] ?? '';
      field(id).value = cap.limits[limit] ?? '';
    }
    for (const [id, key] of [['mask','enable_masking'],['plan','enable_plan'],['memory','enable_memory'],['lessons','enable_lessons']]) {
      field(id).checked = cap.defaults[key];
    }
    field('mode').value = 'eval';
    field('hint').checked = cap.closeout.hint;
    field('coverage').checked = cap.closeout.coverage;
    field('early').checked = cap.closeout.early_coverage;
    field('tail').value = cap.closeout.budget;
    $('requirements-note').textContent = '服务已登记 ' + cap.closeout.requirements_count +
      ' 条需求。不上传时沿用登记清单。文件应为公开需求数组，请勿上传隐藏材料。';
    $('scope-options').replaceChildren(...cap.pytest_scopes.map(scope => check(scope, 'scope-' + scope, tools[scope] || scope)));
    $('approval-note').textContent = '未勾选的操作将逐次申请审批，等待 ' + cap.limits.approval_timeout_sec + ' 秒后拒绝。';
    this.renderTools();
    this.setProvider(true);
    this.onCapabilities(cap);
  }

  setProvider(initial = false) {
    const item = this.cap.providers.find(p => p.provider === value('provider'));
    this.provider = item;
    choices(field('model'), (item?.models || []).map(name => [name, name]), item?.model);
    this.setModel(initial);
  }

  setModel(initial = false) {
    const item = this.provider;
    this.model = item?.model_options?.[value('model')] || item;
    const features = this.model?.collaboration;
    const start = modes.findLast(([key]) => features?.[key]?.enabled)?.[0];
    choices(field('explore'), modes.map(([key, text]) => {
      const reason = features?.[key]?.reason;
      return [key, reason ? text + ' · ' + label(reason) : text, Boolean(reason)];
    }), initial ? start : value('explore'));
    field('review').disabled = !features?.review_diff.available;
    if (initial || field('review').disabled) field('review').checked = Boolean(features?.review_diff.enabled && !field('review').disabled);
    this.update();
  }

  update() {
    if (!this.cap) return;
    const p = this.provider;
    const problems = [];
    if (!value('repo')) problems.push('请先登记可用仓库。' + command);
    if (!p || !value('model')) problems.push('没有可用模型，请检查“能力”中的提供方状态。');
    if (!value('sandbox')) problems.push(this.cap.docker.reason || '没有可用执行环境。');
    if (number('cost') <= 0) problems.push('美元上限必须大于零。');
    const mode = value('explore');
    const few = Math.min(number('steps'), number('requests'));
    if (['explore', 'explore_evidence'].includes(mode) && number('steps') < 3) problems.push('单助手至少需要 3 步。');
    note($('config-status'), problems.join(' '), 'banner warn');
    const tips = [];
    if (mode === 'explore_team' && few < 10) tips.push('不足 10 步或 10 次请求，双路调查将跳过。');
    if (this.model?.collaboration.review_diff.reason) {
      tips.push('独立复核不可用，' + label(this.model.collaboration.review_diff.reason) + '。');
    }
    if (checked('review') && few < 3) tips.push('剩余预算不足 3 步或 3 次请求，独立复核将跳过。');
    tips.push('复核需要同版自测和独立公开检查。所有助手共用总预算。');
    $('collab-note').textContent = tips.join(' ');
    if (p) {
      const source = value('model') === p.model ? label(p.model_source) : '本次指定的登记模型';
      const pricing = this.model.pricing_mode;
      $('model-note').textContent = '模型来源为' + source + '，' + label(pricing) + ' · ' + label(this.model.price_source) + '。' +
        (pricing === 'unknown' ? '无法估算费用，不能视为免费。' : '实际费率与协作条件以启动校验为准。');
    } else $('model-note').textContent = '';
    const commands = value('mode') === 'dev' && value('sandbox') === 'docker' && $('scope-self_test')?.checked;
    field('commands').disabled = !commands;
    if (!commands) field('commands').checked = false;
    field('lessons').disabled = !checked('memory');
    field('coverage').disabled = field('requirements').files.length > 0;
    field('early').disabled = !checked('coverage');
    if (!checked('coverage')) field('early').checked = false;
    field('create').disabled = Boolean(this.busy || problems.length || this.probing);
    $('run-defaults').textContent = [value('model'),label(value('sandbox')),label(value('mode')), number('steps') + ' 步'].join(' · ');
    const grants = selected('scope-options').length + Number(checked('commands'));
    $('grant-state').textContent = grants ? grants + ' 项已授权' : '逐次询问';
  }

  renderTools() {
    const enabled = selected('mcp-options');
    const cap = this.cap;
    const registered = cap.mcp_servers || [];
    $('mcp-options').replaceChildren(...registered.map(server => {
      const title = check(server.id, 'mcp-' + server.id, server.builtin ? '内置只读服务' : server.id);
      const input = title.firstElementChild;
      input.disabled = !server.registered || server.available === false;
      input.checked = !input.disabled && enabled.includes(server.id);
      return block('record', title, mcpStatus(server));
    }));
    if (!registered.length) $('mcp-options').textContent = '没有登记 MCP 服务。';
    $('capability-report').replaceChildren(
      facts([
        ['可用仓库', cap.repositories.filter(repo => repo.available).map(repo => repo.repo_alias).join('、') || command],
        ['Docker', cap.docker.available ? '可用' : cap.docker.reason], ['并发上限', cap.limits.max_active],
        ['每任务上限', cap.limits.max_steps + ' 步 · ' + cap.limits.max_requests + ' 次 · ' + money(cap.limits.max_cost_usd)],
        ['项目规则', yes(cap.defaults.enable_memory)], ['历史经验', yes(cap.memory.lessons_enabled)],
        ['冲突策略', label(cap.memory.conflict_policy)],
      ]),
      ...cap.providers.map(p => block('record', el('h3', p.provider), describeProvider(p))),
      el('h3', '只读 MCP'),
      ...registered.map(server => block('record', el('strong', server.id), mcpStatus(server))),
    );
  }

  async probe(button) {
    if (this.probing) return;
    this.probing = true;
    const cap = this.cap;
    const title = button.textContent;
    button.textContent = '正在探测…';
    button.disabled = true;
    this.update();
    try {
      const fresh = await api('/capabilities?probe_mcp=true');
      if (cap !== this.cap) return;
      cap.mcp_servers = fresh.mcp_servers;
      this.renderTools();
    } catch (error) {
      if (cap === this.cap) (button.id === 'probe-tools' ? $('mcp-options') : $('capability-report')).append(el('p', error.message, 'bad'));
    } finally {
      button.disabled = false;
      button.textContent = title;
      this.probing = false;
      this.update();
    }
  }

  async payload() {
    const scopes = selected('scope-options');
    const servers = selected('mcp-options');
    const exploration = value('explore');
    const req = {
      repo_alias: value('repo'), task: value('task').trim(), mode: value('mode'),
      provider: value('provider'), sandbox_mode: value('sandbox'),
      max_steps: number('steps'), max_requests: number('requests'), max_cost_usd: number('cost'),
      enable_masking: checked('mask'), enable_plan: checked('plan'), enable_memory: checked('memory'),
      enable_lessons: checked('memory') && checked('lessons'), allow_commands: checked('commands'),
      explore: ['explore', 'explore_evidence'].includes(exploration), explore_evidence: exploration === 'explore_evidence',
      explore_team: exploration === 'explore_team', review_diff: checked('review'),
      auto_approve_pytest: scopes.includes('self_test'), pytest_scopes: scopes.filter(s => s !== 'self_test'),
      use_mcp: servers.includes('builtin'), mcp_servers: servers.filter(id => id !== 'builtin'),
    };
    if (!req.task) throw new Error('请填写任务说明。');
    if (value('output')) req.max_output_tokens = number('output');
    if (value('model') !== this.provider.model) req.model = value('model');
    const closeout = {
      hint: checked('hint'), coverage: checked('coverage'), early_coverage: checked('early'), budget: value('tail'),
    };
    const file = field('requirements').files[0];
    if (file) {
      try {
        closeout.requirements = JSON.parse(await file.text());
      } catch {
        throw new Error('请提供可读取的 UTF-8 JSON 需求数组。');
      }
      if (!Array.isArray(closeout.requirements) || !closeout.requirements.length) throw new Error('需求清单应为非空数组。');
    }
    if (Object.keys(closeout).some(key => closeout[key] !== this.cap.closeout[key])) req.closeout = closeout;
    return req;
  }

  async submit() {
    const cap = this.cap;
    this.busy = true;
    this.update();
    note($('create-error'), '');
    try {
      const body = await this.payload();
      if (cap !== this.cap || !this.dialog.open) return;
      // 仅同页、同一未确认请求的手工重试复用幂等键。刷新、重连都不会自动 POST。
      const serialized = JSON.stringify(body);
      if (this.intent?.serialized !== serialized) this.intent = {serialized, key: crypto.randomUUID()};
      const result = await api('/runs', {body, key: this.intent.key});
      if (cap !== this.cap) return;
      this.intent = null;
      this.dialog.close();
      this.form.reset();
      $('benchmark-list').hidden = true;
      for (const section of this.form.querySelectorAll('details')) section.open = false;
      this.configure(cap);
      await this.onCreated(result);
    } catch (error) {
      if (cap === this.cap) {
        const warning = error.status === 0 || error.status >= 500
          ? ' 请先核对任务列表。若要重试，请保留原参数，当前页面会复用受理编号。' : '';
        note($('create-error'), error.message + warning, 'bad');
      }
    } finally {
      this.busy = false;
      this.update();
    }
  }
}
