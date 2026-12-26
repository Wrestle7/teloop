import {$, action, api, badge, block, el, facts, label, note, part, pathFor, when} from './console-ui.js';

export class Lessons {
  constructor(openRun) {
    this.openRun = openRun;
    this.dialog = $('lesson-dialog');
    this.version = 0;
    $('open-lessons').onclick = $('refresh-lessons').onclick = () => this.load();
    this.dialog.onclose = () => this.clear();
  }

  clear() {
    this.version++;
    $('lesson-list').replaceChildren();
    note($('lesson-notice'),'');
  }

  async load(path, body) {
    if (!this.dialog.open) this.dialog.showModal();
    const version = ++this.version;
    const current = () => this.version === version && this.dialog.open;
    note($('lesson-notice'),body ? '正在提交…' : '正在读取…');
    $('refresh-lessons').disabled = true;
    $('lesson-list').inert = true;
    try {
      let result, warning;
      if (body) {
        try {
          result = await api(path,{body});
        } catch (error) {
          warning = error.message + ' 已重新读取记录。';
        }
      }
      if (!current()) return;
      const {items} = await api('/lessons');
      if (!current()) return;
      note($('lesson-notice'),warning || (result ? '本条当前状态 · ' + label(result.status) : ''),warning ? 'warn' : 'good');
      if (result) items.sort((a,b) => Number(b.id === result.id) - Number(a.id === result.id));
      $('lesson-list').replaceChildren(...items.map(item => this.card(item)));
      if (!items.length) $('lesson-list').append(el('p','暂无候选或已审核的经验。'));
    } catch (error) {
      if (current()) {
        $('lesson-list').replaceChildren();
        note($('lesson-notice'),error.message,'bad');
      }
    } finally {
      if (current()) {
        $('lesson-list').inert = false;
        $('refresh-lessons').disabled = false;
      }
    }
  }

  extract(run) {
    return this.load(pathFor(run) + '/lessons',{});
  }

  card(item) {
    const source = action('查看来源');
    source.onclick = () => {
      this.dialog.close();
      this.openRun(item.source_run);
    };
    const actions = block('row wrap',source);
    const decisions = item.status === 'pending' ? [['approve','批准并启用'],['reject','驳回']]
      : item.status === 'active' ? [['disable','停用']] : [];
    for (const [kind, text] of decisions) {
      const button = action(text,null,kind === 'approve' ? 'primary' : 'danger');
      button.dataset.review = kind;
      button.onclick = () => this.load('/lessons/' + part(item.id) + '/review',{action:kind,version:item.version});
      actions.append(button);
    }
    return block('panel stack',block('row wrap between',el('h3',item.topic),badge(item.status)),
      el('p',item.lesson),facts([
        ['适用条件',item.condition],['仓库',item.repo_scope],['公开证据',item.public_evidence.join(' · ')],
        ['来源尝试',item.source_run],['任务摘要',item.source_task],['经验编号',item.id],
        ['审核版本',item.version],['审核摘要',item.review_sha256],['更新时间',when(item.updated_at)],
      ]),actions);
  }
}
