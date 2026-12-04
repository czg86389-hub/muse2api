const PENDING = 'muse2api_pending_connect';

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type !== 'KOMBI_MUSE_IMPORT_TICKET') return false;
  let origin;
  try { origin = new URL(sender.url || '').origin; } catch { origin = ''; }
  const valid = origin === 'http://127.0.0.1:8787'
    && typeof message.ticket === 'string'
    && /^[A-Za-z0-9_-]{32,64}$/.test(message.ticket)
    && message.base === 'http://127.0.0.1:18610'
    && Number.isFinite(message.expires_in)
    && message.expires_in > 0 && message.expires_in <= 600;
  if (!valid) {
    sendResponse({ ok: false });
    return false;
  }
  const pending = {
    ticket: message.ticket,
    base: message.base,
    expires_at: Date.now() + message.expires_in * 1000,
  };
  chrome.storage.local.set({ [PENDING]: pending }).then(() => sendResponse({ ok: true }));
  return true;
});
