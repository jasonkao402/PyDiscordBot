// RSS page: the stored news items. Edit, expire / restore, delete, or add one by hand; the feeds themselves are
// configured in config.toml. Links are shown as text: user data never goes into an href (see dom.js).
import { getJSON, NotReadyError, sendJSON } from '../api.js';
import { el, fmtStamp, twoStepConfirm } from '../dom.js';
import { hitRow, note, searchBox } from '../search.js';

const FIELDS = ['title', 'summary', 'link', 'date'];

function errorText(err) {
    if (err instanceof NotReadyError) return 'Bot 正在啟動，稍後按「重新整理」。';
    return `操作失敗：${err.message.replace(/^\/api\S*: /, '')}`;  // the reason, without the API path
}

/** Replace the options and keep the choice when it still exists. */
function setOptions(select, options) {
    const value = select.value;
    select.replaceChildren(...options.map(([key, text]) => el('option', { value: key, text })));
    if (options.some(([key]) => key === value)) select.value = value;
}

/** @param {HTMLElement} root */
export function mountFeeds(root) {
    const statusBox = el('div', { class: 'feed-status' });
    const feedFilter = el('select', { class: 'filter', 'aria-label': '來源', onchange: reload },
        el('option', { value: '', text: '全部來源' }));
    const stateFilter = el('select', { class: 'filter', 'aria-label': '狀態', onchange: reload },
        el('option', { value: '', text: '全部狀態' }),
        el('option', { value: 'active', text: '有效' }),
        el('option', { value: 'expired', text: '已過期' }));
    const persona = el('select', { class: 'filter', 'aria-label': '角色' });
    const hitCount = el('select', { class: 'filter', 'aria-label': '筆數' },
        el('option', { value: '', text: '筆數：和正式一樣' }),
        ...[5, 10, 20].map((n) => el('option', { value: String(n), text: `筆數：${n}` })));
    const count = el('span', { class: 'muted num' });
    const addBtn = el('button', { class: 'btn-submit btn-sm', text: '新增一則', disabled: true, onclick: openAdd });
    const addSlot = el('div');
    const list = el('div');
    const moreBtn = el('button', { class: 'btn-plain', text: '載入更多', hidden: true, onclick: loadMore });
    const moreError = el('p', { class: 'editor-msg error', hidden: true });
    root.append(
        el('div', { class: 'toolbar' }, el('h2', { text: 'RSS 新聞' }),
            el('button', { class: 'btn-plain', text: '重新整理', onclick: reload }),
            el('span', { class: 'muted', text: '改完後，角色下次搜尋就會用新內容' })),
        statusBox,
        searchBox({
            hint: '跑的是角色真正的 search_memory：新聞和記憶、對話一起排名，所以看得出新聞會不會被擠掉。',
            placeholder: '像模型一樣下關鍵字，例如「FF14 版本更新」',
            controls: [persona, hitCount],
            run: search,
        }),
        el('div', { class: 'toolbar' }, feedFilter, stateFilter, count, addBtn),
        addSlot, list, moreBtn, moreError,
    );

    let shown = new Map();  // uid -> item, as listed
    let feeds = [];
    let retentionDays = 0;
    let rssEnabled = null;  // unknown until the list has loaded once
    let total = 0;
    let request = 0;  // only the newest answer counts when the filters change quickly

    function fetchPage(offset) {
        const query = new URLSearchParams({ offset: String(offset) });
        if (feedFilter.value) query.set('feed', feedFilter.value);
        if (stateFilter.value) query.set('state', stateFilter.value);
        return getJSON(`/api/feeds?${query}`);
    }

    async function loadPersonas() {
        const personas = await getJSON('/api/memory/personas');
        setOptions(persona, personas.map((p) => [String(p.uid), `角色：${p.name}`]));
    }

    async function search(q) {
        // the page was opened before the bot was ready
        if (!persona.value) await loadPersonas();
        if (rssEnabled === null) await reload();
        if (!persona.value) return [note('還沒有角色，所以沒有搜尋可以測。')];
        const params = new URLSearchParams({ q });
        if (hitCount.value) params.set('k', hitCount.value);
        const found = await getJSON(`/api/memory/personas/${persona.value}/search?${params}`);
        const news = found.hits.filter((h) => h.kind === 'news').length;
        const summary = rssEnabled === false ? 'RSS 目前關閉，所以角色搜不到任何新聞。'
            : news ? `${found.hits.length} 筆裡有 ${news} 則新聞。`
                : '沒有新聞命中：可能沒有相符的、已過期或刪除、來源不給這個角色看，或排在顯示的筆數之後。';
        return [
            note(summary),
            ...found.hits.map((h, i) => hitRow(i + 1, h,
                [el('span', { class: h.kind === 'news' ? 'chip ok' : 'chip empty', text: h.label })], h.kind === 'news')),
            el('details', {}, el('summary', { text: '模型會讀到的工具結果' }), el('pre', { text: found.formatted })),
        ];
    }

    function show() {
        loadPersonas().catch(() => {});  // searching loads them again and shows what is wrong
        return reload();
    }

    async function reload() {
        const mine = ++request;
        moreError.hidden = true;
        let data;
        try {
            data = await fetchPage(0);
        } catch (err) {
            if (mine !== request) return;
            list.replaceChildren(el('p', { class: 'muted', text: errorText(err) }));
            moreBtn.hidden = true;
            count.textContent = '';
            return;
        }
        if (mine !== request) return;
        feeds = data.feeds;
        retentionDays = data.retention_days;
        rssEnabled = data.enabled;
        renderStatus(data);
        const wanted = feedFilter.value;
        setOptions(feedFilter, [['', '全部來源'], ...feeds.map((f) => [f.name, f.name]),
            ...data.old_feeds.map((name) => [name, `${name}（已不在設定裡）`])]);
        if (feedFilter.value !== wanted) {  // that feed is gone, so this answer is for the wrong filter
            await reload();
            return;
        }
        addBtn.disabled = feeds.length === 0;
        addBtn.title = feeds.length ? '' : '要先在 config.toml 設定來源';
        shown = new Map();
        list.replaceChildren();
        append(data);
        if (!data.items.length) {
            list.append(el('p', { class: 'muted',
                text: feedFilter.value || stateFilter.value ? '沒有符合條件的新聞。' : '還沒有新聞。' }));
        }
    }

    async function loadMore() {
        const mine = ++request;
        moreBtn.disabled = true;
        moreError.hidden = true;
        try {
            // items that were expired or restored since no longer match the filter, so the server doesn't count them
            const matching = [...shown.values()].filter((i) => !stateFilter.value || i.state === stateFilter.value);
            const data = await fetchPage(matching.length);
            if (mine === request) append(data);
        } catch (err) {
            if (mine === request) {
                moreError.textContent = errorText(err);
                moreError.hidden = false;
            }
        } finally {
            moreBtn.disabled = false;
        }
    }

    function append(data) {
        for (const item of data.items) {
            if (shown.has(item.uid)) continue;  // the bot stored newer items meanwhile, which moved the pages
            shown.set(item.uid, item);
            list.append(itemCard(item));
        }
        total = data.total;
        moreBtn.hidden = data.offset + data.items.length >= total;
        renderCount();
    }

    function renderCount() {
        count.textContent = `顯示 ${shown.size} 則，共 ${total} 則`;
    }

    function renderStatus(data) {
        const notes = [];
        if (!data.enabled) notes.push('RSS 目前關閉（[rss] enabled）：不會抓新聞，角色也搜不到新聞。下面已存的仍可整理。');
        if (!feeds.length) notes.push('沒有設定來源（config.toml 的 [[rss.feed]]），所以不能新增。');
        statusBox.replaceChildren(
            ...notes.map((text) => el('p', { class: 'feed-note', text })),
            ...feeds.map((f) => el('div', { class: 'feed-line' },
                el('strong', { text: f.name }),
                el('span', { class: 'muted', text: f.everyone ? '所有角色' : `角色：${f.personas.join('、') || '（找不到指定的角色）'}` }),
                el('span', { class: 'muted num', text: f.last_fetched_at ? `上次抓取 ${fmtStamp(f.last_fetched_at)}` : '還沒抓過' }),
                f.last_error && el('span', { class: 'feed-error', text: `抓取失敗：${f.last_error}` }))),
            el('p', { class: 'muted feed-hint', text: `超過 ${retentionDays} 天的新聞會自動清掉，手動新增的也一樣。` }),
        );
    }

    function openAdd() {
        const feedSelect = el('select', { class: 'filter', 'aria-label': '來源' },
            ...feeds.map((f) => el('option', { value: f.name, text: f.name })));
        if (feeds.some((f) => f.name === feedFilter.value)) feedSelect.value = feedFilter.value;
        const close = () => {
            addSlot.replaceChildren();
            addBtn.hidden = false;
        };
        const form = itemForm({ title: '', summary: '', link: '', date: '' }, {
            extra: el('label', {}, '來源', feedSelect),
            submitLabel: '新增',
            onCancel: close,
            async onSubmit(values) {
                await sendJSON('POST', '/api/feeds/items', { feed_name: feedSelect.value, ...values });
                close();
                await reload();
            },
        });
        addBtn.hidden = true;
        addSlot.replaceChildren(el('div', { class: 'memory-page' }, form.node));
        form.focus();
    }

    function itemCard(item) {
        const card = el('article', { class: 'memory-page feed-item' });
        const message = el('p', { class: 'editor-msg error', hidden: true });

        function update(next) {
            shown.set(next.uid, next);
            item = next;
            read();
        }

        async function run(action) {
            message.hidden = true;
            for (const button of card.querySelectorAll('button')) button.disabled = true;
            try {
                await action();
            } catch (err) {
                message.textContent = errorText(err);
                message.hidden = false;
            } finally {
                for (const button of card.querySelectorAll('button')) button.disabled = false;
            }
        }

        function read() {
            const expired = item.state === 'expired';
            card.classList.toggle('is-expired', expired);
            message.hidden = true;
            card.replaceChildren(
                el('div', { class: 'page-head' },
                    el('div', { class: 'page-head-info muted' },
                        el('span', { class: 'num', title: item.dated ? '' : '新聞沒有附日期，這是存下來的那天',
                            text: item.dated ? item.date : `${item.date}（存入日）` }),
                        ` · ${item.feed_name} `,
                        el('span', { class: expired ? 'chip empty' : 'chip ok', text: expired ? '已過期' : '有效' }),
                        item.manual && [' ', el('span', { class: 'chip', text: '手動新增' })],
                        item.edited && !item.manual && [' ', el('span', { class: 'chip', text: '已編輯' })]),
                    el('div', { class: 'page-actions' },
                        el('button', { class: 'btn-plain btn-sm', text: '編輯', onclick: edit }),
                        el('button', { class: 'btn-plain btn-sm', text: expired ? '恢復' : '標記過期',
                            onclick: () => run(async () => {
                                update(await sendJSON('PATCH', `/api/feeds/items/${item.uid}`,
                                    { state: expired ? 'active' : 'expired' }));
                            }) }),
                        twoStepConfirm('刪除', '確認刪除', () => run(async () => {
                            await sendJSON('DELETE', `/api/feeds/items/${item.uid}`);
                            shown.delete(item.uid);
                            total -= 1;
                            card.remove();
                            renderCount();
                        })))),
                el('strong', { class: 'feed-title', text: item.title }),
                item.summary && el('p', { class: 'feed-summary', text: item.summary }),
                item.link && el('p', { class: 'feed-link muted', text: item.link }),
                message,
            );
        }

        function edit() {
            const before = { ...item, date: item.dated ? item.date : '' };
            const form = itemForm(before, {
                submitLabel: '儲存',
                onCancel: read,
                async onSubmit(values) {
                    const changes = Object.fromEntries(FIELDS.filter((f) => values[f] !== before[f]).map((f) => [f, values[f]]));
                    if (!Object.keys(changes).length) {
                        read();
                        return;
                    }
                    update(await sendJSON('PATCH', `/api/feeds/items/${item.uid}`, changes));
                },
            });
            card.replaceChildren(form.node);
            form.focus();
        }

        read();
        return card;
    }

    return { show };
}

/** Title, summary, link and date. `onSubmit(values)` may throw: the message is shown and the text is kept. */
function itemForm(values, { extra = null, submitLabel, onSubmit, onCancel }) {
    const title = el('input', { class: 'filter', type: 'text', required: true });
    const summary = el('textarea', { class: 'note-editor', rows: '4' });
    const link = el('input', { class: 'filter', type: 'text', inputmode: 'url', placeholder: 'https://…（可留空）' });
    const date = el('input', { class: 'filter', type: 'date' });
    const inputs = { title, summary, link, date };
    for (const field of FIELDS) inputs[field].value = values[field];
    const message = el('p', { class: 'editor-msg error', hidden: true });
    const submitBtn = el('button', { class: 'btn-submit btn-sm', type: 'submit', text: submitLabel });

    async function submit(event) {
        event.preventDefault();
        if (submitBtn.disabled) return;
        if (date.validity.badInput) {  // half a date, or 2/30: its value reads as '', which would be saved as "no date"
            message.textContent = '日期不完整或不存在，請填完整，或把整欄清空。';
            message.hidden = false;
            date.focus();
            return;
        }
        submitBtn.disabled = true;
        message.hidden = true;
        try {
            await onSubmit(Object.fromEntries(FIELDS.map((f) => [f, inputs[f].value])));
        } catch (err) {
            message.textContent = errorText(err);
            message.hidden = false;
        } finally {
            submitBtn.disabled = false;
        }
    }

    const node = el('form', { class: 'hit-edit-grid', novalidate: true, onsubmit: submit },
        extra,
        el('label', {}, '標題（最多 200 字）', title),
        el('label', {}, '摘要（最多 500 字，換行會併成一行）', summary),
        el('label', {}, '連結', link),
        el('label', {}, '日期（留空就用存入那天）', date),
        el('div', { class: 'editor-bar' }, submitBtn,
            el('button', { class: 'btn-plain btn-sm', type: 'button', text: '取消', onclick: onCancel })),
        message);
    node.addEventListener('keydown', (event) => {
        if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') submit(event);
    });
    return { node, focus: () => title.focus() };
}
