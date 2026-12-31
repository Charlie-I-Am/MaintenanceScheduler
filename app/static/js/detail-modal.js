(function () {
  const STATUS_BADGES = {
    overdue:   ['Overdue',   'bg-danger'],
    due_soon:  ['Due Soon',  'bg-warning text-dark'],
    completed: ['Completed', 'bg-secondary'],
    scheduled: ['Scheduled', 'bg-success'],
  };

  const csrfToken = () =>
    (document.querySelector('meta[name="csrf-token"]') || {}).content || '';

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  // Read-only list helpers (built with textContent, never innerHTML)
  function renderTaskList(container, tasks) {
    container.replaceChildren();
    if (!tasks.length) { container.append(el('span', 'text-muted', 'No tasks yet')); return; }
    tasks.forEach(t => {
      const row = el('div', 'd-flex align-items-center gap-2 mb-1');
      const b = STATUS_BADGES[t.status] || ['—', 'bg-light text-dark'];
      const link = el('a', 'text-decoration-none', t.title);
      link.href = `/tasks/${t.id}/edit`;
      row.append(el('span', 'badge ' + b[1], b[0]), link,
                 el('span', 'text-muted small', '· due ' + t.next_due_date));
      container.append(row);
    });
  }

  function renderEquipmentList(container, items) {
    container.replaceChildren();
    if (!items.length) { container.append(el('span', 'text-muted', 'No equipment in this group yet')); return; }
    items.forEach(i => {
      const row = el('div', 'mb-1');
      const link = el('a', 'text-decoration-none', i.name);
      link.href = `/equipment/${i.id}/edit`;
      row.append(link, el('span', 'text-muted small ms-2', i.category));
      container.append(row);
    });
  }

  function renderStatusBadge(container, status) {
    const b = STATUS_BADGES[status] || ['—', 'bg-light text-dark'];
    container.replaceChildren(el('span', 'badge ' + b[1], b[0]));
  }

  window.createDetailModal = function (cfg) {
    const modalEl = document.getElementById(cfg.modalId);
    const statusEl = modalEl.querySelector('[data-role="save-status"]');
    let currentId = null;
    let currentData = null;
    let needsRefresh = false;

    // Created lazily: Bootstrap's script loads after page content.
    const getModal = () => bootstrap.Modal.getOrCreateInstance(modalEl);

    function setSaveStatus(msg, isError) {
      statusEl.textContent = msg || '';
      statusEl.className = 'small me-auto ' + (isError ? 'text-danger' : 'text-muted');
    }

    function renderDisplay(row, data) {
      const def = cfg.fields[row.dataset.field];
      const raw = row.dataset.raw;
      const text = def.display ? def.display(raw, data) : raw;
      const valueEl = row.querySelector('.field-value');
      valueEl.textContent = text || def.empty || '—';
      valueEl.classList.toggle('text-muted', !text && !!def.empty);
    }

    function populate(data) {
      currentData = data;
      Object.keys(cfg.fields).forEach(field => {
        const row = modalEl.querySelector(`.field-row[data-field="${field}"]`);
        const v = data[field];
        row.dataset.raw = (v === null || v === undefined) ? '' : String(v);
        renderDisplay(row, data);
      });
      if (cfg.onPopulate) cfg.onPopulate(data, modalEl);
      setSaveStatus('');
    }

    function open(id) {
      currentData = null;
      currentId = id;
      setSaveStatus('Loading…');
      fetch(`${cfg.baseUrl}/${id}/data`)
        .then(r => { if (!r.ok) throw new Error(); return r.json(); })
        .then(data => { if (id === currentId) populate(data); })
        .catch(() => setSaveStatus('Could not load details.', true));
      getModal().show();
    }

    function restoreDisplay(row, input) {
      const valueEl = el('div', 'field-value flex-grow-1');
      input.replaceWith(valueEl);
      renderDisplay(row, currentData);
    }

    function saveField(row, input) {
      const field = row.dataset.field;
      const value = input.value;
      if (value === row.dataset.raw) { restoreDisplay(row, input); return; }

      setSaveStatus('Saving…');
      fetch(`${cfg.baseUrl}/${currentId}/update-field`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
        body: JSON.stringify({ field, value }),
      })
        .then(r => r.json().then(data => ({ ok: r.ok, data })))
        .then(({ ok, data }) => {
          restoreDisplay(row, input);
          if (!ok) { setSaveStatus(data.error || 'Could not save.', true); return; }
          needsRefresh = true;
          populate(data);
          setSaveStatus('Saved');
          setTimeout(() => setSaveStatus(''), 1500);
        })
        .catch(() => { restoreDisplay(row, input); setSaveStatus('Could not save (network error).', true); });
    }

    function startEdit(valueEl) {
      const row = valueEl.closest('.field-row');
      const def = cfg.fields[row.dataset.field];
      const raw = row.dataset.raw;
      let input;

      if (def.type === 'textarea') {
        input = el('textarea', 'form-control form-control-sm');
        input.rows = 3;
        input.value = raw;
      } else if (def.type === 'select') {
        input = el('select', 'form-select form-select-sm');
        def.options.forEach(o => {
          const opt = el('option', null, o.label);
          opt.value = o.value;
          opt.selected = (o.value === raw);
          input.append(opt);
        });
      } else {
        input = el('input', 'form-control form-control-sm');
        input.type = def.inputType || 'text';
        if (def.min != null) input.min = def.min;
        input.value = raw;
      }

      valueEl.replaceWith(input);
      input.focus();
      if (input.select && def.type === 'text') input.select();

      let settled = false;
      input.addEventListener('blur', () => {
        if (settled) return;
        settled = true;
        saveField(row, input);
      });
      input.addEventListener('keydown', e => {
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); settled = true; restoreDisplay(row, input); }
        else if (e.key === 'Enter' && def.type !== 'textarea') { e.preventDefault(); input.blur(); }
      });
      // Selects save immediately on change (no need to click away)
      if (def.type === 'select') input.addEventListener('change', () => input.blur());
    }

    // Delegated, so it survives the value element being swapped out
    modalEl.addEventListener('dblclick', e => {
      const valueEl = e.target.closest('.field-value');
      const row = valueEl && valueEl.closest('.field-row');
      if (currentData && row && cfg.fields[row.dataset.field]) startEdit(valueEl);
    });

    document.querySelectorAll(cfg.cardSelector).forEach(card => {
      card.addEventListener('click', e => {
        // Default ignores links/buttons/forms; pages can override (tasks use '.actions-col')
        if (e.target.closest(cfg.ignoreSelector || 'a, button, form')) return;
        if (e.target.closest('a')) e.preventDefault(); // e.g. task title link opens the modal
        open(card.dataset.id);
      });
    });

    modalEl.addEventListener('hidden.bs.modal', () => {
      if (needsRefresh) window.location.reload();
    });
  };

  window.createDetailModal.renderTaskList = renderTaskList;
  window.createDetailModal.renderEquipmentList = renderEquipmentList;
  window.createDetailModal.renderStatusBadge = renderStatusBadge;
})();