/* ================= 基础 ================= */
const $ = id => document.getElementById(id);
const KEY_STORE = 'muse2api_key';
let KEY = localStorage.getItem(KEY_STORE) || new URLSearchParams(location.search).get('key') || '';
$('key').value = KEY;
$('dBase').textContent = location.origin + '/v1';

/* 登录状态：控制提示条和 Key 输入框高亮 */
let authOK = null;
function setAuth(ok){
  if (authOK === ok) return;
  authOK = ok;
  $('authBanner').classList.toggle('show', !ok);
  $('keyBox').classList.toggle('ok', ok);
  $('keyBox').classList.toggle('miss', !ok);
  $('keyLbl').textContent = ok ? '✓ 已登录' : KEY ? 'API Key 无效' : 'API Key 必填';
}

let keyAttempt = 0;
$('key').addEventListener('input', event => {
  ++keyAttempt; // Ignore pending validation if the user edits the field.
  if (event.inputType === 'insertFromPaste' && event.target.value.trim()) saveKey(false);
});
$('key').addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.isComposing) saveKey();
});

async function saveKey(remember = true){
  const candidate = $('key').value.trim();
  const attempt = ++keyAttempt;
  if (!candidate){
    KEY = '';
    localStorage.removeItem(KEY_STORE);
    authOK = null;
    setAuth(false);
    toast('已清除 API Key', 'warn');
    return;
  }
  // Validate before replacing a working key or writing to browser storage.
  try {
    const r = await fetch('/admin/status', {headers:{Authorization:'Bearer ' + candidate}});
    if (attempt !== keyAttempt) return;
    if (r.status === 401){
      $('key').value = KEY;
      return toast('密钥无效，请检查粘贴的内容', 'bad');
    }
    if (!r.ok || typeof (await r.json()).browser_running !== 'boolean') throw new Error();
  } catch (e) {
    if (attempt === keyAttempt) toast('无法验证密钥，请稍后重试', 'warn');
    return;
  }
  if (attempt !== keyAttempt) return;
  KEY = candidate;
  setAuth(true);
  if (remember){
    try {
      localStorage.setItem(KEY_STORE, KEY);
      toast('API Key 已保存到本机浏览器，下次打开自动带上', 'ok');
    } catch (e) { toast('本页已登录，浏览器未能保存密钥', 'warn'); }
  } else {
    toast('已验证，仅本页有效。点击「保存」可记住密钥', 'ok');
  }
  refreshAll();
}

function toast(msg, kind){
  const d = document.createElement('div');
  d.className = 'toast ' + (kind || '');
  d.textContent = msg;
  $('toasts').appendChild(d);
  setTimeout(() => { d.style.opacity = '0'; d.style.transition = '.3s'; }, 3600);
  setTimeout(() => d.remove(), 4000);
}

async function api(path, opts){
  opts = opts || {};
  opts.headers = Object.assign({'Content-Type':'application/json'}, opts.headers || {});
  const requestKey = KEY;
  const checksAuth = ['/admin/status', '/admin/accounts', '/admin/apikey'].includes(path);
  if (requestKey) opts.headers['Authorization'] = 'Bearer ' + requestKey;
  const r = await fetch(path, opts);
  const txt = await r.text();
  let data; try { data = JSON.parse(txt); } catch(e){ data = null; }
  // Public update checks, proxy errors and responses for previous keys cannot prove login.
  if (checksAuth && requestKey === KEY){
    if (r.status === 401) setAuth(false);
    else if (r.ok && data) setAuth(true);
  }
  if (r.status === 401){
    throw new Error('API Key 未填写或填写错误');
  }
  if (!r.ok) {
    let msg = '';
    if (data) {
      if (typeof data.detail === 'string') msg = data.detail;
      else if (Array.isArray(data.detail)) msg = data.detail.map(e => e.msg || 'Invalid value').join('; ');
      else if (typeof data.message === 'string') msg = data.message;
      else if (data.error) msg = typeof data.error === 'string' ? data.error : (data.error.message || JSON.stringify(data.error));
    }
    if (!msg && txt) {
      const statusHints = {
        400: '请求参数有误 (HTTP 400)，请检查输入内容',
        403: '服务器拒绝了该请求 (HTTP 403)，请确认登录状态与访问权限',
        404: '接口不存在 (HTTP 404)，可能是版本不匹配，请刷新页面或更新服务端',
        409: '账号或任务正在使用中，请稍后重试 (HTTP 409)',
        405: '服务端不支持该请求方式 (HTTP 405)，请刷新页面或更新服务端',
        413: '提交内容过大 (HTTP 413)，请减少本次提交的数据量后重试',
        429: '请求过于频繁 (HTTP 429)，请稍等片刻后重试',
        500: '服务端内部错误 (HTTP 500)，请稍后重试或查看服务器日志',
        502: '服务返回网关错误 (HTTP 502)，请稍后重试；持续失败请查看服务器日志',
        503: '服务暂时不可用 (HTTP 503)，可能正在重启或过载，请稍后重试',
        504: '网关超时 (HTTP 504)，上游处理时间过长，请稍后重试或调整反代超时设置',
      };
      msg = statusHints[r.status] || ('服务返回了无法解析的响应 (HTTP ' + r.status + ')，请稍后重试或查看服务器日志');
    }
    throw new Error(msg || ('HTTP ' + r.status));
  }
  return data;
}

function esc(s){
  return String(s == null ? '' : s).replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtBytes(n){
  if (!n && n !== 0) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n/1024).toFixed(1) + ' KB';
  return (n/1048576).toFixed(2) + ' MB';
}
function fmtTime(ts){
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2,'0');
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function ago(ts){
  if (!ts) return '从未';
  const s = Math.max(0, Math.floor(Date.now()/1000) - ts);
  if (s < 60) return s + ' 秒前';
  if (s < 3600) return Math.floor(s/60) + ' 分钟前';
  if (s < 86400) return Math.floor(s/3600) + ' 小时前';
  return Math.floor(s/86400) + ' 天前';
}
function cp(el){
  const t = el.parentElement.innerText.replace(/^(复制|Copy)\n?/, '');
  navigator.clipboard.writeText(t).then(() => toast('已复制', 'ok'));
}

/* ================= 页签 ================= */
function goTab(name){
  const b = document.querySelector(`nav.tabs button[data-t="${name}"]`);
  if (b) b.click();
}
function setCookieOpt(opt){
  document.querySelectorAll('.subtab[data-copt]').forEach(b => {
    const on = b.dataset.copt === opt;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('.copt-panel[data-copt-panel]').forEach(p => {
    p.classList.toggle('active', p.dataset.coptPanel === opt);
  });
  document.querySelectorAll('.copt-meta[data-copt-meta]').forEach(m => {
    m.classList.toggle('active', m.dataset.coptMeta === opt);
  });
  if (opt === 'cli' && $('inBase')) $('cmdText').textContent = buildCmd($('inBase').value);
}
document.querySelectorAll('nav.tabs button').forEach(b => {
  b.onclick = () => {
    closeMediaPreview();
    document.querySelectorAll('nav.tabs button').forEach(x => x.classList.remove('active'));
    document.querySelectorAll('.tab').forEach(x => x.classList.remove('active'));
    b.classList.add('active');
    $('tab-' + b.dataset.t).classList.add('active');
    if (b.dataset.t === 'tasks') loadTasks();
    if (b.dataset.t === 'media') loadMedia();
    if (b.dataset.t === 'cookie') $('cmdText').textContent = buildCmd($('inBase').value);
  };
});
(() => {
  const hdr = document.querySelector('body > header');
  if (!hdr) return;
  const sync = () => document.documentElement.style.setProperty('--header-h', Math.ceil(hdr.getBoundingClientRect().height) + 'px');
  sync();
  if (typeof ResizeObserver !== 'undefined') new ResizeObserver(sync).observe(hdr);
  window.addEventListener('resize', sync);
})();

/* ================= 接入信息 / API Key ================= */
let realKey = '';
let keyShown = false;

async function loadApikey(){
  try{
    const d = await api('/admin/apikey');
    realKey = d.api_key || '';
    $('inBase').value = d.base_url || (location.origin + '/v1');
    renderKey();
    fillExtFields(d.base_url);
    $('cmdText').textContent = buildCmd(d.base_url);
  }catch(e){
    $('inBase').value = location.origin + '/v1';
    fillExtFields(location.origin);
    $('cmdText').textContent = '（先在右上角填入 API Key，这里会生成完整命令）';
  }
}

function maskKey(k){
  if (!k) return '';
  return k.length <= 14 ? k : k.slice(0, 8) + '••••••••••••••' + k.slice(-4);
}
function renderKey(){
  $('inKey').value = keyShown ? realKey : maskKey(realKey);
  $('keyEye').textContent = keyShown ? '隐藏' : '显示';
}
function toggleKey(){ keyShown = !keyShown; renderKey(); }

function buildCmd(baseUrl){
  const root = (baseUrl || location.origin).replace(/\/v1\/?$/, '').replace(/\/+$/, '');
  return `python get_muse_cookie.py --base ${root} --key ${realKey || '你的API_KEY'} --label muse-01`;
}

async function copyText(v){
  if (!v) return toast('没有可复制的内容', 'warn');
  try{
    await navigator.clipboard.writeText(v);
    toast('已复制到剪贴板', 'ok');
  }catch(e){
    const ta = document.createElement('textarea');   // 非 https 时的兜底
    ta.value = v; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); toast('已复制到剪贴板', 'ok'); }
    catch(_){ toast('复制失败，请手动选中复制', 'warn'); }
    ta.remove();
  }
}
async function copyEl(id){ await copyText($(id).value); }
async function copyKey(){ await copyText(realKey); }
async function copyCmd(){ await copyText($('cmdText').textContent); }
async function copyExKey(){ await copyText($('exKey').value); }

/* 扩展方案：把 BASE URL / API Key 填进页面上的复制框 */
function fillExtFields(baseUrl){
  const root = (baseUrl || location.origin)
    .replace(/\/v1\/?$/i, '').replace(/\/+$/, '');
  if ($('exBase')) $('exBase').value = root;
  if ($('exKey')) $('exKey').value = realKey || '';
}
async function loadExtFiles(){
  const el = $('extFiles');
  if (!el) return;
  el.textContent = '读取中…';
  try{
    const d = await api('/admin/extension/files');
    const files = d.files || [];
    el.innerHTML = files.length
      ? `包含 ${files.length} 个文件：` + files.map(f => `<code>${esc(f)}</code>`).join('、')
      : '（扩展目录为空，请检查部署）';
  }catch(e){
    el.textContent = '读取失败：' + e.message;
  }
}

async function rotateKey(){
  if (!confirm('重新生成 API Key？\n\n旧 Key 会立即失效，已经接入的下游项目必须同步更新，否则会报 401。')) return;
  try{
    const d = await api('/admin/apikey/rotate', {method:'POST'});
    realKey = d.api_key;
    ++keyAttempt;
    KEY = d.api_key;
    localStorage.setItem(KEY_STORE, KEY);
    $('key').value = KEY;
    keyShown = true; renderKey();
    $('cmdText').textContent = buildCmd($('inBase').value);
    toast('已生成新 Key 并立即生效，本页已自动更新', 'ok');
  }catch(e){ toast('生成失败：' + e.message, 'bad'); }
}

