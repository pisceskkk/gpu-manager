'use strict';
function mcpBaseURL(){const url=new URL(location.href);url.protocol='https:';url.port='8792';return url.origin}
const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
let state=null, inventory=null, selectedDay=0, view=new URLSearchParams(location.search).get('view')||'overview';
let viewInitialized=false;
const titles={utilization:'历史利用率',tasks:'自动任务',overview:'资源总览',schedule:'排期',storage:'磁盘与权重',docker:'镜像与容器',account:'账号与 Agent',admin:'用户管理',logs:'系统日志'};
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const dt=t=>t?new Date(t*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}):'—';
const bytes=n=>{if(n==null)return'—';const u=['B','KiB','MiB','GiB','TiB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(i?1:0)+' '+u[i]};
async function api(path,body){const r=await fetch(path,{method:body===undefined?'GET':'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});const data=await r.json();if(!r.ok){if(r.status===401)showLogin();throw Error(data.error||r.status)}return data}
function notice(message,error=false){$('#notice').textContent=message;$('#notice').classList.remove('hidden');$('#notice').classList.toggle('error',error)}
function showLogin(){$('#task-scope').value='mine';$('#login').classList.remove('hidden');$('#shell').classList.add('hidden');state=null}
function table(headers,rows){return rows.length?'<table><thead><tr>'+headers.map(x=>'<th>'+esc(x)+'</th>').join('')+'</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(x=>'<td>'+x+'</td>').join('')+'</tr>').join('')+'</tbody></table>':'<div class="empty">暂无数据</div>'}
function setView(v){view=v;$$('.view').forEach(x=>x.classList.toggle('hidden',x.id!==v));$$('nav button').forEach(x=>{x.classList.toggle('active',x.dataset.view===v);if(x.dataset.view===v)x.setAttribute('aria-current','page');else x.removeAttribute('aria-current')});$('#title').textContent=titles[v];if(v==='utilization')loadHistory();if(v==='tasks')loadTasks();if(v==='storage'||v==='docker')loadInventory();if(v==='storage'&&typeof loadWeightDownloads==='function')loadWeightDownloads();if(v==='docker'&&typeof loadDockerPulls==='function')loadDockerPulls();if(v==='account')loadKeys();if(v==='admin')loadUsers();if(v==='logs')loadLogs()}
$('#nav').onclick=e=>{const b=e.target.closest('[data-view]');if(b)setView(b.dataset.view)};
$('#login-form').onsubmit=async e=>{e.preventDefault();try{await api('/api/login',Object.fromEntries(new FormData(e.target)));await refresh()}catch(e){$('#login-error').textContent=e.message}};
$('#register').onclick=async()=>{
 const registration=Object.fromEntries(new FormData($('#login-form')));
 try{
  await api('/api/register',registration);
  $('#login-error').textContent='注册成功，请登录。';
  window.alert(`注册成功！您提供的 SSH 公钥已加入用户「${registration.id}」的配置目录：/home/${registration.id}/.ssh/authorized_keys。\n\n请使用「${registration.id}」用户进行 SSH 登录，不要使用 root 用户。`);
 }catch(e){$('#login-error').textContent=e.message}
};
$('#logout').onclick=async()=>{await api('/api/logout',{});showLogin()};
async function refresh(){try{state=await api('/api/state');if($('#notice').dataset.connectionError){$('#notice').classList.add('hidden');delete $('#notice').dataset.connectionError;}$('#login').classList.add('hidden');$('#shell').classList.remove('hidden');$('#identity').textContent=state.user.id+' · '+({user:'用户',admin:'管理员',initial_admin:'初始管理员'}[state.user.role]);$$('.admin-only').forEach(e=>e.classList.toggle('hidden',state.user.role==='user'));$('#mode').textContent=state.enforce?'运行中':'观察模式';$('#freshness').textContent='采样 '+dt(state.sample.at);$('#workdir').textContent='/home/'+state.user.id+'/';renderOverview();renderSchedule();if(!viewInitialized){setView(titles[view]?view:'overview');viewInitialized=true}}catch(e){if(state){notice(e.message,true);$('#notice').dataset.connectionError='1'}}}
function renderOverview(){const g=state.sample.cards.map(card=>{const processes=state.sample.processes.filter(p=>p.gpu===card.index);const internalOnly=processes.some(p=>p.internal)&&!processes.some(p=>!p.internal);return {...card,internalOnly,raw_util:card.util,raw_used_mb:card.used_mb,util:internalOnly?0:card.util,used_mb:internalOnly?0:card.used_mb}});const avg=g.length?g.reduce((s,x)=>s+x.util,0)/g.length:0;const mem=g.reduce((s,x)=>s+x.used_mb,0), total=g.reduce((s,x)=>s+x.total_mb,0);const active=state.leases.filter(r=>r.status==='active');const values=[['GPU 设备',g.length,'NVIDIA H20'],['业务计算利用率',avg.toFixed(1)+'%','设备平均值'],['业务显存',(total?100*mem/total:0).toFixed(1)+'%',(mem/1024).toFixed(1)+' / '+(total/1024).toFixed(0)+' GiB'],['当前排期',active.length,'人工 '+active.filter(x=>x.kind==='human').length+' · Agent '+active.filter(x=>x.kind==='agent').length]];$('#metrics').innerHTML=values.map(([k,v,s])=>`<div class="metric"><span class="muted">${esc(k)}</span><strong>${esc(v)}</strong><small>${esc(s)}</small></div>`).join('');$('#gpu-grid').innerHTML=g.map(x=>{const r=active.filter(r=>r.cards.includes(x.index));return`<div class="gpu" title="${esc(x.internalOnly?`自动占位实际占用：计算 ${x.raw_util}% · HBM ${(100*x.raw_used_mb/x.total_mb).toFixed(1)}%`:`设备占用：计算 ${x.raw_util}%`)}" style="background:rgb(255,${255-Math.round(x.util*.65)},${255-Math.round(x.util*.65)})"><div class="gpu-top"><b>GPU ${x.index}</b><span>${x.temperature}°C</span></div><div class="value">${x.util}%</div><small>计算核心 · ${x.power.toFixed(0)} W</small><div class="bar"><i style="width:${100*x.used_mb/x.total_mb}%"></i></div><small>HBM ${(100*x.used_mb/x.total_mb).toFixed(1)}% · ${(x.used_mb/1024).toFixed(1)} GiB</small><small>${r.length?r.map(r=>esc(r.owner)).join(' / '):state.sample.processes.some(p=>p.gpu===x.index&&p.internal)?'自动占位':'空闲'}</small></div>`}).join('');$('#gpu-error').textContent=state.sample.error||'';$('#processes').innerHTML=table(['PID','GPU','进程','工作目录'],state.sample.processes.map(p=>[esc(p.pid),esc(p.gpu),esc(p.name)+(p.internal?' · 自动占位':p.owner?' · '+esc(p.owner):''),'<code>'+esc(p.cwd)+'</code>']));}
function dayStart(){return Math.floor((state.server_time+28800)/86400)*86400-28800}
const statusLabel={queued:'排队中',scheduled:'已安排',active:'活动中',cancelled:'已取消',expired:'已到期',completed:'已完成',preempted:'已让出'};
let leasePage=0;
function leaseReadonly(r){return r.readonly||['cancelled','completed','expired','preempted'].includes(r.status)||(r.revoke_at!=null&&state.server_time>=r.revoke_at)||(r.end!=null&&state.server_time>=(r.hard_end||r.end))}
function renderSchedule(){const leases=state.leases.filter(r=>['scheduled','active','queued'].includes(r.status));const rows=[...state.leases].filter(r=>$('#lease-filter').value==='all'||($('#lease-filter').value==='mine'?r.owner===state.user.id:$('#lease-filter').value==='history'?leaseReadonly(r):!leaseReadonly(r))).sort((a,b)=>b.created-a.created||b.id.localeCompare(a.id));const pages=Math.max(1,Math.ceil(rows.length/20));leasePage=Math.min(leasePage,pages-1);$('#lease-page').textContent=`第 ${leasePage+1} / ${pages} 页 · 共 ${rows.length} 条`;$('#lease-prev').disabled=leasePage===0;$('#lease-next').disabled=leasePage>=pages-1;$('#leases').innerHTML=table(['申请人','类型 / 模式','GPU','开始 → 结束','状态','目的','操作'],rows.slice(leasePage*20,(leasePage+1)*20).map(r=>{const mine=r.owner===state.user.id||state.user.role!=='user';let acts=leaseReadonly(r)?'只读记录':'';if(mine&&!leaseReadonly(r)&&!r.external){const choices=[['cancel','取消']];if(r.kind==='human')choices.push([r.exclusive?'share':'exclusive',r.exclusive?'开放共享':'要求独占'],['block','结束后阻塞'],['evict','停止借用者']);else choices.push(['complete','释放']);acts='<div class="actions">'+choices.map(([a,t])=>`<button data-rid="${r.id}" data-action="${a}">${t}</button>`).join('')+'</div>'}return[esc(r.owner),`<span class="badge ${r.kind}">${r.kind==='human'?'人工':'Agent'} · ${r.exclusive?'独占':'共享'}${r.relaxed?' / 自动开放':''}</span>`,esc(r.cards.join(', ')),esc(dt(r.start)+' → '+dt(r.end)),esc(statusLabel[r.status]),esc(r.purpose),acts]}))}
$('#days').onclick=e=>{if(e.target.dataset.day!==undefined){selectedDay=+e.target.dataset.day;renderSchedule()}};
$('#leases').onclick=async e=>{const b=e.target.closest('[data-action]');if(!b)return;if(['cancel','evict'].includes(b.dataset.action)&&!await confirmUI('确认执行此排期操作？'))return;try{await api('/api/reservations/'+b.dataset.rid+'/'+b.dataset.action,{});await refresh()}catch(e){notice(e.message,true)}};
function localInput(t){const d=new Date(t);return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16)}
function diskTable(rows){return table(['路径','占用'],rows.map(x=>['<code>'+esc(x.path)+'</code>',bytes(x.bytes)]))}
async function loadInventory(){try{inventory=await api('/api/inventory');const wdisk=inventory.weights_disk||inventory.disk;const diskHint=wdisk&&wdisk.total?` · 权重目录 ${inventory.weights_dir||'/data/weights'} 可用 ${bytes(wdisk.free)} / ${bytes(wdisk.total)}`:'';$('#inventory-time').textContent=(inventory.at?'更新于 '+dt(inventory.at):'正在统计磁盘…')+diskHint;renderWeights();$('#root-disk').innerHTML=diskTable(inventory.root||[]);$('#home-disk').innerHTML=diskTable(inventory.home||[]);$('#inventory-errors').textContent=Object.entries(inventory.errors||{}).map(([k,v])=>k+': '+v).join('; ');$('#images').innerHTML=table(['名称','Tag','创建日期','大小'],(inventory.images||[]).map(x=>[esc(x.Repository),esc(x.Tag),esc(x.CreatedAt),esc(x.Size)]));$('#containers').innerHTML=table(['名称','镜像','状态'],(inventory.containers||[]).map(x=>[x.Names,x.Image,x.Status].map(v=>`<span class="${x.State==='running'?'':'stopped'}">${esc(v)}</span>`)))}catch(e){notice(e.message,true)}}
let weightSort={key:'name',direction:1}, missingWeightsOpen=false;
function isSuspectedMissingWeight(x){return x?.suspected_missing===true||x?.config_status==='missing'||x?.name==='权重疑似缺失'}
function normWeightKey(s){return String(s||'').replace(/___/g,'.').toLocaleLowerCase().replace(/[^a-z0-9\u4e00-\u9fff]+/g,'')}
function fuzzySubseqScore(needle,hay){
 if(!needle||!hay||needle.length>hay.length)return 0;
 let ni=0,gaps=0,prev=-1;
 for(let hi=0;hi<hay.length&&ni<needle.length;hi++){
  if(hay[hi]===needle[ni]){if(prev>=0)gaps+=hi-prev-1;prev=hi;ni++}
 }
 if(ni<needle.length)return 0;
 return Math.max(1,40-Math.min(35,gaps));
}
function editDist1Match(needle,hay){
 const m=needle.length;
 if(m<4||!hay)return false;
 for(const win of [m,m-1,m+1]){
  if(win<=0||win>hay.length)continue;
  for(let i=0;i<=hay.length-win;i++){
   const sub=hay.slice(i,i+win);
   let a=0,b=0,diff=0;
   while(a<m&&b<win){
    if(needle[a]===sub[b]){a++;b++}
    else{diff++;if(diff>1)break;if(m>win)a++;else if(win>m)b++;else{a++;b++}}
   }
   if(diff+(m-a)+(win-b)<=1)return true;
  }
 }
 return false;
}
function scoreSingleToken(tok,fields,normFields,joinedLower,row){
 if(!tok)return 1;
 const links=row.hub_links||[];
 if(tok==='hf'||tok==='huggingface'){
  if(links.some(l=>l.source==='huggingface'))return 100;
  return joinedLower.includes(tok)?60:0;
 }
 if(tok==='ms'||tok==='modelscope'){
  if(links.some(l=>l.source==='modelscope'))return 100;
  return joinedLower.includes(tok)?60:0;
 }
 if(tok.includes('/')){
  const parts=tok.split('/').filter(Boolean);
  if(parts.length>=2){
   const org=parts[0], model=parts.slice(1).join('/');
   const repoLower=String(row.repo_id||'').toLocaleLowerCase();
   const normFull=normWeightKey(tok);
   if(repoLower&&repoLower===tok)return 200;
   if(repoLower&&repoLower.includes(tok))return 160;
   if(repoLower&&normWeightKey(repoLower)===normFull)return 150;
   const modelScore=scoreSingleToken(model,fields,normFields,joinedLower,row);
   if(!modelScore)return 0;
   if(repoLower){
    const repoOrg=repoLower.split('/')[0];
    if(repoOrg===org||repoOrg.includes(org)||normWeightKey(repoOrg).includes(normWeightKey(org)))return modelScore+80;
    return 0;
   }
   const orgHit=joinedLower.includes(org)||normFields.some(f=>f.includes(normWeightKey(org)));
   return orgHit?modelScore+40:Math.max(10,modelScore-15);
  }
 }
 let best=0;
 for(const f of fields){
  if(!f)continue;
  if(f===tok)best=Math.max(best,130);
  else if(f.startsWith(tok))best=Math.max(best,110);
  else if(f.includes(tok))best=Math.max(best,85);
 }
 if(best)return best;
 const normTok=normWeightKey(tok);
 if(!normTok)return 0;
 for(const nf of normFields){
  if(!nf)continue;
  if(nf===normTok)best=Math.max(best,105);
  else if(nf.startsWith(normTok))best=Math.max(best,90);
  else if(nf.includes(normTok))best=Math.max(best,70);
  else if(normTok.length>=3){
   const sub=fuzzySubseqScore(normTok,nf);
   if(sub)best=Math.max(best,sub);
   else if(normTok.length>=4&&editDist1Match(normTok,nf))best=Math.max(best,22);
  }
 }
 return best;
}
function matchWeightScore(row,rawQuery){
 const q=String(rawQuery||'').trim().toLocaleLowerCase();
 if(!q)return 1;
 const leaf=String(row.path||'').split('/').pop()||'';
 const links=row.hub_links||[];
 const fields=[row.name||'',leaf,row.repo_id||'',row.path||'',row.model_type||'',...(row.architectures||[]),...links.flatMap(l=>[l.repo_id||'',l.source||'',l.label||''])].map(s=>String(s).toLocaleLowerCase()).filter(Boolean);
 const joinedLower=fields.join(' ');
 const normFields=[...new Set(fields.map(normWeightKey).filter(Boolean))];
 const tokens=q.split(/\s+/).filter(Boolean);
 let total=0;
 for(const tok of tokens){
  const sc=scoreSingleToken(tok,fields,normFields,joinedLower,row);
  if(!sc)return 0;
  total+=sc;
 }
 return total;
}
function renderHubLinks(links){
 if(!links||!links.length)return'';
 return ' '+links.map(l=>{
  const cls=l.source==='modelscope'?'ms':'hf';
  const title=(l.source==='modelscope'?'ModelScope':'HuggingFace')+(l.repo_id?': '+l.repo_id:'');
  if(l.url)return `<a class="hub-link ${cls}" href="${esc(l.url)}" target="_blank" rel="noopener noreferrer" title="${esc(title)}">${esc(l.label||cls.toUpperCase())} ↗</a>`;
  return `<span class="hub-link static ${cls}" title="${esc(title)}">${esc(l.label||cls.toUpperCase())}</span>`;
 }).join(' ');
}
function sortWeightRows(list,hasQuery){
 return list.sort((a,b)=>{
  if(hasQuery&&(b._score||0)!==(a._score||0))return (b._score||0)-(a._score||0);
  const key=weightSort.key;
  const order=key==='bytes'?(a.bytes||0)-(b.bytes||0):String(a[key]||'').localeCompare(String(b[key]||''),'zh-CN',{numeric:true,sensitivity:'base'});
  return weightSort.direction*(order||String(a.path||'').localeCompare(String(b.path||'')));
 });
}
function renderWeights(){
 const q=$('#weight-search').value.trim();
 const hasQuery=!!q;
 const matched=[];
 for(const x of (inventory?.weights||[])){
  const score=matchWeightScore(x,q);
  if(score>0)matched.push({...x,_score:score});
 }
 const normal=sortWeightRows(matched.filter(x=>!isSuspectedMissingWeight(x)),hasQuery);
 const missing=sortWeightRows(matched.filter(x=>isSuspectedMissingWeight(x)),hasQuery);
 const heads=[['name','权重名称'],['path','路径'],['bytes','占用']].map(([key,label])=>`<th aria-sort="${weightSort.key===key?(weightSort.direction===1?'ascending':'descending'):'none'}"><button class="sort-heading" data-weight-sort="${key}" aria-label="按${label}排序">${label}<span aria-hidden="true"><i class="${weightSort.key===key&&weightSort.direction===1?'selected':''}">▴</i><i class="${weightSort.key===key&&weightSort.direction===-1?'selected':''}">▾</i></span></button></th>`).join('');
 const emptyMsg=missing.length?`暂无可用权重（下方已自动折叠 ${missing.length} 个疑似缺失路径）`:'暂无匹配权重';
 let html='<table><thead><tr>'+heads+'</tr></thead><tbody>'+normal.map(x=>{
  const displayName=x.name||x.path.split('/').pop();
  const repoSub=(x.repo_id&&x.repo_id.toLocaleLowerCase()!==String(displayName).toLocaleLowerCase())?`<small class="muted repo-sub"> · ${esc(x.repo_id)}</small>`:'';
  const dlTag=x.weight_files_status==='downloading'?' <span class="badge">下载中</span>':'';
  const dupTag=x.duplicates?.length?` <span class="badge warn" title="${esc('疑似重复：'+x.duplicates.map(d=>d.path+'（'+d.reason+'）').join('；'))}">疑似重复</span>`:'';
  return `<tr><td><span class="weight-name">${esc(displayName)}</span>${renderHubLinks(x.hub_links)}${repoSub}${dlTag}${dupTag}${x.config_status==='unreadable'?'<small class="error"> · 配置不可读</small>':''}</td><td><code>${esc(x.path)}</code></td><td>${bytes(x.bytes)}</td></tr>`;
 }).join('')+(normal.length?'':`<tr><td colspan="3" class="empty">${esc(emptyMsg)}</td></tr>`)+'</tbody></table>';
 if(missing.length){
  const missingBytes=missing.reduce((sum,x)=>sum+(x.bytes||0),0);
  html+=`<details id="missing-weights" class="disclosure missing-weights"${missingWeightsOpen?' open':''}><summary>疑似缺失的权重路径（${missing.length} 个，已自动折叠 · 共 ${esc(bytes(missingBytes))}）</summary><table><thead><tr><th>目录 / 状态</th><th>路径</th><th>占用</th></tr></thead><tbody>`+missing.map(x=>{
   const reason=x.missing_reason||'权重疑似缺失';
   const label=x.path.split('/').pop()||x.path;
   return `<tr class="missing-row"><td>${esc(label)}${renderHubLinks(x.hub_links)}<small class="muted"> · ${esc(reason)}</small></td><td><code>${esc(x.path)}</code></td><td>${bytes(x.bytes)}</td></tr>`;
  }).join('')+'</tbody></table></details>';
 }
 $('#weights').innerHTML=html;
 const details=$('#missing-weights');
 if(details&&details.addEventListener)details.addEventListener('toggle',()=>{missingWeightsOpen=!!details.open});
}
$('#weight-search').oninput=renderWeights;
$('#weights').onclick=e=>{const b=e.target.closest('[data-weight-sort]');if(!b)return;const key=b.dataset.weightSort;weightSort={key,direction:weightSort.key===key?-weightSort.direction:1};renderWeights();$('#weights [data-weight-sort="'+key+'"]')?.focus?.()};
async function loadKeys(){loadSSHKeys();try{const keys=await api('/api/keys');$('#keys').innerHTML=table(['名称','创建时间','操作'],keys.map(x=>[esc(x.label),dt(x.created),`<button data-key="${x.hash}" data-key-label="${esc(x.label)}">撤销</button>`]));$('#mcp-config').textContent=JSON.stringify({mcpServers:{'gpu-manager':{command:'python',args:['-m','gpumanager','mcp'],env:{GPU_MANAGER_URL:mcpBaseURL(),GPU_MANAGER_API_KEY:'替换为你的 API key',GPU_MANAGER_CA:'/path/to/server-cert.pem'}}}},null,2)}catch(e){notice(e.message,true)}}
$('#create-key').onclick=async()=>{try{const r=await api('/api/keys',{label:$('#key-label').value});$('#new-key').textContent=r.key+'\n'+r.note;$('#new-key').classList.remove('hidden');loadKeys()}catch(e){notice(e.message,true)}};$('#keys').onclick=async e=>{const b=e.target.closest('[data-key]');if(!b)return;const hash=b.dataset.key;if(!await confirmUI('撤销 API key「'+(b.dataset.keyLabel||'未命名')+'」？使用此密钥的 Agent 将无法继续连接。'))return;try{await api('/api/keys/revoke',{hash});clearSetup();await loadKeys();notice('API key 已撤销')}catch(e){notice(e.message,true)}};
$('#password-form').onsubmit=async e=>{e.preventDefault();try{await api('/api/password',Object.fromEntries(new FormData(e.target)));showLogin()}catch(e){notice(e.message,true)}};
async function loadUsers(){try{const users=await api('/api/admin/users');$('#users').innerHTML=table(['工号','身份','状态','操作'],users.map(u=>[esc(u.id),esc({user:'用户',admin:'管理员',initial_admin:'初始管理员'}[u.role]||u.role),u.disabled?'已停用':'正常',`<div class="actions"><button data-user="${u.id}" data-op="password">修改密码</button>${u.role==='initial_admin'?'':`<button data-user="${u.id}" data-op="disabled" data-value="${u.disabled?0:1}">${u.disabled?'启用':'停用'}</button><button data-user="${u.id}" data-op="role" data-value="${u.role==='admin'?'user':'admin'}">${u.role==='admin'?'设为用户':'设为管理员'}</button>`}</div>`]))}catch(e){notice(e.message,true)}}
$('#users').onclick=async e=>{const b=e.target.closest('[data-user]');if(!b)return;const body={id:b.dataset.user};if(b.dataset.op==='password'){const p=await passwordUI(body.id);if(p===null)return;body.password=p}else{if(!await confirmUI('确认修改 '+body.id+'？'))return;body[b.dataset.op]=b.dataset.op==='disabled'?b.dataset.value==='1':b.dataset.value}try{await api('/api/admin/user',body);loadUsers()}catch(e){notice(e.message,true)}};
async function loadLogs(){try{const rows=await api('/api/admin/logs');$('#log-table').innerHTML=table(['时间','操作者','事件','详情'],rows.map(r=>[dt(r.at),esc(r.actor),esc(r.event),esc(r.data)]))}catch(e){notice(e.message,true)}}$('#reload-logs').onclick=loadLogs;
$('#refresh').onclick=()=>{refresh();if(view==='utilization')loadHistory();if(view==='storage'||view==='docker')loadInventory();if(view==='storage'&&typeof loadWeightDownloads==='function')loadWeightDownloads();if(view==='docker'&&typeof loadDockerPulls==='function')loadDockerPulls()};
refresh();setInterval(()=>{if(state)refresh()},5000);
async function loadSSHKeys(){try{const keys=await api('/api/ssh-keys');$('#ssh-keys').innerHTML=table(['名称','指纹','创建时间','操作'],keys.map(k=>[esc(k.label),'<code>'+esc(k.fingerprint)+'</code>',dt(k.created),`<button data-fingerprint="${esc(k.fingerprint)}">撤销</button>`]))}catch(e){notice(e.message,true)}}
$('#ssh-key-form').onsubmit=async e=>{e.preventDefault();try{await api('/api/ssh-keys',Object.fromEntries(new FormData(e.target)));e.target.reset();loadSSHKeys()}catch(e){notice(e.message,true)}};
$('#ssh-keys').onclick=async e=>{if(e.target.dataset.fingerprint){try{await api('/api/ssh-keys/revoke',{fingerprint:e.target.dataset.fingerprint});loadSSHKeys()}catch(e){notice(e.message,true)}}};





let taskRequest=0;
function taskScope(){return state?.user.role==='user'?'mine':$('#task-scope').value}
async function loadTasks(){const seq=++taskRequest,owner=state?.user.id,scope=taskScope();$('#task-output').textContent='';$('#task-output').classList.add('hidden');$('#task-table').innerHTML='';try{const jobs=await api('/api/tasks?scope='+scope);if(seq!==taskRequest||state?.user.id!==owner||scope!==taskScope())return;$('#task-table').innerHTML=table(['任务','工号','状态','工作目录','开始 / 结束','输出'],jobs.slice().reverse().map(j=>[esc(j.id.slice(0,12)),esc(j.owner),esc(j.status),'<code>'+esc(j.cwd)+'</code>',esc(dt(j.started)+' / '+dt(j.ended)),`<button data-task-log="${j.id}">查看日志</button>`]))}catch(e){notice(e.message,true)}}
$('#task-scope').onchange=loadTasks;$('#reload-tasks').onclick=loadTasks;$('#task-table').onclick=async e=>{const b=e.target.closest('[data-task-log]');if(!b)return;const owner=state?.user.id,scope=taskScope(),seq=taskRequest;try{const r=await api('/api/tasks/'+b.dataset.taskLog+'/logs?scope='+scope);if(seq!==taskRequest||state?.user.id!==owner||scope!==taskScope())return;$('#task-output').textContent=r.logs||'暂无输出';$('#task-output').classList.remove('hidden')}catch(e){notice(e.message,true)}};

$('#lease-prev').onclick=()=>{leasePage=Math.max(0,leasePage-1);renderSchedule()};
$('#lease-next').onclick=()=>{leasePage++;renderSchedule()};
$('#lease-filter').onchange=()=>{leasePage=0;renderSchedule()};
