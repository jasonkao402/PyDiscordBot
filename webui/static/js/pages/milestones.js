// Milestones page: what the bot collected from the milestone channel. Read-only.
import { getJSON } from '../api.js';
import { el, fmtInt, fmtStamp } from '../dom.js';
import { hitRow, note, searchBox } from '../search.js';

/** @param {HTMLElement} root */
export function mountMilestones(root) {
    const summary = el('p', { class: 'muted num' });
    const projects = el('div', { class: 'project-list' });
    const list = el('div', { class: 'note-list' });
    root.append(
        el('div', { class: 'toolbar' }, el('h2', { text: '里程碑' }),
            el('button', { class: 'btn-plain', text: '重新整理', onclick: show }),
            el('span', { class: 'muted', text: '唯讀，由 bot 從里程碑頻道收進來' })),
        searchBox({
            hint: '預覽：角色目前還搜不到里程碑。這裡用和 search_memory 同一套演算法，只搜里程碑（全部專案，不只下面列出的）。',
            placeholder: '專案名稱或摘要裡的字',
            run: search,
        }),
        projects, summary, list,
    );
    let selected = null;  // project name, null = all
    let request = 0;

    async function search(q) {
        const data = await getJSON(`/api/milestones/search?${new URLSearchParams({ q })}`);
        if (data.status === 'unreadable') return [note(`里程碑資料庫讀不出來：${data.error}`)];
        if (data.status === 'missing' || !data.total) return [note('還沒有里程碑。')];
        if (!data.hits.length) return [note(`${fmtInt(data.total)} 筆里程碑裡沒有相符的。`)];
        const full = data.hits.length === data.limit ? `，最多顯示 ${data.limit} 筆` : '';
        return [
            note(`從 ${fmtInt(data.total)} 筆里程碑裡找，最相關的在前${full}。`),
            ...data.hits.map((h, i) => hitRow(i + 1, { score: h.score, date: fmtStamp(h.sent_at), text: h.summary },
                [el('strong', { class: 'milestone-project', text: h.project })])),
        ];
    }

    function fail(text) {
        projects.replaceChildren();
        summary.textContent = '';
        list.replaceChildren(el('p', { class: 'muted', text }));
    }

    /** Called by the router whenever the view opens, so new milestones show up. */
    async function show() {
        const mine = ++request;
        let data;
        try {
            data = await getJSON(selected === null ? '/api/milestones'
                : `/api/milestones?${new URLSearchParams({ project: selected })}`);
        } catch (err) {
            if (mine === request) fail(`讀取失敗：${err.message}`);
            return;
        }
        if (mine !== request) return;
        if (data.status === 'unreadable') {
            fail(`里程碑資料庫讀不出來：${data.error}`);
            return;
        }
        if (selected !== null && !data.projects.some((p) => p.project === selected)) {
            selected = null;  // the project is gone
            if (data.projects.length) {
                await show();
                return;
            }
        }
        if (!data.projects.length) {
            fail('還沒有里程碑。');
            return;
        }
        render(data);
    }

    function render(data) {
        const all = data.projects.reduce((sum, p) => sum + p.count, 0);
        projects.replaceChildren(
            projectButton(null, '全部專案', all, data.projects[0].last_at),
            ...data.projects.map((p) => projectButton(p.project, p.project, p.count, p.last_at)));
        const matching = selected === null ? all : data.projects.find((p) => p.project === selected).count;
        summary.textContent = matching > data.items.length
            ? `只顯示最新 ${fmtInt(data.items.length)} 筆，共 ${fmtInt(matching)} 筆` : `共 ${fmtInt(matching)} 筆`;
        list.replaceChildren(...data.items.map((m) => el('div', { class: 'milestone-row' },
            el('span', { class: 'time num', text: fmtStamp(m.sent_at) }),
            el('strong', { class: 'milestone-project', text: m.project }),
            el('span', { class: 'milestone-summary', text: m.summary }),
            el('span', { class: 'muted milestone-machine', title: '來源機器', text: m.machine }))));
    }

    function projectButton(name, label, count, lastAt) {
        return el('button', {
            class: 'btn-plain project-card', 'aria-pressed': String(name === selected),
            onclick: () => {
                selected = name;
                show();
            },
        },
            el('strong', { text: label }),
            el('span', { class: 'muted num', text: `${fmtInt(count)} 筆 · ${lastAt.slice(0, 10)}` }));
    }

    return { show };
}
