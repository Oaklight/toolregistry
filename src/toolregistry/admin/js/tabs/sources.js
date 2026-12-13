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
            // Match the Tools tab: short names inside a namespace,
            // full name in the tooltip.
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
    }).join('') + renderRuntimeSources(runtimeSources, configWritable));
}

// Runtime declarations the server owns (gateway/source manager).  The
// aggregated cards above describe the tools that exist now; this list shows
// what the server will apply on the next start and whether a failed source
// needs attention.
function renderRuntimeSources(records, configWritable) {
    if (!records || records.length === 0) return '';
    const persist = configWritable === false
        ? `<div class="source-focus" style="margin-bottom:10px;">${t('source.persistOff')}</div>`
        : (configWritable ? `<div class="source-focus" style="margin-bottom:10px;">${t('source.persistOn')}</div>` : '');
    const rows = records.map((record) => {
        const status = record.status || '';
        const cls = status === 'applied' ? 'badge-allow' : (status === 'failed' ? 'badge-deny' : 'badge-neutral');
        const label = status === 'applied' ? t('source.statusApplied')
            : status === 'failed' ? t('source.statusFailed')
            : status === 'excluded' ? t('source.statusExcluded') : status;
        const counts = record.tool_count || {};
        return `
        <div class="source-card">
            <div class="source-card-header">
                ${renderSourceBadge(record.kind || record.type || 'native')}
                <span class="ns-link">${escapeHtml(record.id || '')}</span>
                <span class="badge ${cls}">${escapeHtml(label)}</span>
                <span class="text-muted" style="margin-left:auto;font-size:var(--text-small);">
                    ${record.namespace ? escapeHtml(record.namespace) : ''}
                    ${counts.total !== undefined ? t('source.toolsEnabled', { enabled: counts.enabled || 0, total: counts.total }) : ''}
                </span>
            </div>
            ${record.detail ? `<div class="source-detail">${escapeHtml(record.detail)}</div>` : ''}
            ${record.last_error ? `<div class="source-detail text-error">${t('source.lastError')}: ${escapeHtml(record.last_error)}</div>` : ''}
        </div>`;
    }).join('');
    return `
    <div style="margin-top:20px;padding-top:16px;border-top:1px solid var(--border);">
        <h3 class="card-title" style="font-size:var(--text-body);margin-bottom:4px;">${t('source.runtime')}</h3>
        <p class="text-muted" style="font-size:var(--text-small);margin-bottom:10px;">${t('source.runtimeHint')}</p>
        ${persist}${rows}
    </div>`;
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
