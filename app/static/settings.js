(() => {
  'use strict';
  const form = document.querySelector('[data-password-form]');
  if (!form) return;
  const submit = form.querySelector('[type="submit"]');
  const status = form.querySelector('[data-password-status]');
  let submitting = false;

  form.addEventListener('submit', (event) => {
    if (submitting) {
      event.preventDefault();
      return;
    }
    submitting = true;
    submit.disabled = true;
    submit.textContent = 'Updating…';
    if (status) status.textContent = 'Checking your password…';
    form.setAttribute('aria-busy', 'true');
  });

  window.addEventListener('pageshow', () => {
    submitting = false;
    if (!submit) return;
    submit.disabled = false;
    submit.textContent = 'Update password';
    if (status) status.textContent = '';
    form.removeAttribute('aria-busy');
  });
})();
