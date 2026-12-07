'use strict';

const element = id => document.getElementById(id);
const questionSelect = element('question');
const presetSelect = element('preset');
const scenarioSelect = element('scenario');
const search = element('search');
const catalogRun = 'review-catalog';

function node(tag, value, className) {
  const item = document.createElement(tag);
  item.textContent = value;
  if (className) item.className = className;
  return item;
}

function questionExtras(question) {
  const content = document.createDocumentFragment();
  if (question?.tags?.length) content.append(node('p', '标签 · ' + question.tags.join(' / '), 'context'));
  if (question?.meta || question?.eval) {
    const details = node('details', '');
    details.append(node('summary', '元数据与评测依据'),
      node('pre', JSON.stringify({meta:question.meta, eval:question.eval}, null, 2)));
    content.append(details);
  }
  return content;
}

async function read(path) {
  const response = await fetch(path);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error ?? `${path} · HTTP ${response.status}`);
  return data;
}

function hasFinal(record) {
  return !record?.error && typeof record?.answer === 'string' && !!record.answer.trim();
}

function thoughtDetail(text) {
  const details = node('details', '');
  details.append(node('summary', '查看模型思考'), node('pre', text));
  return details;
}

function makeResult(variant, configuredPrompt, frozenPrompt, record, note) {
  const card = node('article', '', 'result');
  const state = !record ? '未采集' : hasFinal(record) ? '已采集' : '无最终回答';
  card.append(node('h3', variant), node('p', state, 'availability'));
  if (note) card.append(node('p', note, 'note'));
  if (record) {
    const {answer, seconds, finish, usage, http_status: httpStatus} = record;
    card.append(node('p', hasFinal(record) ? answer : record.error ||
      (finish === 'length' ? '输出达到 token 上限，尚无最终回答。' : '原记录未提供回答。'), 'answer'));
    if (record.reasoning_content) card.append(thoughtDetail(record.reasoning_content));
    const metrics = [];
    if (Number.isFinite(seconds)) metrics.push(`${seconds.toFixed(2)} 秒`);
    if (finish != null) metrics.push(`结束 ${finish}`);
    if (httpStatus != null) metrics.push(`HTTP ${httpStatus}`);
    if (usage?.completion_tokens != null) metrics.push(`输出 ${usage.completion_tokens} tokens`);
    if (metrics.length) card.append(node('p', metrics.join(' · '), 'metrics'));
  } else {
    card.classList.add('missing');
    card.append(node('p', '本题暂无该预设的真机结果。', 'answer'));
  }
  const actualPrompt = record?.system ?? frozenPrompt;
  const details = node('div', '', 'system-text');
  details.append(
    node('p', actualPrompt != null ? '实际系统提示' : '候选系统提示', 'context'),
    node('pre', actualPrompt ?? configuredPrompt ?? '原记录未提供'),
  );
  if (actualPrompt != null && configuredPrompt != null && actualPrompt !== configuredPrompt) {
    details.append(node('p', '当前配置'), node('pre', configuredPrompt));
  }
  card.append(details);
  return card;
}

function browseQuestions(questions, matches, label, draw, filterByPreset = false) {
  let visible = [];
  function render() {
    const index = questionSelect.selectedIndex;
    element('previous').disabled = index <= 0;
    element('next').disabled = index < 0 || index >= visible.length - 1;
    draw(visible[index]);
  }
  function filter() {
    const previous = questionSelect.value;
    const query = search.value.trim().toLowerCase();
    visible = questions.filter(question => matches(question, query));
    questionSelect.replaceChildren(...visible.map(q => new Option(label(q), q.id)));
    if (visible.some(q => q.id === previous)) questionSelect.value = previous;
    else questionSelect.selectedIndex = visible.length ? 0 : -1;
    questionSelect.disabled = !visible.length;
    element('count').textContent = `${visible.length} / ${questions.length}`;
    render();
  }
  questionSelect.onchange = render;
  presetSelect.onchange = filterByPreset ? filter : render;
  search.oninput = scenarioSelect.onchange = filter;
  for (const [id, step] of [['previous', -1], ['next', 1]]) {
    element(id).onclick = () => { questionSelect.selectedIndex += step; render(); };
  }
  filter();
}

function showArchive({questions, records, prompts, manifest, note, state, reviews, transfer_error}, run) {
  const byQuestion = new Map(questions.map(question => [question.id, new Map()]));
  const formal = records.filter(record => record.phase === 'formal');
  const variants = new Set(Object.keys(prompts));
  for (const [id, prompt] of Object.entries(manifest.systems)) {
    variants.add(id);
    if (typeof prompt !== 'string') throw new Error(`历史预设 ${id} 缺少系统提示`);
  }
  for (const record of formal) {
    const conditions = byQuestion.get(record.id);
    if (!conditions) throw new Error(`结果使用了未知题号 ${record.id}`);
    const previous = conditions.get(record.version);
    if (!previous || !hasFinal(previous)) conditions.set(record.version, record);
    variants.add(record.version);
  }
  const previousPreset = presetSelect.value;
  const previousScenario = scenarioSelect.value;
  presetSelect.options.length = 1;
  scenarioSelect.options.length = 1;
  for (const variant of variants) presetSelect.add(new Option(variant, variant));
  for (const scenario of new Set(questions.map(question => question.scenario).filter(Boolean))) {
    scenarioSelect.add(new Option(scenario, scenario));
  }
  presetSelect.value = variants.has(previousPreset) ? previousPreset : '';
  scenarioSelect.value = Array.from(scenarioSelect.options).some(option => option.value === previousScenario)
    ? previousScenario : '';

  const byReview = new Map(reviews.map(review => [
    JSON.stringify([review.question, review.variant]), review,
  ]));
  function renderQuestion(question) {
    element('question-meta').textContent = question ? [question.id, question.scenario].filter(Boolean).join(' / ') : '';
    element('question-heading').textContent = question?.question ?? '没有匹配的题目';
    element('purpose').textContent = question?.purpose ?? '';
    element('question-note').textContent = question?.note ?? '';
    element('question-note').hidden = !question?.note;
    element('question-extras').replaceChildren(questionExtras(question));
    element('input-detail').hidden = !question;
    element('sent-input').replaceChildren();
    element('results').replaceChildren();
    if (!question) return;

    const selectedVariants = presetSelect.value ? [presetSelect.value] : variants;
    const sentMessages = new Map();
    for (const variant of selectedVariants) {
      const record = byQuestion.get(question.id).get(variant);
      const userMessage = record?.request?.messages?.find(message => message.role === 'user');
      if (typeof userMessage?.content === 'string') {
        if (!sentMessages.has(userMessage.content)) sentMessages.set(userMessage.content, []);
        sentMessages.get(userMessage.content).push(variant);
      }
      const card = makeResult(
        variant, prompts[variant], manifest.systems[variant], record, manifest.candidate_notes?.[variant],
      );
      if (!record?.error && typeof record?.answer === 'string' && record.answer.trim()) {
        card.querySelector('.system-text').before(
          reviewEditor(run, question.id, variant, byReview.get(JSON.stringify([question.id, variant]))),
        );
      }
      element('results').append(card);
    }
    for (const [message, conditions] of sentMessages) {
      element('sent-input').append(node('p', conditions.join(' / '), 'context'), node('pre', message));
    }
    if (!sentMessages.size) element('sent-input').append(node('p', '当前选择暂无已记录的用户消息。'));
  }

  const model = manifest.model_path?.split('/').pop().replace(/\.gguf$/i, '');
  const runState = {running: '运行中', complete: '已结束', interrupted: '已中断',
    stopped: '已停止', stopping: '正在停止',
    awaiting_transfer: '等待回传'}[state] ?? '树莓派归档';
  const count = manifest.total ? `${formal.length} / ${manifest.total}` : formal.length;
  const errors = formal.filter(record => !hasFinal(record)).length;
  const source = {pi: '真实树莓派', mock: '本机模拟 · mock', endpoint: '自定义端点'}[manifest.target];
  element('summary').textContent = [runState, source, `${questions.length} 道题`, `${count} 条正式记录`,
    errors ? `${errors} 条无最终回答` : '', model, manifest.retry_of ? '补跑自 ' + manifest.retry_of : '',
    transfer_error].filter(Boolean).join(' · ');
  element('recovery-actions').hidden = manifest.target !== 'pi' || !run.startsWith('run-');
  element('stop-run').hidden = !['running','awaiting_transfer'].includes(state);
  element('retry-missing').textContent = '只补跑缺项（沿用原预算，另存）';
  element('retry-missing').disabled = !['complete','interrupted','stopped'].includes(state) ||
    (formal.length >= manifest.total && !errors);
  element('group-note').textContent = note ? `消融说明：${note}` : '本组未填写消融说明。';
  browseQuestions(questions, (q, query) => (!scenarioSelect.value || q.scenario === scenarioSelect.value)
    && `${q.id} ${q.question}`.toLowerCase().includes(query), q => `${q.id} · ${q.question}`, renderQuestion);
  element('workspace').hidden = false;
}

const runSelect = element('run');
let poll;
let archiveRequest = 0;
async function loadRun(refresh = false) {
  clearTimeout(poll);
  if (!runSelect.value) {
    element('summary').textContent = '暂无运行记录。';
    return;
  }
  const request = ++archiveRequest;
  const run = runSelect.value;
  try {
    const data = await read('/api/runs/' + encodeURIComponent(run));
    if (archiveRequest !== request) return;
    const editing = refresh && document.activeElement?.closest('.admin-review');
    if (!editing) {
      if (run === catalogRun) showCatalog(data);
      else showArchive(data, run);
    }
    if (editing || ['running','stopping'].includes(data.state)) poll = setTimeout(() => loadRun(true), 1500);
  } catch (error) {
    if (archiveRequest !== request) return;
    element('workspace').hidden = true;
    element('summary').textContent = `读取结果失败：${error.message}`;
  }
}

async function refreshRuns(selected) {
  try {
    const runs = await read('/api/runs');
    runSelect.replaceChildren(new Option('管理员明评 · 总题集', catalogRun), ...runs.map(id => new Option(id, id)));
    if (runs.includes(selected)) runSelect.value = selected;
    await loadRun();
  } catch (error) {
    element('summary').textContent = `读取运行列表失败：${error.message}`;
  }
}

function switchPanel(design) {
  element('browser-panel').hidden = design;
  element('design-panel').hidden = !design;
  element('results-tab').setAttribute('aria-pressed', String(!design));
  element('design-tab').setAttribute('aria-pressed', String(design));
}

element('results-tab').onclick = () => switchPanel(false);
element('design-tab').onclick = () => switchPanel(true);
runSelect.onchange = () => {
  element('recovery-feedback').textContent = '';
  search.value = '';
  scenarioSelect.value = '';
  presetSelect.value = '';
  questionSelect.replaceChildren();
  loadRun();
};
element('refresh-catalog').onclick = async event => {
  const button = event.currentTarget;
  button.disabled = true;
  const feedback = element('recovery-feedback');
  feedback.textContent = '正在汇总 PC 记录…';
  try {
    await submit('refresh-catalog', {});
    search.value = '';
    await refreshRuns(catalogRun);
    feedback.textContent = '';
  } catch (error) {
    feedback.textContent = '刷新失败：' + error.message;
  } finally {
    button.disabled = false;
  }
};
refreshRuns(new URLSearchParams(location.search).get('run') || catalogRun);

const workbenchConfig = read('/api/config');
workbenchConfig.then(({ballotUrl}) => {
  element('ballot').href = ballotUrl;
  element('ballot').hidden = false;
}).catch(error => {
  console.error('无法读取匿名盲评入口', error);
});
