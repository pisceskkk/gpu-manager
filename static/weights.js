'use strict';
let resolvedPlan=null, weightDownloadsData=null, weightPollTimer=null, hadActiveDownloads=false, sharedProxiesData=null;
const proxyGroupUse={env:null,pool:null};
const openDownloadDetails=new Set();

const dlStatusLabel={
 queued:'排队中',
 downloading:'下载中',
 verifying:'自动校验中',
 paused:'已暂停',
 completed:'已完成',
 failed:'失败',
 cancelled:'已取消',
};
const dlSourceLabel={huggingface:'HuggingFace',modelscope:'ModelScope'};
const diskStatusLabel={ok:'空间充足',low:'空间偏紧',insufficient:'空间不足'};

function formatSpeed(bps){
 if(!bps||bps<=0)return'—';
 return bytes(bps)+'/s';
}
function formatEta(sec){
 if(sec==null||!Number.isFinite(sec)||sec<0)return'—';
 const s=Math.round(sec);
 if(s<60)return s+' 秒';
 const m=Math.floor(s/60), rem=s%60;
 if(m<60)return m+' 分 '+rem+' 秒';
 const h=Math.floor(m/60);
 return h+' 小时 '+(m%60)+' 分';
}
function splitProxyGroups(poolData){
 const list=(poolData?.proxies||[]).filter(p=>p.scheme!=='direct');
 const env=list.filter(p=>p.source==='env');
 const pool=list.filter(p=>p.source!=='env');
 const envOn=proxyGroupUse.env!==null?proxyGroupUse.env:env.some(p=>p.enabled);
 const poolOn=proxyGroupUse.pool!==null?proxyGroupUse.pool:pool.some(p=>p.enabled);
 return {env,pool,envOn:env.length?envOn:false,poolOn:pool.length?poolOn:false};
}
function formatNetSummary(net){
 const g=splitProxyGroups(sharedProxiesData);
 const count=(g.envOn?g.env.length:0)+(g.poolOn?g.pool.length:0);
 if(sharedProxiesData){
  if(count>1)return`通道：${count} 路代理并行加速`;
  if(count===1)return g.envOn?'通道：服务器系统环境代理':'通道：代理池（1 路）';
  return'通道：直连';
 }
 if(!net)return'';
 const c=net.enabled_proxy_count??net.proxies?.length??0;
 if(c>1)return`通道：${c} 路代理并行加速`;
 if((net.mode==='proxy'||net.mode==='multi_proxy')&&c===1)return'通道：代理已启用';
 return'通道：直连';
}
function renderProxyPoolHtml(poolData,scope){
 const {env,pool,envOn,poolOn}=splitProxyGroups(poolData);
 if(!env.length&&!pool.length){
  return'<p class="muted">暂未配置代理，当前将尝试直连；可在下方手动填入代理加入代理池。</p>';
 }
 const chips=[];
 if(env.length){
  const tested=env.filter(p=>p.last_ok!==null&&p.last_ok!==undefined);
  const okCount=tested.filter(p=>p.last_ok===true).length;
  const lat=tested.find(p=>p.last_ok===true)?.last_latency_ms;
  const st=tested.length?(okCount?`<span class="ok-dot">可用${lat?` ${lat}ms`:''}</span>`:'<span class="bad-dot">不可达</span>'):'<span class="muted">已配置</span>';
  const extra=env.length>1?` <span class="muted">（${env.length} 路）</span>`:'';
  chips.push(`<div class="proxy-chip ${envOn?'enabled':''}"><label class="check"><input type="checkbox" data-proxy-group="env" data-proxy-scope="${scope}"${envOn?' checked':''}><span><span class="badge">系统</span> <b>服务器系统环境代理</b>${extra} ${st}</span></label></div>`);
 }
 if(pool.length){
  const tested=pool.filter(p=>p.last_ok!==null&&p.last_ok!==undefined);
  const okCount=tested.filter(p=>p.last_ok===true).length;
  const st=tested.length?(okCount?`<span class="ok-dot">${okCount}/${tested.length} 可用</span>`:`<span class="bad-dot">0/${tested.length} 可用</span>`):'<span class="muted">未测</span>';
  chips.push(`<div class="proxy-chip ${poolOn?'enabled':''}"><label class="check"><input type="checkbox" data-proxy-group="pool" data-proxy-scope="${scope}"${poolOn?' checked':''}><span><span class="badge ms">代理池</span> <b>代理池</b> <span class="muted">共 ${pool.length} 路</span> ${st}</span></label></div>`);
 }else{
  chips.push('<div class="proxy-chip"><span class="badge ms">代理池</span> <span class="muted">暂无已保存出口，可在下方加入代理池</span></div>');
 }
 return '<div class="proxy-chips">'+chips.join('')+'</div>';
}
function renderSharedProxyPools(){
 const {env,pool,envOn,poolOn}=splitProxyGroups(sharedProxiesData);
 const activeCount=(envOn?env.length:0)+(poolOn?pool.length:0);
 const parts=[];
 if(envOn)parts.push('系统环境代理');
 if(poolOn)parts.push(`代理池 ${pool.length} 路`);
 const summary=activeCount>1
  ? `代理配置（已启用 ${parts.join(' + ')}，共 ${activeCount} 路并行加速）`
  : (activeCount===1?`代理配置（已启用 ${parts[0]}）`:'代理配置（当前直连 · 可勾选启用或加入代理池）');
 if($('#weight-proxy-summary'))$('#weight-proxy-summary').textContent=summary;
 if($('#weight-proxy-list'))$('#weight-proxy-list').innerHTML=renderProxyPoolHtml(sharedProxiesData,'weight');
 if($('#docker-proxy-summary'))$('#docker-proxy-summary').textContent=summary;
 if($('#docker-proxy-list'))$('#docker-proxy-list').innerHTML=renderProxyPoolHtml(sharedProxiesData,'docker');
 if($('#weight-net-badge'))$('#weight-net-badge').textContent=formatNetSummary(weightDownloadsData?.network);
 if($('#docker-proxy-badge'))$('#docker-proxy-badge').textContent=activeCount>1?`代理：${activeCount} 路并行`:(activeCount===1?`代理：${parts[0]}`:'代理：直连');
}
function selectedEnabledProxyIds(){
 const {env,pool,envOn,poolOn}=splitProxyGroups(sharedProxiesData);
 if(!env.length&&!pool.length)return null;
 const ids=[];
 if(envOn)ids.push(...env.map(p=>p.id));
 if(poolOn)ids.push(...pool.map(p=>p.id));
 return ids;
}
function renderProxyStatsStrip(stats){
 if(!stats||!stats.length)return'';
 if(stats.length===1&&stats[0].redacted_url==='direct')return'';
 const envStats=stats.filter(s=>String(s.id||'').startsWith('env:'));
 const poolStats=stats.filter(s=>!String(s.id||'').startsWith('env:')&&s.redacted_url!=='direct');
 const agg=(items,title)=>{
  const totalBytes=items.reduce((a,s)=>a+(s.bytes||0),0);
  const totalSpeed=items.reduce((a,s)=>a+(s.speed_bps||0),0);
  const inFlight=items.reduce((a,s)=>a+(s.in_flight||0),0);
  const allCool=items.every(s=>s.cooling_down);
  return `<span class="proxy-stat ${allCool?'cooling':''}"><b>${esc(title)}</b> · ${esc(bytes(totalBytes))} · ${esc(formatSpeed(totalSpeed))}${inFlight?` · ${inFlight} 并发`:''}${allCool?' · 冷却切换中':''}</span>`;
 };
 const pills=[];
 if(envStats.length)pills.push(agg(envStats,'服务器系统环境代理'));
 if(poolStats.length)pills.push(agg(poolStats,poolStats.length>1?`代理池（${poolStats.length} 路）`:'代理池'));
 return pills.length?'<div class="proxy-stats-strip">'+pills.join('')+'</div>':'';
}
async function loadSharedProxies(silent=true){
 try{
  sharedProxiesData=await api('/api/proxies');
  renderSharedProxyPools();
 }catch(e){if(!silent)notice(e.message,true)}
}
async function handleProxyPoolClick(){
 // No per-proxy delete controls in simplified env + pool view.
}
async function handleProxyPoolChange(e){
 const cb=e.target.closest('[data-proxy-group]');
 if(!cb)return;
 const grp=cb.dataset.proxyGroup, checked=!!cb.checked;
 proxyGroupUse[grp]=checked;
 renderSharedProxyPools();
 const {env,pool}=splitProxyGroups(sharedProxiesData);
 const targets=(grp==='env'?env:pool).filter(p=>p.source==='env'||p.can_manage);
 if(targets.length){
  await Promise.allSettled(targets.map(p=>api('/api/proxies/'+p.id+'/toggle',{enabled:checked})));
  await loadSharedProxies(true);
 }
}
async function saveManualProxies(inputSel,labelSel){
 const raw=($(inputSel)?.value||'').trim();
 const label=labelSel?($(labelSel)?.value||'').trim():'';
 if(!raw){notice('请先填入至少一个代理地址',true);return}
 try{
  const r=await api('/api/proxies',{proxies:raw,label,enabled:true});
  sharedProxiesData=r;
  proxyGroupUse.pool=true;
  if($(inputSel))$(inputSel).value='';
  if(labelSel&&$(labelSel))$(labelSel).value='';
  renderSharedProxyPools();
  notice(`已加入 ${(r.saved||[]).length} 个出口到代理池`);
 }catch(err){notice(err.message,true)}
}
async function testAllProxies(btnSel,extraSel){
 const btn=$(btnSel);
 if(btn){btn.disabled=true;btn.textContent='测试中…'}
 try{
  const extra=($(extraSel)?.value||'').trim();
  const r=await api('/api/proxies/test',{extra_proxies:extra||undefined});
  await loadSharedProxies(true);
  const okCount=(r.probes||[]).filter(p=>p.ok).length;
  notice(`代理测速完成：${okCount}/${(r.probes||[]).length} 路可用`);
 }catch(err){notice(err.message,true)}
 finally{if(btn){btn.disabled=false;btn.textContent='测试代理'}}
}

function renderResolvedPlan(){
 const box=$('#weight-resolve-result');
 if(!resolvedPlan){box.innerHTML='';box.classList.add('hidden');return}
 box.classList.remove('hidden');

 if(resolvedPlan.mode==='candidates'){
  const list=resolvedPlan.candidates||[];
  const errs=resolvedPlan.errors?.length?`<p class="muted">部分源查询提示：${esc(resolvedPlan.errors.join('；'))}</p>`:'';
  box.innerHTML=`<div class="dl-plan-card"><div class="panel-head"><h3>找到 ${list.length} 个候选模型（点击直接解析）</h3><button type="button" id="weight-plan-close">收起</button></div>${errs}${list.length?`<div class="candidate-list">${list.map(c=>{
   const localBadge=c.local_matches?.length?` <span class="badge warn">本地已有 ${esc(c.local_matches[0].path.split('/').pop())}${c.local_matches[0].is_complete?'':'（待补全）'}</span>`:'';
   return `<button type="button" class="candidate-item" data-pick-repo="${esc(c.repo_id)}" data-pick-source="${esc(c.source)}" data-pick-endpoint="${esc(c.endpoint||'')}"><span><span class="badge ${c.source==='modelscope'?'ms':'hf'}">${esc(dlSourceLabel[c.source]||c.source)}</span> <b>${esc(c.repo_id)}</b>${localBadge}</span><small class="muted">下载 ${esc(c.downloads||0)} · 收藏 ${esc(c.likes||0)}</small></button>`;
  }).join('')}</div>`:'<div class="empty">未找到匹配模型，请输入完整仓库名（如 Qwen/Qwen2.5-7B-Instruct）或粘贴网址。</div>'}</div>`;
  return;
 }

 const p=resolvedPlan, d=p.disk||{};
 const usedPct=d.total?Math.min(100,100*(d.used+(d.active_reserved||0))/d.total):0;
 const addPct=d.total?Math.min(100-usedPct,100*(d.remaining_download_bytes||0)/d.total):0;
 const verifyTags=[];
 if(p.sha256_count)verifyTags.push('SHA256 × '+p.sha256_count);
 if(p.git_oid_count)verifyTags.push('Git SHA1 × '+p.git_oid_count);
 if(!verifyTags.length)verifyTags.push('大小校验');

 const resumeHint=(d.existing_files||d.partial_bytes)?`<div class="resume-hint">检测到目标目录已有本地数据：已存在 ${d.existing_files||0} 个完整文件（${esc(bytes(d.existing_valid_bytes||0))}）${d.partial_bytes?`，断点缓存 ${esc(bytes(d.partial_bytes))}`:''}，本次预计仅需新增 ${esc(bytes(d.remaining_download_bytes||0))}，将自动校验并断点续传。</div>`:'';

 const dups=p.duplicates||[];
 const dupBox=dups.length?`<div class="dup-box ${p.has_blocking_duplicate?'dup-block':'dup-warn'}">
  <div class="panel-head">
   <strong>${p.has_blocking_duplicate?'检测到本地已有完整重复权重（已默认拦截重复下载）':'检测到本地存在相似或未完成权重目录'}</strong>
  </div>
  <div class="dup-list">${dups.map(item=>`<div class="dup-item">
   <div>
    <code>${esc(item.path)}</code>
    <span class="badge ${item.is_complete?'warn':''}">${item.is_complete?'完整权重':'待补全'}${item.is_same_target?' · 当前目标目录':''}</span>
    <div class="muted">${esc((item.reasons||[]).join('；'))}${item.total_bytes?` · 已有权重 ${esc(bytes(item.total_bytes))}`:''}</div>
   </div>
   ${item.can_resume_here?`<button type="button" data-use-existing-dir="${esc(item.path)}">切换到该目录续传</button>`:''}
  </div>`).join('')}</div>
  ${p.has_blocking_duplicate?'<label class="check dup-override"><input type="checkbox" id="weight-allow-duplicate">我已确认本地已有副本，仍要另存一份</label>':''}
 </div>`:'';

 const previewFiles=(p.files||[]).slice(0,40);
 const localTag={present:'已有完整文件',partial:'有断点可续传',missing:'待下载'};
 const filesTable=table(
  ['文件','大小','校验方式','本地状态'],
  previewFiles.map(f=>[
   `<code>${esc(f.path)}</code>`,
   bytes(f.size),
   f.sha256?'SHA256':(f.git_oid?'Git SHA1':'大小'),
   `<span class="muted">${esc(localTag[f.local_status]||'待下载')}</span>`,
  ])
 )+(p.files.length>40?`<p class="muted">仅展示前 40 个文件，共 ${p.files.length} 个文件。</p>`:'');

 const diskCls=d.status==='insufficient'?'disk-bad':(d.status==='low'?'disk-warn':'disk-ok');
 const startBlocked=!d.can_download||!!p.has_blocking_duplicate;
 const startLabel=!d.can_download?'磁盘空间不足，无法下载':(p.has_blocking_duplicate?'检测到重复权重（勾选确认后可继续）':'开始多线程下载');
 const hubHref=p.source==='modelscope'?`https://www.modelscope.cn/models/${p.repo_id}`:`https://huggingface.co/${p.repo_id}`;
 box.innerHTML=`<div class="dl-plan-card">
  <div class="panel-head">
   <div class="row">
    <a class="hub-link ${p.source==='modelscope'?'ms':'hf'}" href="${esc(hubHref)}" target="_blank" rel="noopener noreferrer">${esc(dlSourceLabel[p.source]||p.source)} ↗</a>
    <h3>${esc(p.repo_id)}</h3>
    <span class="muted">@ ${esc(p.revision)}</span>
    ${p.gated?'<span class="badge warn">受限仓库</span>':''}
   </div>
   <button type="button" id="weight-plan-close">收起</button>
  </div>
  <div class="plan-meta">
   <div><span class="muted">文件规模</span><b>${p.file_count} 个文件（LFS ${p.lfs_count}）· 共 ${esc(bytes(p.total_bytes))}</b></div>
   <div><span class="muted">下载方式</span><b>${esc(p.download_method)}</b></div>
   <div><span class="muted">自动校验</span><b>${esc(verifyTags.join(' · '))} + 结构完整性检查</b></div>
  </div>
  ${dupBox}
  <div class="disk-box ${diskCls}">
   <div class="panel-head">
    <strong>磁盘空间评估 · ${esc(diskStatusLabel[d.status]||d.status)}</strong>
    <span class="muted">挂载分区 ${esc(d.anchor||'')} · 当前可用 ${esc(bytes(d.effective_free))} / 总计 ${esc(bytes(d.total))}</span>
   </div>
   <div class="disk-bar" aria-label="磁盘空间预估"><i class="disk-used" style="width:${usedPct.toFixed(1)}%"></i><i class="disk-add" style="width:${addPct.toFixed(1)}%"></i></div>
   <p class="muted">${esc(d.message)} · 本次需下载 ${esc(bytes(d.remaining_download_bytes))}${d.active_reserved?` · 其他进行中下载已预留 ${esc(bytes(d.active_reserved))}`:''} · 下载后预计剩余 ${esc(bytes(Math.max(0,d.projected_free||0)))}</p>
  </div>
  ${resumeHint}
  <div class="path-box">
   <label>保存路径（统一位于 /data/weights/ 下，可自定义子目录名）
    <div class="row">
     <input id="weight-target-dir" value="${esc(p.target_dir)}" placeholder="/data/weights/模型名">
     <button type="button" id="weight-recheck-path">检测路径与重复</button>
    </div>
   </label>
  </div>
  <details class="disclosure"><summary>查看文件与直连清单（${p.file_count} 个文件）</summary>${filesTable}</details>
  <div class="row plan-actions">
   <button type="button" id="weight-start-download" class="primary"${startBlocked?' disabled':''}>${esc(startLabel)}</button>
   <span class="muted">将使用 ${esc($('#weight-dl-threads')?.value||'8')} 线程并发加速，支持随时暂停与断点续传</span>
  </div>
 </div>`;
}

function renderWeightDownloads(){
 const wrap=$('#weight-downloads');
 if(!wrap)return;
 const netEl=$('#weight-net-badge');
 if(netEl&&weightDownloadsData?.network)netEl.textContent=formatNetSummary(weightDownloadsData.network);
 const jobs=weightDownloadsData?.downloads||[];
 if(!jobs.length){
  wrap.innerHTML='<div class="empty">暂无权重下载任务</div>';
  return;
 }
 wrap.innerHTML=jobs.map(j=>{
  const active=['queued','downloading','verifying'].includes(j.status);
  const v=j.verification||{};
  const vCls=v.status==='passed'?'ok':(v.status==='failed'?'bad':'');
  const actions=[];
  if(j.can_control!==false){
   if(j.status==='queued'||j.status==='downloading'){
    actions.push(['pause','暂停'],['cancel','取消']);
   }else if(j.status==='paused'){
    actions.push(['resume','继续下载'],['cancel-clean','取消并清理断点']);
   }else if(j.status==='failed'){
    actions.push(['resume','重试'],['cancel-clean','取消并清理断点']);
   }else if(j.status==='completed'){
    actions.push(['verify','重新校验'],['remove','移除记录']);
   }else if(j.status==='cancelled'){
    actions.push(['resume','重试'],['remove','移除记录']);
   }
  }
  const detailOpen=openDownloadDetails.has(j.id);
  const filesHtml=table(
   ['文件','进度 / 大小','校验','状态'],
   (j.files||[]).slice(0,50).map(f=>[
    `<code>${esc(f.path)}</code>`,
    `${bytes(f.downloaded||0)} / ${bytes(f.size)}`,
    f.verified?`已通过 (${esc(f.verify_method||'size')})`:(f.sha256?'SHA256':(f.git_oid?'Git SHA1':'大小')),
    esc(f.skipped?'断点跳过':(f.error?f.error:({pending:'等待',downloading:'下载中',paused:'已暂停',completed:'完成',failed:'失败'}[f.status]||f.status))),
   ])
  );
  return `<div class="dl-job" data-job-card="${esc(j.id)}">
   <div class="dl-job-head">
    <div class="row">
     <span class="badge ${j.source==='modelscope'?'ms':'hf'}">${esc(dlSourceLabel[j.source]||j.source)}</span>
     <b>${esc(j.repo_id)}</b>
     <span class="muted">@ ${esc(j.revision)}</span>
     <span class="status-pill status-${esc(j.status)}">${esc(dlStatusLabel[j.status]||j.status)}</span>
    </div>
    <div class="actions">${actions.map(([act,label])=>`<button type="button" data-dl-id="${esc(j.id)}" data-dl-action="${act}">${esc(label)}</button>`).join('')}</div>
   </div>
   <div class="dl-job-path"><code>${esc(j.target_dir)}</code> · <span class="muted">${esc(j.download_method)} · ${j.threads} 线程 · 发起人 ${esc(j.owner)}</span></div>
   <div class="dl-progress-bar"><i class="${active?'active':''} ${j.status==='completed'?'done':''} ${j.status==='failed'?'fail':''}" style="width:${Math.min(100,Math.max(0,j.progress||0))}%"></i></div>
   <div class="dl-job-stats">
    <span><b>${(j.progress||0).toFixed(1)}%</b> · ${esc(bytes(j.downloaded_bytes))} / ${esc(bytes(j.total_bytes))}</span>
    <span>文件 ${j.completed_files}/${j.total_files}${j.skipped_files?`（断点跳过 ${j.skipped_files}）`:''}</span>
    ${j.status==='downloading'?`<span>速度 <b>${esc(formatSpeed(j.speed_bps))}</b> · 预计剩余 ${esc(formatEta(j.eta_seconds))}</span>`:`<span>更新于 ${esc(dt(j.updated))}</span>`}
   </div>
   ${renderProxyStatsStrip(j.proxy_stats)}
   ${v.message?`<div class="verify-line ${vCls}">${esc(v.message)}</div>`:''}
   ${j.error?`<div class="error">${esc(j.error)}</div>`:''}
   <details class="disclosure dl-files-disclosure" data-dl-files="${esc(j.id)}"${detailOpen?' open':''}><summary>文件明细（${(j.files||[]).length} 个）</summary>${filesHtml}</details>
  </div>`;
 }).join('');
 $$('#weight-downloads [data-dl-files]').forEach(el=>{
  el.addEventListener('toggle',()=>{if(el.open)openDownloadDetails.add(el.dataset.dlFiles);else openDownloadDetails.delete(el.dataset.dlFiles)});
 });
}

function scheduleWeightPolling(){
 clearTimeout(weightPollTimer);
 const jobs=weightDownloadsData?.downloads||[];
 const hasActive=jobs.some(j=>['queued','downloading','verifying'].includes(j.status));
 if(hadActiveDownloads&&!hasActive&&typeof loadInventory==='function')loadInventory();
 hadActiveDownloads=hasActive;
 if(hasActive&&state&&view==='storage'){
  weightPollTimer=setTimeout(()=>loadWeightDownloads(true),2500);
 }
}

async function loadWeightDownloads(silent=false){
 try{
  weightDownloadsData=await api('/api/weights/downloads');
  if(weightDownloadsData?.network?.proxy_entries){
   sharedProxiesData={mode:weightDownloadsData.network.mode,proxies:weightDownloadsData.network.proxy_entries,enabled_count:weightDownloadsData.network.enabled_proxy_count};
   renderSharedProxyPools();
  }
  renderWeightDownloads();
  scheduleWeightPolling();
 }catch(e){if(!silent)notice(e.message,true)}
}

async function resolveWeight(overrideQuery=null,overrideSource=null,overrideEndpoint=null){
 const query=(overrideQuery??$('#weight-dl-query').value).trim();
 const source=overrideSource??$('#weight-dl-source').value;
 const revision=($('#weight-dl-revision')?.value||'').trim();
 const endpoint=(overrideEndpoint??($('#weight-dl-endpoint')?.value||'')).trim();
 const token=($('#weight-dl-token')?.value||'').trim();
 const extraProxies=($('#weight-extra-proxy')?.value||'').trim();
 const saveProxies=!!$('#weight-save-proxies')?.checked;
 if(!query)return;
 $('#weight-resolve-error').textContent='';
 const btn=$('#weight-resolve-btn');
 if(btn){btn.disabled=true;btn.textContent='解析中…'}
 try{
  resolvedPlan=await api('/api/weights/resolve',{
   query,source,revision,endpoint,token,
   proxy_ids:selectedEnabledProxyIds(),
   extra_proxies:extraProxies||undefined,
   save_proxies:false,
  });
  if(resolvedPlan?.suggested_threads&&$('#weight-dl-threads')&&Number($('#weight-dl-threads').value)<resolvedPlan.suggested_threads){
   $('#weight-dl-threads').value=String(resolvedPlan.suggested_threads);
  }
  renderResolvedPlan();
 }catch(e){
  $('#weight-resolve-error').textContent=e.message;
 }finally{
  if(btn){btn.disabled=false;btn.textContent='解析权重'}
 }
}

async function recheckTargetPath(newPath){
 if(!resolvedPlan||resolvedPlan.mode!=='resolved')return;
 $('#weight-resolve-error').textContent='';
 try{
  const assessed=await api('/api/weights/assess-path',{
   target_dir:newPath,
   files:(resolvedPlan.files||[]).map(f=>({path:f.path,size:f.size})),
   repo_id:resolvedPlan.repo_id||'',
   config_sha256:resolvedPlan.config_sha256||'',
   config_arch_sig:resolvedPlan.config_arch_sig||{},
  });
  resolvedPlan.target_dir=assessed.target_dir;
  resolvedPlan.target_exists=assessed.target_exists;
  resolvedPlan.disk=assessed.disk;
  resolvedPlan.locations=assessed.locations;
  resolvedPlan.duplicates=assessed.duplicates||[];
  resolvedPlan.has_blocking_duplicate=!!assessed.has_blocking_duplicate;
  for(const f of resolvedPlan.files||[]){
   if(assessed.local_statuses&&assessed.local_statuses[f.path])f.local_status=assessed.local_statuses[f.path];
  }
  renderResolvedPlan();
 }catch(e){
  $('#weight-resolve-error').textContent=e.message;
 }
}

$('#toggle-weight-download')?.addEventListener?.('click',()=>{
 $('#weight-download-panel')?.scrollIntoView?.({behavior:'smooth',block:'start'});
 $('#weight-dl-query')?.focus?.();
});

$('#weight-resolve-form')?.addEventListener?.('submit',e=>{e.preventDefault();resolveWeight()});

$('#weight-net-check')?.addEventListener?.('click',async()=>{
 const btn=$('#weight-net-check'), out=$('#weight-net-result');
 btn.disabled=true;btn.textContent='检测中…';
 try{
  const r=await api('/api/weights/network-check',{});
  if($('#weight-net-badge'))$('#weight-net-badge').textContent=formatNetSummary(r.network);
  out.classList.remove('hidden');
  out.innerHTML='<div class="net-probes">'+(r.probes||[]).map(p=>`<span class="net-probe ${p.ok?'ok':'bad'}"><b>${esc(p.label)}</b> · ${p.ok?`正常 (${p.latency_ms} ms)`:`不可达 (${esc(p.error||'HTTP '+p.status)})`}</span>`).join('')+'</div>';
 }catch(e){notice(e.message,true)}
 finally{btn.disabled=false;btn.textContent='检测连通性'}
});

$('#weight-resolve-result')?.addEventListener?.('change',e=>{
 if(e.target&&e.target.id==='weight-allow-duplicate'&&resolvedPlan?.mode==='resolved'){
  const btn=$('#weight-start-download');
  if(btn&&resolvedPlan.disk?.can_download){
   const allowed=!!e.target.checked;
   btn.disabled=!allowed;
   btn.textContent=allowed?'确认另存并开始多线程下载':'检测到重复权重（勾选确认后可继续）';
  }
 }
});

$('#weight-resolve-result')?.addEventListener?.('click',async e=>{
 if(e.target.closest('#weight-plan-close')){resolvedPlan=null;renderResolvedPlan();return}
 const pick=e.target.closest('[data-pick-repo]');
 if(pick){
  $('#weight-dl-query').value=pick.dataset.pickRepo;
  $('#weight-dl-source').value=pick.dataset.pickSource==='modelscope'?'modelscope':'huggingface';
  await resolveWeight(pick.dataset.pickRepo,pick.dataset.pickSource,pick.dataset.pickEndpoint);
  return;
 }
 const useExisting=e.target.closest('[data-use-existing-dir]');
 if(useExisting){
  await recheckTargetPath(useExisting.dataset.useExistingDir);
  return;
 }
 if(e.target.closest('#weight-recheck-path')){
  await recheckTargetPath($('#weight-target-dir').value);
  return;
 }
 if(e.target.closest('#weight-start-download')){
  if(!resolvedPlan||resolvedPlan.mode!=='resolved')return;
  const targetDir=($('#weight-target-dir')?.value||resolvedPlan.target_dir).trim();
  const threads=Number($('#weight-dl-threads')?.value||8);
  const token=($('#weight-dl-token')?.value||'').trim();
  const allowDuplicate=!!$('#weight-allow-duplicate')?.checked;
  const extraProxies=($('#weight-extra-proxy')?.value||'').trim();
  const saveProxies=$('#weight-save-proxies')?!!$('#weight-save-proxies').checked:true;
  const btn=$('#weight-start-download');
  btn.disabled=true;btn.textContent='启动中…';
  $('#weight-resolve-error').textContent='';
  try{
   const job=await api('/api/weights/downloads',{
    query:resolvedPlan.repo_id,
    source:resolvedPlan.source,
    revision:resolvedPlan.revision,
    endpoint:resolvedPlan.endpoint,
    target_dir:targetDir,
    threads,
    token,
    allow_duplicate:allowDuplicate,
    proxy_ids:selectedEnabledProxyIds(),
    extra_proxies:extraProxies||undefined,
    save_proxies:saveProxies,
   });
   if($('#weight-dl-token'))$('#weight-dl-token').value='';
   if(extraProxies&&saveProxies&&$('#weight-extra-proxy'))$('#weight-extra-proxy').value='';
   resolvedPlan=null;renderResolvedPlan();
   notice('已启动多线程下载：'+job.repo_id+' → '+job.target_dir);
   await loadWeightDownloads();
  }catch(err){
   $('#weight-resolve-error').textContent=err.message;
   btn.disabled=false;btn.textContent='开始多线程下载';
  }
 }
});

$('#reload-weight-downloads')?.addEventListener?.('click',()=>loadWeightDownloads());
$('#weight-proxy-list')?.addEventListener?.('click',handleProxyPoolClick);
$('#weight-proxy-list')?.addEventListener?.('change',handleProxyPoolChange);
$('#weight-add-proxy')?.addEventListener?.('click',()=>saveManualProxies('#weight-extra-proxy','#weight-extra-proxy-label'));
$('#weight-test-proxies')?.addEventListener?.('click',()=>testAllProxies('#weight-test-proxies','#weight-extra-proxy'));

$('#weight-downloads')?.addEventListener?.('click',async e=>{
 const b=e.target.closest('[data-dl-action]');
 if(!b)return;
 const id=b.dataset.dlId, act=b.dataset.dlAction;
 if(act==='cancel'||act==='cancel-clean'){
  const msg=act==='cancel-clean'?'确认取消此下载并清理本地未完成的断点缓存？':'确认取消此下载任务？（已完成的正式文件不会被删除）';
  if(typeof confirmUI==='function'&&!await confirmUI(msg))return;
 }
 try{
  if(act==='cancel-clean')await api('/api/weights/downloads/'+id+'/cancel',{cleanup:true});
  else if(act==='resume')await api('/api/weights/downloads/'+id+'/resume',{
   token:($('#weight-dl-token')?.value||'').trim(),
   proxy_ids:selectedEnabledProxyIds(),
   extra_proxies:($('#weight-extra-proxy')?.value||'').trim()||undefined,
   save_proxies:$('#weight-save-proxies')?!!$('#weight-save-proxies').checked:true,
  });
  else await api('/api/weights/downloads/'+id+'/'+act,{});
  if(act==='verify')notice('校验已完成，结果已更新');
  await loadWeightDownloads();
 }catch(err){notice(err.message,true)}
});
