// ==================== 邀请码池 ====================
let INVITE_ACCOUNTS = [];
function inviteTime(ts){
  if (!ts) return '—';
  try { return new Date(ts * 1000).toLocaleString(); } catch(e){ return String(ts); }
}
function inviteMsg(text, bad){
  const el = $('inviteMsg');
  if (el) { el.textContent = text || ''; el.style.color = bad ? 'var(--danger, #e5484d)' : ''; }
}
function fillInviteAccountSelects(accounts){
  INVITE_ACCOUNTS = accounts || [];
  const label = a => (a.label ? a.label + ' (' + a.id + ')' : a.id) + (a.enabled === false ? ' [已禁用]' : '');
  const scan = $('inviteScanAccount'), red = $('inviteRedeemAccount');
  if (scan) {
    const cur = scan.value;
    scan.innerHTML = '<option value="">全部启用账号</option>' + INVITE_ACCOUNTS.map(a => '<option value="' + esc(a.id) + '">' + esc(label(a)) + '</option>').join('');
    scan.value = cur;
  }
  if (red) {
    const cur = red.value;
    red.innerHTML = INVITE_ACCOUNTS.length ? INVITE_ACCOUNTS.map(a => '<option value="' + esc(a.id) + '">' + esc(label(a)) + '</option>').join('') : '<option value="">没有账号</option>';
    if (cur) red.value = cur;
  }
}
function renderInvites(data){
  const st = data.stats || {};
  $('invTotal').textContent = st.total || 0;
  $('invUnused').textContent = st.unused || 0;
  $('invUsed').textContent = st.used || 0;
  $('invInvalid').textContent = st.invalid || 0;
  $('inviteCount').textContent = st.total || 0;
  const badge = $('inviteAutoBadge');
  if (badge) badge.textContent = '自动兑换：' + (data.auto_redeem ? '开启' : '关闭');
  fillInviteAccountSelects(data.accounts || []);
  const names = {unused: '<span class="badge ok">未使用</span>', used: '<span class="badge mute">已使用</span>', invalid: '<span class="badge bad">无效</span>'};
  const list = data.invites || [];
  $('inviteBody').innerHTML = list.length ? list.map(r => '<tr>'
    + '<td><code>' + esc(r.code) + '</code></td>'
    + '<td>' + (names[r.status] || esc(r.status)) + (r.uses_remaining != null ? ' <span class="mono">剩' + esc(r.uses_remaining) + (r.max_uses != null ? '/' + esc(r.max_uses) : '') + '</span>' : '') + '</td>'
    + '<td>' + (r.source === 'scan' ? '账号抓取' : '手动导入') + '</td>'
    + '<td>' + esc(r.source_account_id || '—') + '</td>'
    + '<td>' + esc(r.used_by_account_id || '—') + '</td>'
    + '<td>' + esc(inviteTime(r.discovered_at)) + '</td>'
    + '<td>' + esc(inviteTime(r.used_at)) + '</td>'
    + '<td>' + esc(r.note || '') + '</td>'
    + '<td><button class="ghost mini" data-code="' + esc(r.code) + '" onclick="deleteInvite(this.dataset.code)">删除</button></td>'
    + '</tr>').join('') : '<tr><td colspan="9" class="empty">邀请码池为空</td></tr>';
}
async function loadInvites(){
  if (!$('inviteBody')) return;
  try { renderInvites(await api('/admin/invites')); }
  catch(e){ $('inviteBody').innerHTML = '<tr><td colspan="9" class="empty">' + esc(e.message) + '</td></tr>'; }
}
async function importInvites(){
  const text = $('inviteImportText').value || '';
  if (!text.trim()) { inviteMsg('请先粘贴邀请码文本', true); return; }
  try {
    const r = await api('/admin/invites/import', {method: 'POST', body: JSON.stringify({text})});
    inviteMsg('识别到 ' + r.recognized.length + ' 个，新增 ' + r.added_count + ' 个，重复 ' + r.duplicate_count + ' 个');
    $('inviteImportText').value = '';
    await loadInvites();
  } catch(e){ inviteMsg(e.message, true); }
}
async function scanInvites(accountId){
  const btn = $('btnInviteScanAll');
  if (btn) btn.disabled = true;
  inviteMsg('正在从账号抓取邀请码…');
  try {
    const r = await api('/admin/invites/scan', {method: 'POST', body: JSON.stringify(accountId ? {account_id: accountId} : {})});
    const parts = (r.results || []).map(x => x.account_id + '：' + (x.ok ? ('找到 ' + (x.found || []).length + ' 个，新增 ' + (x.added || []).length + ' 个'
      + (x.has_redeemed_invite_code === true ? '（该账号已兑换过邀请码）' : '')) : ('失败 ' + (x.error || ''))));
    inviteMsg(parts.join('；') || '没有结果', !(r.results || []).every(x => x.ok));
    renderInvites(Object.assign({}, r, {accounts: INVITE_ACCOUNTS}));
  } catch(e){ inviteMsg(e.message, true); }
  finally { if (btn) btn.disabled = false; }
}
async function redeemInvite(){
  const aid = $('inviteRedeemAccount').value;
  const code = ($('inviteRedeemCode').value || '').trim();
  if (!aid) { inviteMsg('请选择目标账号', true); return; }
  if (!confirm('确认为账号 ' + aid + ' 兑换' + (code ? '邀请码 ' + code : '下一个未使用的邀请码') + '？')) return;
  const btn = $('btnInviteRedeem');
  if (btn) btn.disabled = true;
  inviteMsg('正在兑换…');
  try {
    const r = await api('/admin/invites/redeem', {method: 'POST', body: JSON.stringify({account_id: aid, code: code || undefined})});
    const outcomeText = {success: '兑换成功', invalid: '邀请码无效', already_redeemed: '该账号已兑换过邀请码', window_expired: '已超过可兑换时间窗口', retry: '暂时无法兑换，请稍后重试', own_code: '不能兑换账号自己的邀请码', error: '兑换失败'}[r.outcome] || r.outcome;
    inviteMsg((r.code ? r.code + ' → ' : '') + outcomeText + (r.reason && r.outcome !== 'success' ? '（' + r.reason + '）' : ''), r.outcome !== 'success');
    await loadInvites();
  } catch(e){ inviteMsg(e.message, true); }
  finally { if (btn) btn.disabled = false; }
}
async function deleteInvite(code){
  if (!confirm('删除邀请码 ' + code + '？')) return;
  try { await api('/admin/invites/' + encodeURIComponent(code), {method: 'DELETE'}); await loadInvites(); }
  catch(e){ inviteMsg(e.message, true); }
}
