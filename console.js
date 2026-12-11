const el = id => document.getElementById(id);
const csrf = document.querySelector('meta[name=csrf]').content;
const basePath = document.querySelector('meta[name="base-path"]').content;
const hosted = document.body.dataset.hosted === "true";
const githubLoginEnabled = document.body.dataset.githubLogin === "true";
let state = null;
let identity = {login: null, admin: false};
let review = null;
let branches = [];
let reviewRequest = 0;
let running = false;
let fetching = false;

function message(text, isError = false) {
  el('message').textContent = text;
  el('message').dataset.error = String(isError);
}

async function request(path, data) {
  const response = await fetch(basePath + path, data === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

function controls() {
  const locked = running || !state || !identity.admin;
  el('stage').disabled = locked || Boolean(state?.candidate) || !review?.approved || !review?.merged;
  el('publish').disabled = locked || !state?.candidate || state.percent !== 0;
  el('advance').disabled = locked || !state?.candidate || ![5, 25].includes(state.percent);
  el('pause').disabled = locked || !state?.percent;
  el('promote').disabled = locked || !state?.candidate || state.percent !== 50;
  el('rollback').disabled = locked || !el('release').value;
}

function renderIdentity() {
  document.body.dataset.authorized = String(identity.admin);
  if (hosted && !identity.admin) el('liveLink').hidden = true;
  el('identity').textContent = identity.login
    ? identity.login + (identity.admin ? ' · 业务仓库管理员' : ' · 只读，当前账号无仓库管理员权限')
    : '尚未验证 GitHub 身份。发布与回滚仅限业务仓库管理员。';
  el('login').hidden = Boolean(identity.login) || !githubLoginEnabled;
  el('loginForm').hidden = Boolean(identity.login) || githubLoginEnabled;
  el('logout').hidden = !identity.login;
  controls();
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
  const candidate = state.releases.find(release => release.id === state.candidate);
  el('candidate').textContent = candidate ? candidate.id + ' · ' + candidate.branch : '—';
  el('percent').textContent = state.percent + '%';
  el('samples').textContent = state.metrics.requests + ' / ' + state.metrics.errors;
  el('advance').textContent = state.percent === 5 ? '推进至 25%' : state.percent === 25 ? '推进至 50%' : '推进下一档';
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
  if (fetching || (hosted && !identity.admin)) return;
  fetching = true;
  try {
    render(await request('/api/status'));
  } catch (error) {
    message(error.message, true);
    state = null;
    controls();
  } finally {
    fetching = false;
  }
}

async function selectBranch() {
  const id = ++reviewRequest;
  const selected = branches.find(branch => branch.name === el('branch').value);
  review = null;
  el('prLink').hidden = true;
  controls();
  if (!selected?.pr) {
    el('review').textContent = selected ? '此分支尚无面向发布分支的 PR，请先在 GitHub 创建。' : '请选择一个分支。';
    return;
  }
  el('review').textContent = '正在读取 PR 审批…';
  try {
    const result = await request('/api/review/' + selected.pr);
    if (id !== reviewRequest) return;
    review = result;
    el('prLink').href = review.url;
    el('prLink').hidden = false;
    const summary = '#' + review.number + ' ' + review.title + ' · ' + review.files + ' 个文件 · +' + review.additions + ' / −' + review.deletions;
    const approval = review.approved
      ? '已审批：' + review.reviewers.join('、') + (review.merged ? ' · 已合并' : ' · 等待合并')
      : review.blocked ? '有待解决的变更请求' : '当前提交等待有权限的审阅者审批';
    el('review').textContent = summary + ' · ' + approval;
  } catch (error) {
    if (id === reviewRequest) el('review').textContent = error.message;
  }
  controls();
}

async function loadBranches() {
  el('refreshBranches').disabled = true;
  try {
    const selected = el('branch').value;
    branches = await request('/api/branches');
    el('branch').replaceChildren(new Option('选择分支', ''), ...branches.map(branch =>
      new Option(branch.name + (branch.pr ? ' · PR #' + branch.pr : ''), branch.name)));
    el('branch').value = branches.some(branch => branch.name === selected) ? selected : '';
    await selectBranch();
  } catch (error) {
    el('review').textContent = error.message;
  } finally {
    el('refreshBranches').disabled = false;
  }
}

async function submit(action, value = '') {
  if (running || !identity.admin) return;
  running = true;
  controls();
  message('正在提交操作');
  try {
    await request('/api/action', {action, value});
    await refresh();
  } catch (error) {
    running = false;
    message(error.message, true);
    controls();
  }
}

el('loginForm').addEventListener('submit', async event => {
  event.preventDefault();
  el('tokenLogin').disabled = true;
  const token = el('token').value.trim();
  el('token').value = '';
  try {
    identity = await request('/api/login', {token});
    renderIdentity();
    await Promise.all([loadBranches(), refresh()]);
  } catch (error) {
    message(error.message, true);
  } finally {
    el('tokenLogin').disabled = false;
  }
});
el('logout').addEventListener('click', async () => {
  try {
    await request('/api/logout', {});
    identity = {login: null, admin: false};
    renderIdentity();
  } catch (error) {
    message(error.message, true);
  }
});
el('branch').addEventListener('change', selectBranch);
el('refreshBranches').addEventListener('click', loadBranches);
el('stage').addEventListener('click', () => { if (review) submit('stage', String(review.number)); });
el('rollbackForm').addEventListener('submit', event => {
  event.preventDefault();
  const target = el('release').value;
  if (target && confirm('将生产服务回滚至 ' + target + '？')) submit('rollback', target);
});
el('release').addEventListener('change', controls);
el('advance').addEventListener('click', () => submit('advance'));
el('pause').addEventListener('click', () => submit('pause'));
el('publish').addEventListener('click', () => {
  if (state?.candidate && confirm('将候选版本 ' + state.candidate + ' 发布到 5% 线上流量？')) submit('publish');
});
el('promote').addEventListener('click', () => {
  if (state?.candidate && confirm('将候选版本 ' + state.candidate + ' 全量发布？')) submit('promote');
});

const pageUrl = new URL(window.location.href);
const loginResult = pageUrl.searchParams.get('login');
const loginErrors = {
  cancelled: '已取消 GitHub 授权。',
  denied: '当前 GitHub 账号没有业务仓库管理员权限。',
  expired: 'GitHub 登录请求已失效，请重新登录。',
  unavailable: '暂时无法完成 GitHub 登录，请稍后重试。',
  unconfigured: '管理员尚未配置 GitHub 登录。',
};
if (loginResult) {
  pageUrl.searchParams.delete('login');
  window.history.replaceState(null, '', pageUrl);
  if (Object.hasOwn(loginErrors, loginResult)) message(loginErrors[loginResult], true);
}

request('/api/access').then(result => {
  identity = result;
  renderIdentity();
  if (!hosted || identity.admin) return Promise.all([loadBranches(), refresh()]);
}).catch(error => message(error.message, true));
setInterval(refresh, 4000);
