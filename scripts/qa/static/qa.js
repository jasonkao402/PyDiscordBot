// The QA console page: who speaks where, simulated time, scenario guide, dashboard launcher, verdicts and evidence.
// World actions (chat/skip/scenario/dashboard) and task-card actions use separate locks so they never block or
// overwrite each other, and polling errors never overwrite action errors.
import { getJSON, sendJSON, ConflictError } from '/shared/js/api.js';
import { el, fmtStamp } from '/shared/js/dom.js';

const $ = (id) => document.getElementById(id);
const POLL_MS = 1000;
const SKIPS = [
    { label: '+5 分', minutes: 5 },
    { label: '+1 小時', minutes: 60 },
    { label: '+12 小時', minutes: 720 },
    { label: '下一件事', minutes: 1440, stop_at_message: true },
];

let setup;
let state = null;
let user = localStorage.getItem('qa.user') ?? 'owner';
let place = localStorage.getItem('qa.place') ?? 'lounge';
let task = localStorage.getItem('qa.task') ?? '';
let card = null;
let worldBusy = false;
let cardBusy = false;
let cardSeq = 0;  // monotonic token so rapid task switching never applies stale responses
let askClaude = false;
let shown = '';

function choice(label, pressed, onclick, extra = {}) {
    return el('button', {
        class: 'choice', type: 'button', 'aria-pressed': String(pressed), text: label, onclick,
        disabled: worldBusy, ...extra,
    });
}

function setBanner(id, text) {
    $(id).textContent = text;
    $(id).hidden = !text;
}

const tellAction = (text) => setBanner('action-message', text);
const tellPoll = (text) => setBanner('poll-message', text);

function drawScenarioErrors() {
    const errs = setup?.scenario_errors ?? [];
    if (!errs.length) {
        $('scenario-errors').hidden = true;
        $('scenario-errors').replaceChildren();
        return;
    }
    $('scenario-errors').hidden = false;
    $('scenario-errors').replaceChildren(
        el('strong', { text: '部分情境檔載入失敗（其他情境仍可使用）：' }),
        ...errs.map((e) => el('div', { class: 'wrap', text: `${e.file}：${e.error}` })),
    );
}

/** Run one world action (scenario / say / advance / model / dashboard); independent of card operations. */
async function actWorld(work) {
    if (worldBusy) return;
    worldBusy = true;
    tellAction('');
    drawControls();
    try {
        await work();
    } catch (err) {
        tellAction(err.message.replace(/^\/api\S*: /, ''));
    } finally {
        worldBusy = false;
        drawControls();
        drawState();
    }
}

/** Run one card action (load / verdict / apply / clear); never blocked by chat or fast-forward. */
async function actCard(work) {
    if (cardBusy) return;
    cardBusy = true;
    tellAction('');
    drawCard();
    try {
        await work();
    } catch (err) {
        tellAction(err.message.replace(/^\/api\S*: /, ''));
        if (err instanceof ConflictError) await reloadCurrentCard();
    } finally {
        cardBusy = false;
        drawCard();
    }
}

const start = (id) => actWorld(async () => {
    try {
        state = await sendJSON('POST', '/api/scenario', { scenario: id });
    } catch (err) {
        try {
            state = await getJSON('/api/state');
        } catch {
            state = null;
            shown = '';
        }
        throw err;
    }
});

const skip = ({ minutes, stop_at_message = false }) => actWorld(async () => {
    const before = state?.messages.length ?? 0;
    state = await sendJSON('POST', '/api/advance', { minutes, stop_at_message });
    if (stop_at_message && state.messages.length === before) {
        tellAction('過了 24 小時（模擬時間），沒有新訊息。');
    }
});

const useModel = (mode) => actWorld(async () => {
    askClaude = false;
    const model = await sendJSON('POST', '/api/model', { mode, confirm: mode === 'claude' });
    if (state) state.model = model;
});

const openDashboard = () => actWorld(async () => {
    const dash = await sendJSON('POST', '/api/dashboard/open', {});
    if (state) state.dashboard = dash;
    drawDashboard();
    if (dash?.url) {
        window.open(dash.url, '_blank', 'noopener');
    }
});

function drawDashboard() {
    const dash = state?.dashboard ?? setup?.dashboard;
    const btn = $('open-dashboard');
    const link = $('dashboard-link');
    btn.disabled = worldBusy;
    if (dash?.running && dash?.url) {
        btn.textContent = `打開儀表板（:${dash.port}）`;
        link.href = dash.url;
        link.hidden = false;
    } else if (dash?.error) {
        btn.textContent = '重新打開儀表板（已中斷）';
        link.hidden = true;
    } else {
        btn.textContent = '打開儀表板';
        link.hidden = true;
    }
}

function drawControls() {
    $('skips').replaceChildren(...SKIPS.map((s) => el('button', {
        class: 'btn-plain btn-sm', type: 'button', text: s.label, disabled: worldBusy, onclick: () => skip(s),
    })));
    drawModel();
    drawDashboard();
    $('scenarios').replaceChildren(...setup.scenarios.map((s) => choice(
        s.task ? `${s.task} ${s.title}` : s.title,
        s.id === state?.scenario,
        () => start(s.id),
        { title: '從乾淨的資料重新開始這個情境' },
    )));
    drawGuide();
    $('who').replaceChildren(el('span', { class: 'muted', text: '我是' }), ...setup.users.map((u) => choice(
        u.name === u.label ? u.label : `${u.label}（${u.name}）`, u.key === user,
        () => { user = u.key; localStorage.setItem('qa.user', user); redraw(); }, { title: `ID ${u.id}` },
    )));
    $('where').replaceChildren(el('span', { class: 'muted', text: '在' }), ...setup.places.map((p) => choice(
        p.name, p.key === place, () => { place = p.key; localStorage.setItem('qa.place', place); redraw(); },
    )));
    const me = setup.users.find((u) => u.key === user);
    $('text').placeholder = `以「${me.label}」在${setup.places.find((p) => p.key === place).name}對角色說…`;
    $('say').querySelector('button').disabled = worldBusy;
    for (const btn of $('cards').querySelectorAll('button.load-scenario')) {
        btn.disabled = worldBusy;
    }
}

function drawModel() {
    const model = state?.model ?? { mode: 'fake', calls: 0, limit: 0 };
    const nodes = [
        el('span', { class: 'muted', text: '模型' }),
        choice('假模型', model.mode === 'fake', () => useModel('fake')),
        choice('子代理', model.mode === 'claude', () => { askClaude = true; drawModel(); }),
    ];
    if (model.mode === 'claude' || model.calls) {
        nodes.push(el('span', { class: 'muted num', text: `已用 ${model.calls} / ${model.limit} 次` }));
    }
    if (askClaude && model.mode !== 'claude') {
        nodes.push(
            el('span', { text: `會用掉你的 Claude 額度（${setup.claude_model}，一輪 1 到 3 次）。說話的是 Claude，語氣和正式模型不同。` }),
            el('button', { class: 'btn-send btn-sm', type: 'button', text: '確認使用', disabled: worldBusy, onclick: () => useModel('claude') }),
            el('button', { class: 'btn-plain btn-sm', type: 'button', text: '取消', onclick: () => { askClaude = false; drawModel(); } }),
        );
    }
    $('model').replaceChildren(...nodes);
}

function drawGuide() {
    const scenario = setup.scenarios.find((s) => s.id === state?.scenario);
    if (!scenario) return $('guide').replaceChildren();
    const list = (title, lines) => [el('h3', { text: title }), el('ul', {}, ...lines.map((text) => el('li', { text })))];
    return $('guide').replaceChildren(...list('接下來', scenario.steps), ...list('應該看到', scenario.expect));
}

function fmtCounts(map) {
    const entries = Object.entries(map || {});
    return entries.length ? entries.map(([k, v]) => `${k} ×${v}`).join('、') : '無';
}

function renderActivity(rep) {
    const span = `${rep.from.slice(11, 19)} → ${rep.to.slice(11, 19)}`;
    if (rep.nothing_happened) {
        return [el('div', { class: 'activity-line', text: `快轉（${span}）：這段時間什麼都沒發生。` })];
    }
    const nodes = [
        el('div', {
            class: 'activity-line wrap',
            text: `快轉（${span}）｜迴圈：${fmtCounts(rep.loops)}｜模型請求：${fmtCounts(rep.model_requests)}｜送出訊息：${rep.messages_sent} 則`,
        }),
    ];
    if (rep.outbound?.length) {
        for (const o of rep.outbound) {
            const tag = o.allowed ? `允許 (${o.status})` : `已拒絕 (${o.reason || o.status})`;
            nodes.push(el('div', { class: 'activity-line wrap muted', text: `連外 [${o.method}] ${o.url} → ${tag}` }));
        }
    }
    if (rep.debug?.length) {
        for (const d of rep.debug) {
            nodes.push(el('div', { class: 'activity-line wrap muted', text: d }));
        }
    }
    if (rep.errors?.length) {
        for (const e of rep.errors) {
            nodes.push(el('div', { class: 'activity-line editor-msg error wrap', text: e }));
        }
    }
    return nodes;
}

function drawActivityBox() {
    const box = $('activity');
    const rep = state?.last_advance;
    if (!rep) {
        box.hidden = true;
        box.replaceChildren();
        return;
    }
    box.hidden = false;
    box.className = `activity-box${rep.errors?.length ? ' has-error' : ''}`;
    box.replaceChildren(...renderActivity(rep));
}

function drawState() {
    if (!state) {
        $('now').textContent = '–';
        $('waiting').textContent = '';
        $('activity').hidden = true;
        $('activity').replaceChildren();
        $('chat').replaceChildren(el('p', { class: 'muted', text: '目前沒有載入情境，請從左側選擇一個情境。' }));
        $('turns').replaceChildren(el('p', { class: 'muted', text: '目前沒有載入情境。' }));
        drawDashboard();
        return;
    }
    $('now').textContent = fmtStamp(state.now);
    const replying = state.busy ? ['角色正在回覆…'] : [];
    $('waiting').textContent = [...replying, ...state.waiting.map((w) => `${w.channel}：${w.count} 則待回`
        + (w.due ? `，預定 ${w.due.slice(11, 19)} 一起回` : ''))].join('　');
    drawDashboard();
    drawActivityBox();
    if (state.dashboard?.error && !$('action-message').textContent) {
        tellAction(state.dashboard.error);
    }
    const key = JSON.stringify([state.messages, state.turns, state.failures, state.activity, user]);
    if (key === shown) return;
    shown = key;
    drawChat();
    drawTurns();
}

function drawChat() {
    const mine = setup.users.find((u) => u.key === user).label;
    const chat = $('chat');
    chat.replaceChildren(...(state.messages.length ? state.messages.map((m) => el('div',
        { class: `msg ${m.kind}${m.kind === 'user' && m.label === mine ? ' mine' : ''}` },
        el('div', { class: 'msg-head' }, el('strong', { text: m.name }),
            m.label && m.label !== m.name ? el('span', { class: 'chip', text: m.label }) : null,
            el('span', { text: m.channel_name }), el('span', { class: 'num', text: m.at.slice(11, 19) })),
        el('div', { class: 'msg-text', text: m.text }),
        m.trace_id ? el('button', {
            class: 'btn-plain btn-xs', type: 'button', text: '看這輪的證據',
            onclick: () => showTurn(m.trace_id),
        }) : null)) : [el('p', { class: 'muted', text: '還沒有人說話。' })]));
    chat.scrollTop = chat.scrollHeight;
}

function drawTurns() {
    const failures = state.failures.map((text) => el('p', { class: 'editor-msg error wrap', text }));
    const activityNodes = state.activity?.length ? [
        el('h3', { text: '背景快轉紀錄' }),
        ...state.activity.map((rep) => el('div', { class: `item${rep.errors?.length ? ' has-error' : ''}` }, ...renderActivity(rep))),
    ] : [];
    const turns = state.turns.map((t) => el('div', { class: 'item turn', id: `turn-${t.trace_id}` },
        el('div', { class: 'group' }, el('span', { class: `chip ${t.status}`, text: t.status === 'ok' ? '完成' : t.status }),
            el('span', { text: t.speakers.length ? `說話者：${t.speakers.map((s) => s.name).join('、')}` : '角色主動開口' }),
            el('span', { class: 'muted num', text: `${t.models.length} 次請求 · ${t.elapsed_s.toFixed(1)} 秒` })),
        ...(t.error ? [el('p', { class: 'editor-msg error wrap', text: t.error })] : []),
        ...(t.tool_calls.length ? t.tool_calls.flatMap((c) => [
            el('div', { class: 'wrap', text: `${c.name === 'search_memory' ? '搜尋' : c.name === 'remember' ? '記筆記' : c.name}：${Object.values(c.args).join('｜')}` }),
            el('pre', { class: 'wrap', text: c.result }),
        ]) : [el('p', { class: 'muted', text: '沒有使用工具' })]),
        ...(t.retrieved ? [el('div', { text: '直接附上的搜尋結果' }), el('pre', { class: 'wrap', text: t.retrieved })] : [])));
    $('turns').replaceChildren(
        ...failures,
        ...activityNodes,
        ...(turns.length ? [el('h3', { text: '對話輪次' }), ...turns] : [el('p', { class: 'muted', text: '還沒有任何一輪。' })]),
    );
}

function showTab(name) {
    for (const tab of ['cards', 'turns']) {
        $(tab).hidden = tab !== name;
        $(`tab-${tab}`).setAttribute('aria-pressed', String(tab === name));
    }
}

function showTurn(id) {
    showTab('turns');
    $(`turn-${id}`)?.scrollIntoView({ block: 'start' });
}

// ---- acceptance (independent of worldBusy; guarded by cardSeq to prevent task-ID desync)

async function selectTask(nextTask) {
    task = nextTask;
    localStorage.setItem('qa.task', task);
    const seq = ++cardSeq;
    tellAction('');
    if (!task) {
        card = null;
        drawCard();
        return;
    }
    try {
        const fresh = await getJSON(`/api/cards/${encodeURIComponent(task)}`);
        if (seq !== cardSeq) return;
        card = fresh;
    } catch (err) {
        if (seq !== cardSeq) return;
        card = null;
        tellAction(err.message.replace(/^\/api\S*: /, ''));
    }
    drawCard();
}

async function reloadCurrentCard() {
    const seq = ++cardSeq;
    const myTask = task;
    if (!myTask) {
        card = null;
        return;
    }
    const fresh = await getJSON(`/api/cards/${encodeURIComponent(myTask)}`);
    if (seq === cardSeq && task === myTask) card = fresh;
}

/** Notes that are typed but not saved yet, so a redraw does not lose them. */
function drafts() {
    return new Map([...$('cards').querySelectorAll('textarea')].map((t) => [t.dataset.condition, t.value]));
}

function scenarioRow(scenarioId) {
    if (!scenarioId) return null;
    const found = setup.scenarios.find((s) => s.id === scenarioId);
    if (!found) {
        return el('div', { class: 'scenario-row' },
            el('span', { class: 'warn-text', text: `找不到情境「${scenarioId}」（仍可手動記錄過／不過）` }));
    }
    return el('div', { class: 'scenario-row' },
        el('button', {
            class: 'btn-plain btn-sm load-scenario', type: 'button', text: '載入情境',
            disabled: worldBusy, onclick: () => start(found.id),
        }),
        el('span', { class: 'muted wrap', text: `${found.title}：${found.steps.join(' ')}` }));
}

function conditionItem(c, typed) {
    const r = c.result;
    const myTask = card.id;
    const note = el('textarea', {
        maxlength: '5000', placeholder: '備註（可不填）', 'aria-label': '備註', dataset: { condition: c.text },
    });
    note.value = typed.get(c.text) ?? r?.note ?? '';
    const send = (verdict) => actCard(async () => {
        const seq = ++cardSeq;
        const fresh = await sendJSON('POST', `/api/cards/${encodeURIComponent(myTask)}/result`, {
            condition: c.text, verdict, note: note.value,
        });
        if (seq === cardSeq && task === myTask) card = fresh;
    });
    const lines = [];
    if (r) lines.push(`${fmtStamp(r.at)} 記錄${r.older_code ? '，之後程式有新的 commit，建議重測' : ''}`);
    if (r?.waiting) lines.push(card.reviewed ? '還沒寫進任務卡，按「套用」打勾' : '先記著，審查後才能打勾');
    return el('div', { class: 'item' },
        el('div', { class: 'wrap', text: `${c.ticked ? '☑' : '☐'} ${c.text}` }),
        scenarioRow(c.scenario),
        note,
        el('div', { class: 'group' },
            el('button', {
                class: `choice${r?.verdict === 'pass' ? ' pass' : ''}`, type: 'button', text: '過',
                disabled: cardBusy, onclick: () => send('pass'),
            }),
            el('button', {
                class: `choice${r?.verdict === 'fail' ? ' fail' : ''}`, type: 'button', text: '不過',
                disabled: cardBusy, onclick: () => send('fail'),
            }),
            r?.waiting && card.reviewed ? el('button', {
                class: 'btn-submit btn-sm', type: 'button', text: '套用', disabled: cardBusy,
                onclick: () => actCard(async () => {
                    const seq = ++cardSeq;
                    const fresh = await sendJSON('POST', `/api/cards/${encodeURIComponent(myTask)}/apply`, { condition: c.text });
                    if (seq === cardSeq && task === myTask) card = fresh;
                }),
            }) : null,
            r ? el('button', {
                class: 'btn-plain btn-sm', type: 'button', text: '清除', disabled: cardBusy,
                title: '回到還沒測的狀態，備註也會刪除',
                onclick: () => actCard(async () => {
                    const seq = ++cardSeq;
                    const fresh = await sendJSON('POST', `/api/cards/${encodeURIComponent(myTask)}/clear`, { condition: c.text });
                    note.value = '';
                    if (seq === cardSeq && task === myTask) card = fresh;
                }),
            }) : null),
        ...lines.map((text) => el('div', { class: 'item-state', text })));
}

function drawCard() {
    const typed = drafts();
    const select = el('select', {
        class: 'filter', 'aria-label': '任務',
        onchange: (e) => { selectTask(e.target.value); },
    }, el('option', { value: '', text: '選一張任務卡…' }), ...setup.tasks.map((t) => el('option', { value: t.id, text: `${t.id} ${t.name}` })));
    select.value = task;
    const nodes = [el('div', { class: 'toolbar' }, select)];
    if (card && card.id === task) {
        const [mine, agents] = ['user', 'agent'].map((kind) => card.conditions.filter((c) => c.kind === kind));
        nodes.push(
            el('h3', { text: '使用者驗收' }),
            ...(mine.length ? mine.map((c) => conditionItem(c, typed)) : [el('p', { class: 'muted', text: '這張卡沒有「使用者驗收」。' })]),
            el('h3', { text: '代理驗證（只能看）' }),
            ...agents.map((c) => el('div', { class: 'item agent wrap', text: `${c.ticked ? '☑' : '☐'} ${c.text}` })),
            el('p', { class: 'item-state wrap', text: `結果存在 ${card.path}/qa.json` }),
        );
    }
    $('cards').replaceChildren(...nodes);
}

// ---- start

function redraw() {
    drawControls();
    drawState();
}

async function poll() {
    if (!worldBusy) {
        try {
            const fresh = await getJSON('/api/state');
            tellPoll('');
            if (!worldBusy) {
                const model = JSON.stringify(state?.model);
                state = fresh;
                drawState();
                if (model !== JSON.stringify(state.model)) drawModel();
            }
        } catch (err) {
            tellPoll(err.message.replace(/^\/api\S*: /, '') || '連不上測試台，是不是已經關掉了？');
        }
    }
    setTimeout(poll, POLL_MS);
}

$('say').addEventListener('submit', (event) => {
    event.preventDefault();
    const text = $('text').value.trim();
    if (!text) return;
    actWorld(async () => {
        state = await sendJSON('POST', '/api/say', { user, place, text });
        $('text').value = '';
    }).then(() => $('text').focus());
});
$('open-dashboard').addEventListener('click', () => openDashboard());
$('tab-cards').addEventListener('click', () => showTab('cards'));
$('tab-turns').addEventListener('click', () => showTab('turns'));

setup = await getJSON('/api/setup');
drawScenarioErrors();
if (!setup.users.some((u) => u.key === user)) user = setup.users[0].key;
if (!setup.places.some((p) => p.key === place)) place = setup.places[0].key;
if (!setup.tasks.some((t) => t.id === task)) task = '';
try {
    state = await getJSON('/api/state');
} catch (err) {
    tellPoll(err.message.replace(/^\/api\S*: /, ''));
}
showTab('cards');
redraw();
await selectTask(task);
poll();
