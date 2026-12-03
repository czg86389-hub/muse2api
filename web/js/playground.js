/* ================= 在线测试 ================= */
async function runImage(){
  const btn = $('imgBtn'), box = $('imgRes');
  const prompt = $('imgPrompt').value.trim();
  if (!prompt) return toast('请输入提示词', 'warn');
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span>生成中…';
  box.className = 'result show';
  box.innerHTML = '<span class="spin"></span>正在提交图片任务，生成期间会持续查询状态…';
  const t0 = Date.now();
  try{
    let r = await api('/v1/images/tasks', {method:'POST',
      body: JSON.stringify({prompt, size: $('imgSize').value, timeout:600})});
    const taskId = r.id;
    const deadline = Date.now() + 15 * 60 * 1000;
    let failures = 0;
    while (r.status !== 'completed') {
      if (Date.now() >= deadline) throw new Error('等待超过 15 分钟，请在任务记录查看结果，勿重复提交');
      if (r.status === 'failed') throw new Error(r.error || '图片生成失败');
      box.textContent = `任务 ${taskId} · ${r.status} · 已等待 ${Math.floor((Date.now()-t0)/1000)} 秒`;
      await new Promise(resolve => setTimeout(resolve, 3000));
      try {
        r = await api('/v1/images/tasks/' + encodeURIComponent(taskId));
        failures = 0;
      } catch (e) {
        if (++failures >= 6) throw new Error('状态查询暂时失败，请在任务记录查看，勿重复提交');
      }
    }
    const it = r.data[0];
    box.innerHTML = `<b style="color:var(--ok)">✓ 生成成功</b>
      <span class="mono" style="color:var(--muted);margin-left:10px">${((Date.now()-t0)/1000).toFixed(1)}s · ${fmtBytes(it.bytes)}</span>
      <img src="${esc(it.url)}" alt="">
      <pre class="out">${esc(JSON.stringify(r, null, 2))}</pre>`;
    loadMedia();
  }catch(e){
    box.innerHTML = `<b style="color:var(--bad)">✗ 生成失败</b><pre class="out">${esc(e.message)}</pre>`;
  }finally{ btn.disabled = false; btn.textContent = '开始生成图片'; }
}

async function runVideo(){
  const btn = $('vidBtn'), box = $('vidRes');
  const prompt = $('vidPrompt').value.trim();
  if (!prompt) return toast('请输入提示词', 'warn');
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span>生成中…';
  box.className = 'result show';
  box.innerHTML = '<span class="spin"></span>正在创建视频任务…';
  const t0 = Date.now();
  try{
    const t = await api('/v1/videos', {method:'POST', body: JSON.stringify({
      prompt, duration: parseInt($('vidDur').value) || 5, size: $('vidSize').value})});
    const tick = async () => {
      const s = await api('/v1/videos/' + t.id);
      const el = ((Date.now()-t0)/1000).toFixed(0);
      if (s.status === 'succeeded' || s.status === 'completed'){
        const vurl = (s.result && s.result.url) || s.url || '';
        const vbytes = (s.result && s.result.bytes) || 0;
        box.innerHTML = `<b style="color:var(--ok)">✓ 生成成功</b>
          <span class="mono" style="color:var(--muted);margin-left:10px">${el}s · ${fmtBytes(vbytes)}</span>
          <video src="${esc(vurl)}" controls playsinline></video>
          <pre class="out">${esc(JSON.stringify(s, null, 2))}</pre>`;
        btn.disabled = false; btn.textContent = '开始生成视频';
        loadMedia(); loadTasks();
      }else if (s.status === 'failed'){
        box.innerHTML = `<b style="color:var(--bad)">✗ 生成失败</b><pre class="out">${esc(s.error||'')}</pre>`;
        btn.disabled = false; btn.textContent = '开始生成视频';
      }else{
        box.innerHTML = `<span class="spin"></span>任务 ${esc(s.status)} · 已等待 ${el}s（视频通常 60–120 秒）…`;
        setTimeout(tick, 4000);
      }
    };
    tick();
  }catch(e){
    box.innerHTML = `<b style="color:var(--bad)">✗ 创建任务失败</b><pre class="out">${esc(e.message)}</pre>`;
    btn.disabled = false; btn.textContent = '开始生成视频';
  }
}

