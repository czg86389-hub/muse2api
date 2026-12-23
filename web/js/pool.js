/* ================= 额度显示 ================= */
function fmtCooldownLeft(sec){
  const s = Math.max(0, Number(sec) || 0);
  if (s < 60) return '<1m';
  const h = Math.floor(s / 3600);
  const m = Math.ceil((s % 3600) / 60);
  return h > 0 ? `${h}h${m}m` : `${m}m`;
}
function videoUsageLine(a){
  if (a.video_24h_count == null) return '';
  const cnt = Number(a.video_24h_count || 0);
  const cls = cnt >= 30 ? 'color:var(--bad)' : cnt >= 20 ? 'color:var(--warn)' : 'color:var(--muted)';
  const nextStr = a.video_next_slot_at ? `\n最早一条将于 ${fmtTime(a.video_next_slot_at)} 滚出24h窗口` : '';
  return `<div class="mono" style="font-size:11px;margin-top:2px;${cls}" title="近24小时滚动视频完成数${nextStr}">24h视频: ${cnt}条</div>`;
}
function quotaBadge(a){
  const q = a.quota;
  const vline = videoUsageLine(a);
  if (!q || !q.found){
    return '<span class="badge mute" title="还没查过。点「操作」里的「额度」实时查询">未查</span>' + vline;
  }
  const pct = (q.weekly_used_pct != null) ? q.weekly_used_pct : null;
  const cls = pct == null ? 'info' : pct < 50 ? 'ok' : pct < 80 ? 'warn' : 'bad';
  const plan = (q.plan || '').replace(/\s*plan\s*$/i, '') || '—';
  let title = `计划：${q.plan || '?'}`;
  if (q.weekly_reset) title += `\n周限额重置：${q.weekly_reset}`;
  if (pct != null) title += `\n周用量：已用 ${pct}%`;
  if (q.extra_left) title += `\n额外代币：剩 ${q.extra_left}（已用 ${q.extra_used_pct ?? '?'}%）`;
  if (q.checked_at) title += `\n查询时间：${fmtTime(q.checked_at)}`;
  if (q.checked_at && Date.now()/1000 - q.checked_at > 3600) title += '\n额度数据已超过 1 小时，需重新查询';
  const main = pct != null ? `${plan} · 已用 ${pct}%` : plan;
  const age = q.checked_at ? `<div class="mono" style="font-size:10px;color:var(--muted);margin-top:2px">查询 ${ago(q.checked_at)}</div>` : '';
  const sub = (q.extra_left ? `<div class="mono" style="font-size:11px;color:var(--muted);margin-top:2px">+${esc(q.extra_left)}</div>` : '') + age;
  return `<span class="badge ${cls}" title="${esc(title)}">${esc(main)}</span>${sub}${vline}`;
}

async function queryQuota(aid, btn){
  if (btn){ btn.disabled = true; btn.textContent = '查询中…'; }
  try{
    const q = await api(`/admin/accounts/${aid}/quota`, {method:'POST'});
    if (q.found){
      const extra = q.extra_left ? `，额外剩 ${q.extra_left}` : '';
      toast(`额度：${q.plan || '?'}，周用量已用 ${q.weekly_used_pct ?? '?'}%${extra}`, 'ok');
    }else{
      toast('设置面板里没有读到额度数据（可能是页面结构变了）', 'warn');
    }
    loadPool();
  }catch(e){
    toast('额度查询失败：' + e.message, 'bad');
    if (btn){ btn.disabled = false; btn.textContent = '额度'; }
  }
}

/* ================= 有效期显示 ================= */
function expiryBadge(a){
  const ts = a && a.expires_at;
  if (!ts) return '<span class="badge mute" title="未记录有效期">未知</span>';
  const nowSec = Math.floor(Date.now() / 1000);
  const est = a.expires_estimated
    ? '（按 hatch_vml 约 2 天寿命推算，未取到精确 expires）'
    : '（VM 租约 / 登录会话实测最早到期时间）';
  let tip = `当前租约到期：${fmtTime(ts)}${est}`;
  if (a.sess_expires_at) tip += `\n登录会话 (hatch_sess)：${fmtTime(a.sess_expires_at)}`;
  if (a.onetap_expires_at) tip += `\n免密续签令牌 (One-Tap)：${fmtTime(a.onetap_expires_at)}`;
  else if (a.one_tap_ready) tip += `\n免密续签令牌 (One-Tap)：已就绪`;
  const left = ts - nowSec;
  if (left <= 0) return `<span class="badge bad" title="${esc(tip)}">已过期</span>`;
  const days = left / 86400;
  const txt = days >= 1
    ? `剩 ${days >= 10 ? Math.round(days) : days.toFixed(1)} 天`
    : `剩 ${Math.max(1, Math.floor(left / 3600))} 小时`;
  const cls = days < 1 ? 'bad' : (days < 1.5 && !a.one_tap_ready) ? 'warn' : 'ok';
  let sub = '';
  if (a.sess_expires_at){
    const sDays = Math.max(0, Math.round((a.sess_expires_at - nowSec) / 86400));
    const ot = a.one_tap_ready ? ' · 免密✓' : '';
    sub = `<div class="mono" style="font-size:10px;color:var(--muted);margin-top:2px">会话 ${sDays}d${ot}</div>`;
  }
  return `<span class="badge ${cls}" title="${esc(tip)}">${txt}</span>${sub}`;
}

/* ================= 账号池 ================= */
let accounts = [];

function proxyStatus(account){
  if (!account.proxy) return '';
  const status = account.proxy_status;
  const label = !status?.checked_at ? '代理未测试'
    : status.proxy_reachable === true ? '代理已连通'
    : status.proxy_reachable === false ? '代理未通过' : '代理未确认';
  const title = status?.checked_at ? fmtTime(status.checked_at) : '';
  return '<div class="proxy-summary" title="' + esc(title) + '">' + esc(t(label)) + '</div>';
}

async function loadPool(){
  try{
    const d = await api('/admin/accounts');
    accounts = d.accounts || [];
    const st = d.stats || {};
    $('sTotal').textContent = st.total ?? accounts.length;
    $('sOk').textContent    = st.healthy ?? 0;
    $('sBad').textContent   = st.error ?? 0;
    $('sDis').textContent   = st.disabled ?? 0;
    $('poolCount').textContent = accounts.length;
    $('pAcc').className = 'pill ' + (accounts.length ? 'on' : 'off');
    $('pAcc').innerHTML = `<span class="led"></span>账号 <b>${accounts.length}</b>`;

    // 快过期 / 已过期提醒。hatch_vml 只有约 2 天寿命，且不会因为使用而延长，
    // 所以这里是刚需提醒，不是锦上添花。
    const now = Math.floor(Date.now() / 1000);
    const soon = accounts.filter(a => a.enabled && a.expires_at &&
                                      a.expires_at - now < 12 * 3600);
    const bar = $('expWarn');
    if (soon.length){
      const dead = soon.filter(a => a.expires_at <= now).length;
      const names = soon.slice(0, 4).map(a => esc(a.label)).join('、') +
                    (soon.length > 4 ? ` 等 ${soon.length} 个` : '');
      $('expWarnText').innerHTML = dead
        ? `⚠️ <b>${dead} 个账号已过期</b>，${soon.length - dead ? `另有 ${soon.length - dead} 个即将过期（${names}）` : names}。` +
          `过期的账号无法生成，请重新登录一次（约 30 秒）。`
        : `⏳ <b>${names}</b> 的有效期不足 12 小时。muse.ai 的会话约 2 天到期且不会因使用而延长，` +
          `建议现在重新登录一次，避免生成时突然失败。`;
      bar.style.display = '';
    }else{
      bar.style.display = 'none';
    }

    if (!accounts.length){
      $('poolBody').innerHTML = '<tr><td colspan="10" class="empty">还没有账号。去「获取 Cookie」页签按三步导入一个</td></tr>';
      return;
    }
    $('poolBody').innerHTML = accounts.map(a => {
      const ok = a.ok;
      const badge = !a.enabled ? '<span class="badge mute">已禁用</span>'
                  : ok === true  ? '<span class="badge ok">● 可用</span>'
                  : ok === false ? '<span class="badge bad">● 异常</span>'
                  : '<span class="badge warn">○ 未检测</span>';
      const cool = (a.enabled && a.video_cooldown_left > 0)
                  ? ` <span class="badge warn" title="视频自动冷却至 ${fmtTime(a.video_cooldown_until)}（期间自动跳过该号发视频，图片/对话不受影响）\n原因：${esc(a.video_cooldown_reason || '')}">⏳ 冷却 ${fmtCooldownLeft(a.video_cooldown_left)}</span>`
                  : '';
      const miss = a.essential_ok ? '' : ' <span class="badge bad" title="缺少核心 cookie，无法生成">缺核心</span>';
      return `<tr>
        <td><b>${esc(a.label)}</b><div class="mono ellip proxy-summary" title="${esc(a.proxy?.server || '默认网络')}">${esc(a.proxy?.server || '默认网络')}</div>${proxyStatus(a)}</td>
        <td class="mono">${esc(a.id)}</td>
        <td>${badge}${cool}${miss}</td>
        <td>${expiryBadge(a)}</td>
        <td>${quotaBadge(a)}</td>
        <td><label class="switch" title="${a.enabled ? '点击禁用' : '点击启用'}"><input type="checkbox" ${a.enabled ? 'checked' : ''} onchange="toggleAcc('${a.id}', this.checked)"><span class="slider"></span></label></td>
        <td class="mono">${a.cookie_count}</td>
        <td class="mono" title="${a.last_used ? fmtTime(a.last_used) : ''}">${ago(a.last_used)}</td>
        <td class="mono ellip" title="${esc(a.note||'')}"><div class="note-ellip" title="${esc(a.note||'')}">${esc(a.note || '—')}</div></td>
        <td><div class="acts">
          <button class="ghost mini act-btn" onclick="testAcc('${a.id}')"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg><span>测试</span></button>
          <button class="ghost mini act-btn" onclick="keepaliveOne('${a.id}')" title="静默刷新会话令牌与有效期"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg><span>保活</span></button>
          <button class="ghost mini act-btn" onclick="queryQuota('${a.id}', this)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg><span>额度</span></button>
          <div class="more-wrap">
            <button class="ghost mini more-trigger" type="button" aria-label="更多操作" aria-expanded="false" onclick="toggleRowMenu(event, this)">···</button>
            <div class="more-menu" role="menu">
              <button type="button" role="menuitem" onclick="closeRowMenus();openProxy('${a.id}')">代理</button>
              <button type="button" role="menuitem" onclick="closeRowMenus();renameAcc('${a.id}','${esc(a.label)}')">改名</button>
              <button type="button" role="menuitem" onclick="closeRowMenus();updateCookies('${a.id}')">更新Cookie</button>${a.video_cooldown_left > 0 ? `
              <button type="button" role="menuitem" onclick="closeRowMenus();clearCooldown('${a.id}')">解除视频冷却</button>` : ''}
              <div class="menu-sep"></div>
              <button type="button" role="menuitem" class="danger-item" onclick="closeRowMenus();delAcc('${a.id}','${esc(a.label)}')">删除</button>
            </div>
          </div>
        </div></td>
      </tr>`;
    }).join('');
  }catch(e){
    $('poolBody').innerHTML = authOK === false
      ? '<tr><td colspan="10" class="empty">🔑 请先在右上角填入 API Key 并点「保存」</td></tr>'
      : `<tr><td colspan="10" class="empty">加载失败：${esc(e.message)}</td></tr>`;
  }
}

async function clearCooldown(aid){
  try{
    await api(`/admin/accounts/${aid}/clear-cooldown`, {method:'POST'});
    toast('已解除该账号的视频冷却', 'ok');
    loadPool();
  }catch(e){
    toast('解除冷却失败：' + e.message, 'bad');
  }
}
function closeRowMenus(){
  document.querySelectorAll('.more-menu.open').forEach(m => m.classList.remove('open'));
  document.querySelectorAll('.more-trigger[aria-expanded="true"]').forEach(b => b.setAttribute('aria-expanded', 'false'));
}
function toggleRowMenu(ev, btn){
  ev.stopPropagation();
  const menu = btn.nextElementSibling;
  const wasOpen = menu.classList.contains('open');
  closeRowMenus();
  if (wasOpen) return;
  menu.classList.add('open');
  btn.setAttribute('aria-expanded', 'true');
  const r = btn.getBoundingClientRect();
  const mw = menu.offsetWidth || 142;
  const mh = menu.offsetHeight || 160;
  let left = r.right - mw;
  if (left < 8) left = 8;
  let top = r.bottom + 6;
  if (top + mh > window.innerHeight - 8) top = Math.max(8, r.top - mh - 6);
  menu.style.left = left + 'px';
  menu.style.top = top + 'px';
}
document.addEventListener('click', closeRowMenus);
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeRowMenus(); });
window.addEventListener('scroll', closeRowMenus, true);

async function addAccount(fromManual){
  const labelEl = $(fromManual ? 'mLabel' : 'newLabel');
  const ckEl    = $(fromManual ? 'mCookie' : 'newCookie');
  const label = labelEl.value.trim();
  const raw = ckEl.value.trim();
  if (!raw) return toast('请先粘贴 Cookie', 'warn');
  const lines = raw.split('\n').map(s => s.trim()).filter(Boolean);
  const body = (lines.length > 1) ? {batch: raw} : {label: label, cookie_header: raw};
  try{
    const r = await api('/admin/accounts', {method:'POST', body: JSON.stringify(body)});
    if (r.warning) toast(r.warning, 'warn');
    else toast(`成功导入 ${r.count} 个账号`, 'ok');
    ckEl.value = ''; labelEl.value = '';
    loadPool();
  }catch(e){
    // 请求失败后立即重新读取后端，避免页面继续显示旧的账号数量。
    await loadPool();
    toast('导入失败：' + e.message, 'bad');
  }
}

async function testAcc(id){
  toast('正在真实打开 muse.ai 校验会话…');
  try{
    const r = await api(`/admin/accounts/${id}/test`, {method:'POST'});
    const quotaStatus = r.quota_error ? `；额度读取失败：${r.quota_error}` : r.quota ? `；额度已刷新：${r.quota.weekly_used_pct ?? '?'}%` : '';
    toast((r.ok ? '✓ ' : '✗ ') + r.message + quotaStatus, r.ok && !r.quota_error ? 'ok' : 'warn');
    loadPool();
  }catch(e){ toast('测试失败：' + e.message, 'bad'); }
}

let proxyAccountId = null;
let proxyBusy = false;
function updateProxyMode(){
  const enabled = $('proxyMode').value === 'proxy';
  $('proxyFields').hidden = !enabled;
  for (const id of ['proxyServer', 'proxyUsername', 'proxyPassword']) $(id).disabled = !enabled || proxyBusy;
  $('proxyServer').required = enabled;
  $('proxyMode').disabled = proxyBusy;
  $('proxySave').disabled = proxyBusy;
  const saved = accounts.find(a => a.id === proxyAccountId)?.proxy;
  $('proxyRemove').disabled = proxyBusy || !saved;
  $('proxyTest').disabled = proxyBusy || !enabled || !$('proxyServer').value.trim();
}
function proxyHasChanges(){
  const saved = accounts.find(a => a.id === proxyAccountId)?.proxy;
  if ($('proxyMode').value !== (saved ? 'proxy' : 'default')) return true;
  return !!saved && ($('proxyServer').value.trim() !== saved.server
    || $('proxyUsername').value !== (saved.username || '') || !!$('proxyPassword').value);
}
function openProxy(id){
  const account = accounts.find(a => a.id === id);
  if (!account) return;
  proxyAccountId = id;
  proxyBusy = false;
  $('proxyForm').reset();
  $('proxyMode').value = account.proxy ? 'proxy' : 'default';
  $('proxyServer').value = account.proxy?.server || '';
  $('proxyUsername').value = account.proxy?.username || '';
  $('proxyError').textContent = '';
  $('proxyResult').textContent = '';
  updateProxyMode();
  $('proxyDialog').showModal();
  $(account.proxy ? 'proxyServer' : 'proxyMode').focus();
}
$('proxyDialog').addEventListener('close', () => {
  $('proxyForm').reset();
  proxyAccountId = null;
  proxyBusy = false;
});
$('proxyMode').addEventListener('change', updateProxyMode);
$('proxyForm').addEventListener('input', () => {
  $('proxyResult').textContent = '';
  $('proxyError').textContent = '';
  updateProxyMode();
});
async function saveProxy(remove){
  const id = proxyAccountId;
  if (!id || proxyBusy) return;
  let proxy = null;
  if (!remove && $('proxyMode').value === 'proxy'){
    proxy = {server: $('proxyServer').value.trim(), username: $('proxyUsername').value};
    if ($('proxyPassword').value) proxy.password = $('proxyPassword').value;
  }
  proxyBusy = true;
  updateProxyMode();
  $('proxyError').textContent = '';
  $('proxyResult').textContent = '';
  try{
    await api('/admin/accounts/' + encodeURIComponent(id), {method:'PATCH', body:JSON.stringify({proxy})});
    if (proxyAccountId === id) $('proxyDialog').close();
    toast(proxy ? '代理已保存，下次请求生效' : '代理已移除，恢复默认网络', 'ok');
    await loadPool();
  }catch(e){
    if (proxyAccountId === id) $('proxyError').textContent = e.message;
  }finally{
    if (proxyAccountId === id) { proxyBusy = false; updateProxyMode(); }
  }
}
async function testProxy(){
  const id = proxyAccountId;
  if (!id || proxyBusy) return;
  $('proxyError').textContent = '';
  if (!$('proxyServer').value.trim()) {
    $('proxyError').textContent = '请输入代理链接';
    return;
  }
  const proxy = {server: $('proxyServer').value.trim(), username: $('proxyUsername').value};
  if ($('proxyPassword').value) proxy.password = $('proxyPassword').value;
  proxyBusy = true;
  updateProxyMode();
  $('proxyResult').textContent = '正在通过当前输入的代理检测出口与 Muse 会话…';
  try{
    const r = await api('/admin/accounts/' + encodeURIComponent(id) + '/proxy/test', {method:'POST', body:JSON.stringify({proxy})});
    const label = value => value === true ? '已确认' : value === false ? '未通过' : '未确认';
    const lines = ['代理连通：' + label(r.proxy_reachable)];
    if (r.exit_ip) lines.push('出口 IP：' + r.exit_ip);
    if ('session_ok' in r) lines.push('Muse 会话：' + label(r.session_ok));
    if (r.workspace_status) lines.push('工作区状态：' + r.workspace_status);
    if (r.message) lines.push(r.message);
    if (proxyAccountId === id) {
      $('proxyResult').textContent = lines.join('\n');
      $('proxyResult').style.color = r.ok ? 'var(--ok)' : 'var(--warn)';
    }
    await loadPool();
  }catch(e){
    if (proxyAccountId === id) {
      $('proxyResult').textContent = '';
      $('proxyError').textContent = e.message;
    }
  }finally{
    if (proxyAccountId === id) { proxyBusy = false; updateProxyMode(); }
  }
}
$('proxyForm').addEventListener('submit', event => { event.preventDefault(); saveProxy(false); });
$('proxyRemove').addEventListener('click', () => saveProxy(true));
$('proxyTest').addEventListener('click', testProxy);

async function keepaliveOne(id){
  toast('正在为该账号执行会话静默续期…');
  try{
    const r = await api(`/admin/accounts/${id}/keepalive`, {method:'POST'});
    toast(r.ok ? `✓ 账号保活成功，新到期时间已更新` : `✗ 保活失败: ${r.error||'未知错误'}`, r.ok ? 'ok' : 'bad');
    loadPool();
  }catch(e){ toast('保活失败：' + e.message, 'bad'); }
}

async function keepaliveAll(){
  const btn = $('btnKeepaliveAll');
  if (btn) { btn.disabled = true; btn.innerText = '保活执行中…'; }
  toast('正在唤醒无头浏览器，为账号池执行静默续期与保活…', 'warn');
  try{
    const r = await api('/admin/accounts/keepalive?force=true', {method:'POST'});
    if (r.status === 'busy') {
      toast('保活任务正在后台运行中，请稍候查看', 'warn');
    } else {
      toast(`✓ 成功保活 ${r.refreshed_count || 0} 个账号，跳过 ${r.skipped_count || 0} 个`, 'ok');
    }
    loadPool();
  }catch(e){ toast('保活执行失败：' + e.message, 'bad'); }
  finally{
    if (btn) { btn.disabled = false; btn.innerText = '⚡ 一键保活所有账号'; }
  }
}

async function toggleAcc(id, enabled){
  try{
    await api(`/admin/accounts/${id}`, {method:'PATCH', body: JSON.stringify({enabled})});
    toast(enabled ? '已启用' : '已禁用', 'ok'); loadPool();
  }catch(e){ toast('操作失败：' + e.message, 'bad'); }
}

async function renameAcc(id, old){
  const label = prompt('新的账号标签：', old);
  if (label === null || !label.trim()) return;
  try{
    await api(`/admin/accounts/${id}`, {method:'PATCH', body: JSON.stringify({label: label.trim()})});
    toast('标签已更新', 'ok'); loadPool();
  }catch(e){ toast('改名失败：' + e.message, 'bad'); }
}

async function updateCookies(id){
  const v = prompt('粘贴该账号最新的 Cookie 字符串：');
  if (!v || !v.trim()) return;
  try{
    const r = await api(`/admin/accounts/${id}/cookies`, {method:'POST', body: JSON.stringify({cookie_header: v.trim()})});
    toast(`Cookie 已更新（${r.cookie_count} 条）`, 'ok'); loadPool();
  }catch(e){ toast('更新失败：' + e.message, 'bad'); }
}

async function delAcc(id, label){
  if (!confirm(`确定删除账号「${label}」？此操作不可撤销。`)) return;
  try{
    await api(`/admin/accounts/${id}`, {method:'DELETE'});
    toast('已删除', 'ok'); loadPool();
  }catch(e){ toast('删除失败：' + e.message, 'bad'); }
}

