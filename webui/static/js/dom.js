// DOM helpers. The dashboard never parses HTML strings: every piece of text (LLM replies, Discord names,
// memory pages) goes through textContent, so it can't inject markup. A test fails if HTML parsing sinks appear.

/**
 * el('div', { class: 'card', text: 'hi', onclick: fn, dataset: { uid } }, child1, 'text child', ...)
 * - text: set as textContent
 * - on<event>: must be a function, attached with addEventListener (CSP forbids inline handlers anyway)
 * - anything else becomes an attribute (never pass user data into href/src)
 */
export function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
        if (value === null || value === undefined || value === false) continue;
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = String(value);
        else if (key === 'dataset') Object.assign(node.dataset, value);
        else if (key.startsWith('on')) {
            if (typeof value !== 'function') throw new TypeError(`${key} must be a function`);
            node.addEventListener(key.slice(2), value);
        } else node.setAttribute(key, value === true ? '' : String(value));
    }
    for (const child of children.flat()) {
        if (child === null || child === undefined || child === false) continue;
        node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
}

/** Epoch seconds -> "14:03:27" in the browser's time zone. */
export function fmtClock(epochSeconds) {
    return new Date(epochSeconds * 1000).toLocaleTimeString('zh-TW', { hour12: false });
}

export function fmtSeconds(s) {
    return s < 10 ? `${s.toFixed(1)} s` : `${Math.round(s)} s`;
}

/** 0.873 -> "87%"; null / undefined -> "–" (no data, e.g. no successful request yet). */
export function fmtPercent(x) {
    return x === null || x === undefined ? '–' : `${Math.round(x * 100)}%`;
}

export function fmtInt(n) {
    return Number(n).toLocaleString('en-US');
}

/** A unified diff as a <pre>: added lines green, removed lines red (classes add / del). */
export function diffPre(diff) {
    return el('pre', { class: 'diff' }, ...diff.split('\n').map((line) => el('span', {
        class: line.startsWith('+') && !line.startsWith('+++') ? 'add'
            : line.startsWith('-') && !line.startsWith('---') ? 'del' : '',
        text: `${line}\n`,
    })));
}

/** "2026-12-02T14:03:27.123+08:00" -> "2026-12-02 14:03" (stored timestamps already carry their zone). */
export function fmtStamp(iso) {
    return iso ? iso.slice(0, 16).replace('T', ' ') : '–';
}

/** Inline two-step confirmation button (no window.confirm, CSP-safe). */
export function twoStepConfirm(label, confirmLabel, onConfirm) {
    const wrap = el('span', { class: 'confirm-wrap' });
    function showIdle() {
        wrap.replaceChildren(el('button', {
            class: 'btn-plain btn-sm btn-danger-outline',
            text: label,
            onclick: showConfirm,
        }));
    }
    function showConfirm() {
        const yes = el('button', {
            class: 'btn-reject btn-sm',
            text: confirmLabel,
            onclick: async () => {
                yes.disabled = true;
                no.disabled = true;
                await onConfirm();
                if (wrap.isConnected) showIdle();
            },
        });
        const no = el('button', { class: 'btn-plain btn-sm', text: '取消', onclick: showIdle });
        wrap.replaceChildren(yes, no);
    }
    showIdle();
    return wrap;
}
