// The QA console page: who speaks where, the simulated time, the scenario's guide, verdicts and evidence.
import { getJSON, sendJSON, ConflictError, NotReadyError } from '/shared/js/api.js';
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
let busy = false;
let askClaude = false;
let shown = '';  // what the chat and the evidence show now, to redraw only on a change

function choice(label, pressed, onclick, extra = {}) {
    return el('button', { class: 'choice', type: 'button', 'aria-pressed': String(pressed), text: label, onclick,
        disabled: busy, ...extra });
}

function tell(text) {
    $('message').textContent = text;
    $('message').hidden = !text;
}

/** Run one action; buttons stay disabled meanwhile, a failure is shown on top. */
async function act(work) {
    if (busy) return;
    busy = true;
    tell('');
    drawControls();
    try {
        await work();
    } catch (err) {
        tell(err.message.replace(/^\/api\S*: /, ''));
        if (err instanceof ConflictError) await loadCard();
    } finally {
        busy = false;
        drawControls();
        drawState();
    }
}

const start = (id) => act(async () => { state = await sendJSON('POST', '/api/scenario', { scenario: id }); });

const skip = ({ minutes, stop_at_message = false }) => act(async () => {
    const before = state?.messages.length ?? 0;
    state = await sendJSON('POST', '/api/advance', { minutes, stop_at_message });
    if (stop_at_message && state.messages.length === before) {
        tell('過了 24 小時（模擬時間），沒有新訊息。');
    }
});

const useModel = (mode) => act(async () => {
    askClaude = false;
    const model = await sendJSON('POST', '/api/model', { mode, confirm: mode === 'claude' });
    if (state) state.model = model;
});

function drawControls() {
    $('skips').replaceChildren(...SKIPS.map((s) => el('button', { class: 'btn-plain btn-sm', type: 'button',
        text: s.label, disabled: busy, onclick: () => skip(s) })));
    drawModel();
    $('scenarios').replaceChildren(...setup.scenarios.map((s) => choice(s.task ? `${s.task} ${s.title}` : s.title,
        s.id === state?.scenario, () => start(s.id), { title: '從乾淨的資料重新開始這個情境' })));
    drawGuide();
    $('who').replaceChildren(el('span', { class: 'muted', text: '我是' }), ...setup.users.map((u) => choice(
        u.name === u.label ? u.label : `${u.label}（${u.name}）`, u.key === user,
        () => { user = u.key; localStorage.setItem('qa.user', user); redraw(); }, { title: `ID ${u.id}` })));
    $('where').replaceChildren(el('span', { class: 'muted', text: '在' }), ...setup.places.map((p) => choice(
        p.name, p.key === place, () => { place = p.key; localStorage.setItem('qa.place', place); redraw(); })));
    const me = setup.users.find((u) => u.key === user);
    $('text').placeholder = `以「${me.label}」在${setup.places.find((p) => p.key === place).name}對角色說…`;
    $('say').querySelector('button').disabled = busy;
}

function drawModel() {
    const model = state?.model ?? { mode: 'fake', calls: 0, limit: 0 };
    const nodes = [el('span', { class: 'muted', text: '模型' }),
        choice('假模型', model.mode === 'fake', () => useModel('fake')),
        choice('子代理', model.mode === 'claude', () => { askClaude = true; drawModel(); })];
    if (model.mode === 'claude' || model.calls) {
        nodes.push(el('span', { class: 'muted num', text: `已用 ${model.calls} / ${model.limit} 次` }));
    }
    if (askClaude && model.mode !== 'claude') {
        nodes.push(el('span', { text: `會用掉你的 Claude 額度（${setup.claude_model}，一輪 1 到 3 次）。說話的是 Claude，語氣和正式模型不同。` }),
            el('button', { class: 'btn-send btn-sm', type: 'button', text: '確認使用', onclick: () => useModel('claude') }),
            el('button', { class: 'btn-plain btn-sm', type: 'button', text: '取消', onclick: () => { askClaude = false; drawModel(); } }));
    }
    $('model').replaceChildren(...nodes);
}

function drawGuide() {
    const scenario = setup.scenarios.find((s) => s.id === state?.scenario);
    if (!scenario) return $('guide').replaceChildren();
    const list = (title, lines) => [el('h3', { text: title }), el('ul', {}, ...lines.map((text) => el('li', { text })))];
    return $('guide').replaceChildren(...list('接下來', scenario.steps), ...list('應該看到', scenario.expect));
}

function drawState() {
    if (!state) return;
    $('now').textContent = fmtStamp(state.now);
    const replying = state.busy ? ['角色正在回覆…'] : [];
    $('waiting').textContent = [...replying, ...state.waiting.map((w) => `${w.channel}：${w.count} 則待回`
        + (w.due ? `，預定 ${w.due.slice(11, 19)} 一起回` : ''))].join('　');
    const key = JSON.stringify([state.messages, state.turns, state.failures, user]);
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
        m.trace_id ? el('button', { class: 'btn-plain btn-xs', type: 'button', text: '看這輪的證據',
            onclick: () => showTurn(m.trace_id) }) : null)) : [el('p', { class: 'muted', text: '還沒有人說話。' })]));
    chat.scrollTop = chat.scrollHeight;
}

function drawTurns() {
    const failures = state.failures.map((text) => el('p', { class: 'editor-msg error', text }));
    const turns = state.turns.map((t) => el('div', { class: 'item turn', id: `turn-${t.trace_id}` },
        el('div', { class: 'group' }, el('span', { class: `chip ${t.status}`, text: t.status === 'ok' ? '完成' : t.status }),
            el('span', { text: t.speakers.length ? `說話者：${t.speakers.map((s) => s.name).join('、')}` : '角色主動開口' }),
            el('span', { class: 'muted num', text: `${t.models.length} 次請求 · ${t.elapsed_s.toFixed(1)} 秒` })),
        ...(t.error ? [el('p', { class: 'editor-msg error wrap', text: t.error })] : []),
        ...(t.tool_calls.length ? t.tool_calls.flatMap((c) => [
            el('div', { class: 'wrap', text: `${c.name === 'search_memory' ? '搜尋' : c.name === 'remember' ? '記筆記' : c.name}：${Object.values(c.args).join('｜')}` }),
            el('pre', { class: 'wrap', text: c.result })]) : [el('p', { class: 'muted', text: '沒有使用工具' })]),
        ...(t.retrieved ? [el('div', { text: '直接附上的搜尋結果' }), el('pre', { class: 'wrap', text: t.retrieved })] : [])));
    $('turns').replaceChildren(...failures, ...(turns.length ? turns : [el('p', { class: 'muted', text: '還沒有任何一輪。' })]));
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

// ---- acceptance

async function loadCard() {
    card = task ? await getJSON(`/api/cards/${encodeURIComponent(task)}`) : null;
    drawCard();
}

/** Notes that are typed but not saved yet, so a redraw does not lose them. */
function drafts() {
    return new Map([...$('cards').querySelectorAll('textarea')].map((t) => [t.dataset.condition, t.value]));
}

function conditionItem(c, typed) {
    const r = c.result;
    const note = el('textarea', { maxlength: '5000', placeholder: '備註（可不填）', 'aria-label': '備註', dataset: { condition: c.text } });
    note.value = typed.get(c.text) ?? r?.note ?? '';
    const send = (verdict) => act(async () => {
        card = await sendJSON('POST', `/api/cards/${task}/result`, { condition: c.text, verdict, note: note.value });
        drawCard();
    });
    const lines = [];
    if (r) lines.push(`${fmtStamp(r.at)} 記錄${r.older_code ? '，之後程式有新的 commit，建議重測' : ''}`);
    if (r?.waiting) lines.push(card.reviewed ? '還沒寫進任務卡，按「套用」打勾' : '先記著，審查後才能打勾');
    return el('div', { class: 'item' },
        el('div', { class: 'wrap', text: `${c.ticked ? '☑' : '☐'} ${c.text}` }), note,
        el('div', { class: 'group' },
            el('button', { class: `choice${r?.verdict === 'pass' ? ' pass' : ''}`, type: 'button', text: '過', onclick: () => send('pass') }),
            el('button', { class: `choice${r?.verdict === 'fail' ? ' fail' : ''}`, type: 'button', text: '不過', onclick: () => send('fail') }),
            r?.waiting && card.reviewed ? el('button', { class: 'btn-submit btn-sm', type: 'button', text: '套用', onclick: () => act(async () => {
                card = await sendJSON('POST', `/api/cards/${task}/apply`, { condition: c.text });
                drawCard();
            }) }) : null,
            r ? el('button', { class: 'btn-plain btn-sm', type: 'button', text: '清除', title: '回到還沒測的狀態，備註也會刪除', onclick: () => act(async () => {
                card = await sendJSON('POST', `/api/cards/${task}/clear`, { condition: c.text });
                note.value = '';
                drawCard();
            }) }) : null),
        ...lines.map((text) => el('div', { class: 'item-state', text })));
}

function drawCard() {
    const typed = drafts();
    const select = el('select', { class: 'filter', 'aria-label': '任務', onchange: (e) => {
        task = e.target.value;
        localStorage.setItem('qa.task', task);
        act(loadCard);
    } }, el('option', { value: '', text: '選一張任務卡…' }), ...setup.tasks.map((t) => el('option', { value: t.id, text: `${t.id} ${t.name}` })));
    select.value = task;
    const nodes = [el('div', { class: 'toolbar' }, select)];
    if (card) {
        const [mine, agents] = ['user', 'agent'].map((kind) => card.conditions.filter((c) => c.kind === kind));
        nodes.push(el('h3', { text: '使用者驗收' }),
            ...(mine.length ? mine.map((c) => conditionItem(c, typed)) : [el('p', { class: 'muted', text: '這張卡沒有「使用者驗收」。' })]),
            el('h3', { text: '代理驗證（只能看）' }),
            ...agents.map((c) => el('div', { class: 'item agent wrap', text: `${c.ticked ? '☑' : '☐'} ${c.text}` })),
            el('p', { class: 'item-state wrap', text: `結果存在 ${card.path}/qa.json` }));
    }
    $('cards').replaceChildren(...nodes);
}

// ---- start

function redraw() {
    drawControls();
    drawState();
}

async function poll() {
    if (!busy) {
        try {
            const fresh = await getJSON('/api/state');
            if (!busy) {
                const model = JSON.stringify(state?.model);
                state = fresh;
                drawState();
                if (model !== JSON.stringify(state.model)) drawModel();
            }
        } catch (err) {
            if (!(err instanceof NotReadyError)) tell('連不上測試台，是不是已經關掉了？');
        }
    }
    setTimeout(poll, POLL_MS);
}

$('say').addEventListener('submit', (event) => {
    event.preventDefault();
    const text = $('text').value.trim();
    if (!text) return;
    act(async () => {
        state = await sendJSON('POST', '/api/say', { user, place, text });
        $('text').value = '';
    }).then(() => $('text').focus());
});
$('tab-cards').addEventListener('click', () => showTab('cards'));
$('tab-turns').addEventListener('click', () => showTab('turns'));

setup = await getJSON('/api/setup');
if (!setup.users.some((u) => u.key === user)) user = setup.users[0].key;
if (!setup.places.some((p) => p.key === place)) place = setup.places[0].key;
if (!setup.tasks.some((t) => t.id === task)) task = '';
state = await getJSON('/api/state');
showTab('cards');
redraw();
await act(loadCard);
drawCard();
poll();
