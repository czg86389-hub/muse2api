/* ================= 官方仓库实时更新检测、弹窗通知与一键升级 ================= */
let _notifiedSha = localStorage.getItem('muse2api_notified_sha') || '';
let _dismissedSha = localStorage.getItem('muse2api_dismissed_sha') || '';
let _lastRepoStatus = null;

function toggleRepoPanel(){
  const el = $('repoPanel');
  if (!el) return;
  const show = el.style.display === 'none';
  el.style.display = show ? 'block' : 'none';
  if (show) loadRepoStatus(false);
}

function dismissUpdateBanner(){
  if (_lastRepoStatus && _lastRepoStatus.remote_sha){
    _dismissedSha = _lastRepoStatus.remote_sha;
    localStorage.setItem('muse2api_dismissed_sha', _dismissedSha);
  }
  $('updateBanner').classList.remove('show');
  $('btnRepoTop').classList.remove('updpill-alert');
  if (_lastRepoStatus?.local_version) $('repoTopTxt').textContent = 'v' + _lastRepoStatus.local_version;
}

async function loadRepoStatus(force){
  try{
    let s = await api('/admin/update/check' + (force ? '?force=true' : ''));
    _lastRepoStatus = s;
    for (const id of ['repoHomeLink','repoPanelLink']) {
      const link=$(id); if(link){link.href=s.repo_url;link.title=s.repo_url;}
    }
    if($('repoPanelLink')) $('repoPanelLink').textContent=s.repo_url.replace('https://github.com/','')+' ↗';
    if($('repoCommitsLink')) $('repoCommitsLink').href=s.repo_url+'/commits/'+encodeURIComponent(s.repo_ref||'main');
    const badge = $('repoBadge');
    const topBtn = $('btnRepoTop');
    const desc = $('repoStatusDesc');
    const box = $('repoCommitsBox');
    const banner = $('updateBanner');
    const lVer = 'v' + (s.local_version || '1.5.0');
    const rVer = 'v' + (s.remote_version || s.local_version || '1.5.0');

    // Managed images may intentionally pin an earlier commit of the same release.
    const sameRelease = s.managed_deployment && s.has_update && !s.check_error &&
      s.local_sha && s.remote_sha && s.local_version && s.local_version === s.remote_version;
    const notify = s.has_update && !sameRelease && s.remote_sha !== _dismissedSha;
    const state = sameRelease
      ? (LANG === 'en' ? 'Same version, different commit' : '同版本，提交不同')
      : LANG === 'en'
        ? (s.has_update ? 'Update available' : s.up_to_date === true ? 'Up to date' : 'Version status unconfirmed')
        : (s.has_update ? '有更新' : s.up_to_date === true ? '已是最新' : '版本状态待确认');
    badge.className = 'badge ' + (notify ? 'warn' : s.up_to_date === true ? 'ok' : 'mute');
    badge.textContent = `${state} · ${lVer} (${s.local_sha || 'unknown'})`;
    topBtn.classList.toggle('updpill-alert', !!notify);
    topBtn.innerHTML = `📦 <span id="repoTopTxt">${esc(lVer)}${s.has_update && !notify ? '' : ' · ' + esc(state)}</span>`;
    const bannerHighlights = LANG === 'en' ? (s.highlights_en || s.highlights) : s.highlights;
    $('updBannerVer').textContent = rVer + ' (' + (s.remote_sha || 'unknown') + ')';
    $('updBannerMsg').textContent = s.managed_deployment
      ? (LANG === 'en' ? 'Rebuild and switch the configured image to update.' : '请从配置的仓库分支重建并切换镜像。')
      : ((bannerHighlights || [])[0] || s.remote_msg || state);
    banner.classList.toggle('show', !!notify && !!s.remote_sha);
    desc.innerHTML = `${LANG === 'en' ? 'Installed version: ' : '当前已部署版本：'}<code>${esc(lVer)}</code>（Commit: <code>${esc(s.local_sha || '—')}</code>） · ` +
      `${LANG === 'en' ? 'Update source: ' : '更新来源：'}<a href="${esc(s.repo_url)}" target="_blank">${esc(s.repo_url)}</a> / <code>${esc(s.repo_ref || 'main')}</code><br>` +
      `${LANG === 'en' ? 'Remote version: ' : '远端版本：'}<code>${esc(s.remote_version || '未知')}</code>（Commit: <code>${esc(s.remote_sha || '—')}</code>）` +
      (s.check_error ? `<br>${esc(s.check_error)}` : '') +
      (s.managed_deployment ? '<br>此实例通过镜像部署，更新需从上述分支构建并切换容器。' : '');
    for (const id of ['btnRepoPull', 'btnBannerUpgrade']) {
      const btn = $(id); if (btn) btn.disabled = !!s.managed_deployment;
    }

    let html = '';
    const highlights = (LANG === 'en' && Array.isArray(s.highlights_en) && s.highlights_en.length) ? s.highlights_en : s.highlights;
    if (Array.isArray(highlights) && highlights.length){
      html += `<div style="margin-bottom:8px"><b style="color:var(--text)">✨ 当前版本核心特性 (${esc(rVer)})：</b><ul style="margin:4px 0 0 18px;padding:0;color:var(--muted)">` +
        highlights.map(h => `<li>${esc(h)}</li>`).join('') + `</ul></div>`;
    }
    if (Array.isArray(s.recent_commits) && s.recent_commits.length){
      html += `<div><b style="color:var(--text)">📜 官方仓库最近提交动态：</b><div style="margin-top:5px;display:flex;flex-direction:column;gap:4px">` +
        s.recent_commits.slice(0, 5).map(c =>
          `<div style="display:flex;gap:8px;align-items:center"><a href="${esc(c.url)}" target="_blank" class="mono" style="color:var(--accent)">[${esc(c.sha)}]</a><span>${esc(c.message)}</span><span class="mono" style="margin-left:auto">${esc((c.date||'').replace('T',' ').replace('Z',''))}</span></div>`
        ).join('') + `</div></div>`;
    }
    if (box) box.innerHTML = html || '<span style="color:var(--muted)">暂无提交记录</span>';
    if (force) toast(state, sameRelease ? '' : s.up_to_date === true ? 'ok' : 'warn');
  }catch(e){
    if ($('repoBadge')) { $('repoBadge').className = 'badge mute'; $('repoBadge').textContent = '待鉴权'; }
  }
}

async function upgradeNow(){
  if (_lastRepoStatus?.managed_deployment) return toast('此实例通过镜像部署，请从配置的仓库分支更新容器', 'warn');
  const upgradePrompt = (LANG === 'en' ? 'Update and restart from ' : '确定从 ')
    + (_lastRepoStatus?.repo_url || '') + ' / ' + (_lastRepoStatus?.repo_ref || 'main')
    + (LANG === 'en' ? '?' : ' 更新并重启服务吗？');
  if (!confirm(upgradePrompt)) return;
  const btn1 = $('btnRepoPull'), btn2 = $('btnBannerUpgrade');
  if (btn1) { btn1.disabled = true; btn1.innerHTML = '<span class="spin"></span>正在在线更新…'; }
  if (btn2) { btn2.disabled = true; btn2.innerHTML = '<span class="spin"></span>正在在线更新…'; }
  try{
    const r = await api('/admin/update/upgrade', {method: 'POST', body: JSON.stringify({restart: true})});
    toast('✓ ' + (r.message || '更新完成') + '，服务正在重启，就绪后将自动刷新页面…', 'ok');
    $('updateBanner').classList.remove('show');
    let tries = 0;
    const waitReady = async () => {
      tries++;
      try{
        const hr = await fetch('/healthz?t=' + Date.now(), {cache: 'no-store'});
        if (hr.ok) { location.reload(); return; }
      }catch(_){}
      if (tries < 20) setTimeout(waitReady, 1000);
      else location.reload();
    };
    setTimeout(waitReady, 2500);
  }catch(e){
    toast('在线更新失败：' + e.message, 'bad');
    if (btn1) { btn1.disabled = false; btn1.textContent = '⚡ 一键从 GitHub 在线更新并重启'; }
    if (btn2) { btn2.disabled = false; btn2.textContent = '⚡ 一键在线升级并重启'; }
  }
}

let generationQueueLoaded = false;
function renderGenerationQueue(settings, config) {
  if (!settings) return;
  if (!generationQueueLoaded) { $('generationQueueTimeout').value = settings.queue_timeout; generationQueueLoaded = true; }
  $('generationQueueSummary').textContent = LANG === 'en'
    ? `Execution budget: video ${config.video_timeout}s · image ${config.image_timeout}s`
    : `实际生成时限：视频 ${config.video_timeout} 秒 · 图片 ${config.image_timeout} 秒`;
}
async function saveGenerationQueue() {
  if (!$('generationQueueForm').reportValidity()) return;
  const button=$('generationQueueSave');button.disabled=true;
  try { await api('/admin/generation-queue',{method:'PUT',body:JSON.stringify({queue_timeout:Number($('generationQueueTimeout').value)})}); generationQueueLoaded=false;await loadStatus();toast('排队设置已保存','ok'); }
  catch(e){toast(e.message,'bad');}finally{button.disabled=false;}
}
function taskDuration(task) {
  if (task.total_elapsed == null && task.queue_elapsed == null) return task.elapsed ? `${task.elapsed}s` : '—';
  const total = task.total_elapsed ?? Math.max(0, Date.now()/1000 - task.created_at);
  const queue = task.status === 'queued' ? total : task.queue_elapsed || 0;
  const generation = task.elapsed ?? (task.status === 'processing' ? Math.max(0, total - queue) : 0);
  return `${LANG === 'en' ? 'Queue' : '排队'} ${queue.toFixed(1)}s<br>${LANG === 'en' ? 'Generate' : '生成'} ${generation.toFixed(1)}s<br>${LANG === 'en' ? 'Total' : '总计'} ${total.toFixed(1)}s`;
}


/* ================= 总览刷新 ================= */
async function loadStatus(){
  try{
    const d = await api('/admin/status');
    renderGenerationQueue(d.generation_queue, d.config);
    $('pSvc').className = 'pill on';
    $('pSvc').innerHTML = '<span class="led"></span>服务 <b>正常</b>';
    $('pBr').className = 'pill ' + (d.browser_running ? 'on' : 'off');
    $('pBr').innerHTML = `<span class="led"></span>浏览器 <b>${d.browser_running ? '运行中' : '空闲'}</b>`;
    $('sMedia').textContent = d.media_count ?? 0;
    if (d.base_url){ $('dBase').textContent = d.base_url; $('inBase').value = d.base_url; }
  }catch(e){
    if (authOK === false){
      $('pSvc').className = 'pill';
      $('pSvc').innerHTML = '<span class="led"></span>服务 <b>待登录</b>';
    } else {
      $('pSvc').className = 'pill off';
      $('pSvc').innerHTML = '<span class="led"></span>服务 <b>' + esc(e.message).slice(0,28) + '</b>';
    }
  }
}

function refreshAll(){ loadStatus(); loadPool(); loadInvites(); loadApikey(); loadRepoStatus(false); }

refreshAll();
setInterval(() => {
  loadStatus(); loadPool();
  if ($('tab-tasks').classList.contains('active')) loadTasks();
}, 8000);
setInterval(() => {
  loadRepoStatus(false);
}, 60000);
