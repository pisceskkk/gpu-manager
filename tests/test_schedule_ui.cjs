const fs=require('fs'),vm=require('vm'),assert=require('assert');
const elements=new Map();function el(id){if(!elements.has(id))elements.set(id,{value:id==='#lease-filter'?'all':'',dataset:{},classList:{add(){},remove(){},toggle(){}},addEventListener(){}});return elements.get(id)}
const context=vm.createContext({console,URL,URLSearchParams,location:{search:'',href:'https://localhost:8792/'},document:{querySelector:el,querySelectorAll:()=>[],addEventListener(){}},window:{addEventListener(){}},setInterval(){},fetch:()=>new Promise(()=>{})});
for(const file of ['app.js','booking.js','ui.js'])vm.runInContext(fs.readFileSync('static/'+file,'utf8'),context);
vm.runInContext(`state={server_time:1800001000,user:{id:'alice',role:'user'},leases:Array.from({length:45},(_,i)=>({id:'id'+i,owner:'alice',kind:i%2?'human':'agent',created:i,start:1800000000,end:1800001800,status:'completed',readonly:true,cards:[0],purpose:'record-'+i}))};renderSchedule()`,context);
const rows=()=> (el('#leases').innerHTML.match(/<tr>/g)||[]).length-1;
assert.equal(rows(),20);assert(el('#leases').innerHTML.indexOf('record-44')<el('#leases').innerHTML.indexOf('record-25'));assert(!el('#leases').innerHTML.includes('data-action='));assert(el('#calendar').innerHTML.includes('historical'));assert(!el('#calendar').innerHTML.includes('只读'));assert(!el('#calendar').innerHTML.includes('已完成'));
el('#lease-next').onclick();assert.equal(rows(),20);assert(el('#leases').innerHTML.includes('record-24'));
el('#lease-next').onclick();assert.equal(rows(),5);assert(el('#lease-next').disabled);
el('#lease-filter').value='history';el('#lease-filter').onchange();assert.equal(rows(),20);assert(el('#lease-prev').disabled);
console.log('PASS: newest first, 20/20/5 pagination, filter resets page, readonly actions absent, human/agent calendar history visible');

vm.runInContext(`state.leases=[{id:'expected-window',owner:'alice',kind:'agent',created:1,start:dayStart()+3600,end:dayStart()+5400,hard_end:dayStart()+10800,status:'active',cards:[0],purpose:'window'}];renderSchedule()`,context);
assert.equal((el('#calendar').innerHTML.match(/data-detail="expected-window"/g)||[]).length,1);
assert(el('#calendar').innerHTML.includes('01:30'));
console.log('PASS: calendar displays the expected reservation interval');
