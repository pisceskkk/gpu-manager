'use strict';
let historyRequest=0;
const shanghaiInput=t=>new Date(t+28800000).toISOString().slice(0,16);
const historyTime=id=>Date.parse($(id).value+':00+08:00')/1000;
function recentHistory(){const grain=$('#history-grain').value,now=Date.now();$('#history-end').value=shanghaiInput(now+60000);$('#history-start').value=shanghaiInput(now-({minute:86400,hour:7*86400,day:30*86400}[grain])*1000)}
recentHistory();
$('#history-form').onsubmit=e=>{e.preventDefault();loadHistory()};
$('#history-recent').onclick=()=>{recentHistory();loadHistory()};
$('#history-grain').onchange=()=>loadHistory();
async function loadHistory(){
 const seq=++historyRequest;$('#history-status').textContent='正在加载…';
 try{
  const start=historyTime('#history-start'),end=historyTime('#history-end');
  if(!Number.isFinite(start)||!Number.isFinite(end)||start>=end)throw Error('请选择有效的起止时间');
  const result=await api('/api/history?'+new URLSearchParams({grain:$('#history-grain').value,start,end}));
  if(seq!==historyRequest)return;
  const rows=result.points;
  $('#history-status').textContent=(start+result.step<result.retained_since?'此粒度的部分时段已过保留期。':'')+(rows.length?`${rows.length} 个数据点 · 上海时间`:'此时段暂无数据');
  $('#history-data').innerHTML=table(['时间','业务计算','自动占位','设备显存','采样数'],rows.map(r=>[esc(new Date(r.bucket*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})),r.util.toFixed(1)+'%',r.internal.toFixed(1)+'%',r.hbm.toFixed(1)+'%',r.samples]));
  if(!rows.length){$('#history-chart').innerHTML='<div class="empty">暂无数据</div>';return}
  const left=Math.max(start,rows[0].bucket),right=Math.max(left+result.step,Math.min(end,rows.at(-1).bucket+result.step));
  const x=t=>55+900*(Math.max(left,t)-left)/(right-left),y=v=>210-1.8*Math.max(0,Math.min(100,v));
  function series(key,color,dash=''){
   let paths=[],group=[];
   for(const r of rows){if(group.length&&r.bucket-group.at(-1).bucket>result.step){paths.push(group);group=[]}group.push(r)}paths.push(group);
   return paths.map(points=>`<polyline points="${points.map(r=>`${x(r.bucket)},${y(r[key])}`).join(' ')}" fill="none" stroke="${color}" stroke-width="2" ${dash?'stroke-dasharray="6 4"':''}/>`+points.map(r=>`<circle cx="${x(r.bucket)}" cy="${y(r[key])}" r="${rows.length>300?1:2.5}" fill="${color}"><title>${esc(new Date(r.bucket*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}))} · ${r[key].toFixed(1)}%</title></circle>`).join('')).join('');
  }
  $('#history-chart').innerHTML=`<svg class="history" viewBox="0 0 1000 255" role="img" aria-label="历史业务计算、自动占位与设备显存占用">${[0,25,50,75,100].map(v=>`<line x1="55" x2="955" y1="${y(v)}" y2="${y(v)}" stroke="#e8edf3"/><text x="10" y="${y(v)+4}" font-size="11" fill="#65748a">${v}%</text>`).join('')}${series('util','#2874df')}${series('internal','#b16b27',true)}${series('hbm','#27866a')}<text x="55" y="242" font-size="11" fill="#65748a">${esc(dt(left))}</text><text x="955" y="242" text-anchor="end" font-size="11" fill="#65748a">${esc(dt(right))}</text></svg>`;
 }catch(e){if(seq!==historyRequest)return;$('#history-status').textContent=e.message;$('#history-chart').innerHTML='';$('#history-data').innerHTML=''}
}
