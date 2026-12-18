// 控制登录页的密码显示和提交提示，防止重复提交登录表单。
(() => {
  'use strict';
  const form = document.querySelector('[data-login-form]');
  if (!form) return;
  const password = form.querySelector('[name="password"]');
  const toggle = form.querySelector('[data-password-toggle]');
  const submit = form.querySelector('[type="submit"]');
  const status = form.querySelector('[data-login-status]');
  let submitting = false;
  toggle.hidden = false;
  toggle.addEventListener('click', () => {
    const showing = password.type === 'password';
    password.type = showing ? 'text' : 'password';
    toggle.textContent = showing ? 'Hide password' : 'Show password';
    toggle.setAttribute('aria-pressed', String(showing));
  });
  form.addEventListener('submit', (event) => {
    if (submitting) { event.preventDefault(); return; }
    submitting = true;
    submit.disabled = true;
    submit.textContent = 'Signing in…';
    status.textContent = 'Checking your account…';
    form.setAttribute('aria-busy', 'true');
  });
  window.addEventListener('pageshow', () => {
    submitting = false;
    submit.disabled = false;
    submit.textContent = 'Log in';
    status.textContent = '';
    form.removeAttribute('aria-busy');
    password.type = 'password';
    toggle.textContent = 'Show password';
    toggle.setAttribute('aria-pressed', 'false');
  });
})();
