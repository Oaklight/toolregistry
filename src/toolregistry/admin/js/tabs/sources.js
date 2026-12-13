// ============== Sources ==============
// The panel can be opened focused on one source type, which is how the Tools
// and Namespaces panels link here; the filter is cleared from the banner.
let _sourceFocus = null;

function focusSources(type) {
    _sourceFocus = type || null;
    switchTab('sources');
    refreshSources();
}

function showToolsFromSourceButton(button) {
    const namespace = button.dataset.namespace || '';
    gotoTools({
        source: button.dataset.source || '',
        namespace: namespace === 'default' ? '' : namespace,
    });
}

function clearSourceFocus() {
    _sourceFocus = null;
    refreshSources();
}

async function refreshSources() {
    try {
        const data = await api.getSources();
        renderSources(data.sources || [], data.source_status || [], data.config_writable);
    } catch (e) {
        document.getElementById('sources-body').innerHTML =
            `<div class="empty-state"><div class="text-error">${escapeHtml(e.message)}</div></div>`;
    }
    // The response told the API client whether this panel requires a token;
    // the register form uses that to explain why a local command is refused.
    if (typeof updateStdioHint === 'function') updateStdioHint();
}

function renderSources(sources, runtimeSources = [], configWritable) {
    const body = document.getElementById('sources-body');
    const hasRuntime = Array.isArray(runtimeSources) && runtimeSources.length > 0;

    // A server that owns a source manager is the authority: the page shows
    // its declarations (config plane).  Aggregated cards are the fallback for
    // a bare registry that has no declarations to show.
    if (hasRuntime) {
        renderDeclarations(body, runtimeSources, configWritable);
        return;
    }
    renderAggregated(body, sources);
}

function focusBanner(count) {
    if (!_sourceFocus) return '';
    return `<div class="source-focus">
               <span>${t('source.focused', { type: _sourceFocus })}</span>
               <button class="btn btn-secondary btn-sm" onclick="clearSourceFocus()">${t('source.clearFocus')}</button>
           </div>`;
}

// The registry calls a built-in source ``native``; the declaration says
// ``python``.  One vocabulary at the boundary keeps the badge, the Tools
// filter and the focus banner in agreement.
function displayKind(record) {
    const kind = record.kind || record.type || 'native';
    return kind === 'python' ? 'native' : kind;
}

function declarationStatus(record) {
    const status = record.status || '';
    if (status === 'applied') return { cls: 'badge-allow', label: t('source.statusApplied') };
    if (status === 'failed') return { cls: 'badge-deny', label: t('source.statusFailed') };
    if (status === 'excluded') return { cls: 'badge-neutral', label: t('source.statusExcluded') };
    return { cls: 'badge-neutral', label: status || '—' };
}

function renderDeclarations(body, records, configWritable) {
    const visible = _sourceFocus
        ? records.filter((record) => displayKind(record) === _sourceFocus)
        : records;

    const persist = configWritable === false
        ? `<div class="source-focus" style="margin-bottom:12px;">${t('source.persistOff')}</div>`
        : (configWritable ? `<div class="source-focus" style="margin-bottom:12px;">${t('source.persistOn')}</div>` : '');

    if (visible.length === 0) {
        body.innerHTML = focusBanner() + `
            <div class="empty-state">
                <div class="empty-state-icon">${t('empty.sources')}</div>
                <div class="empty-state-text">${t('source.noneFocused')}</div>
            </div>`;
        return;
    }

    const rows = visible.map((record) => {
        const status = declarationStatus(record);
        const counts = record.tool_count || {};
        const kind = displayKind(record);
        const namespace = record.namespace || '';
        const enabled = (counts.enabled || 0) > 0;
        const toggle = namespace
            ? `<label class="toggle-switch toggle-ns"
                      title="${enabled ? t('ns.disable') : t('ns.enable')}"
                      data-i18n-title="${enabled ? 'ns.disable' : 'ns.enable'}">
                   <input type="checkbox" ${enabled ? 'checked' : ''}
                          onchange="toggleSource(this, '${escapeJsAttr(namespace)}')">
                   <span class="toggle-slider"></span>
               </label>`
            : '';
        const showTools = namespace
            ? `<button class="btn btn-secondary btn-sm"
                       onclick="gotoTools({ source: '${escapeJsAttr(kind)}', namespace: '${escapeJsAttr(namespace)}' })">
                   ${t('source.showTools', { count: counts.total || 0 })}
               </button>`
            : '';
        const toolChips = (record.names || []).slice(0, 12).map((name) => {
            const short = namespace && name.startsWith(namespace + '-')
                ? name.slice(namespace.length + 1) : name;
            return `<button type="button" class="source-tool-chip"
                            title="${escapeHtml(name)}"
                            onclick="showToolDetailModal('${escapeJsAttr(name)}')">${escapeHtml(short)}</button>`;
        }).join('');
        return `
        <div class="source-card">
            <div class="source-card-header">
                ${renderSourceBadge(kind)}
                ${namespace
                    ? `<button type="button" class="ns-link source-title" onclick="gotoTools({ source: '${escapeJsAttr(kind)}', namespace: '${escapeJsAttr(namespace)}' })" title="${t('ns.showTools')}">${escapeHtml(namespace)}</button>`
                    : `<span class="source-title">${t('source.noNamespace')}</span>`}
                <span class="badge ${status.cls}">${escapeHtml(status.label)}</span>
                <span class="text-muted" style="margin-left:auto;font-size:var(--text-small);">
                    ${counts.total !== undefined ? t('source.toolsEnabled', { enabled: counts.enabled || 0, total: counts.total }) : ''}
                </span>
                ${toggle}
            </div>
            ${record.detail ? `<div class="source-detail">${escapeHtml(record.detail)}<span class="source-id" title="${t('source.declarationId')}" data-i18n-title="source.declarationId">${escapeHtml(record.id || '')}</span></div>` : ''}
            ${record.last_error ? `<div class="source-detail text-error">${t('source.lastError')}: ${escapeHtml(record.last_error)}</div>` : ''}
            ${toolChips ? `<div class="source-tools-list">${toolChips}</div>` : ''}
            <div class="source-card-actions">
                ${showTools}
                <button class="btn btn-secondary btn-sm"
                        data-kind="${escapeHtml(kind)}"
                        data-namespace="${escapeHtml(namespace)}"
                        onclick="openRegisterFromSource(this)">${t('source.registerMore')}</button>
            </div>
        </div>`;
    }).join('');

    body.innerHTML = focusBanner() + persist + rows;
}

function renderAggregated(body, sources) {
    if (sources.length === 0) {
        body.innerHTML = `
            <div class="empty-state">
                <div class="empty-state-icon">${t('empty.sources')}</div>
                <div class="empty-state-text">${t('empty.sourcesHint')}</div>
            </div>`;
        return;
    }

    const visible = _sourceFocus ? sources.filter(src => src.type === _sourceFocus) : sources;
    const banner = _sourceFocus
        ? `<div class="source-focus">
               <span>${t('source.focused', { type: _sourceFocus })}</span>
               <button class="btn btn-secondary btn-sm" onclick="clearSourceFocus()">${t('source.clearFocus')}</button>
           </div>`
        : '';

    body.innerHTML = banner + (visible.length === 0
        ? `<div class="empty-state"><div class="empty-state-text">${t('source.noneFocused')}</div></div>`
        : visible.map(src => {
        const toolChips = src.tools.map(tn => {
            let short = tn;
            if (src.namespace && src.namespace !== 'default') {
                for (const sep of ['-', '.']) {
                    const prefix = src.namespace + sep;
                    if (tn.startsWith(prefix)) {
                        short = tn.slice(prefix.length);
                        break;
                    }
                }
            }
            return `<button type="button" class="source-tool-chip" title="${escapeHtml(tn)}" onclick="showToolDetailModal('${escapeJsAttr(tn)}')">${escapeHtml(short)}</button>`;
        }).join('');
        return `
        <div class="source-card">
            <div class="source-card-header">
                ${renderSourceBadge(src.type)}
                <button type="button" class="ns-link" onclick="gotoTools({ namespace: '${escapeJsAttr(src.namespace)}' })" title="${t('ns.showTools')}">${escapeHtml(src.namespace)}</button>
                <span class="text-muted" style="font-size: var(--text-small); margin-left: auto;">${src.enabled_count}/${src.tool_count} ${t('stat.enabled').toLowerCase()}</span>
                <label class="toggle-switch toggle-ns" title="${src.enabled_count > 0 ? t('ns.disable') : t('ns.enable')}" data-i18n-title="${src.enabled_count > 0 ? 'ns.disable' : 'ns.enable'}"><input type="checkbox" ${src.enabled_count > 0 ? 'checked' : ''} onchange="toggleSource(this, '${escapeJsAttr(src.namespace)}')"><span class="toggle-slider"></span></label>
            </div>
            ${src.detail ? `<div class="source-detail">${escapeHtml(src.detail)}</div>` : ''}
            <div class="source-tools-list">${toolChips}</div>
            <div class="source-card-actions">
                <button class="btn btn-secondary btn-sm"
                        data-source="${escapeHtml(src.type)}"
                        data-namespace="${escapeHtml(src.namespace)}"
                        onclick="showToolsFromSourceButton(this)">${t('source.showTools', { count: src.tool_count })}</button>
                <button class="btn btn-secondary btn-sm"
                        data-kind="${escapeHtml(src.type)}"
                        data-detail="${escapeHtml(src.detail || '')}"
                        data-namespace="${escapeHtml(src.namespace)}"
                        onclick="openRegisterFromSource(this)">${t('source.registerMore')}</button>
            </div>
        </div>`;
    }).join(''));
}

async function toggleSource(el, ns) {
    try {
        if (el.checked) await api.enableNamespace(ns);
        else await api.disableNamespace(ns, '');
        refreshSources();
        if (typeof refreshTools === 'function') refreshTools();
        if (typeof refreshStats === 'function') refreshStats();
    } catch (e) {
        el.checked = !el.checked;
        if (typeof showToast === 'function') showToast(e.message, 'error');
    }
}
