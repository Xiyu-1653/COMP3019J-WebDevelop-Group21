// 异步提交书评的新增、编辑和删除操作，并更新评论列表、数量和平均分。
(() => {
  'use strict';

  const csrf = document.querySelector('meta[name="account-csrf-token"]')?.content || '';
  let reviewBusy = false;

  // 显示操作结果，会话过期时提供重新登录的入口。
  function feedback(node, message, loginUrl) {
    if (!node) return;
    node.textContent = message || '';
    if (loginUrl) {
      const link = document.createElement('a');
      link.href = loginUrl;
      link.textContent = ' Sign in again';
      node.append(link);
    }
  }

  function reviewId(review) {
    const id = Number(review && review.review_id);
    if (!Number.isInteger(id) || id < 1) return '';
    return String(id);
  }

  function endpoint(template, id) {
    return template.replace('/0/', `/${id}/`);
  }

  // 用服务端返回的书评数和平均分刷新页面。
  function updateSummary(count, average) {
    const node = document.querySelector('[data-review-summary]');
    if (!node || count == null) return;
    const noun = Number(count) === 1 ? 'review' : 'reviews';
    node.textContent = average == null ? `${count} ${noun}` : `${count} ${noun} · Average ${average} out of 5`;
  }

  // 根据列表中是否还有书评切换空白提示。
  function syncEmpty() {
    const empty = document.querySelector('[data-review-empty]');
    if (empty) empty.hidden = document.querySelectorAll('[data-review-card]').length > 0;
  }

  function hiddenInput(name, value) {
    const input = document.createElement('input');
    input.type = 'hidden';
    input.name = name;
    input.value = value;
    return input;
  }

  function ratingFields(selected) {
    const fieldset = document.createElement('fieldset');
    fieldset.className = 'rating-choices';
    const legend = document.createElement('legend');
    legend.textContent = 'Rating, from 1 to 5';
    fieldset.append(legend);
    for (let star = 1; star <= 5; star += 1) {
      const label = document.createElement('label');
      const input = document.createElement('input');
      input.type = 'radio';
      input.name = 'rating';
      input.value = String(star);
      input.required = true;
      input.checked = Number(selected) === star;
      label.append(input, document.createTextNode(` ${star}`));
      fieldset.append(label);
    }
    return fieldset;
  }

  function commentField(value) {
    const label = document.createElement('label');
    label.append(document.createTextNode('Comment'));
    const area = document.createElement('textarea');
    area.name = 'comment';
    area.maxLength = 1000;
    area.rows = 4;
    area.value = value || '';
    label.append(area);
    return label;
  }

  // 修改成功后同步更新书评内容和编辑表单。
  function applyReview(card, review) {
    if (!card || !review) return;
    const rating = card.querySelector('[data-review-rating]');
    const comment = card.querySelector('[data-review-comment]');
    const updated = card.querySelector('[data-review-updated]');
    if (rating) rating.textContent = `${review.rating} out of 5`;
    if (comment) comment.textContent = review.comment ? review.comment : 'No written comment.';
    if (updated) updated.textContent = review.updated_at || '';
    const area = card.querySelector('textarea[name="comment"]');
    if (area) area.value = review.comment || '';
    card.querySelectorAll('input[name="rating"]').forEach((input) => {
      input.checked = Number(input.value) === Number(review.rating);
    });
  }

  // 用 DOM 节点创建新书评，避免把评论正文当作 HTML 执行。
  function addReviewCard(review) {
    const list = document.querySelector('[data-review-list]');
    const id = reviewId(review);
    if (!list || !id) return;
    const card = document.createElement('article');
    card.className = 'library-panel review-card';
    card.dataset.reviewCard = '';
    card.dataset.reviewId = id;
    const heading = document.createElement('h2');
    heading.textContent = review.username || 'You';
    const rating = document.createElement('p');
    rating.dataset.reviewRating = '';
    rating.textContent = `${review.rating} out of 5`;
    const comment = document.createElement('p');
    comment.dataset.reviewComment = '';
    comment.textContent = review.comment ? review.comment : 'No written comment.';
    const posted = document.createElement('p');
    posted.className = 'review-meta';
    posted.append(document.createTextNode('Posted '));
    const created = document.createElement('span');
    created.dataset.reviewCreated = '';
    created.textContent = review.created_at || '';
    posted.append(created);
    const changed = document.createElement('p');
    changed.className = 'review-meta';
    changed.append(document.createTextNode('Updated '));
    const updated = document.createElement('span');
    updated.dataset.reviewUpdated = '';
    updated.textContent = review.updated_at || '';
    changed.append(updated);
    card.append(heading, rating, comment, posted, changed);

    const editUrl = list.dataset.editUrl;
    const deleteUrl = list.dataset.deleteUrl;
    if (editUrl && deleteUrl && csrf) {
      const edit = document.createElement('form');
      edit.className = 'account-form';
      edit.method = 'post';
      edit.action = endpoint(editUrl, id);
      edit.dataset.reviewEdit = '';
      edit.append(
        hiddenInput('csrf_token', csrf),
        hiddenInput('return_to', list.dataset.returnTo || 'title'),
        ratingFields(review.rating),
        commentField(review.comment),
      );
      const status = document.createElement('p');
      status.className = 'hint';
      status.dataset.reviewStatus = '';
      status.setAttribute('role', 'status');
      status.setAttribute('aria-live', 'polite');
      const save = document.createElement('button');
      save.type = 'submit';
      save.textContent = 'Save changes';
      edit.append(status, save);

      const remove = document.createElement('form');
      remove.method = 'post';
      remove.action = endpoint(deleteUrl, id);
      remove.dataset.reviewDelete = '';
      remove.append(
        hiddenInput('csrf_token', csrf),
        hiddenInput('return_to', list.dataset.returnTo || 'title'),
      );
      const button = document.createElement('button');
      button.type = 'submit';
      button.className = 'danger-button';
      button.textContent = 'Delete review';
      remove.append(button);
      card.append(edit, remove);
    }
    const empty = list.querySelector('[data-review-empty]');
    if (empty) list.insertBefore(card, empty.nextSibling);
    else list.prepend(card);
    syncEmpty();
  }

  // 随表单发送当前会话的令牌，并检查响应是否为 JSON。
  async function post(form) {
    const response = await fetch(form.action, {
      method: 'POST',
      body: new FormData(form),
      headers: { Accept: 'application/json', 'X-CSRF-Token': csrf },
    });
    const type = response.headers.get('content-type') || '';
    if (!type.includes('application/json')) throw new Error('Unexpected response');
    return { response, data: await response.json() };
  }

  // 只接管书评表单，上一次请求完成前阻止重复提交。
  document.addEventListener('submit', async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (!form.matches('[data-review-create], [data-review-edit], [data-review-delete]')) return;
    event.preventDefault();
    if (reviewBusy) return;
    reviewBusy = true;
    const button = form.querySelector('[type="submit"]');
    if (button && !button.dataset.label) button.dataset.label = button.textContent;
    const removing = form.hasAttribute('data-review-delete');
    if (button) {
      button.disabled = true;
      button.textContent = removing ? 'Deleting…' : 'Saving…';
    }
    form.setAttribute('aria-busy', 'true');
    const status = form.querySelector('[data-review-status]')
      || document.querySelector('[data-review-page-status]');
    feedback(status, removing ? 'Deleting your review…' : 'Saving your review…');
    let finished = false;
    try {
      const { response, data } = await post(form);
      if (!response.ok || !data.ok) {
        feedback(status, (data && data.message) || 'Could not update this review.', data && data.login_url);
        return;
      }
      const pageStatus = document.querySelector('[data-review-page-status]');
      if (form.hasAttribute('data-review-create')) {
        addReviewCard(data.review);
        updateSummary(data.review_count, data.average_rating);
        feedback(pageStatus, data.message);
        form.hidden = true;
        finished = true;
        return;
      }
      if (removing) {
        form.closest('[data-review-card]')?.remove();
        updateSummary(data.review_count, data.average_rating);
        syncEmpty();
        const createForm = document.querySelector('[data-review-create]');
        if (createForm) {
          createForm.hidden = false;
          createForm.removeAttribute('aria-busy');
          const publish = createForm.querySelector('[type="submit"]');
          if (publish) {
            publish.disabled = false;
            publish.textContent = publish.dataset.label || 'Publish review';
          }
          const area = createForm.querySelector('textarea');
          if (area) area.value = '';
          createForm.querySelectorAll('input[type="radio"]').forEach((input) => {
            input.checked = false;
          });
          const localStatus = createForm.querySelector('[data-review-status]');
          if (localStatus) localStatus.textContent = '';
          feedback(pageStatus, data.message);
        } else if (document.querySelector('[data-review-summary]')) {
          window.location.reload();
        } else {
          feedback(pageStatus, data.message);
        }
        finished = true;
        return;
      }
      applyReview(form.closest('[data-review-card]'), data.review);
      updateSummary(data.review_count, data.average_rating);
      feedback(status, data.message);
    } catch (_) {
      feedback(status, 'Could not confirm the result. Refresh the page before trying again.');
    } finally {
      reviewBusy = false;
      if (!finished && form.isConnected) {
        form.removeAttribute('aria-busy');
        if (button) {
          button.disabled = false;
          button.textContent = button.dataset.label || button.textContent;
        }
      }
    }
  });
})();
