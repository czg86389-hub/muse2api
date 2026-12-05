import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../extension/popup.js', import.meta.url), 'utf8');
const cookie = (value, extra = {}) => ({name: 'hatch_sess', value, domain: '.muse.ai', path: '/', httpOnly: true, ...extra});

function fixture({incognito = false, tab = true, stores, cookies, language = 'zh-CN', pending = null,
                  base = 'https://test.invalid', permissionGranted = true, onPermission, onCookies} = {}) {
  let currentPending = pending;
  const active = tab ? {id: 27, incognito} : undefined;
  const storeId = incognito ? 'private-7' : 'regular-3';
  const calls = {reads: [], uploads: [], removed: [], saved: [], permissionRequests: [], order: []};
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, {value: '', innerHTML: '', textContent: '', className: '', style: {}, addEventListener() {}});
    return elements.get(id);
  };
  element('base').value = base;
  element('key').value = 'fixture-key';
  const context = vm.createContext({
    document: {getElementById: element, querySelectorAll: () => [], documentElement: {}, title: ''},
    URL, navigator: {language}, localStorage: {getItem: () => null},
    chrome: {
      permissions: {request: async value => {
        calls.permissionRequests.push(Array.from(value.origins));
        calls.order.push('permission');
        if (onPermission) await onPermission(value => { currentPending = value; });
        return permissionGranted;
      }},
      storage: {local: {get: async () => {
        calls.order.push('storage');
        return {muse2api_pending_connect: currentPending};
      }, set: async value => calls.saved.push(value), remove: async key => {
        calls.removed.push(key);
        if (key === 'muse2api_pending_connect') currentPending = null;
      }}},
      tabs: {query: async () => active ? [active] : []},
      cookies: {
        getAllCookieStores: async () => stores ?? [
          {id: 'wrong-default', tabIds: [99]}, {id: storeId, tabIds: [27]},
        ],
        getAll: async query => {
          calls.reads.push(query);
          calls.order.push('cookies');
          assert.equal(query.storeId, storeId, 'must use the active tab store, including regular mode');
          assert.equal(query.url, 'https://muse.ai/api/session');
          assert.equal(query.domain, undefined, 'must not collect every Muse subdomain');
          if (onCookies) await onCookies(value => { currentPending = value; });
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
  return {calls, element, run: code => vm.runInContext(code, context), ready: () => vm.runInContext('extensionReady', context)};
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
  await f.ready();
  f.calls.order.length = 0;
  await f.run('run()');
  assert.equal(f.calls.uploads.length, 1, f.element('log').textContent);
  assert.equal(f.calls.uploads[0].body.cookies.hatch_sess, 'httpOnly%3Afixture%2Bvalue');
  assert.equal(f.calls.uploads[0].request.redirect, 'error', 'cookie uploads must not follow redirects');
  assert.deepEqual(f.calls.permissionRequests[0], ['https://test.invalid/*']);
  assert.equal(f.calls.order[0], 'permission', 'request HTTPS permission directly from the click before the first async storage read');
  assert.equal(f.calls.order[1], 'storage');
  assert.ok(f.calls.order.indexOf('permission') < f.calls.order.indexOf('cookies'),
            'obtain destination access before reading Muse cookies');
  assert.equal(f.calls.uploads[0].body.expires.hatch_sess, 2000000000);
  assert.match(f.element('log').textContent, /Cookie 来源：当前无痕\/InPrivate窗口/);
  assert.match(f.element('log').textContent, /请到管理页测试账号/);
  checks++;
}
for (const options of [{tab: false}, {cookies: [cookie('')]}]) {
  const f = fixture(options);
  await f.ready();
  await f.run('run()');
  assert.equal(f.calls.uploads.length, 0);
  assert.equal(f.element('go').disabled, false);
  checks++;
}
{
  const f = fixture({incognito: true, language: 'en-US'});
  await f.ready();
  await f.run('run()');
  assert.match(f.element('log').textContent, /current Incognito\/InPrivate window/);
  checks++;
}
{
  const f = fixture({pending: {ticket: 'one-time-ticket', base: 'http://127.0.0.1:18610', expires_at: Date.now() + 60_000}});
  await f.ready();
  await f.run('run()');
  assert.equal(f.calls.uploads.length, 1);
  assert.equal(f.calls.uploads[0].url, 'http://127.0.0.1:18610/admin/accounts/connect-ticket');
  assert.equal(f.calls.uploads[0].request.headers['X-Connect-Ticket'], 'one-time-ticket');
  assert.equal(f.calls.uploads[0].request.headers.Authorization, undefined, 'the permanent key must not be sent');
  assert.equal(f.calls.permissionRequests.length, 0, 'loopback hosts are pre-authorized by the minimal manifest scope');
  assert.deepEqual(f.calls.removed, ['muse2api_pending_connect']);
  assert.equal(f.calls.saved[0].muse2api_ext_cfg.key, '', 'ticket import must clear any previously stored permanent key');
  await f.run('run()');
  assert.equal(f.calls.uploads.filter(call => call.url.endsWith('/accounts/connect-ticket')).length, 1,
               'a consumed one-time ticket cannot be reused by clicking again');
  checks++;
}
{
  const f = fixture({pending: {ticket: 'expired-ticket', base: 'http://127.0.0.1:18610', expires_at: Date.now() - 1}});
  await f.ready();
  await f.run('run()');
  assert.equal(f.calls.uploads.length, 0, 'expired tickets must never be sent');
  assert.deepEqual(f.calls.removed, ['muse2api_pending_connect']);
  assert.match(f.element('log').textContent, /Conexão temporária expirada/);
  assert.doesNotMatch(f.element('log').textContent, /API Key/);
  checks++;
}
for (const change of [
  {ticket: 'replacement-ticket', expires_at: Date.now() + 60_000, message: /Conexão temporária mudou/},
  {ticket: 'one-time-ticket', expires_at: Date.now() - 1, message: /Conexão temporária expirada/},
]) {
  const pending = {ticket: 'original-ticket', base: 'https://test.invalid', expires_at: Date.now() + 60_000};
  const f = fixture({pending, onPermission: async replace => replace({...pending, ...change})});
  await f.ready();
  await f.run('run()');
  assert.equal(f.calls.reads.length, 0, 'revalidate a one-time ticket after permission UI returns');
  assert.equal(f.calls.uploads.length, 0, 'never upload cookies with a changed or expired ticket');
  assert.match(f.element('log').textContent, change.message);
  if (change.expires_at <= Date.now()) assert.deepEqual(f.calls.removed, ['muse2api_pending_connect']);
  checks++;
}
for (const change of [
  {ticket: 'replacement-ticket', expires_at: Date.now() + 60_000, message: /Conexão temporária mudou/},
  {ticket: 'one-time-ticket', expires_at: Date.now() - 1, message: /Conexão temporária expirada/},
]) {
  const pending = {ticket: 'original-ticket', base: 'http://127.0.0.1:18610', expires_at: Date.now() + 60_000};
  const f = fixture({pending, onCookies: async replace => replace({...pending, ...change})});
  await f.ready();
  await f.run('run()');
  assert.equal(f.calls.reads.length, 1, 'cookies may be read only after the destination is authorized');
  assert.equal(f.calls.uploads.length, 0, 'revalidate the one-time ticket immediately before upload');
  assert.match(f.element('log').textContent, change.message);
  if (change.expires_at <= Date.now()) assert.deepEqual(f.calls.removed, ['muse2api_pending_connect']);
  checks++;
}
{
  const f = fixture({permissionGranted: false});
  await f.ready();
  await f.run('run()');
  assert.equal(f.calls.reads.length, 0, 'do not read Muse cookies if destination permission is denied');
  assert.equal(f.calls.uploads.length, 0);
  assert.match(f.element('log').textContent, /permissão.*serviço/i);
  checks++;
}
{
  const f = fixture({base: 'http://remote.example'});
  await f.ready();
  await f.run('run()');
  assert.equal(f.calls.permissionRequests.length, 0, 'never request an insecure remote host');
  assert.equal(f.calls.reads.length, 0);
  assert.equal(f.calls.uploads.length, 0);
  assert.match(f.element('log').textContent, /HTTPS/);
  checks++;
}
for (const base of ['https://service.example/path', 'https://user:pass@service.example', 'https://service.example/?token=fixture']) {
  const f = fixture({base});
  await f.ready();
  await f.run('run()');
  assert.equal(f.calls.permissionRequests.length, 0, 'reject paths and embedded credentials before prompting');
  assert.equal(f.calls.reads.length, 0, 'reject malformed destinations before reading cookies');
  assert.equal(f.calls.uploads.length, 0);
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
