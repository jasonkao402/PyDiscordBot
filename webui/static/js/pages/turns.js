// Turn debugger: chat turns still running (live lines) and finished turns (one header row each, newest first).
// Live data arrives on the page's websocket (main.js): "inflight" = the full running list, "trace" = one finished
// turn. The list itself is loaded from /api/traces (on start and after every reconnect); a row expands into the
// full trace from /api/traces/{id}: every LLM request, every tool call with its full result, and the prompt layout.
import { getJSON } from '../api.js';
import { el, fmtClock, fmtInt, fmtPercent, fmtSeconds } from '../dom.js';

const MAX_ROWS = 500;
const PREFIX = {
    baseline: { mark: '◎', text: '第一輪（之後都和它比對）', title: '這次啟動後的第一輪：之後的系統提示詞都和上一輪比對' },
    unchanged: { mark: '✅', text: '和上一輪相同', title: '系統提示詞和上一輪相同：prefix cache 可以命中' },
    changed: { mark: '⚠️', text: '和上一輪不同', title: '系統提示詞和上一輪不同：prefix cache 會 miss（夢境更新記憶頁後屬正常）' },
};
const FAILED = new Set(['rejected', 'empty', 'api_error', 'timeout', 'error']);

/** @param {HTMLElement} root */
export function mountTurns(root) {
    const personaFilter = el('select', { class: 'filter', 'aria-label': '角色', onchange: applyFilters },
        el('option', { value: '', text: '全部角色' }));
    const statusFilter = el('select', { class: 'filter', 'aria-label': '狀態', onchange: applyFilters },
        el('option', { value: '', text: '全部狀態' }),
        el('option', { value: 'ok', text: '成功' }),
        el('option', { value: 'failed', text: '失敗 / 退回' }));
    const counter = el('span', { class: 'muted num' });
    const inflight = el('div', { class: 'inflight' });
    const empty = el('p', { class: 'muted', text: '還沒有對話（只保留這次啟動之後的）。' });
    const list = el('div', { class: 'turn-list' });
    root.append(el('div', { class: 'toolbar' }, el('h2', { text: 'Turns' }), personaFilter, statusFilter, counter),
        inflight, empty, list);

    const entries = new Map();   // trace_id -> entry element (row + lazily loaded detail)
    const personas = new Set();  // persona_uid values already in the filter
    let running = [];            // [{ header, elapsedNode, receivedAt }]
    let ticker = null;

    // ---- in flight

    function renderInflight(items) {
        const receivedAt = performance.now();
        running = items.map((header) => ({ header, elapsedNode: el('span', { class: 'num elapsed' }), receivedAt }));
        inflight.replaceChildren(...running.map(({ header, elapsedNode }) => el('div', { class: 'inflight-line' },
            el('span', { class: 'chip running', text: 'running' }),
            el('span', { class: 'who', text: `${header.persona_name} ← ${header.user_name}` }),
            el('span', { class: 'what', text: header.message }),
            el('span', { class: 'phase', text: header.phase }),
            elapsedNode,
        )));
        tick();
        if (running.length && !ticker) ticker = setInterval(tick, 200);
        if (!running.length && ticker) {
            clearInterval(ticker);
            ticker = null;
        }
    }

    // elapsed = what the server measured + local time since: immune to clock skew between server and browser
    function tick() {
        const now = performance.now();
        for (const { header, elapsedNode, receivedAt } of running) {
            elapsedNode.textContent = fmtSeconds(header.elapsed_s + (now - receivedAt) / 1000);
        }
    }

    // ---- finished turns

    function entryFor(h) {
        let entry = entries.get(h.trace_id);
        if (entry) return entry;
        const row = buildRow(h);
        entry = el('div', { class: 'turn', dataset: { id: h.trace_id, status: h.status, persona: String(h.persona_uid) } }, row);
        row.setAttribute('role', 'button');
        row.setAttribute('tabindex', '0');
        row.setAttribute('aria-expanded', 'false');
        row.addEventListener('click', () => toggle(entry, row, h.trace_id));
        row.addEventListener('keydown', (event) => {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                toggle(entry, row, h.trace_id);
            }
        });
        entries.set(h.trace_id, entry);
        if (!personas.has(h.persona_uid)) {
            personas.add(h.persona_uid);
            personaFilter.append(el('option', { value: String(h.persona_uid), text: h.persona_name }));
        }
        return entry;
    }

    function addTrace(h) {
        if (entries.has(h.trace_id)) return;
        const entry = entryFor(h);
        entry.dataset.pushedAt = String(performance.now());
        list.prepend(entry);
        trim();
        applyFilters();
    }

    /** Re-sync with the server: after a reconnect the server may have restarted or evicted old turns. */
    async function reload() {
        const requestedAt = performance.now();
        let data;
        try {
            data = await getJSON('/api/traces');
        } catch (err) {
            console.error('loading traces failed:', err);
            return;
        }
        const keep = new Set(data.traces.map((h) => h.trace_id));
        // a turn pushed while this request was in flight is newer than the snapshot: keep it, on top
        const pushedMeanwhile = [...list.children].filter(
            (node) => !keep.has(node.dataset.id) && Number(node.dataset.pushedAt) > requestedAt);
        for (const [id, node] of entries) {
            if (!keep.has(id) && !pushedMeanwhile.includes(node)) entries.delete(id);
        }
        list.replaceChildren(...pushedMeanwhile, ...data.traces.map(entryFor));
        renderInflight(data.inflight);
        trim();
        applyFilters();
    }

    function trim() {
        while (list.children.length > MAX_ROWS) {
            const last = list.lastElementChild;
            entries.delete(last.dataset.id);
            last.remove();
        }
    }

    function applyFilters() {
        const persona = personaFilter.value;
        const status = statusFilter.value;
        let shown = 0;
        for (const entry of list.children) {
            const hide = (persona && entry.dataset.persona !== persona)
                || (status === 'ok' && entry.dataset.status !== 'ok')
                || (status === 'failed' && !FAILED.has(entry.dataset.status));
            entry.hidden = hide;
            if (!hide) shown += 1;
        }
        empty.hidden = list.children.length > 0;
        counter.textContent = list.children.length ? `${shown} / ${list.children.length} 輪` : '';
    }

    async function toggle(entry, row, id) {
        let detail = entry.querySelector('.turn-detail');
        if (detail) {
            detail.hidden = !detail.hidden;
            row.setAttribute('aria-expanded', String(!detail.hidden));
            return;
        }
        detail = el('div', { class: 'turn-detail muted', text: '載入中…' });
        entry.append(detail);
        row.setAttribute('aria-expanded', 'true');
        try {
            const trace = await getJSON(`/api/traces/${encodeURIComponent(id)}`);
            detail.className = 'turn-detail';
            detail.replaceChildren(...renderDetail(trace));
        } catch (err) {
            detail.textContent = `讀取失敗：${err.message}`;
        }
    }

    return { renderInflight, addTrace, reload };
}

// ---------------------------------------------------------------- rendering

/** One finished turn as a header row. */
export function buildRow(h) {
    const outcome = h.status === 'ok' ? h.reply : (h.error || h.status);
    const prefix = PREFIX[h.prefix_state];
    return el('div', { class: `turn-row status-${h.status}`, dataset: { id: h.trace_id } },
        el('span', { class: 'num time', text: fmtClock(h.started_at) }),
        el('span', { class: `chip ${h.status}`, text: h.status }),
        el('span', { class: 'who', text: `${h.persona_name} ← ${h.user_name}` }),
        el('span', { class: 'exchange' },
            el('span', { class: 'what', text: h.message }),
            el('span', { class: 'arrow', text: ' → ' }),
            el('span', { class: h.status === 'ok' ? 'reply' : 'reply failed', text: outcome }),
        ),
        el('span', { class: 'metrics num' },
            el('span', { title: 'LLM requests · tool calls', text: `${h.requests} req · ${h.tool_calls} tool` }),
            el('span', { title: '這輪的 prompt cache 命中率（cached / prompt tokens）', text: `cache ${fmtPercent(h.cache_hit)}` }),
            el('span', { text: fmtSeconds(h.elapsed_s) }),
            prefix && el('span', { title: prefix.title, text: prefix.mark }),
        ),
    );
}

function section(title, ...body) {
    return el('section', { class: 'detail-section' }, el('h4', { text: title }), ...body);
}

function renderDetail(d) {
    const parts = [section('使用者訊息', el('pre', { text: d.message_full || '（空）' }))];
    if (d.error_full) parts.push(section('錯誤', el('pre', { class: 'error', text: d.error_full })));
    parts.push(section(`LLM requests（${d.request_list.length}）`,
        d.request_list.length ? requestTable(d.request_list) : el('p', { class: 'muted', text: '沒有送出任何 request。' })));
    parts.push(section(`Tool calls（${d.tool_call_list.length}）`,
        ...(d.tool_call_list.length ? d.tool_call_list.map(toolCall) : [el('p', { class: 'muted', text: '這輪沒有呼叫工具。' })])));
    if (d.prompt) parts.push(section('Prompt', ...promptBlock(d.prompt)));
    return parts;
}

function requestTable(requests) {
    const head = ['#', 'kind', 'model @ provider', 'prompt', 'cached', 'hit', 'completion', 'latency', 'cost', 'error'];
    return el('div', { class: 'table-wrap' }, el('table', { class: 'requests num' },
        el('thead', {}, el('tr', {}, ...head.map((h) => el('th', { text: h })))),
        el('tbody', {}, ...requests.map((r) => el('tr', { class: r.error ? 'failed' : '' },
            el('td', { text: r.n }),
            el('td', { text: r.kind }),
            el('td', { class: 'model', text: `${r.model} @ ${r.provider}` }),
            el('td', { text: fmtInt(r.prompt_tokens) }),
            el('td', { text: fmtInt(r.cached_tokens) }),
            el('td', { text: fmtPercent(r.cache_hit) }),
            el('td', { text: fmtInt(r.completion_tokens) }),
            el('td', { text: fmtSeconds(r.latency_s) }),
            el('td', { text: r.cost ? `$${r.cost.toFixed(5)}` : '–' }),
            el('td', { class: 'error', text: r.error }),
        ))),
    ));
}

function toolCall(t) {
    return el('div', { class: 'tool-call' },
        el('div', { class: 'tool-sig', text: `${t.name}(${JSON.stringify(t.args)})` }),
        el('pre', { text: t.result }),
    );
}

function promptBlock(p) {
    const prefix = PREFIX[p.prefix_state];
    const blocks = [el('p', { class: 'prompt-summary' },
        el('span', { title: prefix.title, text: `${prefix.mark} 系統提示詞${prefix.text}` }),
        el('span', { class: 'muted num', text: ` · ${fmtInt(p.system_chars)} 字 · sha ${p.system_sha}` }),
    )];
    if (p.system_diff) {
        blocks.push(el('details', { open: true }, el('summary', { text: '系統提示詞 diff（上一輪 → 這輪）' }),
            el('pre', { class: 'diff' }, ...p.system_diff.split('\n').map((line) => el('span', {
                class: line.startsWith('+') && !line.startsWith('+++') ? 'add'
                    : line.startsWith('-') && !line.startsWith('---') ? 'del' : '',
                text: `${line}\n`,
            })))));
    }
    for (const [label, text] of [['depth 0（放在使用者這句話前面）', p.depth0], ['記憶索引（在系統提示詞裡）', p.memory_index],
        ['說話者的記憶頁', p.speaker_memory], ['預先檢索的記憶', p.retrieved]]) {
        if (text) blocks.push(el('details', {}, el('summary', { text: `${label} · ${fmtInt(text.length)} 字` }), el('pre', { text })));
    }
    return blocks;
}
