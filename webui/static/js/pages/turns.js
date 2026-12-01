// Turn debugger: chat turns still running (live lines) and finished turns (one header row each, newest first).
// Both arrive on the page's websocket (main.js): "inflight" = the full running list, "trace" = one finished turn.
import { el, fmtClock, fmtPercent, fmtSeconds } from '../dom.js';

const MAX_ROWS = 500;
const PREFIX_MARK = { baseline: '◎', unchanged: '✅', changed: '⚠️' };
const PREFIX_TITLE = {
    baseline: '第一輪：之後的系統提示詞都和這輪比對',
    unchanged: '系統提示詞和上一輪相同：prefix cache 可以命中',
    changed: '系統提示詞和上一輪不同：prefix cache 會 miss',
};

/** @param {HTMLElement} root */
export function mountTurns(root) {
    const inflight = el('div', { class: 'inflight' });
    const empty = el('p', { class: 'muted', text: '還沒有對話（只保留這次啟動之後的）。' });
    const list = el('div', { class: 'turn-list' });
    root.append(el('h2', { text: 'Turns' }), inflight, empty, list);

    const rows = new Map();  // trace_id -> row element
    let running = [];        // [{ header, elapsedNode, receivedAt }]
    let ticker = null;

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

    function addTrace(header) {
        if (rows.has(header.trace_id)) return;
        const row = buildRow(header);
        rows.set(header.trace_id, row);
        list.prepend(row);
        empty.hidden = true;
        while (rows.size > MAX_ROWS) {
            const [oldest] = rows.keys();
            rows.get(oldest).remove();
            rows.delete(oldest);
        }
    }

    return { renderInflight, addTrace, rows };
}

/** One finished turn as a header row. Exported so the detail view can reuse it. */
export function buildRow(h) {
    const outcome = h.status === 'ok' ? h.reply : (h.error || h.status);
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
            el('span', { title: 'LLM requests / tool calls', text: `${h.requests} req · ${h.tool_calls} tool` }),
            el('span', { title: 'prompt cache hit', text: `cache ${fmtPercent(h.cache_hit)}` }),
            el('span', { text: fmtSeconds(h.elapsed_s) }),
            h.prefix_state && el('span', { title: PREFIX_TITLE[h.prefix_state], text: PREFIX_MARK[h.prefix_state] }),
        ),
    );
}
