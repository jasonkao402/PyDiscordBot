// Memory page (read-only): each persona's long-term memory. What every request's system prompt carries, the memory
// pages (with version history), the notes, where consolidation stands, and a search probe that runs the persona's
// real search_memory tool. Routes: #memory (first persona) and #memory/<persona uid>.
import { getJSON, NotReadyError } from '../api.js';
import { diffPre, el, fmtStamp } from '../dom.js';

const NOTE_STATUS = {
    pending: { text: '待整理', class: 'note-pending' },
    integrated: { text: '已納入', class: 'note-integrated' },
    rejected: { text: '已退回', class: 'note-rejected' },
};

function errorText(err) {
    return err instanceof NotReadyError ? 'Bot 正在啟動，稍後按「重新整理」。' : `讀取失敗：${err.message}`;
}

function dreamChip(d) {
    if (d.dreaming) return el('span', { class: 'chip running', text: '做夢中' });
    if (d.backoff) return el('span', { class: 'chip error', title: '上次整理失敗，稍後自動重試', text: '退避中' });
    if (d.should_dream) return el('span', { class: 'chip empty', text: '該整理了' });
    return null;
}

/** @param {HTMLElement} root */
export function mountMemory(root) {
    const list = el('div', { class: 'persona-list' });
    const detail = el('div', { class: 'persona-detail' });
    root.append(
        el('div', { class: 'toolbar' }, el('h2', { text: 'Memory' }),
            el('button', { class: 'btn-plain', text: '重新整理', onclick: () => show(currentPid) }),
            el('span', { class: 'muted', text: '唯讀：這裡看不到也改不到任何資料庫寫入' })),
        el('div', { class: 'memory-layout' }, list, detail),
    );
    let currentPid = null;
    let personas = [];

    /** Called by the router whenever the view opens or the hash changes. */
    async function show(pid) {
        try {
            personas = await getJSON('/api/memory/personas');
        } catch (err) {
            list.replaceChildren(el('p', { class: 'muted', text: errorText(err) }));
            detail.replaceChildren();
            return;
        }
        const target = personas.some((p) => p.uid === pid) ? pid : personas[0]?.uid ?? null;
        currentPid = target;
        renderList();
        if (target === null) {
            detail.replaceChildren(el('p', { class: 'muted', text: '還沒有任何角色。' }));
            return;
        }
        await loadDetail(target);
    }

    function renderList() {
        list.replaceChildren(...personas.map((p) => el('a', {
            class: p.uid === currentPid ? 'persona-card active' : 'persona-card',
            href: `#memory/${p.uid}`,
        },
            el('div', { class: 'persona-name' }, el('span', { text: p.name }), el('span', { class: 'muted num', text: ` #${p.uid}` })),
            el('div', { class: 'persona-counts muted num' },
                el('span', { text: `${p.pages} 頁` }),
                el('span', { text: `筆記 ${p.notes.pending} 待整理` }),
                el('span', { text: `${p.dream.unconsolidated} 輪未整理` }),
            ),
            dreamChip(p.dream),
        )));
    }

    async function loadDetail(pid) {
        detail.replaceChildren(el('p', { class: 'muted', text: '載入中…' }));
        let data;
        try {
            data = await getJSON(`/api/memory/personas/${pid}`);
        } catch (err) {
            detail.replaceChildren(el('p', { class: 'muted', text: errorText(err) }));
            return;
        }
        if (pid !== currentPid) return;  // the user picked another persona meanwhile
        detail.replaceChildren(
            el('h3', { class: 'persona-title', text: `${data.persona.name} #${data.persona.uid}` }),
            dreamSection(data.dream, data.note_counts),
            indexSection(data.memory_index),
            pagesSection(pid, data.pages),
            notesSection(data.notes, data.note_counts, data.note_limit),
            searchSection(pid, data.speakers),
        );
    }

    return { show };
}

// ---------------------------------------------------------------- sections

function section(title, ...body) {
    return el('section', { class: 'detail-section' }, el('h4', { text: title }), ...body);
}

function dreamSection(d, notes) {
    const state = d.dreaming ? '正在做夢（整理記憶）' : d.backoff ? '上次整理失敗，退避中（稍後自動重試）'
        : d.should_dream ? '未整理的對話已達門檻，下一輪對話後會自動整理' : '閒置';
    return section('整理狀態',
        el('div', { class: 'pill-row' },
            el('span', { class: 'pill', title: '還沒被做夢整理進記憶頁的對話輪數 / 自動整理的門檻（summary_memory_range）',
                text: `未整理對話 ${d.unconsolidated} / ${d.threshold}` }),
            el('span', { class: 'pill', text: `待整理筆記 ${notes.pending}` }),
            el('span', { class: d.backoff ? 'pill bad' : 'pill', text: state }),
            !d.auto_dream && el('span', { class: 'pill warn', text: '自動整理已關閉（[memory] auto_dream）' }),
        ));
}

function indexSection(index) {
    return section('記憶索引',
        el('p', { class: 'muted', text: '每次請求的系統提示詞都帶著這段（說話者自己的記憶頁另外放在 depth 0）。' }),
        el('details', {}, el('summary', { text: `展開 · ${index.length} 字` }), el('pre', { text: index || '（空）' })));
}

function pagesSection(pid, pages) {
    if (!pages.length) return section('記憶頁（0）', el('p', { class: 'muted', text: '還沒有記憶頁：做過夢之後才會出現。' }));
    return section(`記憶頁（${pages.length}）`, ...pages.map((page) => {
        const history = el('div', { class: 'page-history' });
        const meta = `v${page.version} · 更新於 ${fmtStamp(page.updated_at)} · 來自 ${page.sources} 輪對話`;
        return el('div', { class: 'memory-page' },
            el('div', { class: 'page-head' },
                el('strong', { text: page.label }),
                el('span', { class: 'muted num', text: page.user_uid ? ` uid ${page.user_uid} · ${meta}` : ` · ${meta}` })),
            el('pre', { text: page.content }),
            page.version > 1 && el('button', {
                class: 'btn-plain',
                text: `版本歷史（${page.version} 版）`,
                onclick: (event) => toggleHistory(event.currentTarget, history, pid, page.page_uid),
            }),
            history,
        );
    }));
}

async function toggleHistory(button, box, pid, pageUid) {
    if (box.childElementCount) {
        box.hidden = !box.hidden;
        return;
    }
    button.disabled = true;
    try {
        const versions = await getJSON(`/api/memory/personas/${pid}/pages/${pageUid}/history`);
        box.replaceChildren(...versions.map((v) => el('div', { class: 'page-version' },
            el('div', { class: 'muted num', text: `v${v.version}${v.current ? '（目前）' : ''} · ${fmtStamp(v.updated_at)}` }),
            v.diff ? diffPre(v.diff) : el('p', { class: 'muted', text: '第一版。' }),
            el('details', {}, el('summary', { text: '全文' }), el('pre', { text: v.content })),
        )));
    } catch (err) {
        box.replaceChildren(el('p', { class: 'muted', text: errorText(err) }));
    } finally {
        button.disabled = false;
    }
}

function notesSection(notes, counts, limit) {
    const total = counts.pending + counts.integrated + counts.rejected;
    const filter = el('select', { class: 'filter', 'aria-label': '筆記狀態', onchange: apply },
        el('option', { value: '', text: `全部（${total}）` }),
        ...Object.entries(NOTE_STATUS).map(([key, s]) => el('option', { value: key, text: `${s.text}（${counts[key]}）` })));
    const rows = notes.map((n) => el('div', { class: 'note-row', dataset: { status: n.status } },
        el('span', { class: `chip ${NOTE_STATUS[n.status]?.class ?? ''}`, text: NOTE_STATUS[n.status]?.text ?? n.status }),
        el('span', { class: 'who', text: n.user_name ?? '（無）' }),
        el('span', { class: 'note-content' },
            el('span', { text: n.content }),
            n.reason && el('span', { class: 'muted note-reason', text: ` · ${n.reason}` })),
        el('span', { class: 'muted num time', text: fmtStamp(n.created_at) }),
    ));
    function apply() {
        for (const row of rows) row.hidden = Boolean(filter.value) && row.dataset.status !== filter.value;
    }
    return section(`筆記（${total}）`,
        el('div', { class: 'toolbar' }, filter,
            total > limit && el('span', { class: 'muted', text: `只列出最新 ${limit} 則` })),
        notes.length ? el('div', { class: 'note-list' }, ...rows) : el('p', { class: 'muted', text: '還沒有筆記。' }));
}

function searchSection(pid, speakers) {
    const query = el('input', { class: 'filter search-input', type: 'search', maxlength: '200', required: true,
        placeholder: '像模型一樣下關鍵字，例如「芒果 過敏 小明」', 'aria-label': '搜尋關鍵字' });
    const speaker = el('select', { class: 'filter', 'aria-label': '說話者' },
        el('option', { value: '', text: '說話者：無' }),
        ...speakers.map((s) => el('option', { value: s.uid, text: `說話者：${s.name}` })));
    const k = el('select', { class: 'filter', 'aria-label': '筆數' },
        el('option', { value: '', text: '筆數：和正式一樣' }),
        ...[5, 10, 20].map((n) => el('option', { value: String(n), text: `筆數：${n}` })));
    const results = el('div', { class: 'search-results' });
    const form = el('form', { class: 'toolbar', onsubmit: run }, query, speaker, k,
        el('button', { class: 'btn-submit', type: 'submit', text: '搜尋' }));

    async function run(event) {
        event.preventDefault();
        const params = new URLSearchParams({ q: query.value.trim() });
        if (speaker.value) params.set('speaker_uid', speaker.value);
        if (k.value) params.set('k', k.value);
        results.replaceChildren(el('p', { class: 'muted', text: '搜尋中…' }));
        try {
            const r = await getJSON(`/api/memory/personas/${pid}/search?${params}`);
            results.replaceChildren(
                r.hits.length ? hitTable(r.hits) : el('p', { class: 'muted', text: '沒有命中。' }),
                el('h4', { text: '模型會讀到的工具結果' }),
                el('pre', { text: r.formatted }),
            );
        } catch (err) {
            results.replaceChildren(el('p', { class: 'muted', text: errorText(err) }));
        }
    }

    return section('搜尋測試',
        el('p', { class: 'muted', text: '跑的是角色真正的 search_memory（BM25 + grep，用 RRF 合併）。'
            + '這次 session 裡的對話已經在 prompt 裡，所以不會被搜到。' }),
        form, results);
}

function hitTable(hits) {
    return el('div', { class: 'table-wrap' }, el('table', { class: 'requests hits' },
        el('thead', {}, el('tr', {}, ...['#', 'score', '種類', '來源', '日期', '內容'].map((h) => el('th', { text: h })))),
        el('tbody', {}, ...hits.map((h, i) => el('tr', {},
            el('td', { class: 'num', text: i + 1 }),
            el('td', { class: 'num', text: h.score.toFixed(4) }),
            el('td', { text: h.kind }),
            el('td', { class: 'model', text: h.label }),
            el('td', { class: 'num', text: h.date || '–' }),
            el('td', { class: 'hit-text', text: h.text }),
        ))),
    ));
}
