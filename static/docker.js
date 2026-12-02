'use strict';
let dockerStateData=null, dockerCleanupData=null, dockerPollTimer=null, hadActiveDockerPulls=false;
const openDockerLogs=new Set();

const dockerStatusLabel={
 queued:'排队中',
 pulling:'拉取中',
 loading:'导入 Docker 中',
 completed:'已完成',
 failed:'失败',
 cancelled:'已取消',
};
const dockerModeLabel={
 oci_proxy:'多代理并发 OCI 加速',
 docker_pull:'Docker 原生多源容灾',
};

function renderDockerPresets(){
 const wrap=$('#docker-vllm-presets');
 if(!wrap)return;
 const presets=dockerStateData?.presets||[
  {ref:'vllm/vllm-openai:v0.33.0',tag:'v0.33.0',note:'当前空闲服务默认镜像'},
  {ref:'vllm/vllm-openai:latest',tag:'latest',note:'最新稳定版'},
  {ref:'vllm/vllm-openai:nightly',tag:'nightly',note:'每日构建版'},
 ];
 wrap.innerHTML=presets.map(p=>`<button type="button" class="preset-btn" data-vllm-ref="${esc(p.ref)}" title="${esc(p.note)}">${esc(p.tag)}<small class="muted"> · ${esc(p.note)}</small></button>`).join('');
}

function renderDockerMirrors(){
 const list=dockerStateData?.mirrors||[];
 const enabledCount=list.filter(m=>m.enabled).length;
 if($('#docker-mirrors-summary'))$('#docker-mirrors-summary').textContent=`备用免费 Docker 镜像源（已启用 ${enabledCount}/${list.length} 个 · 自动故障切换）`;
 const wrap=$('#docker-mirrors-list');
 if(!wrap)return;
 wrap.innerHTML='<div class="proxy-chips">'+list.map(m=>{
  const st=m.last_ok===true?`<span class="ok-dot">可用 ${m.last_latency_ms||0}ms</span>`:(m.last_ok===false?`<span class="bad-dot" title="${esc(m.last_error)}">不可达</span>`:'<span class="muted">未测</span>');
  const tag=m.builtin?'<span class="badge">内置免费源</span>':'<span class="badge ms">自定义</span>';
  const del=m.can_manage?`<button type="button" class="chip-del" data-mirror-del="${esc(m.id)}" aria-label="删除镜像源 ${esc(m.label)}">✕</button>`:'';
  return `<div class="proxy-chip ${m.enabled?'enabled':''}"><label class="check"><input type="checkbox" data-mirror-toggle="${esc(m.id)}"${m.enabled?' checked':''}><span>${tag} <b>${esc(m.label)}</b> <code>${esc(m.host)}</code> ${st}</span></label>${del}</div>`;
 }).join('')+'</div>';
}

function renderDockerPulls(){
 const wrap=$('#docker-pulls');
 if(!wrap)return;
 const pulls=dockerStateData?.pulls||[];
 if(!pulls.length){
  wrap.innerHTML='<div class="empty">暂无镜像拉取任务</div>';
  return;
 }
 wrap.innerHTML=pulls.map(j=>{
  const active=['queued','pulling','loading'].includes(j.status);
  const actions=[];
  if(j.can_control!==false){
   if(active)actions.push(['cancel','取消']);
   else if(j.status==='failed'||j.status==='cancelled')actions.push(['retry','重试'],['remove','移除记录']);
   else actions.push(['remove','移除记录']);
  }
  const triedHtml=(j.tried_mirrors||[]).length?`<div class="tried-mirrors">${j.tried_mirrors.map(t=>`<span class="net-probe ${t.ok?'ok':'bad'}" title="${esc(t.error||'')}">${esc(t.label||t.host)} · ${t.ok?'命中':'失败'}</span>`).join('')}</div>`:'';
  const statsLine=j.total_bytes>0
   ? `<span><b>${(j.progress||0).toFixed(1)}%</b> · ${esc(bytes(j.downloaded_bytes))} / ${esc(bytes(j.total_bytes))}</span><span>镜像层 ${j.layers_done}/${j.layers_total}</span>${j.status==='pulling'?`<span>速度 <b>${esc(formatSpeed(j.speed_bps))}</b> · 预计剩余 ${esc(formatEta(j.eta_seconds))}</span>`:`<span>更新于 ${esc(dt(j.updated))}</span>`}`
   : `<span>当前源：<code>${esc(j.active_mirror||'准备中')}</code></span><span>更新于 ${esc(dt(j.updated))}</span>`;
  const logOpen=openDockerLogs.has(j.id);
  return `<div class="dl-job" data-docker-pull="${esc(j.id)}">
   <div class="dl-job-head">
    <div class="row">
     <span class="badge">${esc(dockerModeLabel[j.mode]||j.mode)}</span>
     <b><code>${esc(j.canonical_ref)}</code></b>
     <span class="status-pill status-${esc(j.status==='pulling'||j.status==='loading'?'downloading':j.status)}">${esc(dockerStatusLabel[j.status]||j.status)}</span>
    </div>
    <div class="actions">${actions.map(([act,label])=>`<button type="button" data-dp-id="${esc(j.id)}" data-dp-action="${act}">${esc(label)}</button>`).join('')}</div>
   </div>
   <div class="dl-job-path"><span class="muted">发起人 ${esc(j.owner)} · ${j.threads} 线程${j.active_mirror?` · 当前源 ${esc(j.active_mirror)}`:''}</span></div>
   <div class="dl-progress-bar"><i class="${active?'active':''} ${j.status==='completed'?'done':''} ${j.status==='failed'?'fail':''}" style="width:${j.total_bytes>0?Math.min(100,Math.max(0,j.progress||0)):(j.status==='completed'?100:(active?25:0))}%"></i></div>
   <div class="dl-job-stats">${statsLine}</div>
   ${renderProxyStatsStrip(j.proxy_stats)}
   ${triedHtml}
   ${j.error?`<div class="error">${esc(j.error)}</div>`:''}
   ${j.log_tail?`<details class="disclosure dl-files-disclosure" data-dp-log="${esc(j.id)}"${logOpen?' open':''}><summary>拉取日志</summary><pre>${esc(j.log_tail)}</pre></details>`:''}
  </div>`;
 }).join('');
 $$('#docker-pulls [data-dp-log]').forEach(el=>{
  el.addEventListener('toggle',()=>{if(el.open)openDockerLogs.add(el.dataset.dpLog);else openDockerLogs.delete(el.dataset.dpLog)});
 });
}

function scheduleDockerPolling(){
 clearTimeout(dockerPollTimer);
 const pulls=dockerStateData?.pulls||[];
 const hasActive=pulls.some(j=>['queued','pulling','loading'].includes(j.status));
 if(hadActiveDockerPulls&&!hasActive&&typeof loadInventory==='function')loadInventory();
 hadActiveDockerPulls=hasActive;
 if(hasActive&&state&&view==='docker'){
  dockerPollTimer=setTimeout(()=>loadDockerPulls(true),2500);
 }
}

async function loadDockerPulls(silent=false){
 try{
  dockerStateData=await api('/api/docker/pulls');
  if(dockerStateData?.proxies){
   sharedProxiesData=dockerStateData.proxies;
   if(typeof renderSharedProxyPools==='function')renderSharedProxyPools();
  }
  renderDockerPresets();
  renderDockerMirrors();
  renderDockerPulls();
  scheduleDockerPolling();
  if(!silent)loadDockerCleanup(true);
 }catch(e){if(!silent)notice(e.message,true)}
}

function renderDockerCleanup(){
 const data=dockerCleanupData;
 if(!data)return;
 const pol=data.policy||{};
 const canManage=data.can_manage!==false;
 const setVal=(sel,v)=>{const el=$(sel);if(el)el.value=String(v)};
 const setChk=(sel,v)=>{const el=$(sel);if(el)el.checked=!!v};
 setChk('#cleanup-auto-containers',pol.auto_prune_exited_containers);
 setVal('#cleanup-days',pol.exited_container_days??7);
 setChk('#cleanup-auto-images',pol.auto_prune_unused_images);
 setVal('#cleanup-min-age',pol.unused_image_min_age_hours??24);
 setChk('#cleanup-protect-idle',pol.protect_idle_image!==false);
 setVal('#cleanup-interval',pol.interval_minutes??60);
 setVal('#cleanup-protected-patterns',(pol.protected_patterns||[]).join(', '));

 const activeLabels=[];
 if(pol.auto_prune_exited_containers)activeLabels.push(`退出超 ${pol.exited_container_days||7} 天容器`);
 if(pol.auto_prune_unused_images)activeLabels.push('未运行镜像');
 if($('#docker-cleanup-status')){
  $('#docker-cleanup-status').textContent=activeLabels.length
   ? `自动清理已开启：${activeLabels.join(' + ')}（每 ${pol.interval_minutes||60} 分钟）`
   : '自动清理：未开启（可勾选保存或手动立即清理）';
 }

 for(const sel of ['#cleanup-auto-containers','#cleanup-days','#cleanup-auto-images','#cleanup-min-age','#cleanup-protect-idle','#cleanup-interval','#cleanup-protected-patterns','#cleanup-save-policy','#cleanup-run-containers','#cleanup-run-images','#cleanup-run-all']){
  const el=$(sel);
  if(el)el.disabled=!canManage;
 }
 $('#docker-cleanup-perm-hint')?.classList?.toggle('hidden',canManage);

 const pv=data.preview;
 const exList=pv?.exited_containers||[];
 const imgList=pv?.unused_images||[];
 const protList=pv?.protected_images||[];
 const reclaim=pv?.unused_images_bytes||0;

 if($('#cleanup-run-containers'))$('#cleanup-run-containers').textContent=`立即清理 ${pol.exited_container_days||7} 天前退出容器（${exList.length}）`;
 if($('#cleanup-run-images'))$('#cleanup-run-images').textContent=`立即清理未运行镜像（${imgList.length}${reclaim?` · ${bytes(reclaim)}`:''}）`;

 const prevBox=$('#docker-cleanup-preview');
 if(prevBox){
  if(data.preview_error){
   prevBox.innerHTML=`<p class="error">无法预览清理列表：${esc(data.preview_error)}</p>`;
  }else if(pv){
   const summaryLine=`<div class="cleanup-summary"><span>当前共 ${pv.total_containers} 个容器（运行中 ${pv.running_containers}），待清理过期退出容器 <b>${exList.length}</b> 个</span><span>共 ${pv.total_images} 个镜像，待清理未运行镜像 <b>${imgList.length}</b> 个（预计释放 <b>${esc(bytes(reclaim))}</b>），受保护 ${protList.length} 个</span></div>`;
   const cTable=exList.length?table(
    ['容器名','镜像','退出时间','已退出','退出码'],
    exList.slice(0,50).map(c=>[
     `<code>${esc(c.name||c.short_id)}</code>`,
     `<code>${esc(c.image_ref||'—')}</code>`,
     dt(c.finished_at),
     `${c.age_days} 天`,
     esc(c.exit_code??'—'),
    ])
   ):'<div class="empty">暂无超过保留天数的已退出容器</div>';
   const iTable=imgList.length?table(
    ['待清理镜像','体积','创建时间','备注'],
    imgList.map(im=>[
     `<code>${esc(im.display_name)}</code>`,
     bytes(im.size),
     im.created_at?dt(im.created_at):'—',
     esc(im.freed_after_container_prune?'随过期容器清理后释放':(im.dangling?'悬空镜像 (<none>)':'未被容器使用')),
    ])
   ):'<div class="empty">暂无可清理的未运行镜像</div>';
   const pTable=protList.length?table(
    ['受保护镜像','体积','保护原因'],
    protList.map(im=>[
     `<code>${esc(im.display_name)}</code>`,
     bytes(im.size),
     `<span class="badge">${esc(im.reason)}</span>`,
    ])
   ):'';
   prevBox.innerHTML=summaryLine+`<details class="disclosure"><summary>查看待清理明细与受保护镜像（容器 ${exList.length} · 镜像 ${imgList.length} · 保护 ${protList.length}）</summary><h4>待清理退出容器</h4>${cTable}<h4>待清理未运行镜像</h4>${iTable}${pTable?`<h4>受保护镜像（不会清理）</h4>${pTable}`:''}</details>`;
  }else{
   prevBox.innerHTML='';
  }
 }

 const runsBox=$('#docker-cleanup-runs');
 if(runsBox){
  const runs=data.runs||[];
  if(!runs.length){
   runsBox.innerHTML='';
  }else{
   runsBox.innerHTML=`<details class="disclosure"><summary>最近清理记录（${runs.length} 条）</summary>`+table(
    ['时间','方式','操作者','清理容器','清理镜像','释放空间','状态'],
    runs.map(r=>[
     dt(r.at),
     r.trigger==='auto'?'定时自动':'手动触发',
     esc(r.actor),
     String(r.removed_containers||0),
     String(r.removed_images||0),
     bytes(r.reclaimed_bytes||0),
     r.error?`<span class="error">${esc(r.error)}</span>`:'正常',
    ])
   )+'</details>';
  }
 }
}

async function loadDockerCleanup(silent=false){
 try{
  dockerCleanupData=await api('/api/docker/cleanup');
  if($('#docker-cleanup-error'))$('#docker-cleanup-error').textContent='';
  renderDockerCleanup();
 }catch(e){if(!silent)notice(e.message,true)}
}

async function triggerDockerCleanup(opts,confirmText){
 if(typeof confirmUI==='function'&&!await confirmUI(confirmText))return;
 if($('#docker-cleanup-error'))$('#docker-cleanup-error').textContent='';
 try{
  const r=await api('/api/docker/cleanup/run',opts);
  dockerCleanupData=r;
  renderDockerCleanup();
  const run=r.run||{};
  notice(`清理完成：移除容器 ${run.removed_containers||0} 个、镜像 ${run.removed_images||0} 个，释放 ${bytes(run.reclaimed_bytes||0)}`);
  if(typeof loadInventory==='function')loadInventory();
 }catch(err){
  if($('#docker-cleanup-error'))$('#docker-cleanup-error').textContent=err.message;
  notice(err.message,true);
 }
}

$('#docker-vllm-presets')?.addEventListener?.('click',e=>{
 const b=e.target.closest('[data-vllm-ref]');
 if(!b)return;
 if($('#docker-image-input'))$('#docker-image-input').value=b.dataset.vllmRef;
});

$('#docker-load-vllm-tags')?.addEventListener?.('click',async()=>{
 const btn=$('#docker-load-vllm-tags'), box=$('#docker-vllm-tags');
 btn.disabled=true;btn.textContent='获取中…';
 try{
  const r=await api('/api/docker/vllm-tags');
  box.classList.remove('hidden');
  if(r.tags?.length){
   box.innerHTML='<div class="tag-chips">'+r.tags.map(t=>`<button type="button" class="tag-chip" data-vllm-ref="${esc(t.ref)}">${esc(t.tag)}${t.full_size?` <small class="muted">${esc(bytes(t.full_size))}</small>`:''}</button>`).join('')+'</div>';
  }else{
   box.innerHTML=`<p class="muted">${esc(r.error||'未获取到在线标签，可直接输入 vllm/vllm-openai:<版本> 拉取')}</p>`;
  }
 }catch(e){notice(e.message,true)}
 finally{btn.disabled=false;btn.textContent='获取更多 vLLM 标签'}
});

$('#docker-vllm-tags')?.addEventListener?.('click',e=>{
 const b=e.target.closest('[data-vllm-ref]');
 if(b&&$('#docker-image-input'))$('#docker-image-input').value=b.dataset.vllmRef;
});

$('#docker-pull-form')?.addEventListener?.('submit',async e=>{
 e.preventDefault();
 const image=($('#docker-image-input')?.value||'').trim();
 const mode=$('#docker-pull-mode')?.value||'auto';
 const threads=Number($('#docker-pull-threads')?.value||8);
 const extraProxies=($('#docker-extra-proxy')?.value||'').trim();
 const saveProxies=$('#docker-save-proxies')?!!$('#docker-save-proxies').checked:true;
 if(!image)return;
 $('#docker-pull-error').textContent='';
 const btn=$('#docker-pull-btn');
 btn.disabled=true;btn.textContent='启动中…';
 try{
  const job=await api('/api/docker/pulls',{
   image,mode,threads,
   proxy_ids:typeof selectedEnabledProxyIds==='function'?selectedEnabledProxyIds():null,
   extra_proxies:extraProxies||undefined,
   save_proxies:saveProxies,
  });
  if(extraProxies&&saveProxies&&$('#docker-extra-proxy'))$('#docker-extra-proxy').value='';
  notice('已启动镜像拉取：'+job.canonical_ref);
  await loadDockerPulls();
 }catch(err){
  $('#docker-pull-error').textContent=err.message;
 }finally{
  btn.disabled=false;btn.textContent='开始拉取镜像';
 }
});

$('#docker-check-mirrors')?.addEventListener?.('click',async()=>{
 const btn=$('#docker-check-mirrors');
 btn.disabled=true;btn.textContent='检测中…';
 try{
  const image=($('#docker-image-input')?.value||'vllm/vllm-openai:latest').trim();
  const r=await api('/api/docker/mirrors/check',{
   image,
   proxy_ids:typeof selectedEnabledProxyIds==='function'?selectedEnabledProxyIds():null,
   extra_proxies:($('#docker-extra-proxy')?.value||'').trim()||undefined,
  });
  if(dockerStateData)dockerStateData.mirrors=r.mirrors;
  else dockerStateData={mirrors:r.mirrors,pulls:[],presets:[]};
  renderDockerMirrors();
  const okCount=(r.probes||[]).filter(p=>p.ok).length;
  notice(`镜像源检测完成（${r.image}）：${okCount}/${(r.probes||[]).length} 个可用`);
 }catch(err){notice(err.message,true)}
 finally{btn.disabled=false;btn.textContent='检测免费镜像源'}
});

$('#docker-add-mirror')?.addEventListener?.('click',async()=>{
 const host=($('#docker-mirror-host')?.value||'').trim();
 const label=($('#docker-mirror-label')?.value||'').trim();
 const prefixMode=$('#docker-mirror-prefix')?.value||'direct';
 if(!host){notice('请输入镜像源域名',true);return}
 try{
  const r=await api('/api/docker/mirrors',{host,label,prefix_mode:prefixMode});
  if(dockerStateData)dockerStateData.mirrors=r.mirrors;
  if($('#docker-mirror-host'))$('#docker-mirror-host').value='';
  if($('#docker-mirror-label'))$('#docker-mirror-label').value='';
  renderDockerMirrors();
  notice('已添加备用镜像源：'+r.added.host);
 }catch(err){notice(err.message,true)}
});

$('#docker-mirrors-list')?.addEventListener?.('change',async e=>{
 const cb=e.target.closest('[data-mirror-toggle]');
 if(!cb)return;
 try{
  await api('/api/docker/mirrors/'+cb.dataset.mirrorToggle+'/toggle',{enabled:!!cb.checked});
  await loadDockerPulls(true);
 }catch(err){notice(err.message,true);cb.checked=!cb.checked}
});

$('#docker-mirrors-list')?.addEventListener?.('click',async e=>{
 const del=e.target.closest('[data-mirror-del]');
 if(!del)return;
 try{
  await api('/api/docker/mirrors/'+del.dataset.mirrorDel+'/remove',{});
  notice('已移除自定义镜像源');
  await loadDockerPulls(true);
 }catch(err){notice(err.message,true)}
});

$('#docker-proxy-list')?.addEventListener?.('click',e=>{if(typeof handleProxyPoolClick==='function')handleProxyPoolClick(e)});
$('#docker-proxy-list')?.addEventListener?.('change',e=>{if(typeof handleProxyPoolChange==='function')handleProxyPoolChange(e)});
$('#docker-add-proxy')?.addEventListener?.('click',()=>{if(typeof saveManualProxies==='function')saveManualProxies('#docker-extra-proxy','#docker-extra-proxy-label')});
$('#docker-test-proxies')?.addEventListener?.('click',()=>{if(typeof testAllProxies==='function')testAllProxies('#docker-test-proxies','#docker-extra-proxy')});
$('#reload-docker-pulls')?.addEventListener?.('click',()=>loadDockerPulls());

$('#docker-pulls')?.addEventListener?.('click',async e=>{
 const b=e.target.closest('[data-dp-action]');
 if(!b)return;
 const id=b.dataset.dpId, act=b.dataset.dpAction;
 if(act==='cancel'&&typeof confirmUI==='function'&&!await confirmUI('确认取消此镜像拉取任务？'))return;
 try{
  if(act==='retry'){
   await api('/api/docker/pulls/'+id+'/retry',{
    proxy_ids:typeof selectedEnabledProxyIds==='function'?selectedEnabledProxyIds():null,
    extra_proxies:($('#docker-extra-proxy')?.value||'').trim()||undefined,
    save_proxies:$('#docker-save-proxies')?!!$('#docker-save-proxies').checked:true,
   });
   notice('已重新发起镜像拉取（自动跳过已校验层与断点）');
  }else{
   await api('/api/docker/pulls/'+id+'/'+act,{});
  }
  await loadDockerPulls();
 }catch(err){notice(err.message,true)}
});

$('#docker-cleanup-refresh')?.addEventListener?.('click',()=>loadDockerCleanup(false));

$('#docker-cleanup-form')?.addEventListener?.('submit',async e=>{
 e.preventDefault();
 if($('#docker-cleanup-error'))$('#docker-cleanup-error').textContent='';
 const btn=$('#cleanup-save-policy');
 if(btn){btn.disabled=true;btn.textContent='保存中…'}
 try{
  dockerCleanupData=await api('/api/docker/cleanup/policy',{
   auto_prune_exited_containers:!!$('#cleanup-auto-containers')?.checked,
   exited_container_days:Number($('#cleanup-days')?.value||7),
   auto_prune_unused_images:!!$('#cleanup-auto-images')?.checked,
   unused_image_min_age_hours:Number($('#cleanup-min-age')?.value??24),
   protect_idle_image:!!$('#cleanup-protect-idle')?.checked,
   interval_minutes:Number($('#cleanup-interval')?.value||60),
   protected_patterns:($('#cleanup-protected-patterns')?.value||'').trim(),
  });
  renderDockerCleanup();
  notice('已保存 Docker 自动清理策略');
 }catch(err){
  if($('#docker-cleanup-error'))$('#docker-cleanup-error').textContent=err.message;
  notice(err.message,true);
 }finally{
  if(btn){btn.disabled=false;btn.textContent='保存自动策略'}
 }
});

$('#cleanup-run-containers')?.addEventListener?.('click',()=>{
 const days=Number($('#cleanup-days')?.value||7);
 const cnt=(dockerCleanupData?.preview?.exited_containers||[]).length;
 triggerDockerCleanup(
  {prune_exited_containers:true,prune_unused_images:false,exited_container_days:days},
  `确认清理退出超过 ${days} 天的容器（当前预览 ${cnt} 个）？运行中容器与空闲 vLLM 容器不会被影响。`
 );
});

$('#cleanup-run-images')?.addEventListener?.('click',()=>{
 const minAge=Number($('#cleanup-min-age')?.value??24);
 const cnt=(dockerCleanupData?.preview?.unused_images||[]).length;
 const sz=bytes(dockerCleanupData?.preview?.unused_images_bytes||0);
 triggerDockerCleanup(
  {prune_exited_containers:false,prune_unused_images:true,unused_image_min_age_hours:minAge},
  `确认清理未运行的镜像（当前预览 ${cnt} 个，约 ${sz}）？运行中容器使用的镜像与受保护镜像不会被删除。`
 );
});

$('#cleanup-run-all')?.addEventListener?.('click',()=>{
 const days=Number($('#cleanup-days')?.value||7);
 const minAge=Number($('#cleanup-min-age')?.value??24);
 const cCnt=(dockerCleanupData?.preview?.exited_containers||[]).length;
 const iCnt=(dockerCleanupData?.preview?.unused_images||[]).length;
 const sz=bytes(dockerCleanupData?.preview?.unused_images_bytes||0);
 triggerDockerCleanup(
  {prune_exited_containers:true,prune_unused_images:true,exited_container_days:days,unused_image_min_age_hours:minAge},
  `确认一键清理退出超 ${days} 天容器（${cCnt} 个）及未运行镜像（${iCnt} 个，约 ${sz}）？`
 );
});
