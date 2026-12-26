import {$, count, el, label, limitText, stages, when} from './console-ui.js';

export const WINDOW = 640;
const kinds = {
  run_accepted: '服务已受理', run_started: '开始运行', run_resumed: '恢复进度', run_finished: '运行结束',
  run_cancelled: '运行取消', checkpoint_saved: '保存进度', revision_changed: '代码版本更新',
  tool_call: '调用工具', tool_result: '工具返回', tool_failure: '工具失败', permission_check: '权限检查',
  llm_request: '准备模型输入', llm_response: '模型返回', llm_error: '模型异常', request_reserved: '预留请求',
  request_sent: '请求出站', request_settled: '请求结算', request_released: '释放预留', request_unknown: '请求未决',
  node_started: '节点开始', node_finished: '节点结束', node_skipped: '节点跳过', node_degraded: '节点降级',
  team_joined: '调查汇合', review_finished: '复核判定', evidence_observed: '观察到证据',
  explorer_started: '单助手开始', explorer_finished: '单助手完成', public_check: '公开验收',
  coverage_check: '需求覆盖', verifier_check: '校验完成', test_observation: '自测记录',
  approval_requested: '申请审批', approval_expired: '审批过期', cancel_requested: '请求取消',
  operation_resolved: '已完成核对', apply_result: '写回结果', delivery_updated: '补丁已登记',
  guardrail_triggered: '触发保护', response_recovered: '恢复已保存的回复', trace_incomplete: '记录尾部不完整',
};
const filters = {
  tool: /tool_|permission_|mcp_|explorer_|node_|team_|evidence_/,
  approval: /approval|cancel|resolve|operation|permission|interrupted|reconciliation/,
  check: /check|test_|verification|revision|delivery|apply|review|guardrail/,
  request: /request_|llm_|response_/,
};

export function eventRow(event) {
  const p = event.payload;
  const type = event.event_type;
  const origin = p.node || event.source;
  const node = Object.hasOwn(stages, origin) ? stages[origin] : '服务';
  const details = [
    Object.hasOwn(kinds, type) ? kinds[type] : type,
    p.tool || p.name, p.purpose, p.status && label(p.status), p.result && label(p.result),
    limitText(p) || (p.reason && label(p.reason)), p.revision != null && 'v' + p.revision,
    p.usage && count(p.usage.total_tokens) + ' Token', p.attempt > 1 && '尝试 ' + p.attempt,
    typeof p.passed === 'boolean' && (p.passed ? '通过' : '未通过'),
  ].filter(Boolean);
  const row = el('li');
  row.dataset.seq = event.seq;
  const time = el('time', when(event.timestamp, true));
  time.title = when(event.timestamp);
  row.append(el('span', '#' + event.seq, 'muted mono'), time,
    el('span', node + (event.step ? ' · ' + event.step : ''), 'secondary'),
    el('span', details.join(' · '), p.ok === false || p.passed === false ? 'bad' : ''));
  return row;
}

export class Timeline {
  constructor() {
    this.list = $('managed-events');
    this.select = $('event-filter');
    this.select.onchange = () => this.draw(this.items, true);
    $('jump-events').onclick = () => this.follow();
    this.list.onscroll = () => {
      if (this.atEnd()) $('jump-events').hidden = true;
    };
    this.reset();
  }

  reset(after = 0, floor = 0) {
    this.cursor = after;
    this.floor = floor;
    this.items = [];
    this.list.replaceChildren();
    this.list.dataset.cursor = after;
    $('jump-events').hidden = true;
    $('timeline-count').textContent = '';
    this.describe();
  }

  describe() {
    const start = this.items[0]?.seq ?? this.cursor + 1;
    const message = [];
    if (this.floor) message.push('服务已清理前 ' + count(this.floor) + ' 条事件。');
    if (start > this.floor + 1) message.push('仅展示最近 ' + count(WINDOW) + ' 条。完整交付结果见补丁与写回。');
    $('timeline-note').textContent = message.join(' ');
    $('timeline-note').hidden = !message.length;
  }

  atEnd() {
    return this.list.scrollHeight - this.list.clientHeight - this.list.scrollTop <= 8;
  }

  follow() {
    this.list.scrollTop = this.list.scrollHeight;
    $('jump-events').hidden = true;
  }

  // 同步分页、SSE 批次和断线补读都走同一连续性检查。缺口后面的事件暂不展示。
  accept(events, runId) {
    let end = this.cursor;
    const added = [];
    for (const event of events) {
      if (event.run_id !== runId || !Number.isSafeInteger(event.seq)) return false;
      if (event.seq <= end) continue;
      if (event.seq !== end + 1) return false;
      added.push(event);
      end = event.seq;
    }
    if (added.length) {
      this.cursor = end;
      this.items = this.items.concat(added).slice(-WINDOW);
      this.draw(added, false);
    }
    return true;
  }

  draw(events, replace) {
    const list = this.list;
    const follow = replace || !list.childElementCount || this.atEnd();
    const first = this.items[0]?.seq ?? 0;
    const filter = filters[this.select.value];
    const fragment = document.createDocumentFragment();
    for (const event of events) {
      if (event.seq >= first && (!filter || filter.test(event.event_type))) fragment.append(eventRow(event));
    }
    if (replace) {
      list.replaceChildren(fragment);
    } else {
      const height = list.scrollHeight;
      const top = list.scrollTop;
      while (list.firstElementChild && Number(list.firstElementChild.dataset.seq) < first) {
        list.firstElementChild.remove();
      }
      const removed = height - list.scrollHeight;
      list.append(fragment);
      if (!follow) list.scrollTop = Math.max(0, top - removed);
    }
    list.dataset.cursor = this.cursor;
    if (follow) this.follow();
    else $('jump-events').hidden = false;
    $('timeline-count').textContent = count(list.childElementCount) + ' 条 · 已同步至 #' + this.cursor;
    this.describe();
  }
}
