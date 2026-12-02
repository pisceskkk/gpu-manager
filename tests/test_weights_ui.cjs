const fs=require('fs'),vm=require('vm'),assert=require('assert');

const elements=new Map();
function makeEl(id){
 if(!elements.has(id)){
  const listeners={};
  elements.set(id,{
   id,
   value:id==='#lease-filter'?'all':(id==='#weight-dl-source'?'auto':(id==='#weight-dl-threads'?'8':'')),
   innerHTML:'',
   textContent:'',
   open:false,
   disabled:false,
   checked:false,
   dataset:{},
   classList:{
    set:new Set(),
    add(c){this.set.add(c)},
    remove(c){this.set.delete(c)},
    toggle(c,f){if(f===undefined){if(this.set.has(c))this.set.delete(c);else this.set.add(c)}else if(f)this.set.add(c);else this.set.delete(c)},
    contains(c){return this.set.has(c)}
   },
   addEventListener(type,fn){(listeners[type]??=[]).push(fn)},
   dispatch(type,ev={}){for(const fn of (listeners[type]||[]))fn(ev)},
   focus(){},
   scrollIntoView(){},
  });
 }
 return elements.get(id);
}

const context=vm.createContext({
 console,
 URL,
 URLSearchParams,
 setTimeout,
 clearTimeout,
 setInterval(){},
 location:{search:'',href:'https://localhost:8792/'},
 document:{
  querySelector:makeEl,
  querySelectorAll:()=>[],
  addEventListener(){},
 },
 window:{addEventListener(){}},
 fetch:()=>new Promise(()=>{}),
});

for(const file of ['app.js','weights.js','docker.js'])vm.runInContext(fs.readFileSync('static/'+file,'utf8'),context);

// 1. Test auto-collapsing suspected missing paths (missing config + missing shards) and HF/MS hub links
vm.runInContext(`
inventory={
 at:1800000000,
 weights_dir:'/data/weights',
 weights_disk:{total:1000*1024**3,used:200*1024**3,free:800*1024**3},
 weights:[
  {
   path:'/data/weights/Qwen3_6-35B-A3B',name:'Qwen3_6-35B-A3B',bytes:70*1024**3,
   config_status:'ok',suspected_missing:false,repo_id:'Qwen/Qwen3.6-35B-A3B',
   model_type:'qwen3_5_moe',architectures:['Qwen3_5MoeForConditionalGeneration'],
   hub_links:[
    {source:'modelscope',label:'MS',repo_id:'Qwen/Qwen3.6-35B-A3B',url:'https://www.modelscope.cn/models/Qwen/Qwen3.6-35B-A3B'},
    {source:'huggingface',label:'HF',repo_id:'Qwen/Qwen3.6-35B-A3B',url:'https://huggingface.co/Qwen/Qwen3.6-35B-A3B'}
   ],
   duplicates:[]
  },
  {
   path:'/data/weights/DeepSeek-V4-Flash',name:'DeepSeek-V4-Flash',bytes:400*1024**3,
   config_status:'ok',suspected_missing:false,repo_id:'deepseek-ai/DeepSeek-V4-Flash',
   model_type:'deepseek_v4',architectures:['DeepseekV4ForCausalLM'],
   hub_links:[{source:'huggingface',label:'HF',repo_id:'deepseek-ai/DeepSeek-V4-Flash',url:'https://huggingface.co/deepseek-ai/DeepSeek-V4-Flash'}],
   duplicates:[]
  },
  {path:'/data/weights/.lock',name:'权重疑似缺失',bytes:4096,config_status:'missing',suspected_missing:true,missing_reason:'缺少 config.json',hub_links:[]},
  {path:'/data/weights/hollow-model',name:'hollow-model',bytes:2*1024**2,config_status:'ok',suspected_missing:true,missing_reason:'缺少 26/26 个权重分片',hub_links:[{source:'modelscope',label:'MS',repo_id:'',url:''}]},
 ]
};
renderWeights();
`,context);

const html=makeEl('#weights').innerHTML;
assert(html.includes('Qwen3_6-35B-A3B'), 'valid weight should be in main table');
assert(html.includes('href="https://www.modelscope.cn/models/Qwen/Qwen3.6-35B-A3B"'), 'renders clickable MS hub jump link');
assert(html.includes('href="https://huggingface.co/Qwen/Qwen3.6-35B-A3B"'), 'renders clickable HF hub jump link');
assert(html.includes('<details id="missing-weights" class="disclosure missing-weights">'), 'suspected missing paths must be collapsed by default');
assert(html.includes('疑似缺失的权重路径（2 个，已自动折叠'), 'collapsed summary shows both missing config and missing shards');
assert(html.includes('缺少 26/26 个权重分片'), 'collapsed row displays specific missing-shards reason');

// 2. Test org/model search, fuzzy/separator-insensitive search, typo tolerance, and hub tag filtering
makeEl('#weight-search').value='Qwen/Qwen3.6-35B-A3B';
makeEl('#weight-search').oninput();
let qHtml=makeEl('#weights').innerHTML;
assert(qHtml.includes('Qwen3_6-35B-A3B')&&!qHtml.includes('DeepSeek-V4-Flash'), 'org/model search matches normalized local directory & repo_id');

makeEl('#weight-search').value='deepsek flash';
makeEl('#weight-search').oninput();
qHtml=makeEl('#weights').innerHTML;
assert(qHtml.includes('DeepSeek-V4-Flash')&&!qHtml.includes('Qwen3_6-35B-A3B'), 'fuzzy multi-token typo search matches DeepSeek-V4-Flash');

makeEl('#weight-search').value='q36a3b';
makeEl('#weight-search').oninput();
qHtml=makeEl('#weights').innerHTML;
assert(qHtml.includes('Qwen3_6-35B-A3B'), 'fuzzy subsequence search matches Qwen3_6-35B-A3B');

makeEl('#weight-search').value='ms';
makeEl('#weight-search').oninput();
qHtml=makeEl('#weights').innerHTML;
assert(qHtml.includes('Qwen3_6-35B-A3B')&&!qHtml.includes('DeepSeek-V4-Flash'), 'hub source filter ms matches MS-linked models');

// Searching for a missing folder shows informative empty main table + collapsed missing section
makeEl('#weight-search').value='hollow-model';
makeEl('#weight-search').oninput();
assert(makeEl('#weights').innerHTML.includes('暂无可用权重（下方已自动折叠 1 个疑似缺失路径）'));

// Preserves expanded state across re-render once user explicitly opens it
makeEl('#weight-search').value='';
makeEl('#missing-weights').open=true;
makeEl('#missing-weights').dispatch('toggle');
vm.runInContext('renderWeights()',context);
assert(makeEl('#weights').innerHTML.includes('<details id="missing-weights" class="disclosure missing-weights" open>'));

// 3. Test resolved download plan UI: /data/weights/ only + duplicate detection blocking + resume switch
vm.runInContext(`
resolvedPlan={
 mode:'resolved',
 source:'modelscope',
 endpoint:'https://www.modelscope.cn',
 repo_id:'Qwen/Qwen3.6-35B-A3B',
 revision:'master',
 model_name:'Qwen3.6-35B-A3B',
 gated:false,
 supports_range:true,
 download_method:'HTTP Range 多线程分片直连 · 自动断点续传（经代理）',
 file_count:26,
 lfs_count:26,
 sha256_count:26,
 git_oid_count:0,
 total_bytes:70*1024**3,
 target_dir:'/data/weights/Qwen3.6-35B-A3B',
 locations:[{path:'/data/weights',label:'共享权重目录',free:500*1024**3,total:1000*1024**3}],
 duplicates:[
  {path:'/data/weights/Qwen3_6-35B-A3B',match_level:'exact',is_complete:true,is_same_target:false,can_resume_here:false,total_bytes:70*1024**3,reasons:['模型权重文件与大小一致（26/26 个文件）','config.json 内容完全一致']},
  {path:'/data/weights/Qwen3.6-35B-A3B-partial',match_level:'exact',is_complete:false,is_same_target:false,can_resume_here:true,total_bytes:0,reasons:['目录名归一化匹配']}
 ],
 has_blocking_duplicate:true,
 disk:{
  anchor:'/data/weights',total:1000*1024**3,used:500*1024**3,free:500*1024**3,
  effective_free:500*1024**3,active_reserved:0,existing_files:0,existing_valid_bytes:0,
  partial_bytes:0,remaining_download_bytes:70*1024**3,projected_free:430*1024**3,
  status:'ok',can_download:true,message:'磁盘空间充足，可安全下载'
 },
 files:[{path:'model-00001-of-00026.safetensors',size:2*1024**3,sha256:'a'.repeat(64),local_status:'missing'}]
};
renderResolvedPlan();
`,context);

const planHtml=makeEl('#weight-resolve-result').innerHTML;
assert(planHtml.includes('检测到本地已有完整重复权重（已默认拦截重复下载）'), 'shows blocking duplicate warning');
assert(planHtml.includes('模型权重文件与大小一致'), 'shows duplicate match reason');
assert(planHtml.includes('data-use-existing-dir="/data/weights/Qwen3.6-35B-A3B-partial"'), 'shows switch-to-resume button for incomplete duplicate');
assert(planHtml.includes('id="weight-start-download" class="primary" disabled>检测到重复权重'), 'blocks start button until duplicate override checked');
assert(!planHtml.includes('个人目录'), 'never offers personal home directory for weights');

// Insufficient disk also disables start button
vm.runInContext(`
resolvedPlan.has_blocking_duplicate=false;
resolvedPlan.duplicates=[];
resolvedPlan.disk.status='insufficient';
resolvedPlan.disk.can_download=false;
resolvedPlan.disk.message='磁盘可用空间不足';
renderResolvedPlan();
`,context);
assert(makeEl('#weight-resolve-result').innerHTML.includes('id="weight-start-download" class="primary" disabled>磁盘空间不足，无法下载'));

// 4. Test live download tasks, simplified env + pool proxy UI, aggregated stats & Docker vLLM UI
vm.runInContext(`
sharedProxiesData={
 mode:'multi_proxy',
 enabled_count:3,
 proxies:[
  {id:'env:0',label:'系统环境代理',redacted_url:'http://proxy-a.example:23',scheme:'http',enabled:true,source:'env',last_ok:true,last_latency_ms:420,can_manage:false},
  {id:'p1',label:'内网代理 (proxy-b)',redacted_url:'http://proxy-b.example:3128',scheme:'http',enabled:true,source:'saved',last_ok:true,last_latency_ms:510,can_manage:true},
  {id:'p2',label:'本机跳板代理 (proxy-c)',redacted_url:'http://***@proxy-c.example:8080',scheme:'http',enabled:true,source:'saved',last_ok:true,last_latency_ms:320,can_manage:true}
 ]
};
renderSharedProxyPools();
weightDownloadsData={
 network:{mode:'multi_proxy',enabled_proxy_count:3,proxies:['http://proxy-a.example:23','http://proxy-b.example:3128','http://***@proxy-c.example:8080']},
 downloads:[
  {
   id:'job1',owner:'alice',source:'modelscope',repo_id:'Qwen/Qwen2.5-7B-Instruct',revision:'master',
   target_dir:'/data/weights/Qwen2.5-7B-Instruct',status:'downloading',threads:16,
   total_files:10,completed_files:4,verified_files:4,skipped_files:1,
   total_bytes:10*1024**3,downloaded_bytes:4*1024**3,progress:40.0,speed_bps:9*1024**2,eta_seconds:600,
   download_method:'HTTP Range 多线程分片直连 · 自动断点续传（3 代理并行出口）',
   proxy_stats:[
    {id:'env:0',label:'系统环境代理',redacted_url:'http://proxy-a.example:23',bytes:2.0*1024**3,speed_bps:4.0*1024**2,in_flight:6,cooling_down:false},
    {id:'p1',label:'内网代理 (proxy-b)',redacted_url:'http://proxy-b.example:3128',bytes:1.0*1024**3,speed_bps:2.0*1024**2,in_flight:5,cooling_down:false},
    {id:'p2',label:'本机跳板代理 (proxy-c)',redacted_url:'http://***@proxy-c.example:8080',bytes:1.0*1024**3,speed_bps:3.0*1024**2,in_flight:5,cooling_down:false}
   ],
   verification:{status:'pending',message:'等待下载完成后自动校验'},error:'',updated:1800000000,can_control:true,
   files:[{path:'config.json',size:1024,downloaded:1024,verified:true,verify_method:'sha256',skipped:true,status:'completed'}]
  }
 ]
};
renderWeightDownloads();
dockerStateData={
 presets:[{ref:'vllm/vllm-openai:v0.33.0',tag:'v0.33.0',note:'当前空闲服务默认镜像'}],
 mirrors:[
  {id:'builtin:1ms',label:'毫秒镜像 (1ms)',host:'docker.1ms.run',enabled:true,builtin:true,last_ok:true,last_latency_ms:1200,can_manage:false},
  {id:'custom:1',label:'自建源',host:'mirror.example',enabled:true,builtin:false,last_ok:null,can_manage:true}
 ],
 pulls:[
  {
   id:'dp1',owner:'alice',canonical_ref:'vllm/vllm-openai:v0.33.0',mode:'oci_proxy',status:'pulling',
   active_mirror:'docker.1ms.run',tried_mirrors:[{host:'docker.1ms.run',label:'毫秒镜像',ok:true}],
   layers_total:20,layers_done:8,total_bytes:10*1024**3,downloaded_bytes:4*1024**3,progress:40.0,speed_bps:8*1024**2,eta_seconds:750,
   threads:16,proxy_stats:[{id:'env:0',label:'系统环境代理',redacted_url:'http://proxy-a.example:23',bytes:2*1024**3,speed_bps:4*1024**2,in_flight:8,cooling_down:false}],
   log_tail:'拉取层 9/20...',error:'',updated:1800000000,can_control:true
  },
  {
   id:'dp2',owner:'alice',canonical_ref:'vllm/vllm-openai:nightly',mode:'oci_proxy',status:'failed',
   active_mirror:'docker.1ms.run',tried_mirrors:[{host:'docker.1ms.run',label:'毫秒镜像',ok:true}],
   layers_total:39,layers_done:22,total_bytes:10*1024**3,downloaded_bytes:6*1024**3,progress:60.0,speed_bps:0,eta_seconds:null,
   threads:32,proxy_stats:[],log_tail:'拉取层 23/39...',error:'HTTP Error 401: Unauthorized',updated:1800000000,can_control:true
  }
 ]
};
renderDockerPresets();
renderDockerMirrors();
renderDockerPulls();
`,context);

assert(makeEl('#weight-proxy-summary').textContent.includes('系统环境代理 + 代理池 2 路，共 3 路并行加速'));
const proxyListHtml=makeEl('#weight-proxy-list').innerHTML;
assert(proxyListHtml.includes('服务器系统环境代理')&&proxyListHtml.includes('代理池')&&proxyListHtml.includes('共 2 路')&&proxyListHtml.includes('2/2 可用'));
assert(!proxyListHtml.includes('内网代理')&&!proxyListHtml.includes('本机跳板代理')&&!proxyListHtml.includes('proxy-b.example')&&!proxyListHtml.includes('proxy-c.example'));
assert(makeEl('#weight-net-badge').textContent.includes('3 路代理并行加速'));
const dlHtml=makeEl('#weight-downloads').innerHTML;
assert(dlHtml.includes('40.0%')&&dlHtml.includes('9.0 MiB/s')&&dlHtml.includes('服务器系统环境代理')&&dlHtml.includes('代理池（2 路）'));
assert(!dlHtml.includes('内网代理')&&!dlHtml.includes('本机跳板代理'));
assert.deepStrictEqual(Array.from(vm.runInContext('selectedEnabledProxyIds()',context)),['env:0','p1','p2']);
vm.runInContext('proxyGroupUse.pool=false;renderSharedProxyPools();',context);
assert.deepStrictEqual(Array.from(vm.runInContext('selectedEnabledProxyIds()',context)),['env:0']);
assert(makeEl('#docker-vllm-presets').innerHTML.includes('vllm/vllm-openai:v0.33.0'));
assert(makeEl('#docker-mirrors-list').innerHTML.includes('docker.1ms.run')&&makeEl('#docker-mirrors-list').innerHTML.includes('mirror.example'));
assert(makeEl('#docker-pulls').innerHTML.includes('vllm/vllm-openai:v0.33.0')&&makeEl('#docker-pulls').innerHTML.includes('镜像层 8/20'));
assert(makeEl('#docker-pulls').innerHTML.includes('data-dp-id="dp2" data-dp-action="retry">重试</button>'), 'failed docker pull shows retry button');

// 5. Test Docker & Container Auto-Cleanup UI
vm.runInContext(`
dockerCleanupData={
 can_manage:true,
 policy:{
  auto_prune_exited_containers:true,
  exited_container_days:7,
  auto_prune_unused_images:true,
  unused_image_min_age_hours:24,
  protect_idle_image:true,
  protected_patterns:['vllm/*'],
  interval_minutes:60
 },
 preview:{
  total_containers:12,
  running_containers:3,
  total_images:5,
  exited_containers:[{id:'c1',short_id:'c1',name:'old-exp',image_ref:'legacy:1',finished_at:1799000000,age_days:9.5,exit_code:0}],
  unused_images:[{id:'i1',short_id:'i1',display_name:'old/unused:1',size:5*1024**3,created_at:1799000000,dangling:false,freed_after_container_prune:false}],
  unused_images_bytes:5*1024**3,
  protected_images:[{id:'i2',short_id:'i2',display_name:'vllm/vllm-openai:v0.33.0',size:25*1024**3,reason:'空闲 vLLM 服务默认镜像保护'}]
 },
 runs:[{id:'r1',at:1800000000,trigger:'auto',actor:'system',removed_containers:2,removed_images:1,reclaimed_bytes:5*1024**3,error:''}]
};
renderDockerCleanup();
`,context);
assert(makeEl('#docker-cleanup-status').textContent.includes('退出超 7 天容器 + 未运行镜像'));
assert(makeEl('#cleanup-run-containers').textContent.includes('7 天前退出容器（1）'));
assert(makeEl('#cleanup-run-images').textContent.includes('未运行镜像（1'));
const cleanupPrev=makeEl('#docker-cleanup-preview').innerHTML;
assert(cleanupPrev.includes('old-exp')&&cleanupPrev.includes('old/unused:1')&&cleanupPrev.includes('空闲 vLLM 服务默认镜像保护'));
assert(makeEl('#docker-cleanup-runs').innerHTML.includes('定时自动'));

console.log('PASS: auto-collapse, hub links, fuzzy & org/model search, /data/weights-only, multi-proxy pool, Docker vLLM & auto-cleanup UI verified');
