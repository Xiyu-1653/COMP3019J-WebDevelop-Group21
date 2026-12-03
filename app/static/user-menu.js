// Open the account menu under the username and close it on outside clicks.
(function () {
  'use strict';

  function init() {
    var menu = document.getElementById('user-menu');
    var toggle = document.getElementById('user-menu-toggle');
    var panel = document.getElementById('user-menu-panel');
    if (!menu || !toggle || !panel) {
      return;
    }

    function setOpen(open) {
      menu.classList.toggle('is-open', open);
      toggle.setAttribute('aria-expanded', String(open));
      panel.hidden = !open;
    }

    function refreshUnread() {
      var url = menu.dataset.unreadUrl;
      if (!url || typeof window.fetch !== 'function') {
        return;
      }
      window.fetch(url, {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
        cache: 'no-store'
      }).then(function (response) {
        return response.ok ? response.json() : null;
      }).then(function (data) {
        if (data && typeof data.unread === 'number') {
          menu.classList.toggle('has-unread', data.unread > 0);
        }
      }).catch(function () {
        // Keep the server-rendered indicator if the refresh fails.
      });
    }

    toggle.addEventListener('click', function (event) {
      event.stopPropagation();
      var opening = panel.hidden;
      setOpen(opening);
      if (opening) {
        refreshUnread();
      }
    });

    // The browser may restore this page from its cache (Back button) with an
    // old red dot. Refresh the count so the indicator matches the server.
    window.addEventListener('pageshow', function (event) {
      if (event.persisted) {
        refreshUnread();
      }
    });

    document.addEventListener('click', function (event) {
      if (!panel.hidden && !menu.contains(event.target)) {
        setOpen(false);
      }
    });

    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && !panel.hidden) {
        setOpen(false);
        toggle.focus();
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
