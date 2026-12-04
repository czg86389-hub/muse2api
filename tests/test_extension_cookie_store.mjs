import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../extension/popup.js', import.meta.url), 'utf8');
const cookie = (value, extra = {}) => ({name: 'hatch_sess', value, domain: '.muse.ai', path: '/', httpOnly: true, ...extra});

function fixture({incognito = false, tab = true, stores, cookies, language = 'zh-CN', pending = null} = {}) {
  const active = tab ? {id: 27, incognito} : undefined;
  const storeId = incognito ? 'private-7' : 'regular-3';
  const calls = {reads: [], uploads: [], removed: [], saved: []};
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, {value: '', innerHTML: '', textContent: '', className: '', style: {}, addEventListener() {}});
    return elements.get(id);
  };
  element('base').value = 'https://test.invalid';
  element('key').value = 'fixture-key';
  const context = vm.createContext({
    document: {getElementById: element, querySelectorAll: () => [], documentElement: {}, title: ''},
    navigator: {language}, localStorage: {getItem: () => null},
    chrome: {
      storage: {local: {get: async () => ({muse2api_pending_connect: pending}), set: async value => calls.saved.push(value), remove: async key => calls.removed.push(key)}},
      tabs: {query: async () => active ? [active] : []},
      cookies: {
        getAllCookieStores: async () => stores ?? [
          {id: 'wrong-default', tabIds: [99]}, {id: storeId, tabIds: [27]},
        ],
        getAll: async query => {
          calls.reads.push(query);
          assert.equal(query.storeId, storeId, 'must use the active tab store, including regular mode');
          assert.equal(query.url, 'https://muse.ai/api/session');
          assert.equal(query.domain, undefined, 'must not collect every Muse subdomain');
          return cookies ?? [cookie(incognito ? 'private-valid' : 'regular-valid')];
        },
      },
    },
    fetch: async (url, request) => {
      calls.uploads.push({url, request, body: JSON.parse(request.body)});
      return {status: 200, ok: true, text: async () => JSON.stringify({added: [{id: 'fixture', label: 'fixture'}]})};
    },
  });
  vm.runInContext(source, context);
  return {calls, element, run: code => vm.runInContext(code, context)};
}

let checks = 0;
for (const incognito of [false, true]) {
  const f = fixture({incognito});
  const result = await f.run('grabCookies()');
  assert.equal(result.cookies.hatch_sess, incognito ? 'private-valid' : 'regular-valid');
  assert.equal(f.calls.reads.length, 1);
  checks++;
}
for (const options of [{tab: false}, {stores: [{id: 'wrong-default', tabIds: [99]}]}]) {
  const f = fixture(options);
  await assert.rejects(f.run('grabCookies()'), /Cookie 存储区/);
  assert.equal(f.calls.reads.length, 0, 'unknown store must fail closed');
  checks++;
}
{
  const f = fixture({cookies: [cookie('path-specific', {path:'/api', expirationDate:2000000000}), cookie('root-lower-priority', {expirationDate:2100000000})]});
  const result = await f.run('grabCookies()');
  assert.equal(result.cookies.hatch_sess, 'path-specific');
  assert.equal(result.expires.hatch_sess, 2000000000);
  checks++;
}
{
  const f = fixture({cookies: [cookie('earlier-session'), cookie('later-cookie', {expirationDate:2100000000})]});
  const result = await f.run('grabCookies()');
  assert.equal(result.cookies.hatch_sess, 'earlier-session');
  assert.equal(result.expires.hatch_sess, undefined, 'do not copy expiry from a discarded duplicate');
  checks++;
}
{
  const f = fixture({incognito: true, cookies: [cookie('httpOnly%3Afixture%2Bvalue', {expirationDate:2000000000})]});
  await f.run('run()');
  assert.equal(f.calls.uploads.length, 1);
  assert.equal(f.calls.uploads[0].body.cookies.hatch_sess, 'httpOnly%3Afixture%2Bvalue');
  assert.equal(f.calls.uploads[0].body.expires.hatch_sess, 2000000000);
  assert.match(f.element('log').textContent, /Cookie 来源：当前无痕\/InPrivate窗口/);
  assert.match(f.element('log').textContent, /请到管理页测试账号/);
  checks++;
}
for (const options of [{tab: false}, {cookies: [cookie('')]}]) {
  const f = fixture(options);
  await f.run('run()');
  assert.equal(f.calls.uploads.length, 0);
  assert.equal(f.element('go').disabled, false);
  checks++;
}
{
  const f = fixture({incognito: true, language: 'en-US'});
  await f.run('run()');
  assert.match(f.element('log').textContent, /current Incognito\/InPrivate window/);
  checks++;
}
{
  const f = fixture({pending: {ticket: 'one-time-ticket', base: 'http://127.0.0.1:18610', expires_at: Date.now() + 60_000}});
  await f.run('run()');
  assert.equal(f.calls.uploads.length, 1);
  assert.equal(f.calls.uploads[0].url, 'http://127.0.0.1:18610/admin/accounts/connect-ticket');
  assert.equal(f.calls.uploads[0].request.headers['X-Connect-Ticket'], 'one-time-ticket');
  assert.equal(f.calls.uploads[0].request.headers.Authorization, undefined, 'the permanent key must not be sent');
  assert.deepEqual(f.calls.removed, ['muse2api_pending_connect']);
  assert.equal(f.calls.saved[0].muse2api_ext_cfg.key, '', 'ticket import must clear any previously stored permanent key');
  checks++;
}
{
  const f = fixture({pending: {ticket: 'expired-ticket', base: 'http://127.0.0.1:18610', expires_at: Date.now() - 1}});
  await f.run('run()');
  assert.equal(f.calls.uploads.length, 0, 'expired tickets must never be sent');
  assert.deepEqual(f.calls.removed, ['muse2api_pending_connect']);
  assert.match(f.element('log').textContent, /Conexão temporária expirada/);
  assert.doesNotMatch(f.element('log').textContent, /API Key/);
  checks++;
}
console.log(`PASS: ${checks} extension cookie-store, URL scope, duplicate precedence and import checks; no live cookies/network`);

{
  const f = fixture();
  const payload = '<img src=x onerror="stealSession()">';
  f.run(`log(${JSON.stringify(payload)}, 'bad')`);
  assert.equal(f.element('log').textContent, payload, 'untrusted status text must stay text');
  assert.equal(f.element('log').innerHTML, '', 'status must never parse response data as markup');
  assert.equal(f.element('log').className, 'show bad');
  f.run(`log('status', 'bad\" onmouseover=\"stealSession()')`);
  assert.equal(f.element('log').className, 'show', 'only known status styles may be selected');
}

console.log('PASS: extension status messages render untrusted errors as text, not executable HTML');
