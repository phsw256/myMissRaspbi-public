'use strict';

const byId = id => document.getElementById(id);
const labels = {pass:'通过', fail:'未通过', error:'出错', skipped:'跳过'};
let report = [];
let sequence = 0;

function append(parent, tag, text, className) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (className) el.className = className;
  parent.append(el);
  return el;
}

function differs(row) {
  return ['pass', 'fail'].includes(row.expected) && ['pass', 'fail'].includes(row.status)
    && row.expected !== row.status;
}

function draw() {
  const detail = byId('judge-detail');
  detail.replaceChildren();
  const choice = byId('judge-record').selectedOptions[0];
  if (!choice) {
    append(detail, 'p', '没有符合筛选条件的记录。');
    return;
  }
  const row = report[Number(choice.value)];
  append(detail, 'p', [row.id, row.sample_id || ('候选 ' + row.variant), row.judge_model || row.method]
    .filter(Boolean).join(' · '), 'context');
  append(detail, 'h2', '原题');
  append(detail, 'p', row.question || '此结果未附原题，本机也未匹配到对应运行记录。', 'question-original');
  append(detail, 'h3', '候选回答');
  append(detail, 'p', row.answer || '无最终回答', 'answer');
  append(detail, 'h3', '裁判判定 · ' + labels[row.status]);
  append(detail, 'p', row.reason || '未记录判定理由。');
  if (row.expected) {
    append(detail, 'h3', '校准预期 · ' + (labels[row.expected] || row.expected));
    if (row.reference_reason) append(detail, 'p', row.reference_reason);
  }
  const spec = row.eval;
  if (spec) {
    append(detail, 'h3', '评分依据');
    for (const [key, name] of [['rubric','评分要求'], ['analysis','题目剖析'], ['expected','规则目标']]) {
      if (typeof spec[key] === 'string') {
        append(detail, 'p', name, 'context');
        append(detail, 'p', spec[key]);
      }
    }
  }
  append(detail, 'p', [row.run, row.record && '记录 ' + row.record, row.graded_at].filter(Boolean).join(' · '), 'metrics');
}

function filter() {
  const select = byId('judge-record');
  const previous = select.value;
  const mode = byId('verdict-filter').value;
  select.replaceChildren();
  report.forEach((row, index) => {
    if (mode !== 'all' && !(mode === 'disagree' ? differs(row) : mode === row.status)) return;
    const title = [row.id, row.sample_id || row.variant, labels[row.status], differs(row) && '与预期不一致'];
    select.add(new Option(title.filter(Boolean).join(' · '), index));
  });
  if (previous && [...select.options].some(option => option.value === previous)) select.value = previous;
  else select.selectedIndex = select.length ? 0 : -1;
  select.disabled = !select.length;
  const comparable = report.filter(row => ['pass', 'fail'].includes(row.expected) && ['pass', 'fail'].includes(row.status));
  const comparison = comparable.length ? ` · ${comparable.length} 条可核对预期，其中 ${report.filter(differs).length} 条不一致` : '';
  byId('report-count').textContent = `${report.length} 条判定${comparison} · 当前显示 ${select.length} 条`;
  draw();
}

async function openReport(file) {
  const request = ++sequence;
  byId('report-error').textContent = '';
  try {
    const options = file ? {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({file:await file.text()})} : {};
    const response = await fetch('/api/judge-report', options);
    const rows = await response.json();
    if (!response.ok) throw Error(rows.error || '读取失败');
    if (request !== sequence) return;
    report = rows;
    byId('report-title').textContent = file ? file.name : 'RuozhiBench · 星影校准样例';
    byId('calibration').hidden = !file;
    byId('verdict-filter').value = 'all';
    byId('judge-record').replaceChildren();
    filter();
  } catch (error) {
    if (request === sequence) byId('report-error').textContent = '无法打开报告：' + error.message;
  }
}

byId('report-file').onchange = event => {
  const file = event.target.files[0];
  if (file) openReport(file);
  event.target.value = '';
};
byId('calibration').onclick = () => openReport();
byId('verdict-filter').onchange = filter;
byId('judge-record').onchange = draw;
openReport();
