// JSON fetch helpers. A 503 means the bot is still starting (webui/deps.py), which the page shows as a banner.

export class NotReadyError extends Error {}
export class ConflictError extends Error {}

async function parseError(r, path) {
    let detail = '';
    try {
        const body = await r.json();
        if (body && typeof body.detail === 'string') detail = body.detail;
    } catch {
        // non-JSON error body
    }
    const msg = detail ? `${path}: ${detail}` : `${path}: HTTP ${r.status}`;
    if (r.status === 503) return new NotReadyError(msg);
    if (r.status === 409) return new ConflictError(msg);
    return new Error(msg);
}

export async function getJSON(path) {
    const r = await fetch(path, { headers: { Accept: 'application/json' } });
    if (!r.ok) throw await parseError(r, path);
    return r.json();
}

export async function sendJSON(method, path, body = undefined) {
    const headers = { Accept: 'application/json' };
    const init = { method, headers };
    if (body !== undefined) {
        headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(body);
    }
    const r = await fetch(path, init);
    if (!r.ok) throw await parseError(r, path);
    return r.json();
}
