import {$, action, api, badge, block, count, el, facts, label, note, part, pathFor, when} from './console-ui.js';

const names = {patch:'补丁', manifest:'清单', diff:'差异', verification:'验收记录'};
const url = (run, artifact) => pathFor(run) + '/artifacts/' + part(artifact.artifact_id);
const expires = grant => Math.ceil(grant.expires_at - Date.now() / 1000);

function summary(run) {
  const changes = run.changes;
  const rows = [];
  if (changes) {
    rows.push(el('strong','版本 ' + changes.revision + ' · ' + changes.count + ' 个文件，含 ' + changes.test_count + ' 个测试文件'));
    for (const file of changes.files) {
      rows.push(block('row wrap',badge(file.kind),el('code',file.path),file.test ? badge(null,'测试') : null));
    }
    if (changes.truncated) rows.push(el('small','仅展示已公开登记的部分路径。'));
  } else {
    rows.push(el('p', run.artifact === 'no_changes' ? '没有净修改，无需写回。' : '本次没有登记逐文件清单。'));
  }
  const checks = el('details');
  checks.append(el('summary','文件校验信息'),facts([
    ['候选摘要', run.candidate_digest || changes?.candidate_digest],
    ...run.artifacts.map(item => [(names[item.kind] || item.kind) + ' SHA-256', item.sha256]),
  ]));
  if (checks.querySelector('dt')) rows.push(checks);
  if (run.apply_result) {
    const value = run.apply_result;
    rows.push(block('row wrap',el('span','最近一次写回记录'),badge(value.result),el('small',when(value.timestamp))));
  }
  if (run.artifacts.length && !run.accepted) rows.push(el('small','下载前请核对验收结果，下载不会写回项目。'));
  return rows;
}

export class Delivery {
  constructor(sync) {
    this.sync = sync;
    $('dismiss-preview').onclick = () => this.invalidate();
    $('confirm-apply').onchange = () => this.tick();
    $('managed-apply').onclick = () => this.review(true);
  }

  invalidate(message = '') {
    // 凭据只活在当前预演的闭包中。关闭、断线、版本变化、超时和提交均使它立即失效。
    this.epoch = (this.epoch || 0) + 1;
    this.grant = null;
    $('write-grant').hidden = true;
    $('confirm-apply').checked = false;
    $('managed-apply').disabled = true;
    $('preview-result').hidden = true;
    $('preview-result').replaceChildren();
    note($('artifact-error'), message, 'bad');
  }

  clear() {
    this.invalidate();
    this.key = this.run = this.patch = null;
    this.pending = false;
    for (const id of ['managed-changes','artifact-controls','artifact-state','patch-content']) $(id).replaceChildren();
    $('patch-content').hidden = true;
  }

  tick() {
    if (!this.grant) return;
    const remaining = expires(this.grant);
    if (remaining <= 0) return this.invalidate('本次确认已过期，请重新预演。');
    $('grant-expiry').textContent = '确认还剩 ' + remaining + ' 秒。写回前将重新检查原仓文件。';
    $('managed-apply').disabled = !$('confirm-apply').checked;
  }

  render(run) {
    if (run.source !== 'v2') return;
    const key = JSON.stringify([run.run_id,run.generation,run.state_version,run.latest,run.status,
      run.candidate_digest,run.artifact,run.artifacts,run.changes,run.apply_result]);
    if (key === this.key) return;
    this.clear();
    this.run = run;
    this.key = key;
    this.patch = run.artifacts.find(item => item.kind === 'patch');
    $('artifact-state').replaceChildren(badge(run.artifact || 'pending'));
    $('managed-changes').replaceChildren(...summary(run));
    const controls = $('artifact-controls');
    for (const item of run.artifacts) {
      const download = el('a','下载' + (names[item.kind] || item.kind) + ' · ' + count(item.size) + ' 字节','button');
      download.href = '/api/v2' + url(run,item);
      download.download = '';
      controls.append(download);
    }
    if (!this.patch) return;
    const view = action('查看净补丁','view-patch');
    view.onclick = () => this.togglePatch(view);
    controls.append(view);
    if (run.latest && run.status === 'finished' && !run.cancel_requested) {
      const button = action('预演写回','managed-preview');
      button.onclick = () => this.review(false);
      controls.append(button);
    }
  }

  async togglePatch(button) {
    const pre = $('patch-content');
    if (!pre.hidden) {
      pre.hidden = true;
      pre.replaceChildren();
      button.textContent = '查看净补丁';
      return;
    }
    button.disabled = true;
    try {
      const text = await api(url(this.run,this.patch), {text:true});
      if (!button.isConnected) return;
      pre.textContent = text;
      pre.hidden = false;
      button.textContent = '收起补丁';
    } catch (error) {
      if (button.isConnected) note($('artifact-error'),error.message,'bad');
    } finally {
      button.disabled = false;
    }
  }

  present(info) {
    const target = $('preview-result');
    target.hidden = false;
    target.replaceChildren(block('row wrap',el('strong','目标仓库 · ' + info.repo_alias),
      badge(info.written ? 'written' : info.status)), facts([
      ['本次目标',info.paths.join('、')], ['与基线一致',info.before.join('、')],
      ['与补丁一致',info.after.join('、')], ['存在冲突',info.conflicts.join('、')],
    ]));
  }

  async review(apply) {
    const preview = $('managed-preview');
    if (this.pending || !this.run || !preview) return;
    const grant = this.grant;
    if (apply && (!grant || expires(grant) <= 0 || !$('confirm-apply').checked)) return this.tick();
    const body = {artifact_id:this.patch.artifact_id};
    if (apply) Object.assign(body, {confirmation:grant.confirmation,confirm:true});
    this.invalidate();
    const epoch = this.epoch;
    this.pending = preview.disabled = true;
    try {
      const info = await api(pathFor(this.run) + (apply ? '/apply' : '/preview'),{body});
      if (this.epoch !== epoch) return;
      this.present(info);
      if (!apply && info.status === 'before' && info.confirmation && info.artifact_id === body.artifact_id &&
          info.repo_alias === this.run.repo_alias && Number.isFinite(info.expires_at)) {
        this.grant = info;
        $('write-grant').hidden = false;
        this.tick();
        $('confirm-apply').focus();
      } else if (apply) {
        this.sync();
      }
    } catch (error) {
      if (this.epoch !== epoch) return;
      if (error.current?.paths) this.present(error.current);
      note($('artifact-error'),error.message + (apply ? ' 请先核对文件，再重新预演。' : ''),'bad');
      if (apply || error.status === 409) this.sync();
    } finally {
      if (preview.isConnected) this.pending = preview.disabled = false;
    }
  }
}
