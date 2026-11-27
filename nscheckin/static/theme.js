'use strict';
/* 主题控制：system（跟随系统）/ light（日间）/ dark（夜间）
 *
 * 分工：
 *   - templates/_theme_boot.html 里的内联脚本在首帧前按偏好写好 <html data-theme>，避免闪白；
 *   - 本文件负责切换、持久化、监听系统主题变化，并同步所有 #theme-select。
 *
 * 偏好存 localStorage['ns-theme']；读不到/非法值一律回落到 system。
 */
(function () {
  const KEY = 'ns-theme';
  const VALID = ['system', 'light', 'dark'];
  const ICONS = { system: '🌗', light: '☀️', dark: '🌙' };
  const LABELS = { system: '跟随系统', light: '日间', dark: '夜间' };

  const mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

  function normalize(pref) {
    return VALID.indexOf(pref) >= 0 ? pref : 'system';
  }

  function get() {
    try {
      return normalize(localStorage.getItem(KEY));
    } catch (e) {
      return 'system';
    }
  }

  function resolve(pref) {
    const p = normalize(pref);
    if (p === 'light' || p === 'dark') return p;
    return mq && mq.matches ? 'dark' : 'light';
  }

  function syncControls(pref, theme) {
    const root = document.documentElement;
    root.dataset.themePref = pref;
    document.querySelectorAll('#theme-select').forEach((sel) => {
      if (sel.value !== pref) sel.value = pref;
    });
    document.querySelectorAll('.theme-switch').forEach((box) => {
      const icon = box.querySelector('.theme-icon');
      if (icon) icon.textContent = ICONS[pref] || ICONS.system;
      box.title = `主题：${LABELS[pref] || LABELS.system}（当前${theme === 'dark' ? '夜间' : '日间'}）`;
    });
  }

  function apply(pref) {
    const p = normalize(pref);
    const theme = resolve(p);
    document.documentElement.setAttribute('data-theme', theme);
    syncControls(p, theme);
    window.dispatchEvent(new CustomEvent('nsthemechange', { detail: { pref: p, theme: theme } }));
    return theme;
  }

  function set(pref) {
    const p = normalize(pref);
    try {
      localStorage.setItem(KEY, p);
    } catch (e) {
      /* 隐私模式禁用 localStorage：本次会话内仍然生效，只是不持久化 */
    }
    return apply(p);
  }

  function cycle() {
    const order = ['system', 'light', 'dark'];
    return set(order[(order.indexOf(get()) + 1) % order.length]);
  }

  // 只有「跟随系统」才响应系统主题变化；手动选定的模式必须稳定不跳
  if (mq) {
    const onSystemChange = () => {
      if (get() === 'system') apply('system');
    };
    if (mq.addEventListener) mq.addEventListener('change', onSystemChange);
    else if (mq.addListener) mq.addListener(onSystemChange); // Safari 13 及更早
  }

  function wire() {
    apply(get());
    document.querySelectorAll('#theme-select').forEach((sel) => {
      sel.addEventListener('change', () => set(sel.value));
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
  else wire();

  window.NSTheme = {
    KEY: KEY,
    VALID: VALID,
    get: get,
    set: set,
    apply: apply,
    resolve: resolve,
    cycle: cycle,
  };
})();
