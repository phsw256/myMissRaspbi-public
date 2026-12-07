'use strict';

const candidateFields = element('candidate-fields');
const questionFields = element('question-fields');
const promptLibrary = element('prompt-library');
const questionLibrary = element('question-library');
const questionScope = element('question-scope');
const sampleSize = element('sample-size');
const draftPreview = element('draft-preview');
const startRun = element('start-run');
const catalogs = {prompts: new Map(), questions: new Map()};
const draftPrefix = 'myMissRaspbi:system-prompt-draft:';
const lastDraftKey = 'myMissRaspbi:last-system-prompt-draft';
let loadedQuestions = [];
let datasetMetadata = {};
let sampleIndices = [];
let sampledFrom = 0;
const targetSelect = element('inference-target');
const connectPi = element('connect-pi');
let configured = false;
let connecting = false;
let submitting = false;

async function submit(path, data, download = false) {
  const response = await fetch('/api/' + path, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data),
  });
  if (download && response.ok) return response.blob();
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

function status(message) {
  element('design-status').textContent = message;
}

async function perform(action) {
  try {
    status('');
    await action();
  } catch (error) {
    status(error.message);
  }
}

function nextCandidateId(used) {
  for (let number = 1; ; number++) {
    let value = '';
    for (let count = number; count > 0; count = Math.floor((count - 1) / 26)) {
      value = String.fromCharCode(65 + (count - 1) % 26) + value;
    }
    if (!used.has(value)) return value;
  }
}

function nextQuestionId(used) {
  for (let index = 1; ; index++) {
    const value = 'U' + String(index).padStart(3, '0');
    if (!used.has(value)) return value;
  }
}

// Existing archived types stay verbatim. New questions can use a common type or a custom one.
const taskTypes = ['进展分享', '情绪陪伴', '聊天互动', '操作意图', '状态边界', '具体建议',
  '基础知识', '实验判断', '归因', '写作转换', '格式约束', '自我认知'];

function taskTypeField(wrapper, value) {
  const select = document.createElement('select');
  const custom = document.createElement('input');
  custom.setAttribute('aria-label', '自定义任务类型');
  custom.placeholder = '填写任务类型';
  select.add(new Option('未分类', ''));
  for (const name of taskTypes) select.add(new Option(name, name));
  const other = new Option('自定义…', '__custom__');
  select.add(other);
  select.value = value && !taskTypes.includes(value) ? other.value : value;
  custom.value = select.value === other.value ? value : '';
  function sync() {
    custom.hidden = select.value !== other.value;
    const active = custom.hidden ? select : custom;
    const inactive = custom.hidden ? custom : select;
    delete inactive.dataset.field;
    active.dataset.field = 'scenario';
  }
  sync();
  select.oninput = sync;
  wrapper.append(select, custom);
}

function addRow(container, model, fields, title) {
  const row = document.createElement('fieldset');
  row.className = 'editor-row';
  row.append(node('legend', title));
  for (const [key, label, lines] of fields) {
    const wrapper = node('label', label);
    if (key === 'scenario') {
      taskTypeField(wrapper, model[key] ?? '');
      row.append(wrapper);
      continue;
    }
    const control = document.createElement(lines ? 'textarea' : 'input');
    control.dataset.field = key;
    if (lines) control.rows = lines;
    control.value = model[key] ?? '';
    wrapper.append(control);
    row.append(wrapper);
  }
  const remove = node('button', '移除' + title);
  remove.type = 'button';
  remove.onclick = () => {
    row.remove();
    updateDraft();
    if (container === candidateFields) savePromptDraft();
  };
  row.append(remove);
  container.append(row);
}

function readRows(container) {
  return Array.from(container.children, row => Object.fromEntries(
    Array.from(row.querySelectorAll('[data-field]'), field => [field.dataset.field, field.value]),
  ));
}

function addCandidate(candidate) {
  addRow(candidateFields, candidate, [
    ['id', '候选编号'], ['system', '系统提示全文', 3], ['note', '单项说明（选填）', 2],
  ], '系统提示');
}

function addQuestion(question) {
  addRow(questionFields, question, [
    ['id', '题号'], ['scenario', '任务类型（选填）'], ['purpose', '测试目的（选填）'],
    ['question', '用户提示正文', 3], ['note', '说明（选填）', 2],
  ], '手动题目');
}

function currentGroup() {
  return {schema_version: 1, note: element('prompt-note').value, candidates: readRows(candidateFields)};
}

function currentQuestions() {
  const manual = readRows(questionFields).filter(q => q.question || q.purpose || q.note || q.scenario);
  return [...loadedQuestions, ...manual];
}

function currentDataset(inputs = currentQuestions()) {
  return {...datasetMetadata, schema_version: 2, questions: inputs};
}

function runQuestions(inputs) {
  if (questionScope.value === 'all') return inputs;
  const count = sampleSize.valueAsNumber;
  if (!Number.isSafeInteger(count) || count < 1 || count > inputs.length) return [];
  if (sampleIndices.length !== count || sampledFrom !== inputs.length) {
    // Partial Fisher–Yates: every question can appear at most once in this run.
    const pool = inputs.map((_, index) => index);
    for (let i = 0; i < count; i++) {
      const j = i + Math.floor(Math.random() * (pool.length - i));
      [pool[i], pool[j]] = [pool[j], pool[i]];
    }
    sampleIndices = pool.slice(0, count);
    sampledFrom = inputs.length;
  }
  return sampleIndices.map(index => inputs[index]);
}

function budgetValue() {
  const input = element('max-tokens');
  if (!input.validity.valid) throw Error('max_tokens 须为正整数或留空。');
  return input.value === '' ? null : input.valueAsNumber;
}

function updateDraft() {
  const count = readRows(candidateFields).length;
  const inputs = currentQuestions();
  const selected = runQuestions(inputs);
  const sampling = questionScope.value === 'sample';
  sampleSize.max = String(inputs.length);
  element('question-total').textContent = `共 ${inputs.length} 题`;
  element('sample-controls').hidden = !sampling;
  element('redraw-sample').disabled = !selected.length;
  element('preview-title').textContent = `预览本次${sampling ? '随机抽取的' : '全部'} ${selected.length} 题`;
  element('call-count').textContent = sampling && inputs.length && !selected.length
    ? `抽题数须为 1 至 ${inputs.length} 的整数。`
    : `${selected.length} 题 × ${count} 条系统提示 = ${selected.length * count} 次调用`;
  startRun.disabled = !configured || submitting || connecting || !count || !selected.length;
  element('board-bundle').disabled = !count || !selected.length;
  const preview = element('draft-questions');
  preview.replaceChildren();
  if (!draftPreview.open) return;
  const list = document.createDocumentFragment();
  for (const item of selected) {
    const row = document.createElement('li');
    row.append(
      node('p', [item.id, item.scenario].filter(Boolean).join(' / '), 'context'),
      node('p', item.question || '待填用户提示', 'draft-question'),
    );
    for (const value of [item.purpose, item.note].filter(Boolean)) row.append(node('p', value, 'note'));
    row.append(questionExtras(item));
    list.append(row);
  }
  preview.append(list);
}

function loadGroup(group) {
  element('prompt-note').value = group?.note ?? '';
  candidateFields.replaceChildren();
  for (const candidate of group?.candidates ?? [{id: 'A'}]) addCandidate(candidate);
  updateDraft();
}

function loadQuestions(dataset) {
  const {questions = [], ...metadata} = dataset ?? {};
  loadedQuestions = questions;
  sampleIndices = [];
  datasetMetadata = metadata;
  const source = metadata.source ?? {};
  const licenses = [...new Set([metadata.license, source.license].filter(Boolean))];
  element('dataset-info').textContent = [metadata.title, metadata.note, metadata.split,
    source.url, source.commit, source.citation, licenses.length && '许可 · ' + licenses.join(' / ')
  ].filter(Boolean).join('\n');
  questionFields.replaceChildren();
  if (!loadedQuestions.length) addQuestion({id: 'U001'});
  updateDraft();
}

function addOption(kind, {id, label, value, metadata}) {
  catalogs[kind].set(id, kind === 'questions' ? {...metadata, questions:value} : value);
  const select = kind === 'prompts' ? promptLibrary : questionLibrary;
  select.add(new Option(kind === 'questions' ? `${label} · ${value.length} 题` : label, id));
}

function savePromptDraft() {
  const group = currentGroup();
  const id = promptLibrary.value.startsWith(draftPrefix)
    ? promptLibrary.value : draftPrefix + crypto.randomUUID();
  const label = '草稿 · ' + (group.note.trim() || group.candidates[0]?.system.trim() ||
    new Date().toLocaleTimeString()).slice(0, 40);
  const entry = {id, label, value: group};
  const feedback = element('prompt-draft-status');
  try {
    localStorage.setItem(id, JSON.stringify(entry));
    if (catalogs.prompts.has(id)) {
      catalogs.prompts.set(id, group);
      promptLibrary.selectedOptions[0].textContent = label;
    } else {
      addOption('prompts', entry);
      promptLibrary.value = id;
    }
    localStorage.setItem(lastDraftKey, id);
    feedback.textContent = '草稿已自动保存到此浏览器。另存会创建新的 JSON 文件。';
  } catch {
    feedback.textContent = '浏览器未能保存草稿。请用「另存提示词组」保存到文件。';
  }
}

function restorePromptDrafts() {
  try {
    for (const id of Object.keys(localStorage).filter(key => key.startsWith(draftPrefix))) {
      const entry = JSON.parse(localStorage.getItem(id));
      if (entry?.id === id && Array.isArray(entry.value?.candidates)) addOption('prompts', entry);
    }
    const id = localStorage.getItem(lastDraftKey);
    if (catalogs.prompts.has(id)) {
      promptLibrary.value = id;
      loadGroup(catalogs.prompts.get(id));
      element('prompt-draft-status').textContent = '已恢复此浏览器的草稿。';
    }
  } catch {
    element('prompt-draft-status').textContent = '无法读取浏览器草稿。仍可另存为 JSON 文件。';
  }
}

async function chooseFile(id, action) {
  const input = element(id);
  try {
    if (input.files.length) await action(await input.files[0].text());
  } finally {
    input.value = '';
  }
}

promptLibrary.onchange = () => {
  const id = promptLibrary.value;
  loadGroup(catalogs.prompts.get(id));
  element('prompt-draft-status').textContent = id.startsWith(draftPrefix)
    ? '已恢复此浏览器的草稿。' : '编辑后自动创建草稿，另存会创建新的 JSON 文件。';
  try {
    if (id.startsWith(draftPrefix)) localStorage.setItem(lastDraftKey, id);
    else localStorage.removeItem(lastDraftKey);
  } catch { /* Edits will report storage errors. */ }
};
questionLibrary.onchange = () => loadQuestions(catalogs.questions.get(questionLibrary.value));
element('prompt-file').onchange = () => perform(() => chooseFile('prompt-file', async file => {
  loadGroup(await submit('parse-prompts', {file}));
  promptLibrary.selectedIndex = -1;
  savePromptDraft();
  status('已载入系统提示词。选择另存可加入本机提示词库。');
}));
element('question-file').onchange = () => perform(() => chooseFile('question-file', async file => {
  const dataset = await submit('parse-questions', {questions: file, include_metadata:true});
  const id = 'import-' + crypto.randomUUID();
  const {questions, ...metadata} = dataset;
  addOption('questions', {id, label:metadata.title || '本次导入题集', value:questions, metadata});
  questionLibrary.value = id;
  loadQuestions(dataset);
  status('已载入题集。');
}));
element('add-candidate').onclick = () => {
  addCandidate({id: nextCandidateId(new Set(readRows(candidateFields).map(x => x.id)))});
  updateDraft();
  savePromptDraft();
};
element('add-question').onclick = () => {
  const used = new Set([...loadedQuestions, ...readRows(questionFields)].map(x => x.id));
  addQuestion({id: nextQuestionId(used)});
  updateDraft();
};
element('save-prompts').onclick = () => perform(async () => {
  const id = promptLibrary.value;
  const snapshot = currentGroup();
  const entry = await submit('prompts', snapshot);
  addOption('prompts', entry);
  if (promptLibrary.value === id && JSON.stringify(currentGroup()) === JSON.stringify(snapshot)) {
    promptLibrary.value = entry.id;
    if (id.startsWith(draftPrefix)) {
      const option = Array.from(promptLibrary.options).find(item => item.value === id);
      try {
        const stored = JSON.parse(localStorage.getItem(id));
        if (JSON.stringify(stored?.value) === JSON.stringify(snapshot)) {
          localStorage.removeItem(id);
          if (localStorage.getItem(lastDraftKey) === id) localStorage.removeItem(lastDraftKey);
          option?.remove();
          catalogs.prompts.delete(id);
        }
      } catch { /* The JSON file was saved successfully. */ }
    }
    element('prompt-draft-status').textContent = '已另存为新的 JSON 文件。';
  }
  status(`已另存 ${entry.id}`);
});
element('save-questions').onclick = () => perform(async () => {
  const entry = await submit('questions', currentDataset());
  addOption('questions', entry);
  questionLibrary.value = entry.id;
  status(`已另存 ${entry.id}`);
});
questionFields.oninput = updateDraft;
questionScope.onchange = () => {
  sampleIndices = [];
  if (questionScope.value === 'sample') {
    const total = currentQuestions().length;
    if (total && sampleSize.valueAsNumber > total) sampleSize.value = String(total);
  }
  updateDraft();
};
sampleSize.oninput = updateDraft;
element('redraw-sample').onclick = () => {
  sampleIndices = [];
  updateDraft();
};
draftPreview.ontoggle = updateDraft;
candidateFields.oninput = savePromptDraft;
element('prompt-note').oninput = savePromptDraft;

startRun.onclick = () => perform(async () => {
  submitting = true;
  updateDraft();
  try {
    const group = currentGroup();
    const questions = currentDataset(runQuestions(currentQuestions()));
    const {id} = await submit('runs', {
      group, questions, max_tokens:budgetValue(), no_think: element('no-think').checked, target: targetSelect.value,
    });
    addOption('prompts', {id, label: id + ' · 已运行预设', value: group});
    const {questions: frozenRows, ...metadata} = questions;
    addOption('questions', {id, label: questions.title || id, value: frozenRows, metadata});
    sampleIndices = [];
    await refreshRuns(id);
    switchPanel(false);
  } finally {
    submitting = false;
    updateDraft();
    updateTarget();
  }
});
element('board-bundle').onclick = () => perform(async () => {
  const blob = await submit('board-bundle', {group: currentGroup(), questions: currentDataset(runQuestions(currentQuestions())),
    max_tokens:budgetValue()}, true);
  const link = document.createElement('a');
  const url = URL.createObjectURL(blob);
  link.href = url;
  link.download = 'pi-inference.zip';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  status('板端批次已生成。采集脚本固定附加 /no_think。');
});

loadGroup();
restorePromptDrafts();
loadQuestions();
async function updateTarget() {
  const target = targetSelect.value;
  connectPi.hidden = target !== 'pi';
  connectPi.disabled = connecting || submitting;
  const message = element('endpoint-status');
  if (target !== 'pi') {
    message.textContent = target === 'mock' ? '本机模拟回执，无需设备或模型。' : '使用启动时配置的本机端点。';
    return;
  }
  if (connecting || submitting) {
    message.textContent = '正在连接树莓派并检查模型…';
    return;
  }
  try {
    const state = await read('/api/pi');
    if (targetSelect.value === target && !connecting && !submitting) message.textContent = state.message;
  } catch (error) {
    if (targetSelect.value === target) message.textContent = error.message;
  }
}

targetSelect.onchange = updateTarget;
async function monitorPi() {
  try {
    const info = await read('/api/pi');
    element('live-pi').textContent = `SSH ${info.ssh} · Pi 模型 ${info.model} · 转发 ${info.tunnel} · ${new Date().toLocaleTimeString()}`;
    if (targetSelect.value === 'pi' && !connecting && !submitting) {
      element('endpoint-status').textContent = info.message;
    }
  } catch {
    element('live-pi').textContent = '工作台状态接口不可达，Pi 状态未知。';
  } finally {
    setTimeout(monitorPi, 5000);
  }
}
monitorPi();

for (const [id, action] of [['recover-run', 'recover'], ['retry-missing', 'retry'], ['stop-run', 'stop']]) {
  const button = element(id);
  button.onclick = async () => {
    const run = runSelect.value;
    button.disabled = true;
    const feedback = element('recovery-feedback');
    feedback.textContent = {recover:'正在检查板端归档…', retry:'正在准备独立补跑批次…',
      stop:'正在请求停止并核对已完成记录…'}[action];
    try {
      const result = await submit(action, {run});
      if (runSelect.value === run) {
        await refreshRuns(result.id ?? run);
        feedback.textContent = result.message ?? '缺项补跑记录：' + result.id;
      }
    } catch (error) {
      if (runSelect.value === run) feedback.textContent =
        (action === 'stop' ? '尚未确认停止及回传，可重试。' : '') + error.message;
    } finally {
      if (id !== 'retry-missing' || runSelect.value === run) button.disabled = false;
    }
  };
}
connectPi.onclick = () => perform(async () => {
  connecting = true;
  updateDraft();
  updateTarget();
  try {
    await submit('pi', {});
  } finally {
    connecting = false;
    updateDraft();
    updateTarget();
  }
});
workbenchConfig.then(({canRun, defaultTarget}) => {
  if (canRun) targetSelect.add(new Option('自定义端点（CLI）', 'endpoint'));
  targetSelect.value = defaultTarget;
  configured = true;
  updateDraft();
  updateTarget();
}).catch(error => status(error.message));

read('/api/library').then(({prompts, questions}) => {
  for (const item of prompts) addOption('prompts', item);
  for (const item of questions) addOption('questions', item);
}).catch(error => status(error.message));
