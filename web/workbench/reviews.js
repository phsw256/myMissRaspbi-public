'use strict';

const reviewStates = new Map();
const reviewPrefix = 'myMissRaspbi:admin-review:v1:';

function reviewDraft(key) {
  try {
    const changes = JSON.parse(localStorage.getItem(reviewPrefix + key)) ?? {};
    if ('preference' in changes) {
      if (!('score' in changes)) changes.score = {like: 4, dislike: 2}[changes.preference] ?? null;
      delete changes.preference;
    }
    return changes;
  }
  catch { return {}; }
}

function keepReviewDraft(key, changes) {
  try {
    if (Object.keys(changes).length) localStorage.setItem(reviewPrefix + key, JSON.stringify(changes));
    else localStorage.removeItem(reviewPrefix + key);
  } catch { /* The server save remains available without browser storage. */ }
}

async function saveReview(state) {
  if (state.saving || !Object.keys(state.changes).length) return;
  clearTimeout(state.timer);
  state.saving = true;
  state.report();
  const changes = {...state.changes};
  try {
    const response = await fetch('/api/reviews', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({...state.identity, changes}),
    });
    if (!response.ok) throw new Error((await response.json()).error);
    for (const [name, value] of Object.entries(changes)) {
      if (state.changes[name] === value) delete state.changes[name];
    }
    keepReviewDraft(state.key, state.changes);
    state.error = '';
  } catch (error) {
    state.error = error.message || '明评暂时无法保存。';
  } finally {
    state.saving = false;
    state.report();
  }
  if (!state.error) saveReview(state);
}

function reviewEditor(run, question, variant, saved) {
  const key = JSON.stringify([run, question, variant]);
  if (!reviewStates.has(key)) {
    const changes = reviewDraft(key);
    reviewStates.set(key, {
      key, identity: {run, question, variant}, changes,
      value: {score: null, note: '', starred: false, ...saved, ...changes},
      saving: false, error: '',
    });
  }
  const state = reviewStates.get(key);
  const editor = node('fieldset', '', 'admin-review');
  editor.append(node('legend', '管理员明评'));
  const options = node('div', '', 'review-options');
  const rating = [1, 2, 3, 4, 5, null].map(value => {
    const button = node('button', value === null ? '未评' : value + ' 分');
    button.type = 'button';
    button.onclick = () => update('score', value, true);
    options.append(button);
    return [button, value];
  });
  const starLabel = node('label', '', 'review-star');
  const star = document.createElement('input');
  star.type = 'checkbox';
  star.checked = state.value.starred;
  star.onchange = () => update('starred', star.checked, true);
  starLabel.append(star, ' 重点');
  options.append(starLabel);
  const noteLabel = node('label', '说明');
  const note = document.createElement('textarea');
  note.rows = 2;
  note.maxLength = 10000;
  note.value = state.value.note;
  note.oninput = () => update('note', note.value, false);
  note.onblur = () => saveReview(state);
  noteLabel.append(note);
  const status = node('span', '', 'context');
  status.setAttribute('role', 'status');
  const retry = node('button', '重试保存');
  retry.type = 'button';
  retry.onclick = () => saveReview(state);
  editor.append(options, noteLabel, status, retry);

  state.report = () => {
    status.textContent = state.error || (state.saving ? '正在保存…' :
      Object.keys(state.changes).length ? '等待保存…' : '');
    retry.hidden = !state.error;
  };

  function renderRating() {
    for (const [button, value] of rating) button.setAttribute('aria-pressed', String(value === state.value.score));
  }

  function update(field, value, now) {
    state.value[field] = state.changes[field] = value;
    state.error = '';
    keepReviewDraft(key, state.changes);
    renderRating();
    state.report();
    clearTimeout(state.timer);
    if (now) saveReview(state);
    else state.timer = setTimeout(() => saveReview(state), 300);
  }

  renderRating();
  state.report();
  if (!state.error) saveReview(state);
  return editor;
}
