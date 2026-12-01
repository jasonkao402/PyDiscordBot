// JSON fetch helpers. A 503 means the bot is still starting (webui/deps.py), which the page shows as a banner.

export class NotReadyError extends Error {}

export async function getJSON(path) {
    const r = await fetch(path, { headers: { Accept: 'application/json' } });
    if (r.status === 503) throw new NotReadyError(`${path}: bot is starting`);
    if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
    return r.json();
}
