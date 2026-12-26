import {active, api, part} from './console-ui.js';
import {Timeline, WINDOW} from './timeline.js';

// 每次连接只从服务端的尝试快照和本页最后一条连续记录恢复。重连不触发控制命令。
export class Subscription {
  constructor(render, state, failed) {
    this.render = render;
    this.state = state;
    this.failed = failed;
    this.timeline = new Timeline();
    this.disconnect();
  }

  disconnect() {
    this.controller?.abort();
    this.stream?.close();
    this.stream = null;
    clearTimeout(this.retry);
    clearTimeout(this.refresh);
    cancelAnimationFrame(this.frame);
  }

  clear() {
    this.disconnect();
    this.id = null;
    this.timeline.reset();
  }

  async connect(id = this.id, misses = 0) {
    this.disconnect();
    if (!id) return;
    const changed = this.id !== id;
    this.id = id;
    this.controller = new AbortController();
    const {signal} = this.controller;
    const path = '/runs/' + part(id);
    const timeline = this.timeline;
    if (changed) timeline.reset();
    this.state(misses ? '正在重连' : '正在同步','info');
    try {
      const run = await api(path,{signal});
      if (signal.aborted) return;
      this.render(run);
      if (run.source === 'v1') return this.state('只读记录','secondary');
      const floor = run.event_floor;
      const start = Math.max(floor, run.last_seq - WINDOW, 0);
      if (changed || timeline.cursor < start || timeline.cursor > run.last_seq || timeline.floor !== floor) {
        timeline.reset(start,floor);
      }
      while (timeline.cursor < run.last_seq) {
        const after = timeline.cursor;
        // 快照之后的事件留给 SSE 触发详情刷新，避免分页多读后遗漏审批或节点状态。
        const size = Math.min(200,run.last_seq - after);
        const data = await api(path + '/events/page?after=' + after + '&limit=' + size,{signal});
        if (signal.aborted) return;
        if (id !== data.run_id || !timeline.accept(data.events,id) || timeline.cursor <= after) {
          throw new Error('事件序号有缺口，正在重新同步。');
        }
      }
      if (active(run)) this.listen(path,signal);
      else this.state('已同步','good');
    } catch (error) {
      if (signal.aborted) return;
      this.disconnect();
      if ([401,403,404].includes(error.status)) return this.failed(error.message,true);
      if (error.status === 410) timeline.reset();
      this.state('等待重连','warn');
      this.failed(error.message,false);
      this.retry = setTimeout(() => this.connect(id,misses+1),Math.min(20000, 700 * 2**misses));
    }
  }

  listen(path, signal) {
    const stream = new EventSource('/api/v2' + path + '/events/browser?after=' + this.timeline.cursor);
    this.stream = stream;
    const pending = [];
    let dirty = false, refreshing = false;
    const restart = () => {
      if (signal.aborted) return;
      this.disconnect();
      this.state('重新同步','warn');
      this.retry = setTimeout(() => this.connect(),250);
    };
    const snapshot = async () => {
      if (signal.aborted || refreshing || !dirty) return;
      refreshing = true;
      dirty = false;
      try {
        const run = await api(path,{signal});
        if (signal.aborted) return;
        if (!active(run)) return this.connect();
        this.render(run);
      } catch {
        return restart();
      } finally {
        refreshing = false;
      }
      if (dirty) this.refresh = setTimeout(snapshot,220);
    };
    const flush = () => {
      if (signal.aborted) return;
      if (!this.timeline.accept(pending.splice(0),this.id)) return restart();
      if (!dirty && !refreshing) this.refresh = setTimeout(snapshot,220);
      dirty = true;
    };
    stream.onopen = () => {
      if (!signal.aborted) this.state('实时同步','good');
    };
    stream.onmessage = message => {
      if (signal.aborted) return;
      try {
        const event = JSON.parse(message.data);
        if (String(event.seq) !== message.lastEventId) return restart();
        pending.push(event);
      } catch {
        return restart();
      }
      if (pending.length === 1) this.frame = requestAnimationFrame(flush);
      if (pending.length >= 200) {
        cancelAnimationFrame(this.frame);
        flush();
      }
    };
    stream.addEventListener('session_expired', () => {
      if (!signal.aborted) window.dispatchEvent(new Event('session-expired'));
    });
    stream.addEventListener('reset',restart);
    stream.onerror = restart;
  }
}
