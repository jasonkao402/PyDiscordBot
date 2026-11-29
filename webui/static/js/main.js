import { mountModeration } from './pages/moderation.js';

const status = document.getElementById('ws-status');
const statusText = document.getElementById('ws-text');

mountModeration(document.getElementById('moderation'), {
    onStatus(live) {
        status.classList.toggle('connected', live);
        statusText.textContent = live ? 'Live' : 'Disconnected - Reconnecting...';
    },
});
