// The search box of the RSS and milestones pages: a form, and the results of the newest search below it.
import { el } from './dom.js';

/**
 * @param {{ hint: string, placeholder: string, controls?: HTMLElement[], run: (q: string) => Promise<Node[]> }} options
 *   `run` returns what to show; when it throws, the message of the error is shown.
 */
export function searchBox({ hint, placeholder, controls = [], run }) {
    const query = el('input', { class: 'filter search-input', type: 'search', maxlength: '200', placeholder,
        'aria-label': '搜尋關鍵字' });
    const results = el('div', { class: 'search-results' });
    let request = 0;  // only the newest search may show its results

    async function submit(event) {
        event.preventDefault();
        const mine = ++request;
        const q = query.value.trim();
        if (!q) {
            results.replaceChildren();
            return;
        }
        results.replaceChildren(el('p', { class: 'muted', text: '搜尋中…' }));
        let nodes;
        try {
            nodes = await run(q);
        } catch (err) {
            nodes = [note(`搜尋失敗：${err.message.replace(/^\/api\S*: /, '')}`)];
        }
        if (mine === request) results.replaceChildren(...nodes);
    }

    return el('section', { class: 'detail-section search-test' },
        el('h4', { text: '搜尋測試' }),
        el('p', { class: 'muted', text: hint }),
        el('form', { class: 'toolbar', onsubmit: submit }, query, ...controls,
            el('button', { class: 'btn-submit', type: 'submit', text: '搜尋' })),
        results);
}

export function note(text) {
    return el('p', { class: 'muted', text });
}

/** One result: its rank, a line about where it comes from, the text. */
export function hitRow(rank, { score, date, text }, source, highlight = false) {
    return el('div', { class: highlight ? 'search-hit is-highlighted' : 'search-hit' },
        el('span', { class: 'num search-rank', text: rank }),
        el('div', {},
            el('div', { class: 'muted search-hit-info' }, ...source,
                el('span', { class: 'num', text: date || '日期不明' }),
                el('span', { class: 'num', text: `分數 ${score.toFixed(4)}` })),
            el('div', { class: 'search-hit-text', text })));
}
