'use strict';
const $ = id => document.getElementById(id);
const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let state = null, editId = null, deleteId = null, key = null, loading = false, settingsDirty = false;
const date = seconds => seconds ? new Date(seconds * 1000).toLocaleString('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : '尚未检查';
const titles = {overview:['运行总览','让会话保持在线。','直接接入工作区，统一管理会话、余额与请求调度。'],accounts:['账号池','一个入口，多个会话。','新增、更新与管理你的工作区账号。'],connect:['API 接入','连接你的客户端。','使用统一入口访问账号池；管理密钥与调用密钥相互独立。'],logs:['运行日志','每一次检查，都有记录。','查看续期、余额查询与代理调用结果。'],settings:['保活设置','让后台接手检查。','可调整检查间隔；会话失效时仍需重新授权。']};
function toast(message) { $('toast').textContent = message; $('toast').hidden = false; clearTimeout(toast.timer); toast.timer = setTimeout(() => $('toast').hidden = true, 6000); }
function showAuth(){if (!$('auth-dialog').open) $('auth-dialog').showModal(); $('connection').textContent='需要管理登录';}
async function api(path, options={}) {
  const response = await fetch(path, {credentials:'same-origin', ...options, headers:{'Content-Type':'application/json','X-Spiritt-Admin':'1',...options.headers}});
  let data; try {data = await response.json();} catch {throw Error('服务响应无效');}
  if (!response.ok) {if(response.status===401 && path!='/admin/login') showAuth(); throw Error(typeof data.detail==='string' ? data.detail : data.error?.message || `请求失败 (${response.status})`);}
  return data;
}
async function action(button, task){const old = button.textContent; button.disabled=true; try{await task();}catch(error){toast(error.message);}finally{button.disabled=false;button.textContent=old;}}
function changePage(page){if(!titles[page])return;document.querySelectorAll('[data-page]').forEach(b=>b.classList.toggle('selected',b.dataset.page===page));document.querySelectorAll('[data-section]').forEach(s=>s.hidden=s.dataset.section!==page);$('breadcrumb').textContent=titles[page][0];$('title').textContent=titles[page][1];$('description').textContent=titles[page][2];}
function badge(a){if(!a.enabled)return ['已暂停','warn'];if(a.state!=='authenticated')return [{pending:'未授权',expired:'会话失效',blocked:'访问受限'}[a.state]||a.state,'bad'];if(a.last_error)return ['需关注','warn'];if(a.in_use)return ['使用中','warn'];if(a.cooldown>Date.now()/1000)return ['冷却中','warn'];if(a.balance?.total===0)return ['余额不足','warn'];return ['已就绪',''];}
function accountCard(a){const [status,cls]=badge(a); const b=a.balance;return `<article class="account"><div class="account-top"><div class="avatar">${escape((a.label||a.email||'?')[0].toUpperCase())}</div><div class="identity"><strong>${escape(a.label||a.email)}</strong><small>${escape(a.workspace_origin||'尚未绑定工作区')} · ${escape(a.provider||'未授权')}</small></div><span class="status ${cls}">${escape(status)}</span></div><div class="account-details"><div><small>余额 / 最近查询 ${date(a.balance_checked)}</small><strong>${b?escape(b.total):'—'}</strong><span class="tiny">付费 ${b?.paid??'—'} · 每日 ${b?.daily_remaining??'—'}/${b?.daily_limit??'—'}</span></div><div><small>最近续期 / 下次检查</small><strong>${date(a.last_refreshed)}</strong><span class="tiny">${a.enabled&&state.settings.enabled?date(a.next_check):'自动检查已暂停'}</span></div><div><small>设备 ID / 到期提示</small><span class="tiny">${escape(a.device_id)}</span><span class="tiny">${a.expires_hint?date(a.expires_hint):'到期时间未知'} · 续期 ${a.refresh_count} 次</span></div><div class="account-actions"><button data-action="check" data-id="${escape(a.id)}">续期</button><button data-action="balance" data-id="${escape(a.id)}">查余额</button><button data-action="edit" data-id="${escape(a.id)}">更新 Cookie</button><button data-action="toggle" data-id="${escape(a.id)}">${a.enabled?'暂停':'启用'}</button><button class="danger" data-action="delete" data-id="${escape(a.id)}">移除</button></div></div>${a.last_error?`<p class="account-error">${escape(a.last_error)}</p>`:''}</article>`;}
function empty(){return '<div class="empty"><strong>还没有匹配的账号</strong><p>粘贴工作区地址和 Cookie，验证后即可入池。</p><button class="primary" data-action="add">＋ 新增账号</button></div>';}
function renderAccounts(){if(!state)return;const query=$('search').value.trim().toLowerCase();const filtered=state.accounts.filter(a=>`${a.label} ${a.email} ${a.workspace_origin||''}`.toLowerCase().includes(query));$('overview-list').innerHTML=state.accounts.slice(0,4).map(accountCard).join('')||empty();$('accounts-list').innerHTML=filtered.map(accountCard).join('')||empty();$('account-summary').textContent=`显示 ${filtered.length} / ${state.accounts.length} 个账号`;}
function render(){const accounts=state.accounts, events=state.events, recent=events.filter(e=>e.kind==='chat'&&e.ts>=state.now-86400), balances=accounts.filter(a=>a.balance);$('ready').textContent=accounts.filter(a=>a.eligible).length;$('total').textContent=accounts.length;$('nav-count').textContent=accounts.length;$('pool-count').textContent=`${accounts.length} 个账号`;$('balance').textContent=balances.length?balances.reduce((s,a)=>s+a.balance.total,0):'—';$('balance-note').textContent=`${balances.length}/${accounts.length} 个账号的最近余额快照`;$('requests').textContent=recent.length;$('request-note').textContent=recent.length?`${recent.filter(e=>e.status===200).length} 次成功 · 最近 100 条事件内`:'暂无代理调用';$('maintenance').textContent=!state.settings.enabled?'已暂停':state.worker_running?'运行中':'未运行';$('maintenance-note').textContent=`常规间隔 ${state.settings.interval} 秒 · 单进程调度`;$('connection').textContent='控制台已连接';$('connection-dot').classList.add('green');renderAccounts();if(!settingsDirty){$('keepalive-enabled').checked=state.settings.enabled;$('interval').value=state.settings.interval;}$('event-count').textContent=`${events.length} 条`;$('events').innerHTML=events.map(e=>`<tr><td>${date(e.ts)}<small>${escape({chat:'代理调用',keepalive:'会话续期',check:'余额 / 身份检查',scheduler:'后台调度'}[e.kind]||e.kind)}</small></td><td>${escape(accounts.find(a=>a.id===e.account_id)?.label||accounts.find(a=>a.id===e.account_id)?.email||'—')}</td><td><span class="status ${e.status>=400?'bad':''}">${e.status}</span></td><td>${Number(e.duration||0).toFixed(2)}s</td><td><code>${escape(e.code)}</code></td></tr>`).join('')||'<tr><td colspan="5">尚无运行记录</td></tr>';}
async function refresh(silent=false){if(loading)return;loading=true;try{state=await api('/admin/state');render();}catch(error){if(!silent)toast(error.message);}finally{loading=false;}}
function openAccount(a=null){editId=a?.id||null;$('account-form').reset();$('account-title').textContent=a?'更新账号会话':'新增账号';$('account-label').value=a?.label||'';$('origin').value=a?.workspace_origin||'';$('account-error').textContent='';$('origin-note').textContent='可省略 https://，多余的末尾斜杠会自动去掉。';$('account-dialog').showModal();}
async function copy(value){try{await navigator.clipboard.writeText(value);toast('已复制');}catch{toast('剪贴板不可用，请手动选择复制');}}
document.querySelectorAll('[data-page]').forEach(b=>b.addEventListener('click',()=>changePage(b.dataset.page)));
document.querySelectorAll('[data-close]').forEach(b=>b.addEventListener('click',()=>{$(b.dataset.close).close();if(b.dataset.close==='account-dialog')$('cookie').value='';}));
$('auth-dialog').addEventListener('cancel',e=>e.preventDefault());
$('account-dialog').addEventListener('close',()=>$('cookie').value='');
$('add').onclick=()=>openAccount();$('search').oninput=renderAccounts;
$('refresh').onclick=e=>action(e.currentTarget,()=>refresh());
$('check-all').onclick=e=>action(e.currentTarget,async()=>{const data=await api('/admin/check',{method:'POST'});const failed=data.results.filter(r=>r.error||r.refresh_accepted===false).length;toast(failed?`${failed} 个账号需关注，请查看卡片`:'全部检查完成');await refresh();});
$('auth-form').onsubmit=async e=>{e.preventDefault();await action(e.submitter,async()=>{try{await api('/admin/login',{method:'POST',body:JSON.stringify({key:$('admin-key').value})});$('admin-key').value='';$('auth-error').textContent='';$('auth-dialog').close();await refresh();}catch(error){$('auth-error').textContent=error.message;}});};
$('logout').onclick=e=>action(e.currentTarget,async()=>{await api('/admin/logout',{method:'POST'});key=null;state=null;$('api-key').textContent='••••••••••••••••••••••••';$('overview-list').innerHTML='';$('accounts-list').innerHTML='';$('events').innerHTML='';$('account-dialog').close();showAuth();});
async function correctWorkspaceOrigin(required=false) {
  const value = $('origin').value;
  if (!value.trim()) { if (required) throw Error('请输入工作区地址'); return null; }
  try {
    const result = await api('/admin/normalize-origin', {method:'POST',body:JSON.stringify({origin:value})});
    if ($('origin').value !== value && $('origin').value !== result.origin) { if(required) throw Error('地址已变化，请再次保存'); return null; }
    $('origin').value = result.origin;
    $('origin-note').textContent = result.corrected ? '已自动纠正：' + result.origin : '地址已验证；末尾不保留斜杠。';
    return result.origin;
  } catch (error) {
    $('origin-note').textContent = error.message;
    if (required) throw error;
    return null;
  }
}
$('origin').addEventListener('blur', () => correctWorkspaceOrigin());
$('account-form').onsubmit=async e=>{e.preventDefault();await action(e.submitter,async()=>{try{const origin=await correctWorkspaceOrigin(true);const data=await api(editId?`/admin/accounts/${editId}/session`:'/admin/accounts',{method:editId?'PUT':'POST',body:JSON.stringify({label:$('account-label').value.trim(),origin,cookie:$('cookie').value.trim()})});$('account-dialog').close();$('cookie').value='';toast(data.check.error||'会话已验证并保存到账号池');await refresh();}catch(error){$('account-error').textContent=error.message;}});};
document.addEventListener('click',e=>{const button=e.target.closest('[data-action]');if(!button)return;const id=button.dataset.id,a=state?.accounts.find(a=>a.id===id);switch(button.dataset.action){case 'add':openAccount();break;case 'edit':openAccount(a);break;case 'delete':deleteId=id;$('confirm-dialog').showModal();break;case 'toggle':action(button,async()=>{await api(`/admin/accounts/${id}`,{method:'PATCH',body:JSON.stringify({enabled:!a.enabled})});await refresh();});break;default:action(button,async()=>{const r=await api(`/admin/accounts/${id}/${button.dataset.action}`,{method:'POST'});toast(r.error||(r.refresh_accepted===false&&button.dataset.action==='check'?'续期未被接受，请查看账号提示':'检查完成'));await refresh();});}});
$('confirm-form').onsubmit=async e=>{e.preventDefault();await action(e.submitter,async()=>{await api(`/admin/accounts/${deleteId}`,{method:'DELETE'});$('confirm-dialog').close();toast('本地账号已移除');await refresh();});};
$('settings-form').oninput=()=>settingsDirty=true;
$('settings-form').onsubmit=async e=>{e.preventDefault();await action(e.submitter,async()=>{await api('/admin/settings',{method:'PUT',body:JSON.stringify({enabled:$('keepalive-enabled').checked,interval:Number($('interval').value)})});settingsDirty=false;toast('保活设置已保存');await refresh();});};
const base=location.origin+'/v1';document.querySelectorAll('.base-url').forEach(e=>e.textContent=base);$('copy-url').onclick=()=>copy(base);
$('example').textContent=`from openai import OpenAI\n\nclient = OpenAI(\n    base_url="${base}",\n    api_key="YOUR_API_KEY",\n)\nmodel = client.models.list().data[0].id\nreply = client.chat.completions.create(\n    model=model,\n    messages=[\n        {"role": "user", "content": "你好"}\n    ],\n)\nprint(reply.choices[0].message.content)`;
async function getKey(){if(!key)key=(await api('/admin/api-key',{method:'POST'})).api_key;return key;}
$('reveal-key').onclick=e=>action(e.currentTarget,async()=>{if($('api-key').textContent.startsWith('•')){$('api-key').textContent=await getKey();}else{$('api-key').textContent='••••••••••••••••••••••••';key=null;}});
$('copy-key').onclick=e=>action(e.currentTarget,async()=>copy(await getKey()));
refresh(true);setInterval(()=>{if(!document.hidden&&!$('auth-dialog').open)refresh(true);},15000);
