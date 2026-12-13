// ============== API Keys ==============
// Keys set here persist to the shared store file and are applied to the
// process environment; the value is write-only in the UI (only a masked form
// is ever returned).
async function refreshKeys() {
    const body = document.getElementById('keys-body');
    if (!body) return;
    try {
        const data = await api.getKeys();
        renderKeys(data);
    } catch (e) {
        body.innerHTML = `<div class="empty-state"><div class="text-error">${escapeHtml(e.message)}</div></div>`;
    }
}

function keySourceLabel(source) {
    if (source === 'environment') return t('keys.sourceEnv');
    if (source === 'store') return t('keys.sourceStore');
    return t('keys.sourceUnset');
}

function renderKeys(data) {
    const body = document.getElementById('keys-body');
    const keys = data.keys || [];
    const hint = document.getElementById('keys-store-path');
    if (hint) {
        hint.textContent = data.store_path || '';
        hint.style.display = data.store_path ? '' : 'none';
    }
    if (keys.length === 0) {
        body.innerHTML = `
            <div class="empty-state">
                <div class="empty-state-icon">${t('keys.empty')}</div>
                <div class="empty-state-text">${t('keys.emptyHint')}</div>
            </div>`;
        return;
    }
    body.innerHTML = `
        <div class="table-container">
        <table class="keys-table">
            <thead>
                <tr>
                    <th data-i18n="keys.name">${t('keys.name')}</th>
                    <th data-i18n="keys.value">${t('keys.value')}</th>
                    <th data-i18n="keys.source">${t('keys.source')}</th>
                    <th data-i18n="keys.usedBy">${t('keys.usedBy')}</th>
                    <th></th>
                </tr>
            </thead>
            <tbody>
                ${keys.map((key) => `
                    <tr>
                        <td><code title="${escapeHtml(key.name)}">${escapeHtml(key.name)}</code></td>
                        <td><span class="text-muted">${key.configured ? escapeHtml(key.masked) : t('keys.sourceUnset')}</span></td>
                        <td><span class="badge badge-neutral">${escapeHtml(keySourceLabel(key.source))}</span></td>
                        <td>${(key.required_by || []).slice(0, 3).map((name) =>
                            `<button class="source-tool-chip" title="${escapeHtml(name)}" onclick="showToolDetailModal('${escapeJsAttr(name)}')">${escapeHtml(name)}</button>`
                        ).join(' ')}</td>
                        <td class="keys-actions">
                            <button class="btn btn-secondary btn-sm"
                                    onclick="editKey('${escapeJsAttr(key.name)}')"
                                    data-i18n="keys.replace">${t('keys.replace')}</button>
                            ${key.stored ? `<button class="btn btn-danger btn-sm"
                                    onclick="removeKey('${escapeJsAttr(key.name)}')"
                                    data-i18n="keys.delete">${t('keys.delete')}</button>` : ''}
                        </td>
                    </tr>`).join('')}
            </tbody>
        </table>
        </div>`;
}

async function saveKeyForm() {
    const nameInput = document.getElementById('key-name');
    const valueInput = document.getElementById('key-value');
    const name = nameInput.value.trim();
    const value = valueInput.value.trim();
    if (!name || !value) {
        showToast(t('keys.required'), 'error');
        return;
    }
    try {
        await api.setKey(name, value);
        valueInput.value = '';
        nameInput.value = '';
        showToast(t('keys.saved', { name }), 'success');
        refreshKeys();
    } catch (e) {
        showToast(e.message, 'error');
    }
}

async function editKey(name) {
    const value = await new Promise((resolve) => {
        if (typeof showPrompt === 'function') {
            showPrompt(t('keys.replace'), t('keys.enterValue', { name }), resolve);
        } else {
            resolve(window.prompt(t('keys.enterValue', { name })));
        }
    });
    if (!value || !value.trim()) return;
    try {
        await api.setKey(name, value.trim());
        showToast(t('keys.saved', { name }), 'success');
        refreshKeys();
    } catch (e) {
        showToast(e.message, 'error');
    }
}

async function removeKey(name) {
    const ok = await new Promise((resolve) => {
        if (typeof showConfirm === 'function') {
            showConfirm(t('keys.delete'), t('keys.confirmDelete', { name }), () => resolve(true), 'danger');
        } else {
            resolve(window.confirm(t('keys.confirmDelete', { name })));
        }
    });
    if (!ok) return;
    try {
        await api.deleteKey(name);
        showToast(t('keys.deleted', { name }), 'success');
        refreshKeys();
    } catch (e) {
        showToast(e.message, 'error');
    }
}
