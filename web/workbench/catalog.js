'use strict';

function distinct(values) {
  return [...new Set(values.filter(Boolean))];
}

function showCatalog({questions, counts, updated_at, reviews}) {
  element('recovery-actions').hidden = true;
  element('stop-run').hidden = true;
  element('group-note').textContent = '';
  element('workspace').hidden = !questions.length;
  if (!updated_at) {
    element('summary').textContent = '点击「刷新记录」从 PC 上的推理记录生成总题集。';
    return;
  }
  element('summary').textContent = `${counts.questions} 道题 · ${counts.answers} 份不同回答 · ` +
    `${counts.successful} 次成功，${counts.failed} 次失败 · 更新于 ${new Date(updated_at).toLocaleString()}`;
  const systems = distinct(questions.map(q => q.system));
  const systemLabels = new Map(systems.map((system, i) => [system, 'S' + (i + 1)]));
  const scenarios = distinct(questions.flatMap(q => q.sources.map(s => s.description.scenario)));
  for (const [select, values] of [[presetSelect, systems], [scenarioSelect, scenarios]]) {
    const previous = select.value;
    select.options.length = 1;
    for (const value of values) {
      select.add(new Option(select === presetSelect ? systemLabels.get(value) + ' · ' + value : value, value));
    }
    select.value = values.includes(previous) ? previous : '';
  }
  const saved = new Map(reviews.map(r => [r.question + '/' + r.variant, r]));
  function label(q) {
    return [systemLabels.get(q.system), q.sources[0].question_id, q.sources[0].description.question].join(' · ');
  }
  function render(q) {
    element('question-extras').replaceChildren();
    element('question-heading').textContent = q?.sources[0].description.question ?? '没有匹配的题目';
    element('question-meta').textContent = q ? distinct(q.sources.map(s => s.description.scenario)).join(' / ') : '';
    element('purpose').textContent = q ? '系统提示 · ' + q.system : '';
    const notes = element('question-note');
    notes.textContent = q ? distinct(q.sources.flatMap(s => [s.description.purpose, s.description.note,
      s.group_note, s.candidate_note])).join('\n') : '';
    notes.hidden = !notes.textContent;
    element('input-detail').hidden = !q;
    element('sent-input').replaceChildren(node('pre', q?.user ?? ''));
    const results = element('results');
    results.replaceChildren();
    if (!q) return;
    for (const [index, answer] of q.answers.entries()) {
      const sources = q.sources.filter(s => s.answer_id === answer.id);
      const card = node('article', '', 'result');
      card.append(node('h3', '回答 ' + (index + 1)), node('p', answer.model, 'context'),
        node('p', answer.answer, 'answer'));
      for (const s of sources.filter(s => s.review)) {
        const r = s.review;
        const value = [r.score && r.score + ' 分', r.starred && '重点', r.note].filter(Boolean).join(' · ');
        card.append(node('p', `原明评（${s.run} / ${s.question_id} / ${s.variant}） ${value}`, 'note'));
      }
      card.append(reviewEditor(catalogRun, q.id, answer.id, saved.get(q.id + '/' + answer.id)),
        catalogSources(sources, '查看回答来源'));
      results.append(card);
    }
    const failures = q.sources.filter(s => !s.answer_id);
    if (failures.length) results.append(catalogSources(failures, '查看失败记录'));
  }
  browseQuestions(questions, (q, query) => (!presetSelect.value || q.system === presetSelect.value)
    && (!scenarioSelect.value || q.sources.some(s => s.description.scenario === scenarioSelect.value))
    && (q.user.toLowerCase().includes(query) || q.sources.some(s => s.question_id.toLowerCase().includes(query))),
  label, render, true);
}

function catalogSources(sources, caption) {
  const details = node('details', '');
  details.append(node('summary', `${caption}（${sources.length}）`));
  for (const s of sources) {
    const title = node('p', `${s.run} / ${s.question_id} / ${s.variant} · 第 ${s.record} 条`, 'context');
    const info = [s.description.question, s.description.scenario, s.description.purpose, s.description.note,
      s.group_note, s.candidate_note, s.error].filter(Boolean).join('\n');
    details.append(title, node('p', info, 'note'));
    details.append(questionExtras(s.description));
    if (s.reasoning_content) details.append(thoughtDetail(s.reasoning_content));
  }
  return details;
}
