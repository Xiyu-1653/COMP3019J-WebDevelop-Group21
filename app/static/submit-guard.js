// Stop a form from being submitted twice while its request is in flight.
// This is a UX guard only: the server's state checks, transactions and
// database constraints remain the real protection against duplicates.
(function () {
  'use strict';

  var RETRY_AFTER_MS = 15000;

  function controlLabel(control) {
    return control.tagName === 'INPUT' ? control.value : control.textContent;
  }

  function setControlLabel(control, label) {
    if (control.tagName === 'INPUT') {
      control.value = label;
    } else {
      control.textContent = label;
    }
  }

  function findSubmitButton(form, submitter) {
    if (submitter && submitter.form === form) {
      return submitter;
    }
    return form.querySelector('button[type="submit"], input[type="submit"]');
  }

  function restore(control) {
    if (!control || !control.dataset.submitting) {
      return;
    }
    control.disabled = false;
    setControlLabel(control, control.dataset.originalLabel || controlLabel(control));
    delete control.dataset.submitting;
    delete control.dataset.originalLabel;
  }

  document.addEventListener('submit', function (event) {
    var form = event.target;
    var button = findSubmitButton(form, event.submitter);

    // A form-level handler (for example the "Cancel selected" confirmation)
    // may have cancelled this submission; leave the form untouched.
    if (event.defaultPrevented) {
      return;
    }

    // The first request is still pending: ignore Enter-key or programmatic
    // re-submissions until the page navigates or the fallback timer fires.
    if (form.dataset.submitting === 'true') {
      event.preventDefault();
      return;
    }

    if (!button || button.disabled) {
      return;
    }

    form.dataset.submitting = 'true';
    button.dataset.submitting = 'true';
    button.dataset.originalLabel = controlLabel(button);
    button.disabled = true;
    setControlLabel(button, 'Submitting…');

    window.setTimeout(function () {
      // The page did not navigate, so the request failed or never answered.
      // Let the user try again.
      delete form.dataset.submitting;
      restore(button);
    }, RETRY_AFTER_MS);
  });

  // When the browser restores this page from its cache (for example after a
  // network error page and pressing Back), re-enable anything still marked
  // as submitting.
  window.addEventListener('pageshow', function (event) {
    if (!event.persisted) {
      return;
    }
    document.querySelectorAll('form[data-submitting="true"]').forEach(function (form) {
      delete form.dataset.submitting;
    });
    document.querySelectorAll(
      'button[data-submitting="true"], input[data-submitting="true"]'
    ).forEach(restore);
  });
})();
