// Health strip (top bar): uptime, recent prompt-cache hit rate, and today's usage per model from /api/health.
// Request-billed models show count / daily limit (the quota is what runs out); token-billed ones show $.
import { getJSON, NotReadyError } from './api.js';
import { el, fmtPercent } from './dom.js';

const POLL_MS = 15000;
const MARQUEE_MS = 12000;  // there and back: twice the animation-duration of .pill-name-text
const BILLING_TITLE = {
    request: '依次計費：每次請求扣 1 次額度，看次數',
    token: '依 token 計費：看花費',
    mixed: '⚠️ 多個 provider 用同一個 model id 但計費方式不同：次數和花費都列出來',
    unknown: '⚠️ config 沒寫這個 provider 的 billing（"token" 或 "request"）：次數和花費都列出來',
};

function fmtDuration(seconds) {
    const m = Math.floor(seconds / 60);
    if (m < 60) return `${m}m`;
    const h = Math.floor(m / 60);
    return h < 48 ? `${h}h ${m % 60}m` : `${Math.floor(h / 24)}d ${h % 24}h`;
}

/** The model name in a box of limited width; CSS scrolls it when it does not fit. */
function modelName(name) {
    const text = el('span', { class: 'pill-name-text', text: name });
    text.style.animationDelay = `-${Date.now() % MARQUEE_MS}ms`;  // go on where the previous render was
    return el('span', { class: 'pill-name' }, text);
}

function modelPill(m) {
    const parts = [m.limit ? `${m.requests}/${m.limit} req` : `${m.requests} req`];
    if (m.cost !== null) parts.push(`$${m.cost.toFixed(4)}`);
    if (m.errors) parts.push(`${m.errors} err`);
    const used = m.limit ? m.requests / m.limit : 0;
    const level = used >= 1 ? 'bad' : used >= 0.9 || m.errors ? 'warn' : '';
    const flag = m.billing === 'mixed' || m.billing === 'unknown' ? '⚠️ ' : '';
    return el('span', {
        class: `pill ${level}`,
        title: `${m.model}\n${BILLING_TITLE[m.billing] ?? m.billing}\n今日 cache 命中 ${fmtPercent(m.cache_hit)}`,
    }, flag, modelName(m.model), ` · ${parts.join(' · ')}`);
}

/** @param {HTMLElement} root  @returns {{refreshSoon: () => void}} */
export function mountStrip(root) {
    let timer = null;
    let soon = null;

    function render(h) {
        const offset = h.tz_offset_hours >= 0 ? `+${h.tz_offset_hours}` : String(h.tz_offset_hours);
        root.replaceChildren(
            el('span', { class: 'pill', title: `今天 = ${h.day}（額度在 UTC${offset} 的午夜重置）`, text: `up ${fmtDuration(h.uptime_s)}` }),
            el('span', { class: 'pill', title: '最近一小時 chat 請求的 prompt cache 命中率（cached / prompt tokens）',
                text: `cache 1h ${fmtPercent(h.chat_cache_hit_1h)}` }),
            ...h.models.map(modelPill),
        );
    }

    async function refresh() {
        clearTimeout(timer);
        try {
            render(await getJSON('/api/health'));
        } catch (err) {
            const starting = err instanceof NotReadyError;
            if (!starting) console.error('health refresh failed:', err);
            root.replaceChildren(el('span', { class: starting ? 'pill' : 'pill bad', text: starting ? '啟動中…' : '用量讀取失敗' }));
        }
        timer = setTimeout(() => (document.visibilityState === 'visible' ? refresh() : (timer = null)), POLL_MS);
    }

    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && timer === null) refresh();
    });
    refresh();

    return {
        refreshSoon() {  // after a turn finished: its requests just landed in llm_usage
            clearTimeout(soon);
            soon = setTimeout(refresh, 800);
        },
    };
}
