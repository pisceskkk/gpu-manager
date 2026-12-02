'use strict';
$('#overview-booking').onclick=()=>openBooking();
$('#lease-filter').onchange=()=>{leasePage=0;renderSchedule()};
$('#register').addEventListener('click',e=>{
 const key=$('#login-form').elements.public_key;
 if(!key.value.trim()){
  e.stopImmediatePropagation();key.closest('details').open=true;key.focus();
  $('#login-error').textContent='请填写 SSH 公钥后注册。';
 }
},true);

// One top-layer hint works with keyboard focus, hover and touch, including dialogs.
const helpPopup=$('#help-popover');
let helpAnchor=null, helpPinned=false;
function hideHelp(){
 if(helpPopup.matches(':popover-open'))helpPopup.hidePopover();
 if(helpAnchor){helpAnchor.setAttribute('aria-expanded','false');helpAnchor.removeAttribute('aria-describedby')}
 helpAnchor=null;helpPinned=false;
}
function showHelp(button){
 if(helpAnchor!==button)hideHelp();
 helpAnchor=button;
 const parent=button.closest('dialog')||document.body;
 if(helpPopup.parentElement!==parent)parent.append(helpPopup);
 helpPopup.textContent=button.dataset.help;
 button.setAttribute('aria-describedby','help-popover');button.setAttribute('aria-expanded','true');
 if(!helpPopup.matches(':popover-open'))helpPopup.showPopover();
 const box=button.getBoundingClientRect(), hint=helpPopup.getBoundingClientRect();
 helpPopup.style.left=Math.max(12,Math.min(box.left,innerWidth-hint.width-12))+'px';
 helpPopup.style.top=Math.max(12,box.bottom+hint.height+12>innerHeight?box.top-hint.height-8:box.bottom+8)+'px';
}
$$('.help').forEach(button=>{
 button.setAttribute('aria-expanded','false');
 button.addEventListener('pointerenter',e=>{if(e.pointerType==='mouse'&&!helpPinned)showHelp(button)});
 button.addEventListener('pointerleave',()=>{if(!helpPinned)hideHelp()});
 button.addEventListener('focus',()=>{if(!helpPinned)showHelp(button)});
 button.addEventListener('blur',()=>{if(helpAnchor===button)hideHelp()});
 button.addEventListener('click',()=>{if(helpAnchor===button&&helpPinned)hideHelp();else{showHelp(button);helpPinned=true}});
});
document.addEventListener('pointerdown',e=>{if(!e.target.closest('.help')&&!helpPopup.contains(e.target))hideHelp()});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&helpAnchor){hideHelp();e.preventDefault();e.stopPropagation()}},true);
window.addEventListener('resize',hideHelp);
document.addEventListener('scroll',hideHelp,true);
$$('dialog').forEach(dialog=>dialog.addEventListener('close',hideHelp));

function passwordUI(owner){return new Promise(resolve=>{
 const dialog=$('#password-dialog'),form=$('#admin-password-form');
 $('#password-title').textContent='修改 '+owner+' 的密码';form.reset();
 let finished=false;
 function finish(value){if(finished)return;finished=true;dialog.close();resolve(value)}
 form.onsubmit=e=>{e.preventDefault();finish(form.elements.password.value)};
 $('#cancel-password').onclick=()=>finish(null);
 dialog.oncancel=e=>{e.preventDefault();finish(null)};
 dialog.showModal();form.elements.password.focus();
})}
