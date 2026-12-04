import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const background = fs.readFileSync(new URL('../extension/background.js', import.meta.url), 'utf8');
const bridge = fs.readFileSync(new URL('../extension/connect-bridge.js', import.meta.url), 'utf8');

{
  let listener, stored, response;
  const context = vm.createContext({
    URL,
    chrome: {storage: {local: {set: async value => { stored = value; }}}},
    chromeRuntime: {},
  });
  context.chrome.runtime = {onMessage: {addListener: fn => { listener = fn; }}};
  vm.runInContext(background, context);
  const accepted = listener({type: 'KOMBI_MUSE_IMPORT_TICKET', ticket: 'a'.repeat(40),
    base: 'http://127.0.0.1:18610', expires_in: 600},
  {url: 'http://127.0.0.1:8787/#/muse'}, value => { response = value; });
  assert.equal(accepted, true);
  await Promise.resolve();
  assert.equal(response.ok, true);
  assert.equal(stored.muse2api_pending_connect.ticket, 'a'.repeat(40));
  assert.equal(stored.muse2api_pending_connect.base, 'http://127.0.0.1:18610');
  listener({type: 'KOMBI_MUSE_IMPORT_TICKET', ticket: 'b'.repeat(40),
    base: 'http://evil.invalid', expires_in: 600},
  {url: 'http://127.0.0.1:8787/'}, value => { response = value; });
  assert.equal(response.ok, false);
}

{
  let handler;
  const sent = [];
  const replies = [];
  const page = {};
  const context = vm.createContext({
    location: {origin: 'http://127.0.0.1:8787'},
    window: {
      addEventListener: (_name, fn) => { handler = fn; },
      postMessage: (message, origin) => replies.push({message, origin}),
    },
    chrome: {runtime: {sendMessage: (message, callback) => { sent.push(message); callback({ok: true}); }}},
  });
  vm.runInContext(bridge, context);
  handler({source: {}, origin: 'http://127.0.0.1:8787', data: {type: 'KOMBI_MUSE_CONNECT'}});
  handler({source: context.window, origin: 'http://evil.invalid', data: {type: 'KOMBI_MUSE_CONNECT'}});
  assert.equal(sent.length, 0);
  handler({source: context.window, origin: 'http://127.0.0.1:8787', data: {
    type: 'KOMBI_MUSE_CONNECT', request_id: 'r1', ticket: 'a'.repeat(40),
    base: 'http://127.0.0.1:18610', expires_in: 600,
  }});
  assert.equal(sent.length, 1);
  assert.equal(replies.at(-1).message.type, 'KOMBI_MUSE_CONNECT_ACK');
  assert.equal(replies.at(-1).message.request_id, 'r1');
  assert.equal(replies.at(-1).message.ok, true);
}

console.log('PASS: Studio handshake accepts only the local origin and stores a short-lived ticket; no real browser or cookies');
