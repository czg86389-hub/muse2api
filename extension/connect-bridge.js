window.addEventListener('message', (event) => {
  if (event.source !== window || event.origin !== location.origin) return;
  const message = event.data;
  if (message?.type !== 'KOMBI_MUSE_CONNECT' || typeof message.request_id !== 'string') return;
  chrome.runtime.sendMessage({
    type: 'KOMBI_MUSE_IMPORT_TICKET',
    ticket: message.ticket,
    base: message.base,
    expires_in: message.expires_in,
  }, (response) => {
    window.postMessage({
      type: 'KOMBI_MUSE_CONNECT_ACK',
      request_id: message.request_id,
      ok: Boolean(response?.ok),
    }, location.origin);
  });
});
