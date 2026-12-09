'use strict';

const CSRF = window.NS_CSRF || '';
let STATE = { accounts: [], settings: {}, schedule: {}, runs: [] };

const RESULT_TEXT = {
  success: '签到成功',
  already: '今日已签到',
  invalid: 'Cookie 失效',
  forbidden: '被 Cloudflare 拦截',
  blocked: 'IP 被风控，稍后重试',
  fail: '签到失败',
  error: '执行异常',
  skip: '已跳过',
};

const $ = (sel, root) => (root || document).querySelector(sel);
const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

function esc(value) {
  return String(value == null ? '' : value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}

function toast(message, isError) {
  const el = $('#toast');
  el.textContent = message;
  el.hidden = false;
  el.className = 'toast' + (isError ? ' error' : ' ok');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, 6000);
}

async function api(path, form) {
  const body = new FormData();
  if (form) {
    for (const [k, v] of Object.entries(form)) {
      if (v !== undefined && v !== null) body.append(k, v);
    }
  }
  const resp = await fetch(path, {
    method: 'POST',
    headers: { 'X-CSRF-Token': CSRF },
    body,
  });
  if (resp.status === 401) { location.href = '/login'; return { ok: false }; }
  try { return await resp.json(); } catch (e) { return { ok: false, message: '响应异常' }; }
}

function showCodeRow(holder, mode, otpSession, hint, email) {
  const row = holder.querySelector('.acc-code');
  if (!row) return;
  row.hidden = false;
  row.dataset.mode = mode;
  row.dataset.otpSession = otpSession || '';
  row.dataset.email = email || '';
  row.dataset.emailSent = '';
  row.querySelector('.code-hint').textContent = hint || '';
  row.querySelector('.code-status').textContent = '';
  const isSms = mode === 'sms';
  const isOtp = mode === 'otp';
  const isEmail = mode === 'email';
  const input = row.querySelector('.code-input');
  input.hidden = isSms; // 短信是「你发出去」，没有要填的码
  input.value = '';
  // 长度绝不能限制：NodeSeek 邮箱验证码是长串（2026-10-18 实测 >12 位）。
  // 这里再兜一次 removeAttribute，防止浏览器缓存了旧 HTML/旧 JS 组合。
  input.removeAttribute('maxlength');
  // 手机端键盘按通道切换：TOTP 是纯数字，邮箱码可能是长串字母数字
  input.setAttribute('inputmode', isOtp ? 'numeric' : 'text');
  // 二次验证的码可能是验证器给的，也可能是发到邮箱的：占位语把两种都说清
  input.placeholder = isOtp ? '验证器动态码 / 邮箱验证码' : '邮箱验证码';
  const submit = row.querySelector('[data-act="submit-code"]');
  submit.hidden = isSms;
  submit.textContent = isOtp ? '提交动态码' : '提交邮箱验证码';
  row.querySelector('[data-act="sms-check"]').hidden = !isSms;
  // 二次验证也可能落到邮箱：给就地发码入口（用的是账号/上游给的同一个邮箱）
  row.querySelector('[data-act="send-email"]').hidden = !isOtp;
  const resend = row.querySelector('[data-act="email-code"]');
  resend.hidden = !isEmail;
  // 重新进入流程时必须清掉上一轮的发码倒计时：否则按钮文案会被旧定时器每秒覆写成
  // 「重新发送(58s)」，与提示语「点『发送邮箱验证码』」对不上（2026-10-16 实测）。
  if (resend._timer) {
    clearInterval(resend._timer);
    resend._timer = null;
  }
  resend.disabled = false;
  resend.textContent = '发送邮箱验证码';
  row.querySelector('[data-act="alt-sms"]').hidden = !isOtp;
  if (!isSms) input.focus();
  return row;
}

function startCooldown(button, seconds, label) {
  if (button._timer) {          // 上一轮的倒计时必须先停掉，否则它会每秒覆写按钮文案
    clearInterval(button._timer);
    button._timer = null;
  }
  let left = seconds;
  const reset = label || button.textContent;
  button.disabled = true;
  button.textContent = `重新发送(${left}s)`;
  const timer = setInterval(() => {
    left -= 1;
    if (left <= 0) {
      clearInterval(timer);
      button._timer = null;
      button.disabled = false;
      button.textContent = reset;
      return;
    }
    button.textContent = `重新发送(${left}s)`;
  }, 1000);
  button._timer = timer;
}

// ---------------- 登录方式（对应 NodeSeek 的三条登录通道）----------------
const LOGIN_MODES = {
  password: { tag: '密码登录', button: '账号密码登录', act: 'relogin' },
  email: { tag: '邮箱验证码', button: '发送邮箱验证码', act: 'email-code' },
  sms: { tag: '短信验证', button: '短信验证登录', act: 'sms-start' },
};

const MODE_HINTS = {
  password: '账号密码：正常直接登录；若账号开了二次验证，面板会当场弹出小窗口补验证码 —— 验证器 2FA 码直接填，若验证码是发到邮箱的，窗口里点「发送邮箱验证码」收码再填；也支持改用短信验证。',
  email: '邮箱动态验证码：点卡片上的按钮，面板自动打码发码，你从注册邮箱取码填回即可。',
  sms: '短信动态验证：点卡片上的按钮拿到 4 位挑战码，需要你用该手机号把短信发到上游号码（是「你发出去」，不是「收码」），面板自动检测。',
};

const FIELD_RULES = {
  password: { username: true, password: true, phone: false },
  email: { username: true, password: false, phone: false },
  sms: { username: false, password: false, phone: true },
};

function applyModeFields() {
  const form = $('#account-form');
  const mode = form.login_mode.value;
  const rule = FIELD_RULES[mode] || FIELD_RULES.password;
  $('#field-username').hidden = !rule.username;
  $('#field-password').hidden = !rule.password;
  $('#field-phone').hidden = !rule.phone;
  $('#mode-hint').textContent = MODE_HINTS[mode] || '';
}

const SMS_TIMERS = new Map();

function stopSmsPolling(key) {
  const t = SMS_TIMERS.get(key);
  if (t) {
    clearInterval(t);
    SMS_TIMERS.delete(key);
  }
}

// 短信是反向验证：轮询上游是否已收到该手机号发来的挑战短信（5 秒 × 12 次，与站点原逻辑一致）
function startSmsPolling(holder, id, times, interval) {
  const row = holder.querySelector('.acc-code');
  if (!row) return;
  const key = String(id);
  stopSmsPolling(key);
  let n = 0;
  const first = row.querySelector('[data-act="sms-check"]');
  first.disabled = true;
  row.querySelector('.code-status').textContent = `等待短信到达… 0/${times}`;
  SMS_TIMERS.set(key, setInterval(async () => {
    n += 1;
    const res = await api(`/api/accounts/${id}/sms-check`);
    // 每拍重新找当前页面上的节点；找不到（卡片已被重画/删除）就跳过这一拍
    const row = document.querySelector('.account[data-id="' + id + '"] .acc-code');
    if (!row) {
      if (n >= times) stopSmsPolling(key); // 节点一直找不到时，到次数也要收掉定时器
      return;
    }
    const status = row.querySelector('.code-status');
    const checkBtn = row.querySelector('[data-act="sms-check"]');
    if (res.ok) {
      stopSmsPolling(key);
      status.textContent = '已通过';
      toast(res.message || '登录成功', false);
      row.hidden = true;
      await loadState();
      return;
    }
    if (res.need_restart) {
      stopSmsPolling(key);
      status.textContent = res.message || '挑战已过期，请重新开始';
      checkBtn.disabled = false;
      return;
    }
    status.textContent = `等待短信到达… ${n}/${times}${res.message ? ' · ' + res.message : ''}`;
    if (n >= times) {
      stopSmsPolling(key);
      status.textContent = '未检测到该短信：确认已发出后点「开始检测」重试';
      checkBtn.disabled = false;
    }
  }, interval * 1000));
}

async function doRelogin(holder, id, button) {
  const old = button.textContent;
  button.disabled = true;
  button.textContent = '登录中…';
  const res = await api(`/api/accounts/${id}/relogin`);
  button.disabled = false;
  button.textContent = old;
  const email = res.email || '';
  if (res.need2fa) {
    // 二次验证：码可能来自验证器，也可能是发到邮箱的 —— 两种都给入口，别只摆一个输入框
    toast('需要二次验证：请补验证码', true);
    showCodeRow(
      holder,
      'otp',
      res.otp_session || '',
      res.message ||
        `需要二次验证：验证器动态码直接填；若该账号的验证码是发到邮箱的，点「发送邮箱验证码」` +
          `${email ? '（发到 ' + email + '）' : ''}，收码后填入`,
      email
    );
    return;
  }
  if (res.need_email) {
    // 上游直接要求邮箱验证（忘记 2FA 的兜底）：就地摆好发码入口，用户一键继续
    toast(res.message || '上游要求邮箱验证', true);
    showCodeRow(holder, 'email', '', res.message || '', email);
    return;
  }
  toast(res.message || (res.ok ? '完成' : '失败'), !res.ok);
  await loadState();
}

async function doEmailCode(holder, id, button) {
  const old = button.textContent;
  button.disabled = true;
  button.textContent = '发送中…';
  const res = await api(`/api/accounts/${id}/email-code`);
  toast(res.message || (res.ok ? '已发送' : '发送失败'), !res.ok);
  if (res.ok) {
    // 发码成功 ⇒ 本行改成「邮箱验证码」形态（提交按钮随之改走邮箱验码接口）
    const row = showCodeRow(
      holder,
      'email',
      '',
      `验证码已发送到 ${res.email || '注册邮箱'}，请查收邮箱（含垃圾邮件箱）后填入提交`,
      res.email || ''
    );
    if (row) row.dataset.emailSent = '1';
    const resend = row && row.querySelector('[data-act="email-code"]');
    if (resend) resend.textContent = '重新发送';
    startCooldown(button, 60, old);
  } else {
    button.disabled = false;
    button.textContent = old;
  }
}

async function doSmsStart(holder, id) {
  const res = await api(`/api/accounts/${id}/sms-start`);
  if (!res.ok) {
    toast(res.message || '无法开始短信验证', true);
    return;
  }
  toast(res.message || '已生成挑战码，面板会自动检测', false);
  showCodeRow(
    holder,
    'sms',
    '',
    `用「${res.phone}」把短信内容「${res.sms_text}」发送到 ${res.receiver}（注意：是你要发出去，不是收码），发完面板自动检测`
  );
  // 关键信息（号码 / 短信正文 / 接收号）用 <code> 高亮，避免在长句里看错；值均经 esc() 转义
  const hintEl = holder.querySelector('.acc-code .code-hint');
  if (hintEl) {
    hintEl.innerHTML =
      `用「<code>${esc(res.phone)}</code>」把短信内容「<code>${esc(res.sms_text)}</code>」` +
      `发送到 <code>${esc(res.receiver)}</code>（注意：是你要发出去，不是收码），发完面板自动检测`;
  }
  startSmsPolling(holder, id, res.poll_times || 12, res.poll_interval || 5);
}

function cookieTag(acc) {
  if (!acc.has_cookie) return '<span class="tag warn">尚未登录</span>';
  return acc.cookie_ok ? '<span class="tag ok">已登录</span>' : '<span class="tag warn">登录待更新</span>';
}

// 装饰：卡片头像取备注名/用户名的首字符
function avatarChar(acc) {
  const name = String(acc.label || acc.username || '#').trim();
  return (Array.from(name)[0] || '#').toUpperCase();
}

function renderAccounts() {
  const wrap = $('#account-list');
  const list = STATE.accounts || [];
  $('#account-empty').hidden = list.length > 0;
  // 重画前先记下所有已展开的验证码行，画完后按账号 id 写回
  const savedCodes = $$('.account', wrap).map((card) => {
    const row = card.querySelector('.acc-code');
    if (!row || row.hidden) return null;
    const input = row.querySelector('.code-input');
    const hint = row.querySelector('.code-hint');
    const status = row.querySelector('.code-status');
    return {
      id: card.dataset.id,
      mode: row.dataset.mode || '',
      otpSession: row.dataset.otpSession || '',
      email: row.dataset.email || '',
      emailSent: row.dataset.emailSent || '',
      value: input ? input.value : '',
      hintHtml: hint ? hint.innerHTML : '',
      statusText: status ? status.textContent : '',
    };
  }).filter(Boolean);
  wrap.innerHTML = list.map((acc) => {
    const signText = acc.mode === 'lucky' ? '运气签到' : '固定签到';
    const lm = LOGIN_MODES[acc.login_mode] || LOGIN_MODES.password;
    const last = acc.last_run_at
      ? `${esc(acc.last_run_at)} · ${RESULT_TEXT[acc.last_result] || esc(acc.last_result) || '—'}${acc.last_message ? ' · ' + esc(acc.last_message) : ''}`
      : '尚未执行';
    const tags = [
      `<span class="tag">${signText}</span>`,
      `<span class="tag">${lm.tag}</span>`,
      cookieTag(acc),
      acc.tg_enabled ? `<span class="tag ok">TG 通知已开</span>` : '<span class="tag">TG 未开</span>',
      acc.tg_enabled && acc.tg_only_fail ? '<span class="tag">仅失败通知</span>' : '',
      acc.login_mode === 'password'
        ? (acc.has_password ? '' : '<span class="tag warn">缺密码（无法自动续期）</span>')
        : '<span class="tag">需人工续期</span>',
      acc.today_ok ? '<span class="tag ok">今日已签</span>' : '<span class="tag warn">今日未签</span>',
      acc.enabled ? '' : '<span class="tag warn">已停用</span>',
    ].filter(Boolean).join('');

    return `
      <div class="account${acc.enabled ? '' : ' disabled'}${acc.today_ok ? ' is-done' : ' is-pending'}" data-id="${acc.id}">
        <div class="acc-avatar" aria-hidden="true">${esc(avatarChar(acc))}</div>
        <div class="acc-main">
          <div class="acc-name">${esc(acc.label || acc.username || ('#' + acc.id))}
            ${acc.username ? `<span class="muted">@${esc(acc.username)}</span>` : ''}
          </div>
          <div class="acc-tags">${tags}</div>
          <div class="acc-last muted">最近：${last}</div>
        </div>
        <div class="acc-actions">
          <button data-act="checkin">立即签到</button>
          <button class="ghost" data-act="${lm.act}">${lm.button}</button>
          <button class="ghost" data-act="test-tg">测试 TG</button>
          <button class="ghost" data-act="edit">编辑</button>
          <button class="ghost danger" data-act="delete">删除</button>
        </div>
        <div class="acc-code" hidden data-mode="" data-otp-session="" data-email="" data-email-sent="">
          <span class="code-hint muted"></span>
          <!-- 不加 maxlength：NodeSeek 的邮箱验证码是长串（2026-10-18 实测 >12 位），
               写死长度会把码截断导致永远验不过。inputmode 由 showCodeRow 按通道切换。 -->
          <input class="code-input" type="text" inputmode="text" autocomplete="one-time-code"
                 spellcheck="false" autocapitalize="off" placeholder="验证码">
          <span class="code-status muted"></span>
          <button data-act="submit-code">提交验证码</button>
          <button class="ghost" data-act="send-email" hidden>发送邮箱验证码</button>
          <button class="ghost" data-act="email-code" hidden>重新发送</button>
          <button class="ghost" data-act="sms-check" hidden>开始检测</button>
          <button class="ghost" data-act="alt-sms" hidden>改用短信验证</button>
          <button class="ghost" data-act="cancel-code">取消</button>
        </div>
      </div>`;
  }).join('');

  // 写回：找不到对应账号（已被删除）就丢掉
  savedCodes.forEach((s) => {
    const card = $$('.account', wrap).find((c) => c.dataset.id === String(s.id));
    const row = card && card.querySelector('.acc-code');
    if (!row) return;
    const isSms = s.mode === 'sms';
    const isOtp = s.mode === 'otp';
    const isEmail = s.mode === 'email';
    row.dataset.mode = s.mode;
    row.dataset.otpSession = s.otpSession;
    row.dataset.email = s.email;
    row.dataset.emailSent = s.emailSent;
    row.querySelector('.code-hint').innerHTML = s.hintHtml;
    row.querySelector('.code-status').textContent = s.statusText;
    const input = row.querySelector('.code-input');
    input.value = s.value;
    input.hidden = isSms;
    input.removeAttribute('maxlength');
    input.setAttribute('inputmode', isOtp ? 'numeric' : 'text');
    input.placeholder = isOtp ? '验证器动态码 / 邮箱验证码' : '邮箱验证码';
    const submit = row.querySelector('[data-act="submit-code"]');
    submit.hidden = isSms;
    submit.textContent = isOtp ? '提交动态码' : '提交邮箱验证码';
    row.querySelector('[data-act="sms-check"]').hidden = !isSms;
    row.querySelector('[data-act="send-email"]').hidden = !isOtp;
    const resend = row.querySelector('[data-act="email-code"]');
    resend.hidden = !isEmail;
    if (s.emailSent) resend.textContent = '重新发送';
    row.querySelector('[data-act="alt-sms"]').hidden = !isOtp;
    // 短信轮询仍在跑时，「开始检测」保持禁用
    if (isSms && SMS_TIMERS.has(String(s.id))) row.querySelector('[data-act="sms-check"]').disabled = true;
    row.hidden = false;
  });
}

function renderRuns() {
  const tbody = $('#runs-table tbody');
  tbody.innerHTML = (STATE.runs || []).map((r) => `
    <tr>
      <td class="nowrap">${esc(r.ts)}</td>
      <td>${esc(r.label || r.username || ('#' + r.account_id))}</td>
      <td>${r.mode === 'lucky' ? '运气' : '固定'}</td>
      <td class="${r.result === 'success' || r.result === 'already' ? 'ok-text' : 'warn-text'}">${RESULT_TEXT[r.result] || esc(r.result)}</td>
      <td>${esc(r.message)}</td>
      <td>${r.tg_message_id ? '已送达 ' + esc(r.tg_message_id) : '—'}</td>
    </tr>`).join('');
}

function fillSettings() {
  const s = STATE.settings || {};
  const form = $('#settings-form');
  form.schedule_mode.value = s.schedule_mode || 'fixed';
  form.fixed_time.value = s.fixed_time || '';
  form.window_start.value = s.window_start || '';
  form.window_end.value = s.window_end || '';
  form.solver_type.value = s.solver_type || 'none';
  form.solver_base.value = s.solver_base || '';
  form.solver_client_key.value = '';
  form.solver_client_key.placeholder = s.has_solver_key ? '已配置，留空则不修改' : '未配置';
  form.catch_up.checked = !!s.catch_up;
  form.solver_advanced.checked = !!s.solver_advanced;
}

function scheduleBadge() {
  const sc = STATE.schedule || {};
  const bits = (sc.jobs || []).map((j) => (j.id === 'daily' ? '下次 ' + j.next : null)).filter(Boolean);
  $('#schedule-badge').textContent = `排程：${sc.desc || '—'}${bits.length ? ' · ' + bits.join(' · ') : ''}`;
}

// 装饰：顶部概览数字，只读 STATE，不发请求
function renderStats() {
  const set = (id, html) => { const el = document.getElementById(id); if (el) el.innerHTML = html; };
  const list = STATE.accounts || [];
  const total = list.length;
  const enabled = list.filter((a) => a.enabled).length;
  const done = list.filter((a) => a.today_ok).length;
  const loggedIn = list.filter((a) => a.has_cookie && a.cookie_ok).length;
  set('stat-accounts', `${total}<small>个</small>`);
  set('stat-accounts-sub', total ? `启用 ${enabled} · 停用 ${total - enabled}` : '尚未添加');
  set('stat-today', `${done}<small>/ ${total}</small>`);
  const today = document.getElementById('stat-today');
  if (today) today.className = 'stat-value' + (total && done >= total ? ' is-ok' : (total ? ' is-warn' : ''));
  const bar = document.getElementById('stat-today-bar');
  if (bar) bar.style.width = total ? `${Math.round((done / total) * 100)}%` : '0%';
  set('stat-login', `${loggedIn}<small>/ ${total} 正常</small>`);
  const bad = total - loggedIn;
  set('stat-login-sub', bad > 0 ? `${bad} 个需要重新登录` : (total ? '全部登录有效' : '—'));
  const sc = STATE.schedule || {};
  const job = (sc.jobs || []).find((j) => j.id === 'daily');
  const m = job && /(\d{4})-(\d{2})-(\d{2})[ T](\d{2}:\d{2})/.exec(String(job.next || ''));
  set('stat-next', m ? esc(m[4]) + `<small>${esc(m[2] + '-' + m[3])}</small>` : '—');
  set('stat-next-sub', esc(sc.desc || '未排程'));
}

function render() {
  renderStats();
  renderAccounts();
  renderRuns();
  fillSettings();
  scheduleBadge();
}

async function loadState() {
  const resp = await fetch('/api/state');
  if (resp.status === 401) { location.href = '/login'; return; }
  STATE = await resp.json();
  render();
}

function showForm(acc) {
  const form = $('#account-form');
  form.hidden = false;
  form.id.value = acc ? acc.id : '';
  $('#form-title').textContent = acc ? '编辑账号' : '添加账号';
  form.label.value = acc ? acc.label : '';
  form.login_mode.value = acc ? acc.login_mode : 'password';
  form.username.value = acc ? acc.username : '';
  form.password.value = '';
  form.password.placeholder = acc && acc.has_password ? '已配置，留空则不修改' : '登录密码（加密存储）';
  form.phone.value = acc ? acc.phone : '';
  form.mode.value = acc ? acc.mode : 'fixed';
  form.tg_bot_token.value = '';
  form.tg_bot_token.placeholder = acc && acc.has_tg_token ? '已配置，留空则不修改' : '123456:ABC…';
  form.tg_chat_id.value = acc ? acc.tg_chat_id : '';
  form.enabled.checked = acc ? acc.enabled : true;
  form.tg_enabled.checked = acc ? acc.tg_enabled : false;
  form.tg_only_fail.checked = acc ? acc.tg_only_fail : false;
  applyModeFields();
  form.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

document.addEventListener('click', async (ev) => {
  const button = ev.target.closest('[data-act]');
  if (!button) return;
  const holder = ev.target.closest('.account');
  if (!holder) return;
  const id = holder.dataset.id;
  const act = button.dataset.act;

  if (act === 'checkin' || act === 'test-tg') {
    button.disabled = true;
    const old = button.textContent;
    button.textContent = '执行中…';
    const res = await api(`/api/accounts/${id}/${act === 'checkin' ? 'checkin' : 'test-tg'}`);
    button.disabled = false;
    button.textContent = old;
    toast(res.message || (res.ok ? '完成' : '失败'), !res.ok);
    await loadState();
    return;
  }

  // 三种登录方式各走一个入口；二次验证行里的「发码 / 改用短信」复用同一实现
  if (act === 'relogin') { await doRelogin(holder, id, button); return; }
  if (act === 'email-code' || act === 'send-email') { await doEmailCode(holder, id, button); return; }
  if (act === 'sms-start' || act === 'alt-sms') { await doSmsStart(holder, id); return; }
  if (act === 'sms-check') { startSmsPolling(holder, id, 12, 5); return; }

  if (act === 'submit-code') {
    const row = holder.querySelector('.acc-code');
    if (!row) return;
    const input = row.querySelector('.code-input');
    // 长码从邮件里复制出来常夹换行/空格；邮箱码本身不含空白，统一清掉再提交
    const code = (input.value || '').trim().replace(/\s+/g, '');
    input.value = code;
    if (!code) { toast('请先填写验证码', true); return; }
    button.disabled = true;
    const old = button.textContent;
    button.textContent = '提交中…';
    const res = row.dataset.mode === 'otp'
      ? await api(`/api/accounts/${id}/otp`, { otp_code: code, otp_session: row.dataset.otpSession || '' })
      : await api(`/api/accounts/${id}/email-login`, { code });
    button.disabled = false;
    button.textContent = old;
    toast(res.message || (res.ok ? '完成' : '失败'), !res.ok);
    if (res.ok) {
      input.value = '';
      row.hidden = true;
      await loadState();
      return;
    }
    // 上游要求邮箱验证 / 动态码过期：前者就地切成邮箱码形态（发码入口就在旁边），
    // 后者收起本行，避免用户反复重试同一个死码
    if (res.need_email) {
      row.dataset.otpSession = '';
      input.value = '';
      showCodeRow(holder, 'email', '', res.message || '', res.email || '');
      return;
    }
    if (res.otp_expired) {
      row.hidden = true;
      row.dataset.otpSession = '';
      input.value = '';
    }
    return;
  }

  if (act === 'cancel-code') {
    const row = holder.querySelector('.acc-code');
    if (row) {
      row.hidden = true;
      row.dataset.otpSession = '';
      row.querySelector('.code-input').value = '';
      row.querySelector('.code-status').textContent = '';
    }
    stopSmsPolling(id); // 取消时同时停掉短信轮询，避免后台空转
    return;
  }

  if (act === 'edit') {
    showForm(STATE.accounts.find((a) => String(a.id) === String(id)));
    return;
  }

  if (act === 'delete') {
    const acc = STATE.accounts.find((a) => String(a.id) === String(id));
    if (!confirm(`确认删除「${(acc && acc.label) || id}」？签到记录一并删除。`)) return;
    const res = await api(`/api/accounts/${id}/delete`);
    toast(res.message || '已删除', !res.ok);
    await loadState();
  }
});

$('#btn-add').addEventListener('click', () => showForm(null));
$('#form-login-mode').addEventListener('change', applyModeFields);
$('#btn-cancel').addEventListener('click', () => { $('#account-form').hidden = true; });
// 弹窗体验：Esc 关闭（等同点「取消」）
document.addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape' && !$('#account-form').hidden) $('#account-form').hidden = true;
});
$('#btn-refresh').addEventListener('click', async () => { await loadState(); toast('已刷新'); });

$('#btn-run-all').addEventListener('click', async () => {
  if (!confirm('立即对所有启用账号执行签到？')) return;
  const btn = $('#btn-run-all');
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '执行中…';
  const res = await api('/api/run-all');
  btn.disabled = false;
  btn.textContent = old;
  toast(res.message || '完成', !res.ok);
  await loadState();
});

$('#account-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const form = ev.target;
  const payload = {
    label: form.label.value,
    login_mode: form.login_mode.value,
    username: form.username.value,
    password: form.password.value,
    phone: form.phone.value,
    mode: form.mode.value,
    tg_bot_token: form.tg_bot_token.value,
    tg_chat_id: form.tg_chat_id.value,
    enabled: form.enabled.checked ? '1' : '0',
    tg_enabled: form.tg_enabled.checked ? '1' : '0',
    tg_only_fail: form.tg_only_fail.checked ? '1' : '0',
  };
  const id = form.id.value;
  const res = await api(id ? `/api/accounts/${id}` : '/api/accounts', payload);
  toast(res.message || (res.ok ? '已保存' : '保存失败'), !res.ok);
  if (res.ok) {
    form.hidden = true;
    await loadState();
  }
});

$('#settings-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const form = ev.target;
  const res = await api('/api/settings', {
    schedule_mode: form.schedule_mode.value,
    fixed_time: form.fixed_time.value,
    window_start: form.window_start.value,
    window_end: form.window_end.value,
    solver_type: form.solver_type.value,
    solver_base: form.solver_base.value,
    solver_client_key: form.solver_client_key.value,
    solver_advanced: form.solver_advanced.checked ? '1' : '0',
    catch_up: form.catch_up.checked ? '1' : '0',
  });
  toast(res.message || (res.ok ? '已保存' : '保存失败'), !res.ok);
  if (res.ok) await loadState();
});

$('#password-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const form = ev.target;
  const res = await api('/api/admin-password', {
    current_password: form.current_password.value,
    new_password: form.new_password.value,
  });
  toast(res.message || (res.ok ? '已更新' : '更新失败'), !res.ok);
  if (res.ok) form.reset();
});

loadState();
