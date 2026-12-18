// 控制用户名下方的账户菜单，在用户点击菜单外部时收起菜单。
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

    toggle.addEventListener('click', function (event) {
      event.stopPropagation();
      setOpen(panel.hidden);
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
