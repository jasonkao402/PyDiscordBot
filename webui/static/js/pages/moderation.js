// Moderation queue: live list over /ws, with send / hold & edit / reject. Ported from cog_dev/templates/index.html.
import { el } from '../dom.js';

const ActionState = { DEFAULT: 0, COMPLETED: 1, HOLD: 2, REJECTED: 3 };

/**
 * @param {HTMLElement} root
 * @param {{onStatus?: (live: boolean) => void, onCount?: (n: number) => void}} hooks
 */
export function mountModeration(root, { onStatus = () => {}, onCount = () => {} } = {}) {
    const empty = el('p', { class: 'muted', text: '目前沒有待審的回覆。' });
    const queue = el('div', { class: 'queue' });
    root.append(empty, queue);

    const cards = new Map();   // uid -> card element
    const timers = new Map();  // uid -> { start, duration, state } for the visual countdown

    function connect() {
        const proto = location.protocol === 'https:' ? 'wss' : 'ws';
        const ws = new WebSocket(`${proto}://${location.host}/ws`);
        ws.addEventListener('open', () => onStatus(true));
        ws.addEventListener('message', (event) => render(JSON.parse(event.data)));
        ws.addEventListener('close', () => {
            onStatus(false);
            setTimeout(connect, 2000);
        });
    }

    function render(messages) {
        const live = new Set(messages.map((m) => m.uid));
        for (const [uid, card] of cards) {
            if (!live.has(uid)) {
                card.remove();
                cards.delete(uid);
                timers.delete(uid);
            }
        }

        for (const msg of messages) {
            let card = cards.get(msg.uid);
            if (!card) {
                card = buildCard(msg);
                cards.set(msg.uid, card);
                queue.append(card);
                const elapsedMs = msg.remaining !== undefined ? (msg.ttl - msg.remaining) * 1000 : 0;
                timers.set(msg.uid, { start: Date.now() - elapsedMs, duration: msg.ttl * 1000, state: msg.actionState });
                if (msg.actionState === ActionState.HOLD) showEditor(card, msg.uid);
                continue;
            }

            const timer = timers.get(msg.uid);
            timer.state = msg.actionState;
            if (msg.actionState === ActionState.DEFAULT && msg.remaining !== undefined) {
                timer.start = Date.now() - (msg.ttl - msg.remaining) * 1000;  // resync the countdown
                timer.duration = msg.ttl * 1000;
            }

            if (msg.actionState === ActionState.HOLD) {
                showEditor(card, msg.uid);
            } else if (msg.actionState === ActionState.DEFAULT) {
                showText(card, msg.uid);
                const content = card.querySelector('.msg-content');
                if (content.textContent !== msg.content) content.textContent = msg.content;  // e.g. after an edit
            }
        }
        empty.hidden = messages.length > 0;
        onCount(messages.length);
    }

    function buildCard(msg) {
        const card = el('div', { class: 'msg-card' },
            el('div', { class: 'msg-header', text: `Reply to: ${msg.user_display_name}` }),
            el('div', { class: 'msg-input', text: `Input: ${msg.input_msg}` }),
            el('div', { class: 'msg-content', text: msg.content }),
            el('div', { class: 'controls' }),
            el('div', { class: 'progress-container' }, el('div', { class: 'progress-bar' })),
        );
        setControls(card, msg.uid, false);
        return card;
    }

    function setControls(card, uid, held) {
        const controls = card.querySelector('.controls');
        if (held) {
            controls.replaceChildren(
                el('button', { class: 'btn-submit', text: 'Submit Edit & Resume', onclick: () => submitEdit(card, uid) }),
            );
        } else {
            controls.replaceChildren(
                el('button', { class: 'btn-send', text: 'Send Now', onclick: () => act(uid, 'send') }),
                el('button', { class: 'btn-hold', text: 'Hold & Edit', onclick: () => act(uid, 'hold') }),
                el('button', { class: 'btn-reject', text: 'Reject', onclick: () => act(uid, 'reject') }),
            );
        }
    }

    // Swap the reply text for a textarea (HOLD), keeping whatever the admin already typed.
    function showEditor(card, uid) {
        const content = card.querySelector('.msg-content');
        if (!content) return;
        const textarea = el('textarea', { class: 'msg-content-edit' });
        textarea.value = content.textContent;
        content.replaceWith(textarea);
        setControls(card, uid, true);
    }

    function showText(card, uid) {
        const textarea = card.querySelector('.msg-content-edit');
        if (!textarea) return;
        textarea.replaceWith(el('div', { class: 'msg-content', text: textarea.value }));
        setControls(card, uid, false);
    }

    function tick() {
        const now = Date.now();
        for (const [uid, timer] of timers) {
            const bar = cards.get(uid)?.querySelector('.progress-bar');
            if (!bar) continue;
            if (timer.state === ActionState.HOLD) {
                bar.style.backgroundColor = 'var(--yellow)';  // frozen while held
                continue;
            }
            const remainingPct = Math.max(0, 100 - ((now - timer.start) / timer.duration) * 100);
            bar.style.width = `${remainingPct}%`;
            bar.style.backgroundColor = remainingPct <= 20 ? 'var(--red)' : 'var(--accent)';
        }
        requestAnimationFrame(tick);
    }

    async function act(uid, action) {
        try {
            await fetch(`/action/${action}?msg_id=${encodeURIComponent(uid)}`, { method: 'POST' });
        } catch (err) {
            console.error('Action failed:', err);
        }
    }

    async function submitEdit(card, uid) {
        const textarea = card.querySelector('.msg-content-edit');
        try {
            await fetch('/action/submit_edit', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ msg_id: uid, new_content: textarea.value }),
            });
        } catch (err) {
            console.error('Edit failed:', err);
        }
    }

    connect();
    requestAnimationFrame(tick);
}
