// Page shell: one websocket for everything live, the moderation rail, the "bot is starting" banner, views.
import { getJSON } from './api.js';
import { mountFeeds } from './pages/feeds.js';
import { mountMemory } from './pages/memory.js';
import { mountMilestones } from './pages/milestones.js';
import { mountModeration } from './pages/moderation.js';
import { mountTurns } from './pages/turns.js';
import { mountStrip } from './strip.js';

const wsStatus = document.getElementById('ws-status');
const wsText = document.getElementById('ws-text');
const layout = document.getElementById('layout');
const rail = document.getElementById('rail');
const pendingCount = document.getElementById('pending-count');
const banner = document.getElementById('starting-banner');
const baseTitle = document.title;

// Replies auto-send after a few seconds, so the rail shows up on every view and the tab title carries the count.
const moderation = mountModeration(document.getElementById('moderation'), {
    onCount(n) {
        rail.hidden = n === 0;
        layout.classList.toggle('has-rail', n > 0);
        pendingCount.textContent = n ? String(n) : '';
        document.title = n ? `(${n}) ${baseTitle}` : baseTitle;
    },
});
const turns = mountTurns(document.getElementById('turns'));
const memory = mountMemory(document.getElementById('memory'));
const feeds = mountFeeds(document.getElementById('feeds'));
const milestones = mountMilestones(document.getElementById('milestones'));
const strip = mountStrip(document.getElementById('health'));

const handlers = new Map([
    ['pending', (data) => moderation.render(data)],
    ['inflight', (data) => turns.renderInflight(data)],
    ['trace', (data) => {
        turns.addTrace(data);
        strip.refreshSoon();
    }],
]);

function setLive(live) {
    wsStatus.classList.toggle('connected', live);
    wsText.textContent = live ? 'Live' : 'Disconnected - Reconnecting...';
}

function connect() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.addEventListener('open', () => {
        setLive(true);
        turns.reload();  // turns that finished while disconnected (or a restarted server) only show up this way
    });
    ws.addEventListener('message', (event) => {
        const msg = JSON.parse(event.data);
        const handler = handlers.get(msg.type);
        if (handler) handler(msg.data);
    });
    ws.addEventListener('close', () => {
        setLive(false);
        setTimeout(connect, 2000);
    });
}

// /api/status never answers 503, so it can tell "starting" apart from "down".
async function pollStatus() {
    try {
        const status = await getJSON('/api/status');
        banner.hidden = status.ready;
        if (status.ready) {
            strip.refreshSoon();  // the strip showed "starting" until now
            return;
        }
    } catch (err) {
        console.error('status poll failed:', err);
    }
    setTimeout(pollStatus, 3000);
}

// Hash routes: #turns, #memory, #memory/<persona uid>, #feeds, #milestones. Unknown names fall back to #turns.
const VIEWS = new Set(['turns', 'memory', 'feeds', 'milestones']);

function route() {
    const [hashName, arg] = location.hash.slice(1).split('/');
    const name = VIEWS.has(hashName) ? hashName : 'turns';
    for (const view of document.querySelectorAll('.view')) view.hidden = view.id !== name;
    for (const link of document.querySelectorAll('#nav a')) link.classList.toggle('active', link.dataset.view === name);
    if (name === 'memory') memory.show(arg ? Number(arg) : null);  // reloads each time: memory changes after dreams
    if (name === 'feeds') feeds.show();
    if (name === 'milestones') milestones.show();
}

window.addEventListener('hashchange', route);
route();
connect();
pollStatus();
