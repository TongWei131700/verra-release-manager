const el = id => document.getElementById(id);
const csrf = document.querySelector('meta[name=csrf]').content;
let state = null;
let running = false;
let fetching = false;

function message(text, isError = false) {
  el('message').textContent = text;
  el('message').dataset.error = String(isError);
}

function controls() {
  el('stage').disabled = running || !state || Boolean(state.candidate);
  el('publish').disabled = running || !state?.candidate;
  el('advance').disabled = running || !state?.candidate || state.percent >= 50;
  el('pause').disabled = running || !state?.percent;
  el('rollback').disabled = running || !el('release').value;
}

function render(data) {
  if (data.state) state = data.state;
  running = Boolean(data.job?.running);
  el('project').textContent = data.project;
  el('liveLink').href = data.url;
  el('liveLink').hidden = false;
  if (data.job) message(data.job.message, data.job.ok === false);
  if (!state) return controls();
  el('stable').textContent = state.stable;
  el('candidate').textContent = state.candidate || '—';
  el('percent').textContent = state.percent + '%';
  el('samples').textContent = state.metrics.requests + ' / ' + state.metrics.errors;
  const selected = el('release').value;
  const targets = state.releases.filter(release => release.id !== state.stable || state.candidate);
  el('release').replaceChildren(new Option('选择已部署版本', ''), ...targets.map(release =>
    new Option(release.id + (release.branch ? ' · ' + release.branch : ''), release.id)));
  el('release').value = targets.some(release => release.id === selected) ? selected : '';
  const rows = state.history.slice(-8).reverse().map(record => {
    const row = document.createElement('li');
    row.textContent = new Date(record.at * 1000).toLocaleString('zh-CN') + ' · ' + record.action + ' · ' + record.target + ' · ' + record.percent + '%';
    return row;
  });
  el('history').replaceChildren(...rows);
  el('empty').hidden = rows.length > 0;
  controls();
}

async function refresh() {
  if (fetching) return;
  fetching = true;
  try {
    const response = await fetch('/api/status');
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    render(data);
  } catch (error) {
    message(error.message, true);
    state = null;
    controls();
  } finally {
    fetching = false;
  }
}

async function submit(action, value = '') {
  if (running) return;
  running = true;
  controls();
  message('正在提交操作');
  try {
    const response = await fetch('/api/action', {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
      body: JSON.stringify({action, value}),
    });
    if (!response.ok) throw new Error((await response.json()).error);
    await refresh();
  } catch (error) {
    running = false;
    message(error.message, true);
    controls();
  }
}

el('stageForm').addEventListener('submit', event => { event.preventDefault(); submit('stage', el('sha').value.trim()); });
el('rollbackForm').addEventListener('submit', event => {
  event.preventDefault();
  const target = el('release').value;
  if (target && confirm('将生产服务回滚至 ' + target + '？')) submit('rollback', target);
});
el('release').addEventListener('change', controls);
el('advance').addEventListener('click', () => submit('advance'));
el('pause').addEventListener('click', () => submit('pause'));
el('publish').addEventListener('click', () => {
  if (state?.candidate && confirm('将候选版本 ' + state.candidate + ' 发布到线上？')) submit('publish');
});
refresh();
setInterval(refresh, 4000);
