/* Muse2API Cookie 导入 —— 读取 muse.ai 的 cookie 并 POST 到 muse2api 服务。
 *
 * 关键点：用 chrome.cookies 而不是 document.cookie。
 * muse.ai 的关键会话 cookie（hatch_sess / hatch_vml）带 httpOnly，
 * 网页 JS 读不到，只有浏览器扩展的 cookies 接口能拿到。
 * hatch_gw 是可重新签发的路由缓存，不应阻止账号导入。
 */

const $ = (id) => document.getElementById(id);
const STORE = 'muse2api_ext_cfg';
let pendingConnect = null;

// Keep the action unavailable until the saved destination/ticket is loaded.
$('go').disabled = true;

const manifestVersion = chrome.runtime?.getManifest?.().version;
if (manifestVersion) $('extensionVersion').textContent = `v${manifestVersion}`;

const ESSENTIAL = ['hatch_sess'];

/* ================= 界面语言 / UI language =================
 * 中文是源语言；葡语、英语通过下面的词典替换。
 * 新增中文文案时，请在 I18N_PT / I18N_EN 或对应的 PATTERNS 里补齐。 */
const LANG_STORE = 'muse2api_lang';
const LANG = (() => {
  try { const v = localStorage.getItem(LANG_STORE); if (v === 'zh' || v === 'en' || v === 'pt') return v; } catch (e) {}
  const browserLanguage = (navigator.language || '').toLowerCase();
  return browserLanguage.startsWith('zh') ? 'zh' : browserLanguage.startsWith('pt') ? 'pt' : 'en';
})();
function setLang(v) {
  try { localStorage.setItem(LANG_STORE, v); } catch (e) {}
  location.reload();
}

/* 整句：中文 → 英文 */
const I18N_EN = {
  // popup.html 静态文案
  'Muse2API Cookie 导入': 'Muse2API Cookie Import',
  '把当前浏览器里 muse.ai 的登录态，一键同步到你的 muse2api 服务。':
    'Sync the muse.ai login session from this browser to your muse2api service in one click.',
  '服务地址（BASE URL）': 'Service URL (BASE URL)',
  'API Key': 'API Key',
  '账号标签（可留空）': 'Account label (optional)',
  '例如 muse-main': 'e.g. muse-main',
  '读取并导入': 'Read and import',
  // popup.js 日志 / 状态
  '请先填服务地址': 'Please enter the service URL first',
  '请先填 API Key': 'Please enter the API Key first',
  'Conexão temporária recebida do Estúdio. A chave principal não será pedida.': 'A temporary Studio connection is ready. The permanent key will not be requested.',
  '连接已过期，请回到 Estúdio 再点一次“连接账号”。': 'The connection expired. Return to Studio and click “Connect account” again.',
  '已收到 Estúdio 的一次性连接授权。无需填写 API Key。': 'A one-time Studio connection is ready. No API Key is needed.',
  '正在读取 muse.ai 的 Cookie…': 'Reading muse.ai cookies…',
  '无法确认当前窗口的 Cookie 存储区。请在已登录 Muse 的窗口中打开扩展，并确认已允许扩展在无痕/InPrivate 模式运行。':
    'Cannot identify the current window\'s cookie store. Open the extension in the window signed in to Muse, and allow it in Incognito/InPrivate mode if needed.',
  '正在读取当前{window}窗口的 muse.ai Cookie…': 'Reading muse.ai cookies from the current {window} window…',
  '无痕/InPrivate': 'Incognito/InPrivate',
  '普通': 'regular',
  '\nCookie 来源：当前{window}窗口。导入仅保存登录态，请到管理页测试账号。':
    '\nCookie source: current {window} window. Import only saves the session; test the account on the admin page.',
  '没读到 muse.ai 的 Cookie。\n请先在这个浏览器里打开并登录 https://muse.ai/ ，再回来点一次。':
    'No muse.ai cookies found.\nOpen and log in to https://muse.ai/ in this browser first, then click again.',
  '读到 {n} 条 Cookie，但缺核心项：{missing}\n未读到登录会话，请检查当前浏览器的登录状态和扩展权限。':
    'Read {n} cookies, but missing core items such as: {missing}\nThe login session could not be read. Check this browser\'s login and extension permissions.',
  '读到 {n} 条 Cookie，正在上传到 {base} …': 'Read {n} cookies, uploading to {base} …',
  'API Key 不对（服务返回 401）。\n请到管理页「账号池」页顶部复制正确的 API Key。':
    'Invalid API Key (the service returned 401).\nCopy the correct API Key from the top of the "Account Pool" tab on the admin page.',
  '导入失败：HTTP {status}\n{body}': 'Import failed: HTTP {status}\n{body}',
  '(自动)': '(auto)',
  '未知': 'unknown',
  '✓ 导入成功\n账号标签：{label}\n账号 ID：{id}\nCookie 条数：{count}\n有效期到：{expires}\n':
    '✓ Imported successfully\nAccount label: {label}\nAccount ID: {id}\nCookie count: {count}\nValid until: {expires}\n',
  '✓ 已更新登录会话\n账号标签：{label}\n账号 ID：{id}\nCookie 条数：{count}\n有效期到：{expires}\n':
    '✓ Login session updated\nAccount label: {label}\nAccount ID: {id}\nCookie count: {count}\nValid until: {expires}\n',
  '\n注意：{warning}': '\nNote: {warning}',
  '出错了：{msg}\n\n常见原因：\n· 服务地址填错或服务没启动\n· 这个地址不是 https（或证书不被信任）\n· 浏览器拦截了跨域请求':
    'Something went wrong: {msg}\n\nCommon causes:\n· The service URL is wrong or the service is not running\n· The URL is not https (or the certificate is not trusted)\n· The browser blocked the cross-origin request',
  // 服务端（/admin/accounts）可能返回的整句
  '未解析到任何 cookie，请检查格式': 'No cookies could be parsed; please check the format',
  '缺少 Authorization: Bearer <key>': 'Missing Authorization: Bearer <key>',
  'API key 无效': 'Invalid API key',
  'Endereço do serviço inválido.': 'Invalid service address.',
  'Use somente o endereço principal do serviço, sem caminho ou parâmetros.': 'Enter only the service root address, without a path or parameters.',
  'Endereços fora deste computador precisam usar HTTPS.': 'Service addresses outside this computer must use HTTPS.',
  'Permissão negada para o endereço do serviço. Nenhum cookie foi lido.': 'Permission denied for the service address. No cookies were read.',
  'Conexão temporária expirada. Volte ao Estúdio e clique novamente em “Conectar conta”.': 'The temporary connection expired. Return to Studio and click “Connect account” again.',
  'Conexão temporária mudou. Feche e abra novamente o complemento.': 'The temporary connection changed. Close and reopen the extension.',
  'Conexão temporária chegou agora. Feche e abra novamente o complemento.': 'A temporary connection just arrived. Close and reopen the extension.',
  'Falha ao carregar a configuração: {msg}': 'Could not load the configuration: {msg}',
};

/* 整句：中文 → Português (Brasil) */
const I18N_PT = {
  'Muse2API Cookie 导入': 'Importação de Cookies do Muse2API',
  '把当前浏览器里 muse.ai 的登录态，一键同步到你的 muse2api 服务。':
    'Envie a sessão do muse.ai deste navegador para o seu serviço Muse2API.',
  '服务地址（BASE URL）': 'Endereço do serviço',
  'API Key': 'Chave de acesso',
  '账号标签（可留空）': 'Nome da conta (opcional)',
  '例如 muse-main': 'Ex.: Conta Muse 1',
  '读取并导入': 'Conectar conta',
  '请先填服务地址': 'O endereço do serviço está vazio.',
  '请先填 API Key': 'A chave de acesso está vazia.',
  '已收到 Estúdio 的一次性连接授权。无需填写 API Key。':
    'Autorização temporária recebida do Estúdio. Você não precisa informar uma chave.',
  '正在读取 muse.ai 的 Cookie…': 'Lendo a sessão do muse.ai…',
  '无法确认当前窗口的 Cookie 存储区。请在已登录 Muse 的窗口中打开扩展，并确认已允许扩展在无痕/InPrivate 模式运行。':
    'Não consegui identificar esta janela. Abra a extensão na janela em que você entrou no Muse; no modo anônimo, permita o uso da extensão.',
  '正在读取当前{window}窗口的 muse.ai Cookie…': 'Lendo os cookies do muse.ai desta janela {window}…',
  '无痕/InPrivate': 'anônima',
  '普通': 'normal',
  '\nCookie 来源：当前{window}窗口。导入仅保存登录态，请到管理页测试账号。':
    '\nSessão lida desta janela {window}. O serviço vai salvar a conexão; depois, confira a conta na tela do Muse.',
  '没读到 muse.ai 的 Cookie。\n请先在这个浏览器里打开并登录 https://muse.ai/ ，再回来点一次。':
    'Não encontrei a sessão do muse.ai.\nAbra https://muse.ai/ neste navegador, entre na sua conta e tente novamente.',
  '读到 {n} 条 Cookie，但缺核心项：{missing}\n未读到登录会话，请检查当前浏览器的登录状态和扩展权限。':
    'Encontrei {n} cookies, mas faltam itens essenciais: {missing}.\nA sessão não foi enviada. Confira se você entrou no Muse e se a extensão tem permissão.',
  '读到 {n} 条 Cookie，正在上传到 {base} …': 'Sessão encontrada. Conectando ao serviço {base}…',
  'API Key 不对（服务返回 401）。\n请到管理页「账号池」页顶部复制正确的 API Key。':
    'A chave de acesso foi recusada.\nVolte ao Estúdio e inicie a conexão novamente.',
  '导入失败：HTTP {status}\n{body}': 'Não foi possível conectar (erro {status}).\n{body}',
  '(自动)': '(automático)',
  '未知': 'não informado',
  '✓ 导入成功\n账号标签：{label}\n账号 ID：{id}\nCookie 条数：{count}\n有效期到：{expires}\n':
    '✓ Conta conectada\nNome: {label}\nCódigo: {id}\nItens da sessão: {count}\nConexão válida até: {expires}\n',
  '✓ 已更新登录会话\n账号标签：{label}\n账号 ID：{id}\nCookie 条数：{count}\n有效期到：{expires}\n':
    '✓ A conexão da conta foi atualizada\nNome: {label}\nCódigo: {id}\nItens da sessão: {count}\nConexão válida até: {expires}\n',
  '\n注意：{warning}': '\nAviso: {warning}',
  '出错了：{msg}\n\n常见原因：\n· 服务地址填错或服务没启动\n· 这个地址不是 https（或证书不被信任）\n· 浏览器拦截了跨域请求':
    'Não consegui conectar: {msg}\n\nConfira se o endereço está correto e se o serviço está ligado.',
  '未解析到任何 cookie，请检查格式': 'O serviço não conseguiu ler os dados da sessão.',
  '缺少 Authorization: Bearer <key>': 'A autorização temporária expirou. Volte ao Estúdio e conecte novamente.',
  'API key 无效': 'A chave de acesso não é válida.',
  'Endereço do serviço inválido.': 'O endereço do serviço não é válido.',
  'Use somente o endereço principal do serviço, sem caminho ou parâmetros.': 'Informe somente o endereço principal do serviço, sem caminho nem parâmetros.',
  'Endereços fora deste computador precisam usar HTTPS.': 'Endereços fora deste computador precisam usar HTTPS.',
  'Permissão negada para o endereço do serviço. Nenhum cookie foi lido.': 'A permissão para o serviço foi negada. Nenhuma sessão foi lida.',
};

/* 含富文本的块：data-i18n="key" → 英文 innerHTML */
const I18N_EN_HTML = {
  steps: '<b>Before you start, check two things:</b><br>\n'
    + '    1. You are logged in to <a href="https://muse.ai/" target="_blank"\n'
    + '       style="color:#4f8cff">muse.ai</a> in <b>this browser</b> (you can see the chat interface).<br>\n'
    + '    2. The service URL and API Key above are filled in (you can copy them from the top of the "Account Pool" tab on the muse2api admin page).',
  foot: 'This extension does only one thing: it uses the browser\'s <code>chrome.cookies</code> API to read muse.ai\n'
    + '    cookies (including the httpOnly ones) and POSTs them to the service URL you entered.\n'
    + '    Nothing is collected or uploaded to any third-party server.',
};

const I18N_PT_HTML = {
  steps: '<b>Antes de conectar:</b><br>\n'
    + '    1. Entre no <a href="https://muse.ai/" target="_blank" style="color:#4f8cff">muse.ai</a> neste navegador.\n'
    + '    2. Deixe aberta a janela em que sua conta Muse está conectada e clique em <b>Conectar conta</b>.',
  foot: 'A extensão lê a sessão do muse.ai nesta janela e a envia somente ao endereço de serviço mostrado acima.\n'
    + '    Na conexão iniciada pelo Estúdio, o endereço chega por uma autorização temporária.',
};

/* 服务端返回的含变量文案：[正则, 替换串] */
const I18N_EN_PATTERNS = [
  [/^缺少核心 cookie：(.*)，该账号可能无法生成$/s, 'Missing core cookies: $1; this account may not be able to generate'],
];
const I18N_PT_PATTERNS = [
  [/^缺少核心 cookie：(.*)，该账号可能无法生成$/s, 'Faltam itens essenciais da sessão: $1. Talvez esta conta não consiga gerar clipes.'],
];

function t(s, vars) {
  let out = s;
  if (LANG !== 'zh' && typeof s === 'string') {
    const dictionary = LANG === 'pt' ? I18N_PT : I18N_EN;
    const patterns = LANG === 'pt' ? I18N_PT_PATTERNS : I18N_EN_PATTERNS;
    if (Object.prototype.hasOwnProperty.call(dictionary, s)) out = dictionary[s];
    else for (const [re, rep] of patterns) if (re.test(s)) { out = s.replace(re, rep); break; }
  }
  if (vars) out = out.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(vars[k]) : m));
  return out;
}

function applyLang() {
  $('langSel').value = LANG;
  if (LANG === 'zh') return;
  document.documentElement.lang = LANG === 'pt' ? 'pt-BR' : 'en';
  document.title = t(document.title);
  document.querySelectorAll('[data-i18n]').forEach((el) => {
    const html = (LANG === 'pt' ? I18N_PT_HTML : I18N_EN_HTML)[el.dataset.i18n];
    if (html) el.innerHTML = html;
  });
  document.querySelectorAll('[data-i18n-text]').forEach((el) => {
    el.textContent = t(el.textContent.trim());
  });
  document.querySelectorAll('[placeholder]').forEach((el) => {
    el.placeholder = t(el.placeholder);
  });
}

function log(html, cls) {
  const el = $('log');
  el.className = cls && ['ok', 'bad', 'warn'].includes(cls) ? `show ${cls}` : 'show';
  // Service responses and browser errors are untrusted. Render them as text so a
  // crafted error cannot execute markup inside this privileged extension popup.
  el.textContent = String(html);
}

/* 规范化服务地址：去掉结尾斜杠和 /v1 后缀 */
function normBase(v) {
  let s = (v || '').trim();
  if (!s) return '';
  if (!/^https?:\/\//i.test(s)) s = 'https://' + s;
  s = s.replace(/\/+$/, '');
  s = s.replace(/\/v1$/i, '');
  return s;
}

function destination(base) {
  let url;
  try { url = new URL(base); } catch (e) { throw new Error('Endereço do serviço inválido.'); }
  if (url.username || url.password || url.search || url.hash || (url.pathname !== '/' && url.pathname !== '')) {
    throw new Error('Use somente o endereço principal do serviço, sem caminho ou parâmetros.');
  }
  const loopback = url.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(url.hostname);
  if (url.protocol !== 'https:' && !loopback) {
    throw new Error('Endereços fora deste computador precisam usar HTTPS.');
  }
  return { url, loopback };
}

async function allowDestination(base) {
  const { url, loopback } = destination(base);
  if (!loopback) {
    const origin = `https://${url.hostname}/*`;
    const granted = await chrome.permissions.request({ origins: [origin] });
    if (!granted) throw new Error('Permissão negada para o endereço do serviço. Nenhum cookie foi lido.');
  }
}

async function loadCfg() {
  const o = await chrome.storage.local.get([STORE, 'muse2api_pending_connect']);
  pendingConnect = o.muse2api_pending_connect || null;
  const c = o[STORE] || {};
  if (c.base) $('base').value = c.base;
  if (c.key) $('key').value = c.key;
  if (c.label) $('label').value = c.label;
  const pending = o.muse2api_pending_connect;
  if (pending?.ticket && pending.expires_at > Date.now()) {
    $('base').value = pending.base;
    $('manualConfig').style.display = 'none';
    $('ticketNotice').style.display = 'block';
    log(t('已收到 Estúdio 的一次性连接授权。无需填写 API Key。'), 'ok');
  }
  // 没有配置过就尝试从当前标签页猜一个（用户在管理页上时）
  if (!c.base) {
    try {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      const u = tab && tab.url ? new URL(tab.url) : null;
      if (u && /\/admin/.test(u.pathname)) {
        $('base').value = u.origin;
        const k = new URLSearchParams(u.search).get('key');
        if (k) $('key').value = k;
      }
    } catch (e) { /* 忽略 */ }
  }
  $('go').disabled = false;
}

async function saveCfg({ clearKey = false } = {}) {
  await chrome.storage.local.set({
    [STORE]: {
      base: normBase($('base').value),
      key: clearKey ? '' : $('key').value.trim(),
      label: $('label').value.trim(),
    },
  });
}

async function grabCookies() {
  // A spanning extension shares its regular context with incognito windows.
  // Select the active tab's store explicitly; never guess or fall back.
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const stores = await chrome.cookies.getAllCookieStores();
  const store = tab && stores.find((s) => s.tabIds.includes(tab.id));
  if (!store) {
    throw new Error(t('无法确认当前窗口的 Cookie 存储区。请在已登录 Muse 的窗口中打开扩展，并确认已允许扩展在无痕/InPrivate 模式运行。'));
  }
  const windowKind = t(tab.incognito ? '无痕/InPrivate' : '普通');
  log(t('正在读取当前{window}窗口的 muse.ai Cookie…', { window: windowKind }));
  // URL filtering excludes unrelated subdomains and paths. Chrome orders
  // matches by longest path, then earliest creation time (as cookies.get does).
  const all = await chrome.cookies.getAll({ url: 'https://muse.ai/api/session', storeId: store.id });
  const out = Object.create(null), exp = Object.create(null);
  for (const c of all) {
    if (Object.prototype.hasOwnProperty.call(out, c.name)) continue;
    out[c.name] = c.value;
    if (c.expirationDate) exp[c.name] = Math.floor(c.expirationDate);
  }
  return { cookies: out, expires: exp, windowKind };
}

async function run() {
  let pending = pendingConnect;
  if (pending && (!Number.isFinite(pending.expires_at) || pending.expires_at <= Date.now())) {
    pendingConnect = null;
    void chrome.storage.local.remove('muse2api_pending_connect');
    return log(t('Conexão temporária expirada. Volte ao Estúdio e clique novamente em “Conectar conta”.'), 'bad');
  }
  const base = normBase(pending?.base || $('base').value);
  const key = $('key').value.trim();
  const label = $('label').value.trim();

  if (!base) return log(t('请先填服务地址'), 'bad');
  if (!pending && !key) return log(t('请先填 API Key'), 'bad');

  $('go').disabled = true;
  log(t('正在读取 muse.ai 的 Cookie…'));

  try {
    // Call permissions.request synchronously from the button click, before
    // any storage/API await can consume Chrome's transient user activation.
    await allowDestination(base);
    const saved = await chrome.storage.local.get('muse2api_pending_connect');
    const currentPending = saved.muse2api_pending_connect;
    if (pending && (!Number.isFinite(currentPending?.expires_at) || currentPending.expires_at <= Date.now())) {
      await chrome.storage.local.remove('muse2api_pending_connect');
      pendingConnect = null;
      return log(t('Conexão temporária expirada. Volte ao Estúdio e clique novamente em “Conectar conta”.'), 'bad');
    }
    if (pending && currentPending?.ticket !== pending.ticket) {
      return log(t('Conexão temporária mudou. Feche e abra novamente o complemento.'), 'bad');
    }
    if (pending) {
      pending = currentPending;
      pendingConnect = currentPending;
    }
    if (!pending && currentPending?.ticket) {
      return log(t('Conexão temporária chegou agora. Feche e abra novamente o complemento.'), 'bad');
    }
    const { cookies, expires, windowKind } = await grabCookies();
    const names = Object.keys(cookies);
    if (!names.length) {
      return log(t('没读到 muse.ai 的 Cookie。\n请先在这个浏览器里打开并登录 '
                 + 'https://muse.ai/ ，再回来点一次。'), 'bad');
    }
    const missing = ESSENTIAL.filter((n) => !cookies[n]);
    if (missing.length) {
      log(t('读到 {n} 条 Cookie，但缺核心项：{missing}\n'
          + '未读到登录会话，请检查当前浏览器的登录状态和扩展权限。',
          { n: names.length, missing: missing.join(LANG === 'en' ? ', ' : '、') }), 'warn');
      return;
    }

    if (pending) {
      const latest = (await chrome.storage.local.get('muse2api_pending_connect')).muse2api_pending_connect;
      if (!Number.isFinite(latest?.expires_at) || latest.expires_at <= Date.now()) {
        await chrome.storage.local.remove('muse2api_pending_connect');
        pendingConnect = null;
        return log(t('Conexão temporária expirada. Volte ao Estúdio e clique novamente em “Conectar conta”.'), 'bad');
      }
      if (latest.ticket !== pending.ticket) {
        return log(t('Conexão temporária mudou. Feche e abra novamente o complemento.'), 'bad');
      }
      pending = latest;
      pendingConnect = latest;
    }

    log(t('读到 {n} 条 Cookie，正在上传到 {base} …', { n: names.length, base }));

    const endpoint = pending ? '/admin/accounts/connect-ticket' : '/admin/accounts';
    const headers = { 'Content-Type': 'application/json' };
    if (pending) headers['X-Connect-Ticket'] = pending.ticket;
    else headers.Authorization = 'Bearer ' + key;
    const r = await fetch(base + endpoint, {
      method: 'POST',
      headers,
      body: JSON.stringify({ label, cookies, expires }),
      redirect: 'error',
    });

    const text = await r.text();
    let data;
    try { data = JSON.parse(text); } catch (e) { data = { raw: text }; }

    if (r.status === 401) {
      if (pending) return log(t('连接已过期，请回到 Estúdio 再点一次“连接账号”。'), 'bad');
      return log(t('API Key 不对（服务返回 401）。\n'
                 + '请到管理页「账号池」页顶部复制正确的 API Key。'), 'bad');
    }
    if (!r.ok) {
      const body = typeof data.detail === 'string' ? t(data.detail) : text.slice(0, 300);
      return log(t('导入失败：HTTP {status}\n{body}', { status: r.status, body }), 'bad');
    }

    const a = (data.added && data.added[0]) || {};
    if (pending) {
      await chrome.storage.local.remove('muse2api_pending_connect');
      pendingConnect = null;
    }
    await saveCfg({ clearKey: Boolean(pending) });
    log(t(data.relogin ? '✓ 已更新登录会话\n账号标签：{label}\n账号 ID：{id}\nCookie 条数：{count}\n有效期到：{expires}\n'
                       : '✓ 导入成功\n账号标签：{label}\n账号 ID：{id}\nCookie 条数：{count}\n有效期到：{expires}\n', {
          label: a.label || label || t('(自动)'),
          id: a.id || '?',
          count: a.cookie_count || names.length,
          expires: a.expires_at ? new Date(a.expires_at * 1000).toLocaleString() : t('未知'),
        })
        + t('\nCookie 来源：当前{window}窗口。导入仅保存登录态，请到管理页测试账号。', { window: windowKind })
        + (data.warning ? t('\n注意：{warning}', { warning: t(data.warning) }) : ''), 'ok');
  } catch (e) {
    log(t('出错了：{msg}\n\n常见原因：\n'
        + '· 服务地址填错或服务没启动\n'
        + '· 这个地址不是 https（或证书不被信任）\n'
        + '· 浏览器拦截了跨域请求', { msg: e && e.message ? e.message : String(e) }), 'bad');
  } finally {
    $('go').disabled = false;
  }
}

applyLang();
$('langSel').addEventListener('change', (e) => setLang(e.target.value));
$('go').addEventListener('click', run);
const extensionReady = loadCfg().catch((e) => {
  $('go').disabled = false;
  log(t('Falha ao carregar a configuração: {msg}', { msg: e && e.message ? e.message : String(e) }), 'bad');
});
