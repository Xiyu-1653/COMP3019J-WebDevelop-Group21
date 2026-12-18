// 异步处理续借和通知已读操作，刷新未读数时忽略过时的响应。
(() => {
  'use strict';
  const script = document.currentScript;
  const countUrl = script.dataset.noticeCountUrl;
  const csrf = document.querySelector('meta[name="account-csrf-token"]')?.content || '';

  function feedback(node, message, loginUrl) {
    if (!node) return;
    node.textContent = message;
    if (loginUrl) {
      const link = document.createElement('a');
      link.href = loginUrl;
      link.textContent = ' Sign in again';
      node.append(link);
    }
  }

  let unreadGeneration = 0;

  function refreshCount() {
    return loadUnreadCount();
  }

  async function loadUnreadCount() {
    if (!countUrl) return;
    const generation = ++unreadGeneration;
    try {
      const response = await fetch(countUrl, { headers: { Accept: 'application/json' }, cache: 'no-store' });
      if (generation !== unreadGeneration) return;
      if (!response.ok) throw new Error('Count unavailable');
      const data = await response.json();
      if (generation !== unreadGeneration) return;
      document.querySelectorAll('[data-unread-count]').forEach(badge => {
        badge.hidden = data.unread === 0;
        badge.textContent = String(data.unread);
        badge.setAttribute('aria-label', `${data.unread} unread notices`);
      });
      document.querySelectorAll('[data-unread-total]').forEach(node => { node.textContent = String(data.unread); });
    } catch (_) {
      if (generation !== unreadGeneration) return;
      document.querySelectorAll('[data-unread-count]').forEach(badge => {
        badge.hidden = false;
        badge.textContent = '?';
        badge.setAttribute('aria-label', 'Unread count unavailable; open notices to retry');
      });
    }
  }

  // Read on load, after a notice action, and when the reader returns to this
  // tab. There is no background timer, so an idle session can still expire.
  refreshCount();
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') refreshCount();
  });

  async function post(form) {
    const response = await fetch(form.action, {
      method: 'POST', body: new FormData(form),
      headers: { Accept: 'application/json', 'X-CSRF-Token': csrf },
    });
    if (response.redirected || !response.headers.get('content-type')?.includes('application/json')) {
      throw new Error('Unexpected response');
    }
    return { response, data: await response.json() };
  }

  document.querySelectorAll('[data-renew-form]').forEach(form => {
    let busy = false;
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const button = form.querySelector('[type="submit"]');
      if (busy || button.disabled) return;
      busy = true;
      button.disabled = true;
      button.textContent = 'Renewing…';
      form.setAttribute('aria-busy', 'true');
      const row = form.closest('[data-loan-row]');
      const due = row.querySelector('[data-loan-due]');
      const oldDate = due.textContent.trim();
      const status = row.querySelector('[data-renew-feedback]');
      feedback(status, 'Checking renewal eligibility…');
      let retryable = false;
      try {
        const { response, data } = await post(form);
        if (response.ok && data.ok) {
          if (data.due_at) due.textContent = data.due_at;
          row.querySelector('[data-loan-state]').textContent = 'On loan · Renewed';
          button.textContent = 'Renewed';
          feedback(status, data.due_at
            ? `Renewed. Previously shown due date: ${oldDate}. New due date: ${data.due_at}.`
            : `${data.message} Refresh your loans to see the latest due date.`);
        } else {
          retryable = !data.uncertain && response.status !== 401 && response.status !== 403;
          button.textContent = 'Renew';
          feedback(status, data.message || 'Could not renew this loan.', data.login_url);
        }
      } catch (_) {
        button.textContent = 'Check loan status';
        feedback(status, 'Could not confirm the result. Refresh your loans before retrying.');
      } finally {
        busy = false;
        form.removeAttribute('aria-busy');
        if (retryable) button.disabled = false;
      }
    });
  });

  let noticeBusy = false;
  document.querySelectorAll('[data-notice-form]').forEach(form => {
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (noticeBusy) return;
      noticeBusy = true;
      const buttons = Array.from(document.querySelectorAll('[data-notice-form] button'));
      buttons.forEach(button => { button.disabled = true; });
      form.setAttribute('aria-busy', 'true');
      const status = document.querySelector('[data-account-feedback]');
      feedback(status, 'Updating notices…');
      try {
        const { response, data } = await post(form);
        feedback(status, data.message || 'Could not update notices.', data.login_url);
        if (response.ok && data.ok) {
          const cards = form.hasAttribute('data-read-all')
            ? document.querySelectorAll('[data-notice-card]') : [form.closest('[data-notice-card]')];
          cards.forEach(card => {
            card.classList.remove('is-unread');
            card.querySelector('[data-notice-state]').textContent = 'Read';
            card.querySelector('[data-notice-form]')?.remove();
          });
          if (form.hasAttribute('data-read-all')) form.remove();
          await refreshCount();
        }
      } catch (_) {
        feedback(status, 'Could not confirm the update. Refresh notices to check their status.');
      } finally {
        noticeBusy = false;
        form.removeAttribute('aria-busy');
        buttons.forEach(button => { button.disabled = false; });
      }
    });
  });

  const filters = document.querySelector('[data-fee-filters]');
  if (filters) {
    filters.hidden = false;
    filters.addEventListener('click', event => {
      const button = event.target.closest('[data-fee-filter]');
      if (!button) return;
      const selected = button.dataset.feeFilter;
      let count = 0;
      document.querySelectorAll('[data-fee-row]').forEach(row => {
        row.hidden = selected !== 'all' && row.dataset.feeStatus !== selected;
        if (!row.hidden) count++;
      });
      filters.querySelectorAll('button').forEach(item => item.setAttribute('aria-pressed', String(item === button)));
      document.querySelector('[data-fee-status]:not([data-fee-row])').textContent = count
        ? `Showing ${count} ${selected === 'all' ? '' : selected + ' '}${count === 1 ? 'charge' : 'charges'}.`
        : 'No charges match this filter.';
    });
  }
})();
