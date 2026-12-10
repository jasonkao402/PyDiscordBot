// Memory page & editor: each persona's long-term memory. View/edit memory pages (with version history & restore),
// manage pending/rejected notes, check consolidation status, and run the search_memory probe.
// Routes: #memory (first persona) and #memory/<persona uid>.
import { ConflictError, getJSON, NotReadyError, sendJSON } from '../api.js';
import { diffPre, el, fmtStamp } from '../dom.js';

const NOTE_STATUS = {
    pending: { text: '待整理', class: 'note-pending' },
    integrated: { text: '已納入', class: 'note-integrated' },
    rejected: { text: '已退回', class: 'note-rejected' },
};

function errorText(err) {
    if (err instanceof NotReadyError) return 'Bot 正在啟動，稍後按「重新整理」。';
    if (err instanceof ConflictError) return '版本已變動（可能剛跑過自動整理），請按「重新整理」後再修改。';
    return `操作失敗：${err.message}`;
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
            el('span', { class: 'muted', text: '手動編輯記憶頁會自動保留版本歷史，改完下一輪聊天立即生效' })),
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
            p.reply_mode === 'passive'
                ? el('span', { class: 'chip empty', title: '被動模式：訊息先堆著，過一陣子一起回（/replymode）', text: '被動回覆' })
                : null,
            p.proactive
                ? el('span', { class: 'chip empty', title: '會主動找有開啟 /proactive me 的人聊天', text: '主動' })
                : null,
        )));
    }

    async function refreshCurrent() {
        await show(currentPid);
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
            personaSection(pid, data.persona, data.speakers, refreshCurrent),
            indexSection(data.memory_index),
            pagesSection(pid, data.pages, data.page_chars ?? 1500, refreshCurrent),
            notesSection(pid, data.notes, data.note_counts, data.note_limit, refreshCurrent),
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

const ROLE_META = {
    sys: { text: 'sys', class: 'role-sys' },
    user: { text: 'user', class: 'role-user' },
    bot: { text: 'bot', class: 'role-bot' },
};

function personaSection(pid, persona, speakers, onChanged) {
    const statusLine = el('p', { class: 'editor-msg muted', hidden: true });
    const bodySlot = el('div', { class: 'page-body' });
    const pre = el('pre', { text: persona.content || '' });
    let draftGetter = () => ({ persona_name: persona.name, content: persona.content });

    const previewBtn = el('button', {
        class: 'btn-plain btn-sm',
        text: '預覽',
        onclick: () => openPromptPreview(pid, draftGetter(), speakers),
    });
    const editBtn = el('button', { class: 'btn-plain btn-sm', text: '編輯', onclick: openEditor });

    function showReadMode() {
        draftGetter = () => ({ persona_name: persona.name, content: persona.content });
        statusLine.hidden = true;
        editBtn.hidden = false;
        bodySlot.replaceChildren(pre);
    }

    function openEditor() {
        editBtn.hidden = true;
        statusLine.hidden = true;
        const nameInput = el('input', {
            class: 'filter persona-name-input',
            type: 'text',
            maxlength: '120',
            'aria-label': '角色名稱',
        });
        nameInput.value = persona.name;
        const textarea = el('textarea', {
            class: 'memory-editor',
            rows: String(Math.min(24, Math.max(8, (persona.content || '').split('\n').length + 2))),
            'aria-label': '編輯角色設定（Persona）',
        });
        textarea.value = persona.content || '';
        draftGetter = () => ({ persona_name: nameInput.value, content: textarea.value });

        const counter = el('span', { class: 'muted num char-count' });
        function updateCount() {
            counter.textContent = `${textarea.value.trim().length} 字`;
        }
        textarea.addEventListener('input', updateCount);
        updateCount();

        const saveBtn = el('button', { class: 'btn-submit btn-sm', text: '儲存', onclick: save });
        const cancelBtn = el('button', { class: 'btn-plain btn-sm', text: '取消', onclick: showReadMode });

        async function save() {
            const nextName = nameInput.value.trim();
            const nextContent = textarea.value.trim();
            if (!nextName || !nextContent) {
                statusLine.textContent = '角色名稱與設定內容都不能是空白。';
                statusLine.className = 'editor-msg error';
                statusLine.hidden = false;
                return;
            }
            if (nextName === persona.name && nextContent === (persona.content || '').trim()) {
                showReadMode();
                return;
            }
            saveBtn.disabled = true;
            cancelBtn.disabled = true;
            statusLine.textContent = '儲存中…';
            statusLine.className = 'editor-msg muted';
            statusLine.hidden = false;
            try {
                await sendJSON('PATCH', `/api/memory/personas/${pid}`, {
                    persona_name: nextName,
                    content: nextContent,
                });
                await onChanged();
            } catch (err) {
                statusLine.textContent = errorText(err);
                statusLine.className = 'editor-msg error';
                statusLine.hidden = false;
                saveBtn.disabled = false;
                cancelBtn.disabled = false;
            }
        }

        textarea.addEventListener('keydown', (e) => {
            if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                e.preventDefault();
                save();
            }
        });

        bodySlot.replaceChildren(
            el('div', { class: 'persona-edit-name' },
                el('label', { class: 'muted', text: '名稱' }),
                nameInput),
            textarea,
            el('div', { class: 'editor-bar' },
                saveBtn,
                cancelBtn,
                counter,
                el('span', { class: 'muted editor-hint', text: 'Ctrl+Enter 儲存 · 若 Bot 正在執行，請在 Discord 執行 /clearcache 生效' }),
            ),
        );
        textarea.focus();
    }

    bodySlot.replaceChildren(pre);
    const meta = `更新於 ${fmtStamp(persona.updated_at)} · ${(persona.content || '').length} 字`;
    const volatile = persona.volatile_placeholders?.length
        ? el('span', {
            class: 'chip error',
            title: '系統提示內含會每輪變動的佔位符，會破壞 prefix cache',
            text: `含變動佔位符：${persona.volatile_placeholders.map((p) => `{{${p}}}`).join(', ')}`,
        })
        : null;

    return section('人設卡（Persona）',
        el('div', { class: 'memory-page' },
            el('div', { class: 'page-head' },
                el('div', { class: 'page-head-info' },
                    el('strong', { text: persona.name }),
                    el('span', { class: 'muted num', text: ` · ${meta}` }),
                    volatile && ' ',
                    volatile),
                el('div', { class: 'page-actions' }, previewBtn, editBtn)),
            bodySlot,
            statusLine,
        ));
}

function openPromptPreview(pid, draft, speakers) {
    const speakerSelect = el('select', { class: 'filter', 'aria-label': '預覽說話者' },
        el('option', { value: '', text: '說話者：預覽使用者' }),
        ...speakers.map((s) => el('option', { value: s.uid, text: `說話者：${s.name}` })));
    if (speakers.length) speakerSelect.value = speakers[0].uid;

    const body = el('div', { class: 'preview-body' }, el('p', { class: 'muted', text: '載入預覽中…' }));
    const summaryBar = el('div', { class: 'pill-row preview-summary' });

    function setAllOpen(open) {
        for (const d of body.querySelectorAll('details')) d.open = open;
    }

    const dialog = el('dialog', { class: 'preview-dialog' },
        el('div', { class: 'preview-head' },
            el('strong', { text: '發送結構預覽' }),
            speakerSelect,
            el('button', { class: 'btn-plain btn-xs', text: '全部展開', onclick: () => setAllOpen(true) }),
            el('button', { class: 'btn-plain btn-xs', text: '全部收合', onclick: () => setAllOpen(false) }),
            el('span', { class: 'spacer' }),
            el('button', { class: 'btn-plain btn-sm', text: '關閉', onclick: () => dialog.close() })),
        summaryBar,
        body,
    );

    dialog.addEventListener('click', (e) => {
        if (e.target === dialog) dialog.close();
    });
    dialog.addEventListener('close', () => dialog.remove());

    async function load() {
        body.replaceChildren(el('p', { class: 'muted', text: '載入預覽中…' }));
        summaryBar.replaceChildren();
        try {
            const payload = {
                persona_name: draft.persona_name,
                content: draft.content,
            };
            if (speakerSelect.value) payload.speaker_uid = speakerSelect.value;
            const r = await sendJSON('POST', `/api/memory/personas/${pid}/preview_prompt`, payload);
            summaryBar.replaceChildren(
                el('span', { class: 'pill', text: `共 ${r.messages.length} 則訊息` }),
                el('span', { class: 'pill', text: `歷史 ${r.history_turns} 輪` }),
                el('span', { class: 'pill', text: `總計 ${r.total_chars} 字` }),
                r.volatile_placeholders.length > 0 && el('span', {
                    class: 'pill bad',
                    text: `⚠️ 含變動佔位符：${r.volatile_placeholders.join(', ')}`,
                }),
            );
            body.replaceChildren(...r.messages.map((m, idx) => {
                const role = ROLE_META[m.role] ?? { text: m.role, class: '' };
                const isHistory = m.segments.length === 1 && m.segments[0].tag === 'history';
                const segNodes = m.segments.map((seg) => el('details', { class: 'preview-seg', open: !isHistory },
                    el('summary', { class: 'preview-seg-head' },
                        el('span', { class: `tag-chip tag-${seg.tag.replace(/\./g, '-')}`, text: seg.tag }),
                        el('span', { text: seg.label }),
                        el('span', { class: 'muted num', text: ` · ${seg.content.length} 字` })),
                    el('pre', { text: seg.content }),
                ));
                return el('details', { class: 'preview-msg', open: !isHistory },
                    el('summary', { class: 'preview-msg-head' },
                        el('span', { class: `chip ${role.class}`, text: role.text }),
                        el('span', { class: 'muted num', text: `#${idx + 1}` }),
                        el('strong', { text: m.label }),
                        el('span', { class: 'muted num', text: ` · ${m.chars} 字` })),
                    el('div', { class: 'preview-msg-body' }, ...segNodes),
                );
            }));
        } catch (err) {
            body.replaceChildren(el('p', { class: 'editor-msg error', text: errorText(err) }));
        }
    }

    speakerSelect.addEventListener('change', load);
    document.body.append(dialog);
    dialog.showModal();
    load();
}

function pagesSection(pid, pages, pageChars, onChanged) {
    if (!pages.length) return section('記憶頁（0）', el('p', { class: 'muted', text: '還沒有記憶頁：做過夢之後才會出現。' }));
    return section(`記憶頁（${pages.length}）`, ...pages.map((page) => pageCard(pid, page, pageChars, onChanged)));
}

function pageCard(pid, page, pageChars, onChanged) {
    const history = el('div', { class: 'page-history' });
    const statusLine = el('p', { class: 'editor-msg muted', hidden: true });
    const meta = `v${page.version} · 更新於 ${fmtStamp(page.updated_at)} · 來自 ${page.sources} 輪對話`;
    const bodySlot = el('div', { class: 'page-body' });
    const pre = el('pre', { text: page.content });
    const editBtn = el('button', { class: 'btn-plain btn-sm', text: '編輯', onclick: openEditor });
    const historyBtn = page.version > 1 ? el('button', {
        class: 'btn-plain btn-sm',
        text: `版本歷史（${page.version} 版）`,
        onclick: () => toggleHistory(historyBtn, history, pid, page, onChanged),
    }) : null;

    function showReadMode() {
        statusLine.hidden = true;
        editBtn.hidden = false;
        bodySlot.replaceChildren(pre);
    }

    function openEditor() {
        editBtn.hidden = true;
        statusLine.hidden = true;
        const textarea = el('textarea', {
            class: 'memory-editor',
            rows: String(Math.min(24, Math.max(8, page.content.split('\n').length + 2))),
            'aria-label': `編輯 ${page.label} 記憶頁`,
        });
        textarea.value = page.content;
        const counter = el('span', { class: 'muted num char-count' });
        function updateCount() {
            const len = textarea.value.trim().length;
            counter.textContent = `${len} / ${pageChars} 字`;
            counter.classList.toggle('over-limit', len > pageChars);
        }
        textarea.addEventListener('input', updateCount);
        updateCount();

        const saveBtn = el('button', { class: 'btn-submit btn-sm', text: '儲存', onclick: save });
        const cancelBtn = el('button', { class: 'btn-plain btn-sm', text: '取消', onclick: showReadMode });
        const delConfirm = twoStepConfirm('刪除此頁', '確認刪除記憶頁', async () => {
            saveBtn.disabled = true;
            cancelBtn.disabled = true;
            try {
                await sendJSON('DELETE', `/api/memory/personas/${pid}/pages/${page.page_uid}?expected_version=${page.version}`);
                await onChanged();
            } catch (err) {
                statusLine.textContent = errorText(err);
                statusLine.className = 'editor-msg error';
                statusLine.hidden = false;
                saveBtn.disabled = false;
                cancelBtn.disabled = false;
            }
        });

        async function save() {
            const next = textarea.value.trim();
            if (!next) {
                statusLine.textContent = '記憶頁不能是空白（若要刪除請按「刪除此頁」）。';
                statusLine.className = 'editor-msg error';
                statusLine.hidden = false;
                return;
            }
            if (next === page.content.trim()) {
                showReadMode();
                return;
            }
            saveBtn.disabled = true;
            cancelBtn.disabled = true;
            statusLine.textContent = '儲存中…';
            statusLine.className = 'editor-msg muted';
            statusLine.hidden = false;
            try {
                await sendJSON('PUT', `/api/memory/personas/${pid}/pages/${page.page_uid}`, {
                    content: next,
                    expected_version: page.version,
                });
                await onChanged();
            } catch (err) {
                statusLine.textContent = errorText(err);
                statusLine.className = 'editor-msg error';
                statusLine.hidden = false;
                saveBtn.disabled = false;
                cancelBtn.disabled = false;
            }
        }

        textarea.addEventListener('keydown', (e) => {
            if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                e.preventDefault();
                save();
            }
        });

        bodySlot.replaceChildren(
            textarea,
            el('div', { class: 'editor-bar' },
                saveBtn,
                cancelBtn,
                counter,
                el('span', { class: 'muted editor-hint', text: 'Ctrl+Enter 儲存' }),
                el('span', { class: 'spacer' }),
                delConfirm,
            ),
        );
        textarea.focus();
    }

    bodySlot.replaceChildren(pre);
    const overChip = page.content.length > pageChars
        ? el('span', { class: 'chip empty', title: `超過建議字數 ${pageChars} 字，可用付費模型做一次全頁壓縮整理`,
            text: `超過建議字數（${page.content.length}/${pageChars}）` })
        : null;
    const rulesChip = page.rules_entries != null && page.rules_entries > page.rules_limit
        ? el('span', { class: 'chip empty', title: `群組規則與默契不會被自動刪除：超過 ${page.rules_limit} 條時請手動合併`,
            text: `群組規則過多（${page.rules_entries}/${page.rules_limit}）` })
        : null;
    return el('div', { class: 'memory-page' },
        el('div', { class: 'page-head' },
            el('div', { class: 'page-head-info' },
                el('strong', { text: page.label }),
                el('span', { class: 'muted num', text: page.user_uid ? ` uid ${page.user_uid} · ${meta}` : ` · ${meta}` }),
                overChip && ' ',
                overChip,
                rulesChip && ' ',
                rulesChip),
            el('div', { class: 'page-actions' }, editBtn, historyBtn)),
        bodySlot,
        statusLine,
        history,
    );
}

/** Inline two-step confirmation button (no window.confirm, CSP-safe). */
function twoStepConfirm(label, confirmLabel, onConfirm) {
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

async function toggleHistory(button, box, pid, page, onChanged) {
    if (box.childElementCount) {
        box.hidden = !box.hidden;
        return;
    }
    button.disabled = true;
    try {
        const versions = await getJSON(`/api/memory/personas/${pid}/pages/${page.page_uid}/history`);
        const errBox = el('p', { class: 'editor-msg error', hidden: true });
        box.replaceChildren(errBox, ...versions.map((v) => {
            const restore = !v.current ? twoStepConfirm(`還原到 v${v.version}`, `確認還原 v${v.version}`, async () => {
                errBox.hidden = true;
                try {
                    await sendJSON('PUT', `/api/memory/personas/${pid}/pages/${page.page_uid}`, {
                        content: v.content,
                        expected_version: page.version,
                    });
                    await onChanged();
                } catch (err) {
                    errBox.textContent = errorText(err);
                    errBox.hidden = false;
                }
            }) : null;
            return el('div', { class: 'page-version' },
                el('div', { class: 'version-head' },
                    el('span', { class: 'muted num', text: `v${v.version}${v.current ? '（目前）' : ''} · ${fmtStamp(v.updated_at)}` }),
                    restore),
                v.diff ? diffPre(v.diff) : el('p', { class: 'muted', text: '第一版。' }),
                el('details', {}, el('summary', { text: '全文' }), el('pre', { text: v.content })),
            );
        }));
    } catch (err) {
        box.replaceChildren(el('p', { class: 'muted', text: errorText(err) }));
    } finally {
        button.disabled = false;
    }
}

function notesSection(pid, notes, counts, limit, onChanged) {
    const total = counts.pending + counts.integrated + counts.rejected;
    const filter = el('select', { class: 'filter', 'aria-label': '筆記狀態', onchange: apply },
        el('option', { value: '', text: `全部（${total}）` }),
        ...Object.entries(NOTE_STATUS).map(([key, s]) => el('option', { value: key, text: `${s.text}（${counts[key]}）` })));
    const errLine = el('p', { class: 'editor-msg error', hidden: true });
    const rows = notes.map((n) => noteRow(pid, n, errLine, onChanged));
    function apply() {
        for (const row of rows) row.hidden = Boolean(filter.value) && row.dataset.status !== filter.value;
    }
    return section(`筆記（${total}）`,
        el('div', { class: 'toolbar' }, filter,
            total > limit && el('span', { class: 'muted', text: `只列出最新 ${limit} 則` })),
        errLine,
        notes.length ? el('div', { class: 'note-list' }, ...rows) : el('p', { class: 'muted', text: '還沒有筆記。' }));
}

function noteRow(pid, n, errLine, onChanged) {
    const contentSlot = el('span', { class: 'note-content' });
    const actionsSlot = el('span', { class: 'note-actions' });
    const editable = n.status !== 'integrated';

    async function runMutation(fn) {
        errLine.hidden = true;
        try {
            await fn();
            await onChanged();
        } catch (err) {
            errLine.textContent = errorText(err);
            errLine.hidden = false;
        }
    }

    function showRead() {
        const text = n.content || '';
        const isLong = text.length > 140 || text.split('\n').length > 3;
        if (isLong) {
            const body = el('div', { class: 'hit-text-body clamped', text });
            const cue = el('span', { class: 'hit-toggle muted', text: `展開全文（${text.length} 字）` });
            function toggleNote() {
                const clamped = body.classList.toggle('clamped');
                cue.textContent = clamped ? `展開全文（${text.length} 字）` : '收合';
            }
            const toggleWrap = el('div', {
                class: 'note-collapsible',
                role: 'button',
                tabindex: '0',
                title: '點擊展開或收合',
                onclick: toggleNote,
                onkeydown: (e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        toggleNote();
                    }
                },
            }, body, cue);
            contentSlot.replaceChildren(
                toggleWrap,
                n.reason && el('span', { class: 'muted note-reason', text: ` · ${n.reason}` }),
            );
        } else {
            contentSlot.replaceChildren(
                el('span', { text }),
                n.reason && el('span', { class: 'muted note-reason', text: ` · ${n.reason}` }),
            );
        }
        if (!editable) {
            actionsSlot.replaceChildren();
            return;
        }
        const editBtn = el('button', { class: 'btn-plain btn-xs', text: '編輯', onclick: showEdit });
        const toggleBtn = n.status === 'pending'
            ? el('button', {
                class: 'btn-plain btn-xs',
                text: '退回',
                onclick: () => runMutation(() => sendJSON('PATCH', `/api/memory/personas/${pid}/notes/${n.note_uid}`, {
                    status: 'rejected',
                    reason: '手動退回',
                })),
            })
            : el('button', {
                class: 'btn-plain btn-xs',
                text: '恢復待整理',
                onclick: () => runMutation(() => sendJSON('PATCH', `/api/memory/personas/${pid}/notes/${n.note_uid}`, {
                    status: 'pending',
                })),
            });
        const delBtn = twoStepConfirm('刪除', '確認刪除', () => runMutation(() =>
            sendJSON('DELETE', `/api/memory/personas/${pid}/notes/${n.note_uid}`)));
        actionsSlot.replaceChildren(editBtn, toggleBtn, delBtn);
    }

    function showEdit() {
        const input = el('textarea', { class: 'note-editor', rows: '2', 'aria-label': '編輯筆記' });
        input.value = n.content;
        const save = el('button', {
            class: 'btn-submit btn-xs',
            text: '儲存',
            onclick: () => {
                const next = input.value.trim();
                if (!next) {
                    errLine.textContent = '筆記內容不能是空白。';
                    errLine.hidden = false;
                    return;
                }
                if (next === n.content.trim()) {
                    showRead();
                    return;
                }
                runMutation(() => sendJSON('PATCH', `/api/memory/personas/${pid}/notes/${n.note_uid}`, { content: next }));
            },
        });
        const cancel = el('button', { class: 'btn-plain btn-xs', text: '取消', onclick: showRead });
        contentSlot.replaceChildren(input);
        actionsSlot.replaceChildren(save, cancel);
        input.focus();
    }

    showRead();
    return el('div', { class: 'note-row', dataset: { status: n.status } },
        el('span', { class: `chip ${NOTE_STATUS[n.status]?.class ?? ''}`, text: NOTE_STATUS[n.status]?.text ?? n.status }),
        el('span', { class: 'who', text: n.user_name ?? '（無）' }),
        contentSlot,
        el('span', { class: 'muted num time', text: fmtStamp(n.created_at) }),
        actionsSlot,
    );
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
    const errLine = el('p', { class: 'editor-msg error', hidden: true });
    const form = el('form', { class: 'toolbar', onsubmit: onSubmit }, query, speaker, k,
        el('button', { class: 'btn-submit', type: 'submit', text: '搜尋' }));

    async function runSearch() {
        const q = query.value.trim();
        if (!q) return;
        const params = new URLSearchParams({ q });
        if (speaker.value) params.set('speaker_uid', speaker.value);
        if (k.value) params.set('k', k.value);
        errLine.hidden = true;
        results.replaceChildren(el('p', { class: 'muted', text: '搜尋中…' }));
        try {
            const r = await getJSON(`/api/memory/personas/${pid}/search?${params}`);
            results.replaceChildren(
                r.hits.length ? hitTable(pid, r.hits, errLine, runSearch) : el('p', { class: 'muted', text: '沒有命中。' }),
                el('h4', { text: '模型會讀到的工具結果' }),
                el('pre', { text: r.formatted }),
            );
        } catch (err) {
            results.replaceChildren(el('p', { class: 'muted', text: errorText(err) }));
        }
    }

    function onSubmit(event) {
        event.preventDefault();
        runSearch();
    }

    return section('搜尋測試',
        el('p', { class: 'muted', text: '跑的是角色真正的 search_memory（BM25 + grep，用 RRF 合併）。'
            + '這次 session 裡的對話已經在 prompt 裡，所以不會被搜到；命中的舊對話紀錄可以直接編輯或刪除清洗。' }),
        form, errLine, results);
}

function hitTable(pid, hits, errLine, onChanged) {
    const tbody = el('tbody');
    hits.forEach((h, i) => {
        const isTranscript = h.kind === 'transcript' && Boolean(h.msg_uid);
        const editRow = el('tr', { class: 'hit-edit-row', hidden: true });

        function openEdit() {
            errLine.hidden = true;
            const userInput = el('textarea', { class: 'note-editor', rows: '2', 'aria-label': '使用者說' });
            userInput.value = h.user_prompt ?? '';
            const replyInput = el('textarea', { class: 'note-editor', rows: '4', 'aria-label': '角色回覆' });
            replyInput.value = h.main_content ?? '';

            const saveBtn = el('button', { class: 'btn-submit btn-sm', text: '儲存', onclick: save });
            const cancelBtn = el('button', { class: 'btn-plain btn-sm', text: '取消', onclick: closeEdit });

            async function save() {
                const nextReply = replyInput.value.trim();
                if (!nextReply) {
                    errLine.textContent = '角色回覆不能是空白（若要整輪移除請按「刪除」）。';
                    errLine.hidden = false;
                    return;
                }
                saveBtn.disabled = true;
                cancelBtn.disabled = true;
                errLine.hidden = true;
                try {
                    await sendJSON('PATCH', `/api/memory/personas/${pid}/interactions/${h.msg_uid}`, {
                        user_prompt: userInput.value.trim(),
                        main_content: nextReply,
                    });
                    await onChanged();
                } catch (err) {
                    errLine.textContent = errorText(err);
                    errLine.hidden = false;
                    saveBtn.disabled = false;
                    cancelBtn.disabled = false;
                }
            }

            function closeEdit() {
                editRow.hidden = true;
                editRow.replaceChildren();
            }

            for (const box of [userInput, replyInput]) {
                box.addEventListener('keydown', (e) => {
                    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                        e.preventDefault();
                        save();
                    }
                });
            }

            editRow.replaceChildren(el('td', { colspan: '7', class: 'hit-edit-cell' },
                el('div', { class: 'hit-edit-grid' },
                    el('label', { class: 'muted' }, '使用者說（user_prompt）', userInput),
                    el('label', { class: 'muted' }, '角色回覆（main_content）', replyInput),
                ),
                el('div', { class: 'editor-bar' },
                    saveBtn,
                    cancelBtn,
                    el('span', { class: 'muted editor-hint', text: `msg #${h.msg_uid} · Ctrl+Enter 儲存` }),
                ),
            ));
            editRow.hidden = false;
            replyInput.focus();
        }

        const actionsCell = isTranscript
            ? el('td', { class: 'hit-actions' },
                el('button', { class: 'btn-plain btn-xs', text: '編輯', onclick: openEdit }),
                twoStepConfirm('刪除', '確認刪除', async () => {
                    errLine.hidden = true;
                    try {
                        await sendJSON('DELETE', `/api/memory/personas/${pid}/interactions/${h.msg_uid}`);
                        await onChanged();
                    } catch (err) {
                        errLine.textContent = errorText(err);
                        errLine.hidden = false;
                    }
                }))
            : el('td', { class: 'muted', text: '–' });

        const isLong = h.text.length > 140 || h.text.split('\n').length > 3;
        let textCell;
        if (isLong) {
            const body = el('div', { class: 'hit-text-body clamped', text: h.text });
            const cue = el('span', { class: 'hit-toggle muted', text: `展開全文（${h.text.length} 字）` });
            function toggleText() {
                const clamped = body.classList.toggle('clamped');
                cue.textContent = clamped ? `展開全文（${h.text.length} 字）` : '收合';
            }
            textCell = el('td', {
                class: 'hit-text collapsible',
                role: 'button',
                tabindex: '0',
                title: '點擊展開或收合',
                onclick: toggleText,
                onkeydown: (e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        toggleText();
                    }
                },
            }, body, cue);
        } else {
            textCell = el('td', { class: 'hit-text', text: h.text });
        }

        tbody.append(
            el('tr', {},
                el('td', { class: 'num', text: i + 1 }),
                el('td', { class: 'num', text: h.score.toFixed(4) }),
                el('td', { text: h.kind }),
                el('td', { class: 'model', text: h.label }),
                el('td', { class: 'num', text: h.date || '–' }),
                textCell,
                actionsCell,
            ),
            editRow,
        );
    });

    return el('div', { class: 'table-wrap' }, el('table', { class: 'requests hits' },
        el('thead', {}, el('tr', {}, ...['#', 'score', '種類', '來源', '日期', '內容', '操作'].map((h) => el('th', { text: h })))),
        tbody,
    ));
}
