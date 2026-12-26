"""用本机 Chromium 系浏览器回归合成录入和验收报告。仅在隔离的页面副本注入操作。"""
import argparse
import hashlib
from html.parser import HTMLParser
import json
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from time import monotonic

from mdca.audit_loop import audit_loop
from mdca.local_server import create_server
from mdca.query_bundle import build_query_bundle
from mdca.verification import build_report
from verification_cases import cases
from verification_view import render_html


_COMMON = r"""
let p40Seq=0;
const p40Mark=(phase,label)=>{
 const data=document.body.dataset;
 data.p40Phase=phase;data.p40Seq=String(++p40Seq);
 data.p40Site=label;
};
p40Mark('start','start');
const find=s=>document.querySelector(s);
const check=(ok,label)=>{p40Mark('check',label);if(!ok)throw new Error(label)};
const click=s=>{
 p40Mark('click','button');const b=find(s);
 if(!b||b.disabled||!b.getClientRects().length)throw new Error('button');
 b.click()
};
const wait=async (fn,label)=>{
 p40Mark('wait',label);
 for(let i=0;i<600;i++){if(fn())return;await new Promise(resolve=>setTimeout(resolve,25))}
 document.body.dataset.p40Phase='wait-limit';
 throw new Error(label)
};
const change=(el,v)=>{p40Mark('change','input');el.value=v;el.dispatchEvent(new Event('input',{bubbles:true}));
 el.dispatchEvent(new Event('change',{bubbles:true}))};
"""
_FLOW = r"""
await wait(()=>find('#drBody'),'editor');
click('#wfPaste');
// 五列初填与修订回填是两个入口。错误定位到整行，草稿不能被部分覆盖。
const badLine='reported.Tw\t50\tC\tmeasured\t待补';
change(find('#wpText'),'field\tvalue\tunit\tmethod\tevidence\nparams.Pcu\t10\tW\tanalytic\tSYN-OK\n'+badLine);
click('#wpCheck');
await wait(()=>find('#wpResult [data-line="3"]'),'paste-problem');
check(find('#wpApply').hidden&&!dr.fields['params.Pcu']&&find('#wpResult').textContent.includes('占位词'),'paste-kept');
click('#wpResult [data-line="3"]');
const pasted=find('#wpText');
check(document.activeElement===pasted&&pasted.value.slice(pasted.selectionStart,pasted.selectionEnd)===badLine,'paste-line');
change(pasted,'');
click('#wpExample');click('#wpCheck');
await wait(()=>find('#wpApply')&&!find('#wpApply').hidden&&!find('#wpApply').disabled,'paste');
click('#wpApply');
check(find('#wfStage').textContent.includes('合成示例'),'sample');
for(const [k,v] of Object.entries({case_id:'SYN-P40',design_id:'SYN-TEST',version:'v1',
 point_id:'P1',temperature_type:'mean'}))change(find('[data-ident='+k+']'),v);
// 模拟接受合成示例中的单项来源切换，送审仍使用原勾选与确认按钮。
const mode=(next)=>{
 const saved=window.confirm;
 try{
  window.confirm=msg=>msg.includes('更改来源将清空');
  change(find('#drTref [data-prop="mode"]'),next);
 }finally{window.confirm=saved}
};
const proof=k=>find('#dr'+k+' [data-prop="evidence"]');
const previous={...dr.fields['params.Tref']};
const twProof=proof('Tw').value;
mode('assumption');
change(proof('Tref'),'N.A.');
change(proof('Tw'),'待补');
click('#drPreview');
await wait(()=>!dr.busy&&find('#drStatus [data-goto="reported.Tw"]'),'manual-issues');
check(!find('#drRun')&&!find('#drConfirm')&&!dr.preview&&find('#drStatus').textContent.includes('占位词')&&
 find('#drStatus .dcount strong').textContent.trim()==='8 / 10','manual-blocked');
click('#drStatus [data-goto="reported.Tw"]');
check(document.activeElement===proof('Tw')&&proof('Tw').value==='待补','manual-focus');
change(proof('Tw'),twProof);
click('#drStatus [data-goto="params.Tref"]');
check(document.activeElement===proof('Tref')&&proof('Tref').value==='N.A.','assumption-focus');
mode('manual');
for(const key of ['value','method','evidence'])change(find('#drTref [data-prop="'+key+'"]'),previous[key]);
click('#drPreview');await wait(()=>find('#drConfirm'),'preview');
check(find('#drRun').disabled,'approval');
click('#drConfirm');click('#drRun');
await wait(()=>al.current&&al.current.cases.length===1&&!dr.busy,'archive');
const archived=al.current.cases[0],ref=al.current.ref.run_id;
check(archived.case_id==='SYN-P40'&&archived.archive_status==='archived'&&
 archived.engineering_status==='BLOCK','block');
click('#tabs [data-v="0"]');
await wait(()=>find('#pane .fileSource')&&!al.busy,'source');
check(find('#pane .fileSource').textContent.includes(ref.slice(0,8))&&
 find('#pane').textContent.includes('SYN-P40')&&find('#pane').textContent.includes('53.333'),'sourceLabel');
const result=D.cases[caseIndex].engineering_audit;
check(result.status==='BLOCK'&&result.original_input.case_id==='SYN-P40','reportCase');
const cmp=result.checks.find(c=>c.check==='I1_thermal_kcl').evidence.comparison;
check(cmp.Tw_reported_C===50&&Math.abs(cmp.Tw_model_C-160/3)<1e-9&&
 Math.abs(cmp.Tw_residual_K+10/3)<1e-9,'value');
// 查当前报告自己的录入依据。原始数值、字段来源与人工声明各自保留。
{
 const path='reported.Tw',row=find('#original tr[data-path="reported.Tw"]');
 const x=result.original_input.audit_draft.fields[path],search=find('#rawFilter');
 check(x.evidence===twProof&&row.querySelector('.rawProof')?.textContent.includes(twProof)&&
  row.cells[1].textContent.includes('50')&&!row.textContent.includes('来源未记录')&&
  !find('#original .rawWarn'),'recorded-proof');
 change(search,twProof);
 check(!row.hidden,'proof-search');
 change(search,'SYN-other-no-record');
 check(row.hidden,'proof-missing');
 change(search,'');
 const render=(doc)=>{
  const box=document.createElement('div');box.innerHTML=rawInputs(doc,null,{});
  return box;
 };
 const doc=structuredClone(result.original_input),fields=doc.audit_draft.fields;
 doc.reported.Tw={value:50,unit:'C',source:'SYN-DIRECT',verified:false};
 doc.params.Tw={value:60,unit:'C'};
 fields[path].evidence='SYN-REV <br> proof';
 const get=box=>box.querySelector('tr[data-path="reported.Tw"]');
 const fixed=render(doc),r=get(fixed);
 check(['SYN-DIRECT','声明未核实','SYN-REV <br> proof'].every(k=>r.textContent.includes(k))&&
  !r.querySelector('br')&&!fixed.querySelector('tr[data-path="params.Tw"] .rawProof'),'separate-proof');
 fields[path].value='51';
 check(get(render(doc)).querySelector('.rawWarn')&&get(render(doc)).cells[1].textContent.includes('50'),'proof-conflict');
 fields[path]=null;
 check(!get(render(doc)).querySelector('.rawProof'),'proof-fallback');
 delete doc.params.Tref;
 fields['params.Tref']={mode:'assumption',accepted:true,default_value:20,unit:'C',evidence:'SYN-DEFAULT'};
 const d=render(doc);
 check(!d.querySelector('tr[data-path="params.Tref"]')&&d.querySelector('.rawAssume li')?.textContent.includes('SYN-DEFAULT'),'default-proof');
 // 按本案模型绑定行号，映射数字保留原串，CSV 初稿与修订可分别保存派生及原始声明。
 const model='a'.repeat(64);
 doc.audit_draft.model_sha256=model;
 doc.params.Ta={value:25,unit:'C'};
 const mapped=fields['params.Ta']={mode:'mapped',source:{file_sha256:model,line_number:2},
  evidence_refs:['confirmation/1/evidence_refs/1','SYN-HIDDEN'],unit:'C'};
 const ta=()=>render(doc).querySelector('tr[data-path="params.Ta"]');
 for(const value of [' 2.50e1\t','0'.repeat(128)+'25']){
  mapped.raw_value=value;
  const cell=ta();
  check(!cell.querySelector('.rawWarn')&&cell.textContent.includes(value)&&
   cell.textContent.includes('confirmation/1/evidence_refs/1')&&!cell.textContent.includes('SYN-HIDDEN'),'mapped-proof');
 }
 mapped.source.file_sha256='b'.repeat(64);
 check(ta().querySelector('.rawWarn')&&!ta().textContent.includes('confirmation/'),'stale-model');
 const copper=fields['params.Pcu'];
 const cu=()=>render(doc).querySelector('tr[data-path="params.Pcu"]');
 const csv=copper.csv={field:'CopperLoss',line:3,value:copper.value,unit:copper.unit,result_origin:'unknown',
  recalculation_run_id:'',recalculation_evidence_ref:''};
 for(const [claim,ref,note] of [['existing_solution','','声明已有解'],['export_recalculation','','导出重算'],
  ['unknown','SYN-LOG','导出重算'],['unknown','\ufeffunknown','导出重算'],['unknown','需实机确认','来源未知']]){
  csv.result_origin=claim;csv.recalculation_evidence_ref=ref;
  const cell=cu();
  check(cell.textContent.includes(note)&&cell.textContent.includes('未独立核实')&&!cell.querySelector('.rawWarn'),'csv-proof');
 }
 csv.value=copper.value+'.0000000000000001';
 check(cu().querySelector('.rawWarn'),'csv-precision');
 csv.value=copper.value+'0e-1';
 check(!cu().querySelector('.rawWarn'),'csv-exponent');
 csv.result_origin='export_recalculation';
 csv.origin={status:'existing_solution_declared',declarations:{result_origin:'existing_solution'}};
 check(cu().querySelector('.rawWarn')&&!cu().textContent.includes('声明已有解'),'stale-origin');
 fields['params.Tref'].evidence='𠀀'.repeat(257);
 check(render(doc).querySelector('.rawAssume li')?.textContent.includes(fields['params.Tref'].evidence),'unicode-proof');
 doc.params.Tref={value:10,unit:'C'};
 const conflict=render(doc);
 check(!conflict.querySelector('.rawAssume')&&conflict.querySelector('tr[data-path="params.Tref"] .rawWarn'),'default-conflict');
 delete doc.audit_draft;
 check(!render(doc).querySelector('.rawProof,.rawHint,.rawAssume,.rawWarn'),'no-draft');
}
// 单件修复不更改已经归档的报告。模拟选择文件，不读取本机设计资料。
click('#tabs [data-v="6"]');
const selectFiles=async(input,files)=>{
 const group=new DataTransfer();
 for(const f of files)group.items.add(f);
 input.files=group.files;input.dispatchEvent(new Event('change',{bubbles:true}));
 await wait(()=>!al.busy,'read-queue');
};
const item=i=>find('[data-al-one="'+i+'"]');
const file=i=>new File([alDemo(i,50)],'PRIVATE-NAME.json');
const invalid=new File([new Uint8Array([255])],'PRIVATE-BAD.json');
const identify=()=>{for(const [k,v] of Object.entries({design_id:'SYN-清单',version:'vB',point_id:'P1'}))change(find('#al_'+k),v)};
await selectFiles(find('#alFiles'),[file(0),invalid,file(2)]);
check(al.files[1].read_error==='invalid_case_utf8'&&find('.alqueue .broken')&&!find('.alqueue').textContent.includes('PRIVATE'),'read-failure');
identify();click('#alApprove');
const oldList=al.files,stale=item(1);
await selectFiles(item(1),[]);
check(al.approved&&al.files===oldList,'cancel');
const fix=file(1);
await selectFiles(item(1),[fix]);
check(!al.approved&&find('#alRun').disabled&&al.files[1].caseId==='SYN-B'&&
 al.files[0]===oldList[0]&&al.files[2]===oldList[2]&&al.design_id==='SYN-清单'&&al.version==='vB'&&al.point_id==='P1','swap-one');
await selectFiles(stale,[invalid]);
check(al.files[1].caseId==='SYN-B','stale-picker');
await selectFiles(item(1),[file(0)]);
check(find('.alqueue').textContent.includes('重名'),'same-id');
await selectFiles(item(1),[fix]);
click('#alApprove');await selectFiles(item(1),[fix]);
check(!al.approved&&al.current.ref.run_id===ref,'repeat-file');
const ids=al.files.map(x=>x.sha256);
check(alRequestSize()===alEncoder.encode(JSON.stringify({action:'run',confirmed:true,design_id:al.design_id,version:al.version,
 point_id:al.point_id,cases:al.files.map(x=>({text:x.text,sha256:x.sha256}))})).length,'exact-size');
click('#alApprove');click('#alRun');
await wait(()=>!al.busy&&al.current.ref.run_id!==ref,'second-run');
const saved=al.current;
check(saved.counts.archived===3&&saved.cases.every((c,i)=>c.input_sha256===ids[i]&&c.sequence===i+1)&&
 al.history.some(r=>r.ref.run_id===ref),'preserve-hashes');
// 换稿时仍可查看归档结论。逐项对照只使用本页的标识和输入摘要。
{
 const pending=i=>find('[data-al-pending="'+i+'"]');
 const prior=i=>find('[data-al-archived="'+i+'"]');
 const jump=i=>prior(i).querySelector('button');
 const source=window.fetch;
 let calls=0;
 window.fetch=(...args)=>{calls++;return source(...args)};
 check(find('#alPendingMatch').textContent.includes('3 份相同')&&
  find('#alArchiveMatch').textContent.includes('仅属本次归档'),'match-all');
 const before=jump(0);
 await selectFiles(item(0),[new File([alDemo(0,53.333333333333336)],'case.json')]);
 before.click();
 check(!find('.alentry details[open]')&&pending(0).textContent.includes('文件不同')&&
  prior(0).textContent.includes('文件不同')&&prior(0).closest('article').textContent.includes('BLOCK')&&
  find('#alArchiveMatch').textContent.includes('1 份不同'),'pending-edited');
 const version=find('#al_version'),staleJump=jump(0);
 version.focus();change(version,'vC');staleJump.click();
 check(!find('.alentry details[open]')&&!jump(0)&&document.activeElement===version&&
  find('#alArchiveMatch').textContent.includes('版本与归档不同')&&find('#alArchiveMatch').textContent.includes('仍可对比两轮'),'scope-reset');
 change(version,'vB');
 await selectFiles(item(0),[new File(['\ufeff'+alDemo(0,50)],'case.json')]);
 check(pending(0).textContent.includes('文件不同'),'bom');
 await selectFiles(item(0),[file(0)]);
 await selectFiles(item(1),[file(0)]);
 check(!jump(0)&&!jump(1)&&pending(1).textContent.includes('重名')&&jump(2),'duplicate');
 const mixed=String.raw`{"case_id":"SYN-A","case_\u0069d":"SYN-B","schema":"1.0","params":{},"limits":{}}`;
 await selectFiles(item(1),[new File([mixed],'case.json')]);
 check(!jump(1)&&jump(0)&&al.files[1].text===mixed&&!al.files[1].caseId&&
  pending(1).textContent.includes('重复'),'ambiguous-key');
 const nested=String.raw`{"case_\u0069d":"SYN-B","note":"\"case_id\"","items":[{"case_id":"SYN-A"}]}`;
 await selectFiles(item(1),[new File([nested],'case.json')]);
 check(jump(1)&&al.files[1].caseId==='SYN-B','nested-key');
 await selectFiles(item(1),[file(1)]);
 check(!calls&&!al.approved&&al.current===saved,'local-only');
 window.fetch=source;
}
click('#alApprove');await selectFiles(item(1),[invalid]);
check(al.files[1].read_error==='invalid_case_utf8'&&!al.files[1].text&&!al.approved,'reject-replacement');
check(find('[data-al-pending="1"]').textContent.includes('读取失败')&&
 !find('[data-al-archived="1"] button'),'unreadable');
click('[data-al-drop="1"]');
check(al.files.length===2&&al.files[1].sha256===ids[2]&&al.current===saved,'compact');
check(find('[data-al-pending="1"]').textContent.includes('归档 #3')&&
 find('[data-al-archived="2"]').textContent.includes('序号变更')&&
 !find('[data-al-archived="1"] button'),'moved-by-id');
click('[data-al-archived="2"] button');
await wait(()=>find('[data-al-raw="1"]').textContent===al.files[1].text,'show-pending');
check(document.activeElement===find('[data-al-pending="1"]').closest('summary')&&
 !al.approved&&find('#alRun').disabled,'pending-focus');
click('[data-al-drop="1"]');click('[data-al-drop="0"]');
check(!al.files.length&&find('#alApprove').disabled&&find('#alRun').disabled&&!find('#alBytes')&&!find('#alArchiveMatch')&&!find('[data-al-archived]'),'empty-queue');
{

const put=(el,data)=>{
 const files=new DataTransfer();
 files.items.add(new File([alDemo(data,50)],'case.json'));
 el.files=files.files;el.dispatchEvent(new Event('change',{bubbles:true}));
};
const tick=el=>{el.checked=true;el.dispatchEvent(new Event('change',{bubbles:true}))};
mcDoc={file_sha256:'a'.repeat(64),targets:[]};
put(find('#alFiles'),0);
await wait(()=>!al.busy,'initial');
for(const [k,v] of Object.entries({design_id:'SYN-A',version:'v1',point_id:'fixed'}))change(find('#al_'+k),v);
const live=()=>[find('#alAttach'),find('#alApprove'),find('#al_version')];
const late=([a,b,v])=>{tick(a);tick(b);change(v,'unexpected');tick(b)};
const clear=()=>!al.attached&&!al.approved&&!find('#alAttach').checked&&!find('#alApprove').checked&&find('#alRun').disabled&&al.version==='v1';
const old=live();
tick(old[0]);tick(old[1]);
const originalHash=alHash;
let resume;
alHash=async bytes=>{await new Promise(resolve=>{resume=resolve});return originalHash(bytes)};
put(find('[data-al-one]'),1);
await wait(()=>resume&&al.busy,'delayed');
late(old);alHash=originalHash;resume();
await wait(()=>!al.busy,'released');
const busySafe=clear();
change(find('#al_version'),'v1');
const last=live();
tick(last[0]);tick(last[1]);put(find('[data-al-one]'),2);
await wait(()=>!al.busy,'newest');
late(last);
const detachedSafe=clear();
check(busySafe===true&&detachedSafe===true,'late-results');

 mcDoc=null;
}
"""
_INSPECT = r"""
await wait(()=>find('#drBody'),'ready');
click('#tabs [data-v="6"]');
const raw=(id)=>({...JSON.parse(alDemo(0,50)),case_id:id});
const noLimit=raw('no-limit');delete noLimit.limits;
const duplicate=JSON.stringify(raw('dup-nested')).replace('"Tw":50','"Tw":40,"Tw":50');
const entries=[
 JSON.stringify(raw('ready')),
 JSON.stringify({...raw('report'),engineering_audit:{status:'PASS'}}),
 JSON.stringify({...raw('wrong-schema'),schema:'0.9'}),
 JSON.stringify(noLimit),
 duplicate,
 JSON.stringify({...raw('preview'),preview_version:1}),
];
const send=window.fetch,posts=[];
const ask=(url,options)=>{posts.push(JSON.parse(options.body));return send(url,options)};
window.fetch=ask;
const put=async(s,texts)=>{
 const dt=new DataTransfer();
 for(const text of texts)dt.items.add(new File([text],'synthetic.json'));
 const input=find(s);input.files=dt.files;input.dispatchEvent(new Event('change',{bubbles:true}));
 await wait(()=>!al.busy,'files');
};
const cell=i=>find('[data-al-format="'+i+'"]');
const checkNow=async()=>{
 click('#alInspect');await wait(()=>!find('#alInspect').disabled,'format');
};
const note=()=>find('#alInspectNote').textContent;
await put('#alFiles',entries);
check(!posts.length&&cell(0).hidden&&!al.approved&&!al.current,'no-auto');
await checkNow();
check(posts.length===1&&posts[0].action==='inspect_inputs'&&Object.keys(posts[0]).length===2&&
 !al.approved&&!al.current&&find('#alRun').disabled&&note().includes('1 / 6'),'inspect-only');
['格式可送审','正式输入','schema','limits','重复键','正式输入'].forEach((v,i)=>{
 check(!cell(i).hidden&&cell(i).textContent.includes(v),'inspect-row');
});
click('#alInspectGo');
check(document.activeElement===find('[data-al-swap="1"]'),'locate-rejected');
const original=await alPost(posts[0]);
for(const alter of [
 d=>{d.request_sha256='0'.repeat(64)},d=>d.cases.reverse(),d=>d.cases.pop(),
 d=>{d.cases[0].input_sha256=d.cases[1].input_sha256},d=>{d.cases[0].case_id='other'},
 d=>{d.cases[0].failure=null;d.cases[1].failure=null},
 ...[1,2,3,5].map(i=>d=>{
  const id=JSON.parse(entries[i]).case_id;
  check(!!id&&id===al.files[i].caseId&&d.cases[i].failure.code==='not_formal_case','fixture-id');
  d.cases[i].case_id=id;d.cases[i].failure=null;
 }),
 d=>{d.cases[1].failure.code='unknown-private-code'}
]){
 const data=structuredClone(original);alter(data);
 window.fetch=async()=>({ok:true,json:async()=>data});
 await checkNow();
 check(cell(0).hidden&&cell(1).hidden&&!note().includes('unknown-private-code')&&note().includes('不符'),'mismatch');
}
let resume;
window.fetch=()=>new Promise(resolve=>{resume=()=>resolve({ok:true,json:async()=>original})});
const stale=find('#alInspect');
const delayed=stale.onclick();
await wait(()=>resume&&stale.disabled,'delay');
await put('[data-al-one="0"]',[entries[1]]);
resume();await delayed;
window.fetch=ask;stale.click();
check(cell(0).hidden&&!note()&&posts.length===2,'discard-late');
await put('#alFiles',[entries[0],entries[0],entries[2]]);
await checkNow();
check([0,1].every(i=>cell(i).textContent.includes('重复'))&&note().includes('0 / 3'),'both-duplicate');
click('[data-al-drop="0"]');
check(cell(0).hidden&&!note(),'drop-stale');
await checkNow();
check(note().includes('1 / 2')&&cell(0).textContent.includes('格式可送审'),'recheck');
await put('#alFiles',entries);
for(const [k,v] of Object.entries({design_id:'SYN',version:'v1',point_id:'P'}))change(find('#al_'+k),v);
window.fetch=async()=>({ok:false,json:async()=>({error:'invalid_audit_request'})});
await checkNow();
window.fetch=ask;
check(!al.approved&&!al.current&&cell(0).hidden&&note().includes('服务版本')&&!note().includes('旁证')&&posts.every(x=>x.action==='inspect_inputs'),'error-no-archive');
click('#alApprove');click('#alRun');await wait(()=>!al.busy,'run');
const r=al.current;
check(r?.counts.archived===1&&r.counts.failed===5&&r.cases[0].engineering_status==='BLOCK','counts');
check(r.cases.slice(1).every((c,i)=>c.failure.stage==='input'&&!c.case_id&&c.input_sha256===al.files[i+1].sha256&&
 c.failure.code===(i===3?'invalid_case_json':'not_formal_case')),'reasons');
check(!find('[data-al-archived="4"] button')&&!al.approved,'no-false-pair');
check(posts.filter(x=>x.action==='run').length===1,'manual-only');
"""
_TRACE = r"""
await wait(()=>find('#drBody'),'ready');
click('#tabs [data-v="6"]');
const [a,b]=__REFS__;
await alTask(()=>alOpen(a));
const old=find('[data-al-report="2"]'),oldRev=find('[data-rv-start="2"]');
await alTask(()=>alOpen(b));
check(al.diff&&al.current.ref.run_id===b.run_id,'compare');
check(document.activeElement===find('#alResultTitle'),'landing-results');
const pair=al.diff,now=al.current,base=al.base;
const fetchReal=window.fetch;
for(const patch of [
 r=>{r.ref=a},r=>{r.cases[2].sequence=1},r=>{r.cases[0].sequence=3},
 r=>{r.report_view_sha256.pop()},r=>{r.report_view_sha256[1]=r.report_view_sha256[0]}
]){
 const run=structuredClone(now);patch(run);
 window.fetch=async()=>({ok:true,json:async()=>({run})});
 await alTask(()=>alOpen(b));window.fetch=fetchReal;
 check(al.error&&al.current===now&&al.diff===pair,'receipt-swap');
}
const idx=pair.data.entries.findIndex(e=>e.before?.case_id==='T04');
const button=side=>'[data-al-pair="'+idx+'"][data-al-side="'+side+'"]';
const left=button('before'),right=button('after');
const entry=pair.data.entries[idx];
// 前四条是录入依据，实际温度变化必须先可见。展开明细不重新读归档。
{
 const panel=find('[data-al-changes="'+idx+'"]');
 const first=panel?.querySelector('tbody tr');
 check(first?.cells[0].textContent==='reported.Tw'&&first.cells[1].textContent==='50'&&
  first.cells[2].textContent==='50.15'&&panel.textContent.includes('另有 4 处'),'input-priority');
 const extra=panel.querySelector('[data-al-group="1"]');
 check(extra?.textContent.includes('口径与证据')&&!extra.querySelector('tbody'),'proof-closed');
 extra.querySelector('summary').click();
 await wait(()=>extra.querySelectorAll('tbody tr').length===4,'proof-details');
 check(extra.textContent.includes('SYN-Pcu-vA')&&extra.textContent.includes('SYN-Pcu-vB'),'proof-detail-sides');
 extra.open=false;
 // 缺键和显式值不合并。转义路径不能折成另一条路径，也不能注入标记。
 const fake=document.createElement('div');
 const row=(path,before,after)=>({path:'/input/fields/'+path,before,after,before_present:true,after_present:true});
 const changes=[row('audit_draft/fields/reported.Tw/value','40','50'),row('limits/Tw_max',0,null),
  {...row('reported/Tw_unc',null,0),before_present:false},row('params/Pcu/unit','W','kW'),
  row('params/a~1b~0c/verified',false,true),row('custom/<br>','','<b>')];
 const sample={...entry,changes};
 const renderGroup=()=>{fake.innerHTML=alChange(sample,idx);return fake.querySelector('.alDelta')};
 const primary=renderGroup(),tr=primary?.querySelectorAll('tbody tr');
 check(tr?.length===3&&tr[0].cells[1].textContent==='0'&&tr[0].cells[2].textContent==='null'&&
  tr[1].cells[1].textContent==='无此项'&&tr[1].cells[2].textContent==='0'&&
  tr[2].cells[2].textContent==='"kW"','input-side-values');
 const groups=alDeltaGroups(sample);
 fake.innerHTML=alDeltaTable([...groups[1],...groups[2]],'合成');
 check(fake.textContent.includes('params["a/b~c"].verified')&&fake.textContent.includes('false')&&
  fake.textContent.includes('audit_draft.fields["reported.Tw"].value')&&!fake.querySelector('b,br'),'input-path');
 // 仅换依据时，整数转成浮点的记录也可能出现。显示相同的路径保留并后置。
 const same=Array.from({length:4},(_,i)=>row('params/part'+i+'/value',i,i));
 sample.changes=[...same,row('reported/Tw',50,53.33),
  {...row('params/Rrs',null,{value:1.1,unit:'K/W',source:'A'.repeat(160)}),before_present:false}];
 const front=renderGroup();
 check(front.querySelector('tbody th').textContent==='reported.Tw'&&front.textContent.includes('显示值相同')&&
  front.textContent.includes('1.1 K/W')&&front.querySelector('td details'),'numeric-order');
 sample.changes=[row('audit_draft/fields/params.Pcu/csv/origin/status','unknown','export_recalculation'),
  row('audit_draft/fields/params.Pcu/csv/result_origin','unknown','export_recalculation')];
 check(renderGroup().querySelector('tbody th').textContent.endsWith('.csv.result_origin'),'csv-source');
 sample.coverage_events=[{code:'anomaly_resolution_needs_review',path:'/checks/I1_thermal_kcl',reason:'input_basis_weakened'}];
 sample.basis_changes=[{check:'I1_thermal_kcl',field:'Tref',kind:'strengthened',
  before:{source:'default',effective:20,unit:'C'},after:{source:'explicit',effective:20,unit:'C'}}];
 renderGroup();
 check(fake.querySelector('.basis37')&&fake.querySelector('.alpill.alwarn')?.textContent==='异常消除待核实','review-preserved');
 // 在内存对照副本上测试第 4、28、29 项的边界，之后恢复实际归档。
 const later={...entry,changes:Array.from({length:29},(_,i)=>row('params/part'+i+'/value',0,i+1))};
 pair.data.entries[idx]=later;render();
 const pages=find('[data-al-changes="'+idx+'"] [data-al-group="0"]');
 pages.querySelector('summary').click();
 await wait(()=>pages.querySelectorAll('tbody tr').length===24,'first-page');
 const [prev,next]=pages.querySelectorAll('.alPages button');
 check(prev.disabled&&!next.disabled&&pages.querySelector('tbody th').textContent==='params.part4.value','first-item');
 next.click();
 check(next.disabled&&!prev.disabled&&pages.querySelectorAll('tbody tr').length===1&&
  pages.querySelector('tbody th').textContent==='params.part28.value','last-item');
 prev.click();
 check(pages.querySelectorAll('tbody tr').length===24,'previous-page');
 pair.data.entries[idx]=entry;render();
 sample.engineering_comparability='operating_context_changed';
 check(!renderGroup(),'input-context');
}
for(const patch of [
 t=>{t.case_id='T10';t.archive_status='failed';t.engineering_status=null},
 t=>{t.archive_status='failed'},t=>{t.case_sequence=1},t=>{t.sequence=3}
]){
 const wrong=structuredClone(entry);
 patch(wrong.after);pair.data.entries[idx]=wrong;render();
 check(!find(left)&&!find(right)&&find('#alResult').textContent.includes('归档关联不符'),'wrong-side');
}
pair.data.entries[idx]=entry;render();
check(find(left)?.textContent.includes('#2')&&find(right)?.textContent.includes('#3'),'pair-index');
check(document.querySelectorAll('.alTrace button').length===11&&!find('[data-al-report="2"]'),'unpaired');
old.click();oldRev.click();
check(!al.busy&&!find('#rvDialog')&&view===6,'detached');
const stale=find(right);
click('#alDemo1');
await wait(()=>!al.busy&&al.files.length===3,'pending');
const pending=al.files;
stale.click();
check(!al.busy&&view===6,'stale');
const item=()=>D.cases[caseIndex],reportReady=()=>view===0&&!al.busy&&!pcState.waiting;
const selected=(ref,n,value)=>{
 const origin=rvOrigins.get(item());
 return item().case_id==='T04'&&item().engineering_audit.original_input.reported.Tw===value&&
  origin?.run.ref.run_id===ref.run_id&&origin.sequence===n&&
  find('.sourceBar').textContent.includes(ref.run_id.slice(0,8)+' · #'+n);
};
click(left);
await wait(reportReady,'open-left');
check(selected(a,2,50)&&find('#alBack').textContent==='返回两轮对比','origin-left');
// 当前读到的是原轮第 2 案。直达原始申报时清空筛选，不能从其他同名来源猜值。
{
 const strip=find('.thermalstrip');
 check(strip&&strip.querySelectorAll('button[data-raw]').length===1&&
  strip.textContent.includes('比较用不确定度')&&!strip.textContent.includes('申报不确定度'),'no-false-unc');
 change(find('#rawFilter'),'ignore-this-row');
 click('.thermalstrip [data-raw="reported.Tw"]');
 check(document.activeElement?.dataset.path==='reported.Tw'&&!find('#rawFilter').value&&
  !document.activeElement.hidden&&document.activeElement.cells[1].textContent.includes('50'),'direct-declared');
 const core=item().engineering_audit;
 const node={declared:true,status:'EXECUTED',source_paths:['params.Tr','reported.Tw','meta.Tr','limits.Tr','params.Tr','reported.Tr']};
 const decl=(path,record=0)=>({path,record});
 const fake={original_input:{params:{Tr:{value:55,unit:'C'},Tr_uncertainty:{value:0,unit:'K'}},meta:{Tr:55},
  reported:{Tw:55,Tr:56,Tr_unc:0},_ai_reported:{Tr_unc:0},limits:{Tr:55}},
  declarations:{Tr_unc:[decl('params.Tr_uncertainty',{value:0,unit:'K'}),decl('_ai_reported.Tr_unc'),
   decl('reported.Tr_unc'),decl('meta.Tr_unc'),decl('limits.Tr_unc'),decl('reported.Tr_unc'),decl('private')]},
  checks:[{check:'I1_thermal_kcl',executed:true,status:'PARTIAL',nodes:{Tr:node},
   evidence:{declared_uncertainty_K:{Tr:0},comparison:{Tr_reported_C:55,Tr_residual_K:1,Tr_exceeded:true}}}]};
 const staging=document.createElement('div');
 staging.innerHTML=thermalStrip(fake);
 const links=[...staging.querySelectorAll('[data-raw]')].map(el=>el.dataset.raw);
 check(links.join('|')==='params.Tr|params.Tr_uncertainty|_ai_reported.Tr_unc|reported.Tr_unc'&&
  staging.textContent.includes('申报不确定度')&&staging.querySelector('.excess'),'source-alias-zero');
 const probe=fake.checks[0];
 const val=(value,unit)=>({value,unit});
 node.source_paths=['params.Tr','reported.Tr','_ai_reported.Tr'];
 const alias={params:{Tr:val(55,'℃')},reported:{Tr:'55.0',Tr_unc:'0.00'},
  _ai_reported:{Tr:val('5.5e1',' °C '),Tr_uncertainty:val(0,'K')}};
 const ok={original_input:alias,declarations:{Tr_unc:[decl('reported.Tr_unc','0.00'),decl('_ai_reported.Tr_uncertainty',val(0,'K'))]}};
 check(thermalSourceLinks(ok,probe,'Tr').split('data-raw').length===4&&
  thermalSourceLinks(ok,probe,'Tr',true).split('data-raw').length===3,'source-legacy');
 for(const bad of [false,' ','0x0',null,[],{value:0},val(0,'C'),val(false,'K')]){
  for(const [input,record] of [[bad,0],[0,bad]]){
   const wrong={original_input:{reported:{Tr_unc:input}},declarations:{Tr_unc:[decl('reported.Tr_unc',record)]}};
   check(!thermalSourceLinks(wrong,probe,'Tr',true),'source-unit');
  }
 }
 const mixed={original_input:{reported:{Tr:55,Tr_unc:0}},declarations:{
  Tr:[{path:'reported.Tr',record:55,implicit_unit:'K'}],
  Tr_unc:[{path:'reported.Tr_unc',record:0,implicit_unit:'C'}]}};
 check(!thermalSourceLinks(mixed,probe,'Tr')&&!thermalSourceLinks(mixed,probe,'Tr',true),'swapped-implicit');
 mixed.declarations.Tr[0].implicit_unit='℃';mixed.declarations.Tr_unc[0].implicit_unit='K';
 check(thermalSourceLinks(mixed,probe,'Tr')&&thermalSourceLinks(mixed,probe,'Tr',true),'valid-implicit');
 for(const unit of ['C','°C','°c','c','℃']){
  const raw={original_input:{reported:{Tr:val(55,unit)}}};
  check(thermalSourceLinks(raw,probe,'Tr').includes('reported.Tr'),'source-degrees');
 }
 node.status='SKIPPED';
 check(!thermalStrip(fake).includes('data-raw'),'skipped-no-jump');
 node.status='EXECUTED';
 check(!thermalStrip({...fake,original_input:null}).includes('data-raw')&&
  !thermalStrip({...fake,checks:[{...fake.checks[0],executed:false}]}),'no-unbound-jump');
 const actual=core.checks.find(x=>x.check==='I1_thermal_kcl');
 check(!thermalSourceLinks(core,actual,'Ts'),'no-ts-link');
}

const edit=find('[data-rv-start]');
edit.click();
await wait(()=>find('#rvPreview'),'revision');
const field='[data-rv-field="reported.Tw"]';
click(field);
check(find('.rvFocus').textContent.includes('50')&&find('#rvDialog').textContent.includes('vA'),'revision-left');
click('#rvClose');
click('#alBack');
edit.click();
check(!find('#rvDialog')&&al.files===pending&&al.current===now&&al.base===base&&al.diff===pair&&
 document.activeElement===find(left),'back');
const previous=item();
const read=async(ref,sequence)=>alPost({action:'report',ref,sequence,report_format:'json_text'});
const oldDoc=await read(a,3),newDoc=await read(b,1);
check(oldDoc.binding.case_hash===newDoc.binding.case_hash&&
 oldDoc.binding.report_view_sha256!==newDoc.binding.report_view_sha256,'equal-engineering');
window.fetch=async()=>({ok:true,json:async()=>({...newDoc,report_json:oldDoc.report_json})});
click('[data-al-report="1"]');
await wait(()=>!al.busy,'same-hash');
window.fetch=fetchReal;
check(view===6&&al.error&&al.message.includes('不符')&&item()===previous,'different-doc');
const first=await read(a,2),second=await read(b,3);
for(const corrupt of [
 x=>Object.assign(x,first),x=>{x.report_json=first.report_json},x=>{x.binding.ref.sha256=a.sha256},
 x=>{x.binding.report_view_sha256=first.binding.report_view_sha256},x=>{x.binding.sequence=2},x=>{x.binding.input_sha256=first.binding.input_sha256},
 x=>{x.report_json+=' '},x=>{delete x.binding},
]){
 const data=structuredClone(second);corrupt(data);
 window.fetch=async()=>({ok:true,json:async()=>data});
 click(right);
 await wait(()=>!al.busy,'rejected');window.fetch=fetchReal;
 check(view===6&&al.error&&al.message.includes('不符')&&item()===previous&&al.current===now,'mismatch');
}
let resume;
window.fetch=(...args)=>new Promise(resolve=>{resume=()=>resolve(fetchReal(...args))});
click(right);
await wait(()=>resume&&al.busy,'request');
click('#tabs [data-v="0"]');
click('#tabs [data-v="6"]');
window.fetch=fetchReal;resume();
await wait(()=>!al.busy,'released');
check(view===6&&item()===previous&&al.diff===pair,'late');
click(right);
await wait(reportReady,'open-right');
check(selected(b,3,50.15),'origin-right');
click('#alBack');
check(al.files===pending&&al.current===now&&al.diff===pair&&document.activeElement===find(right),'queue');
// 同一案的铜耗和案例哈希都相同，证据按当前归档取，不能沿用另一轮。
const proofIndex=pair.data.entries.findIndex(e=>e.before?.case_id==='T10');
for(const [side,match,other] of [['after','SYN-CU-vB','SYN-CU-vA'],['before','SYN-CU-vA','SYN-CU-vB']]){
 click('[data-al-pair="'+proofIndex+'"][data-al-side="'+side+'"]');
 await wait(reportReady,'proof-open');
 const row=find('#original tr[data-path="params.Pcu"]'),filter=find('#rawFilter');
 check(item().case_id==='T10'&&row.cells[1].textContent.includes('10 W')&&
  row.textContent.includes('P40-synthetic')&&row.textContent.includes(match)&&
  !row.textContent.includes(other)&&!filter.value,'proof-origin');
 change(filter,match);check(!row.hidden,'proof-current');
 change(filter,other);check(row.hidden,'proof-other');
 click('#alBack');
}
// 通过案例索引与对比索引跳转。两轮方法的证据按钮要指向相应归档的申报原值。
{
 click('[data-al-jump="case-0"]');
 check(document.activeElement.id==='al-case-0'&&document.activeElement.textContent.includes('T10'),'case-index');
 click('[data-al-jump="diff"]');
 check(document.activeElement.id==='al-diff','diff-index');
 const missing=pair.data.entries.findIndex(e=>e.comparison==='unpaired'&&e.before?.[0]?.case_id==='T01');
 const jump='[data-al-jump="pair-'+missing+'"]';
 check(find(jump)?.textContent.includes('T01失去覆盖 · 本轮无对应记录'),'missing-index');
 click(jump);
 const uncovered=document.activeElement;
 check(uncovered.id==='al-pair-'+missing&&uncovered.querySelectorAll('.alTrace button').length===1&&
  uncovered.querySelector('[data-al-side="before"]')?.textContent.includes('#4')&&!uncovered.querySelector('.alok'),'missing-card');
 for(const patch of [e=>e.coverage_events=[],e=>e.after=[...e.before,...e.before],e=>e.comparison='duplicate_identity']){
  const copy=structuredClone(pair);patch(copy.data.entries[missing]);
  check(!alReviewIndex(copy).includes('pair-'+missing+'"'),'ambiguous-index');
 }
 for(const id of ['SYN-METHOD','SYN-LOAD']){
  const j=pair.data.entries.findIndex(e=>e.before?.case_id===id);
  const e=pair.data.entries[j],method=id==='SYN-METHOD';
  click('[data-al-jump="pair-'+j+'"]');
  const card=document.activeElement;
  check(card.id==='al-pair-'+j&&card.textContent.includes('BLOCK → PASS')&&!card.querySelector('.alok'),'jump-review');
  if(method){
   const note=card.querySelector('.alAttribution')?.textContent;
   check(note?.includes('实测 (measured) → 解析计算 (analytic)')&&note.includes('reported.Tw.palette.method'),'show-method');
   const bad=structuredClone(e.coverage_events);
   bad[0].measurement_basis_changes=[{before:[{path:'/input/reported/Tw/palette/method',value:'<secret>'}],
    after:[{path:'/input/reported/custom/palette/method',value:'<secret>'}]}];
   check(!alEvidenceNote(bad).includes('secret')&&!alEvidenceNote(bad).includes('custom'),'method-whitelist');
   const tags=(path,value)=>({path:'/input/'+path,value});
   const verify=[{code:'anomaly_resolution_needs_review',measurement_basis_changes:[
    {before:[tags('limits/temperature_type','mean')],after:[tags('reported/Tw/palette/temp_basis','hotspot')]},
    {before:[tags('audit_draft/fields/reported.Tw/method','measured')],after:[]},
    {before:[tags('reported/Tw/palette/dim','2D')],after:[tags('reported/Tw/palette/dim','3D')]}
   ]}];
   const text=alEvidenceNote(verify);
   check(text.includes('limits.temperature_type')&&text.includes('实测 (measured) → 未列出声明')&&text.includes('2D → 3D'),'proof-sources');
   const panel=alContextPanel(['/reported/Tw/node_id','/reported/Tw/palette/method'],{reported:{Tw:{value:1,node_id:'X'}}});
   check(panel.includes('data-al-full')&&panel.includes('本案未记录')&&panel.includes('data-raw="reported.Tw"'),'proof-links');
  }else check(card.querySelector('.alContext')?.textContent.includes('reported.Tw.palette.load_case')&&
   !card.querySelector('.alDelta')&&card.textContent.includes('负载工况'),'show-conflict');
  if(!method){
   const targets=alPairTargets(pair,e);
   const copy={...e,comparison:'same_engineering'};
   check(alContextPaths(copy,targets).includes('/reported/Tw/palette/load_case'),'same-context');
   // 冲突集合含有未改动的铜耗，只突出两份报告都明确声明且确有变化的绕组温度。
   const repeated={...copy,engineering_comparability:'operating_context_changed',comparability_paths:['/load_case','/meta']};
   const unchanged={load_case:'peak',meta:{load_case:'continuous'}};
   const recorded=alLoadRows(repeated.comparability_paths,unchanged,structuredClone(unchanged));
   for(const comparability_paths of [['/meta'],repeated.comparability_paths]){
    const explanation=alChange({...repeated,comparability_paths},j);
    check(explanation.includes('请核对负载工况')&&!explanation.includes('工况有变化')&&
     explanation.includes('仅核对输入和执行记录')&&recorded.split('声明相同').length===3&&!recorded.includes('声明变化'),'load-replay');
   }
   const loadPanel=card.querySelector('[data-al-load]');
   const result=loadPanel.querySelector('[role="status"]'),toggle=()=>loadPanel.querySelector('summary').click();
   const replies=new Map();
   window.fetch=async(url,opt)=>{
    const req=JSON.parse(opt.body);
    check(req.action==='report'&&req.report_format==='json_text','load-readonly');
    const r=await fetchReal(url,opt),data=await r.json();
    replies.set(req.ref.run_id,data);
    return {ok:r.ok,json:async()=>data};
   };
   toggle();await wait(()=>result.querySelector('li'),'load-pair');
   window.fetch=fetchReal;
   const rows=[...result.querySelectorAll('li')];
   check(replies.size===2&&rows[0].textContent.includes('reported.Tw.palette.load_case')&&
    rows[0].textContent.includes('连续 (continuous) → 峰值 (peak)')&&
    rows.filter(x=>x.textContent.includes('声明变化')).length===1&&
    rows.some(x=>x.textContent.includes('params.Pcu')&&x.textContent.includes('声明相同'))&&!result.querySelector('.alok'),'load-changed');
   const meta=alLoadRows(['/meta','/load_case','/custom'],{meta:{note:'<secret>'},load_case:'rated'},
    {meta:{note:'<other>'},load_case:'short_circuit'});
   check(meta.includes('额定 (rated) → 短路 (short_circuit)')&&meta.includes('待核实')&&
    !meta.includes('custom')&&!meta.includes('secret')&&!meta.includes('other'),'load-enums');
   for(const v of [null,'continuous','<secret>',{value:'peak'},['peak']]){
    const text=alLoadRows(['/meta'],{meta:{load_case:'continuous'}},{meta:{load_case:v}});
    check(!text.includes('声明变化')&&!text.includes('secret')&&
     text.includes(v==='continuous'?'声明相同':'待核实'),'load-unknown');
   }
   // 两侧不能串案。折叠或重开时，前次迟到的成功响应不可覆盖当前的错配提示。
   const closeLoad=async()=>{toggle();await wait(()=>!result.textContent,'load-closed')};
   await closeLoad();
   let delayed=0,releaseLoad;
   const holdLoad=new Promise(resolve=>{releaseLoad=resolve});
   window.fetch=async(url,opt)=>{
    const data=replies.get(JSON.parse(opt.body).ref.run_id);delayed++;await holdLoad;
    return {ok:true,json:async()=>data};
   };
   toggle();await wait(()=>delayed===2,'hold-load');
   await closeLoad();
   window.fetch=async()=>({ok:true,json:async()=>replies.get(a.run_id)});
   toggle();await wait(()=>result.textContent.includes('未能同时核实'),'load-swapped');
   window.fetch=fetchReal;releaseLoad();await new Promise(resolve=>setTimeout(resolve,80));
   check(!result.querySelector('li')&&result.textContent.includes('未能同时核实')&&
    al.current===now&&al.diff===pair&&!al.busy,'load-late');
   await closeLoad();
   const seq=targets.after.sequence;
   check(alLoadConflict(now.cases[seq-1]).includes('/reported/Tw/palette/load_case')&&
    find('[data-al-report="'+seq+'"]').closest('article').textContent.includes('工况声明冲突'),'first-warning');
   const claimKey='[data-al-claims="'+seq+'"]';
   const claims=find(claimKey),out=claims.querySelector('[role="status"]');
   const switchClaims=()=>claims.querySelector('summary').click();
   check(!claims.open&&!out.textContent&&!find('[data-al-claims="2"]'),'single-idle');
   const calls=[];
   window.fetch=async(url,opt)=>{
    const req=JSON.parse(opt.body);calls.push(req);
    return fetchReal(url,opt);
   };
   switchClaims();await wait(()=>out.querySelector('li')||out.textContent.includes('未能核实'),'single-claims');
   window.fetch=fetchReal;
   check(calls.length===1&&calls[0].action==='report'&&calls[0].sequence===seq&&
    seq!==now.cases[seq-1].entry&&calls[0].ref.run_id===b.run_id,'single-sequence');
   const fields=[...out.querySelectorAll('li')];
   check(fields.some(x=>x.textContent.includes('params.Pcu')&&x.textContent.includes('连续 (continuous)'))&&
    fields.some(x=>x.textContent.includes('reported.Tw')&&x.textContent.includes('峰值 (peak)'))&&
    !out.querySelector('.alok')&&!out.textContent.includes('SYN-LOAD'),'single-values');
   const original={meta:{load_case:'peak',note:'private'},load_case:'continuous'};
   for(const doc of [null,{}, {...original,load_case:'peak'},{...original,load_case:['continuous']},
    {...original,load_case:'private'},{...original,reported:{Tw:{palette:{load_case:'peak'}}}}]){
    check(!alSingleLoads(doc,['/meta','/load_case']),'single-incomplete');
   }
   check(alSingleLoads(original,['/meta','/load_case']).length===2&&
    !alSingleLoads(original,['/meta','/params/Pcu/palette/load_case'])&&
    !alSingleLoads(original,['/meta','/meta'])&&!alSingleLoads(original,['/meta','/private']),'single-paths');
   const retract=async()=>{switchClaims();await wait(()=>!out.textContent,'single-close')};
   const stale=out.querySelector('button');
   await retract();
   let sent=false,releaseSingle;
   const holdSingle=new Promise(resolve=>{releaseSingle=resolve});
   window.fetch=async()=>{sent=true;await holdSingle;return {ok:true,json:async()=>replies.get(b.run_id)}};
   switchClaims();await wait(()=>sent,'single-held');
   await retract();
   window.fetch=async()=>({ok:true,json:async()=>replies.get(a.run_id)});
   switchClaims();await wait(()=>out.textContent.includes('未能核实'),'single-refusal');
   window.fetch=fetchReal;releaseSingle();await new Promise(resolve=>setTimeout(resolve,80));stale.click();
   check(!out.querySelector('li')&&out.textContent.includes('未能核实')&&view===6&&!al.busy,'single-late');
   await retract();
   switchClaims();await wait(()=>out.querySelector('button'),'single-again');
   const jump=[...out.querySelectorAll('button')].find(el=>el.textContent.includes('reported.Tw'));
   jump.click();await wait(reportReady,'single-open');
   check(document.activeElement.dataset.path==='reported.Tw'&&
    document.activeElement.textContent.includes('SYN-LOAD-vB')&&document.activeElement.textContent.includes('load_case=peak'),'single-source');
   click('#alBack');
   check(document.activeElement===find(claimKey+' summary')&&al.diff===pair&&al.current===now,'single-return');
   click('[data-al-report="'+seq+'"]');await wait(reportReady,'open-conflict');
   click('.alContext [data-raw="reported.Tw"]');
   check(document.activeElement.textContent.includes('load_case=peak'),'load-initial');
   click('#alBack');
  }
  for(const side of ['after','before']){
   const key='[data-al-pair="'+j+'"][data-al-side="'+side+'"]';
   click(key);await wait(reportReady,'basis-open');
   click('.alContext [data-raw="reported.Tw"]');
   const row=document.activeElement;
   check(row.dataset.path==='reported.Tw'&&row.textContent.includes(id+(side==='before'?'-vA':'-vB')),'basis-receipt');
   click('#alBack');check(document.activeElement===find(key),'basis-back');
  }
 }
}
// 切换两侧原案，核对限制比较的字段确实指向对应归档的原值。
{
 const j=pair.data.entries.findIndex(e=>e.before?.case_id==='SYN-UNIT');
 const unit=pair.data.entries[j];
 const card=find('[data-al-pair="'+j+'"]').closest('article');
 check(unit.engineering_comparability==='measurement_basis_changed'&&
  card.querySelector('.alContext')?.textContent.includes('params.Pcu.unit')&&
  !card.querySelector('.alDelta')&&card.textContent.includes('失去覆盖'),'context-unit');
 for(const [side,expected] of [['after','10 kW'],['before','10 W']]){
  const key='[data-al-pair="'+j+'"][data-al-side="'+side+'"]';
  click(key);await wait(reportReady,'context-open');
  change(find('#rawFilter'),'unrelated');
  click('.alContext [data-raw="params.Pcu"]');
  const r=document.activeElement;
  check(r.dataset.path==='params.Pcu'&&!r.hidden&&!find('#rawFilter').value&&r.cells[1].textContent===expected,'context-row');
  click('#alBack');
  check(document.activeElement===find(key),'context-back');
 }
 const trusted=alPairTargets(pair,unit);
 // 工况字段、参数别名与同一轮内冲突均有来源入口。未知路径仍整组拒收。
 const declarations=['/cooling','/speed_rpm','/steady','/meta/cooling','/params/ambient_C/value','/meta/point_id',
  '/meta/temperature_type','/limits/temperature_type','/point_id','/meta/operating_point_id','/temperature_type','/meta/operating_point'];
 for(const [comparison,engineering_comparability] of [['input_changed','operating_context_changed'],
  ['same_engineering','operating_context_changed'],['same_engineering','context_unavailable']]){
  const sample={...unit,comparison,engineering_comparability,comparability_paths:declarations};
  const valid=alContextPaths(sample,trusted);
  const panel=alContextPanel(valid,{cooling:'air',point_id:'A',temperature_type:'mean',
   meta:{cooling:'water',point_id:'B',operating_point_id:'B',operating_point:'B',temperature_type:'hotspot'},
   params:{ambient_C:{value:20}},limits:{temperature_type:'mean'}});
  check(['meta.point_id','meta.operating_point_id','meta.operating_point','meta.temperature_type','limits.temperature_type'].every(
   key=>panel.includes('data-raw="'+key+'"'))&&panel.includes('>point_id · 完整输入')&&
   panel.includes('>temperature_type · 完整输入'),'context-identity');
  const displayed=document.createElement('div');displayed.innerHTML=panel;
  check(valid.length===declarations.length&&panel.includes('cooling · 完整输入')&&
   panel.includes('data-raw="meta.cooling"')&&panel.includes('data-raw="params.ambient_C"')&&
   displayed.textContent.includes('speed_rpm · 本案未记录')&&!alContextPanel(valid,undefined,j).includes('data-al-load'),'context-origin');
  for(const p of ['/meta/other','/meta/cooling/tail','/params/cooling/value','/speed_rpm/','/cooling/extra']){
   check(!alContextPaths({...sample,comparability_paths:[...declarations,p]},trusted).length,'context-restricted');
  }
 }
 for(const paths of [undefined,null,'/params/Ta/value',['/params/Ta/value'],['/params/Pcu/unit','/secret'],
  ['/params/other/unit'],['/params/Pcu/palette/custom'],['/params/Pcu/unit/extra'],['<b>untrusted</b>']]){
  const bad={...unit,comparability_paths:paths};
  const html=alChange(bad,j);
  check(!alContextPaths(bad,trusted).length&&!html.includes('class="alContext"')&&
   !html.includes('comparability_paths')&&!html.includes('untrusted'),'context-guard');
 }
 check(!alContextPaths(unit,{...trusted,after:{run:{...now,point_id:'different'}}}).length,'context-point');
}
click('#tabs [data-v="8"]');
const choose=(run,n)=>pcChoices().find(x=>x.r===run&&x.c.sequence===n);
pcPick([choose(base,2),choose(now,3)]);
await wait(()=>!pcState.waiting&&find('[data-pc-report="0"]'),'matrix');
const matrix=pcState.result;
click('[data-pc-report="0"]');
await wait(reportReady,'matrix-open');
check(selected(a,2,50)&&find('#alBack').textContent==='返回方案对比','matrix-source');
click('#alBack');
check(view===8&&pcState.result===matrix,'matrix-back');
window.fetch=async()=>({ok:true,json:async()=>first});
click('[data-pc-report="1"]');
await wait(()=>!pcState.waiting,'matrix-reject');
window.fetch=fetchReal;
check(view===8&&pcState.error&&pcState.notice.includes('不符')&&selectedOrigin(),'matrix-mismatch');
function selectedOrigin(){return rvOrigins.get(item())?.run.ref.run_id===a.run_id}
"""
_BATCH = r"""
await wait(()=>find('#drBody'),'batch-ready');
const item=()=>D.cases[caseIndex];
const realFetch=window.fetch;
let requests=0;
window.fetch=(...args)=>{requests++;return realFetch(...args)};
// 一条旧口径记录无法展示时，前后两份报告及原始序号仍可回查。
click('#tabs [data-v="0"]');
{
 const [block,pass]=JSON.parse(find('#engineering-samples').textContent);
 const invalid=structuredClone(block);
 block.input_sequence=1;invalid.input_sequence=2;invalid.params.Pcu.palette.baseline={source:'SYN-HIDDEN'};
 delete pass.input_sequence;
 const open=async payload=>{
  const el=find('#file'),dt=new DataTransfer();
  dt.items.add(new File([JSON.stringify(payload)],'audit.json'));
  el.files=dt.files;await el.onchange();
 };
 // 两个工况都使用 Pfe。异常的单位、原值与链接只能来自报告明确定位的那一行。
 {
  const data=structuredClone(block),doc=data.engineering_audit.original_input,path='operating_points[1].Pfe';
  const record={value:2,unit:'kW',source:'SYN-HIDDEN'};
  doc.params.Pfe={value:1,unit:'W'};
  doc.operating_points=[{Pfe:{value:1,unit:'W'}},{Pfe:record,x:'SYN-HIDDEN'}];
  const issue={severity:'BLOCK',code:'V1_unit',params:['Pfe'],message:'单位待核',detail:{path,record}};
  data.validation.issues=[issue];
  const inspect=async obj=>{
   await open(obj);
   if(!find('#evidence-0')?.textContent)click('[data-action="issue"][data-v="0"]');
   check(!find('#importNotice').textContent.includes('读取失败'),'point-import');
  };
  await inspect(data);
  const banner=()=>find('aside.caution')?.textContent||'';
  check(banner().includes(path+' · 申报原值 2 kW')&&!banner().includes('params.Pfe'),'point-headline');
  change(find('#rawFilter'),'params.Pfe');click('#evidence-0 [data-raw]');
  const pt=document.activeElement;
  check(pt.dataset.path===path&&pt.textContent.includes('2 kW')&&!pt.textContent.includes('SYN-HIDDEN')&&
   !pt.hidden&&!find('#rawFilter').value&&pt.classList.contains('spot'),'point-focus');
  for(const payload of [
   {path:'operating_points[0].Pfe',record},{path:'operating_points[01].Pfe',record},
   {path:'operating_points[9].Pfe',record},{path:'operating_points[1].x',record},
   {path,record:{value:2,unit:'W'}},{path},{path:'operating_points[1].SYN-HIDDEN',record},{}
  ]){
   issue.detail=payload;
   await inspect(data);
   check(!find('#evidence-0 [data-raw]')&&!banner().includes('申报原值')&&
    !find('tr[data-path^="operating_points"]')&&!find('#evidence-0').textContent.includes('SYN-HIDDEN'),'point-gap');
  }
  doc.params.Pfe.unit='kW';
  issue.detail={path:'params.Pfe',value:1,unit:'kW'};
  await inspect(data);
  check(find('#evidence-0 [data-raw="params.Pfe"]')&&banner().includes('params.Pfe · 申报原值 1 kW'),'point-top');
  delete doc.params.Pfe.unit;issue.detail.unit='';
  await inspect(data);
  check(find('#evidence-0 [data-raw="params.Pfe"]')&&banner().includes('单位未填'),'point-missing-unit');
  // 同名键不能仅凭名称回退。路径缺失及段名与契约不符都须待核。
  doc.reported.Pfe={value:1,unit:'kW'};
  issue.detail={record:doc.reported.Pfe};
  await inspect(data);
  check(!find('#evidence-0 [data-raw]'),'unit-no-path');
  issue.detail.path='reported.Pfe';
  await inspect(data);
  check(!find('#evidence-0 [data-raw]')&&!banner().includes('申报原值'),'unit-wrong-section');
  issue.detail={path:'params.Pfe.interval',record:doc.params.Pfe};
  await inspect(data);
  check(!find('#evidence-0 [data-raw]')&&!banner().includes('申报原值'),'unit-not-interval');
  issue.detail={path:'params.Pfe',unit:'',value:2};
  await inspect(data);
  check(!find('#evidence-0 [data-raw]')&&!banner().includes('申报原值'),'point-top-mismatch');
 }
 // V2 和 D1 检查参数。申报温度即便同名同值也不能代替参数区间和核实声明。
 {
  const report=structuredClone(block),raw=report.engineering_audit.original_input;
  const issue={code:'V2_optimistic',message:'未核实参数',params:['Tw'],severity:'BLOCK',detail:{source:''}};
  report.validation.issues=[issue];report.params_overwritten=[];
  raw.reported.Tw={value:53,unit:'C',verified:true};
  raw.params.Tw={value:53,unit:'C',verified:false,conservatism:'optimistic'};
  report.params.Tw={...raw.params.Tw,source:''};
  const inspect=async expected=>{
   await open(report);
   if(!find('#evidence-0')?.textContent)click('[data-action="issue"][data-v="0"]');
   const box=find('#evidence-0'),links=box.querySelectorAll('[data-raw]');
   check(!find('#importNotice').textContent.includes('读取失败')&&(expected?
    links.length===1&&links[0].dataset.raw==='params.Tw':!links.length&&box.textContent.includes('位置待核')),'param-only');
  };
  await inspect(true);
  issue.detail.source='other';await inspect(false);
  raw.params.Tw={value:53,unit:'C',interval:[50,60],verified:true};
  report.params.Tw={...raw.params.Tw,source:''};
  raw.domain={Tw:[45,54]};
  Object.assign(issue,{code:'D1_out_of_domain',severity:'REVIEW',detail:{domain:[45,54],target:[50,60]}});
  await inspect(true);
  change(find('#rawFilter'),'reported.Tw');click('#evidence-0 [data-raw]');
  check(document.activeElement.dataset.path==='params.Tw'&&document.activeElement.textContent.includes('60')&&
   !find('#rawFilter').value,'param-interval');
  check(find('#evidence-0').textContent.includes('[45, 54] C')&&find('#evidence-0').textContent.includes('[50, 60] C'),'param-domain');
  raw.domain.Tw={interval:[45,54],temp_basis:'20C'};await inspect(false);
  raw.domain.Tw=[45,54];
  issue.detail.target=[50,53];await inspect(false);
  raw.params.Tw={value:53,unit:'C',verified:null,interval:null};
  report.params.Tw={value:53,unit:'C',verified:false,source:''};
  Object.assign(issue,{code:'V2_unverified',severity:'BLOCK',detail:{source:''}});
  await inspect(true);
  check(find('[data-path="params.Tw"]').textContent.includes('核实声明为空'),'param-null');
  Object.assign(issue,{code:'V2_benchmark_exempt',severity:'REVIEW'});await inspect(false);
  raw.benchmark='synthetic';await inspect(true);
 }
 // 原值表只显示实际声明。保守性、区间、验证状态和测量不确定度分开。
 {
  const next=structuredClone(block),doc=next.engineering_audit.original_input;
  Object.assign(doc.params.Pcu,{value:.01,unit:'kW',verified:false,conservatism:'optimistic',interval:[.009,.011]});
  Object.assign(doc.params.Pfe,{value:1,unit:'W',interval:[0,1.025],conservatism:'conservative'});
  delete doc.params.Pfe.verified;
  doc.reported.Tw={value:50,unit:'C',interval:[49.5,50.125]};
  doc.reported.Tw_unc=.5;
  await open(next);
  const row=k=>find('#original tr[data-path="'+k+'"]');
  const expect=(key,...fields)=>{
   change(find('#rawFilter'),key);
   const actual=[...document.querySelectorAll('#original tbody tr:not([hidden])')].map(x=>x.dataset.path);
   check(actual.length===fields.length&&fields.every(k=>actual.includes(k)),'declaration-search');
  };
  const copper=row('params.Pcu'),iron=row('params.Pfe');
  check(copper.textContent.includes('声明未核实')&&copper.textContent.includes('[0.009, 0.011] kW')&&
   copper.textContent.includes('optimistic')&&!copper.textContent.includes('conservative'),'declaration-copper');
  check(iron.textContent.includes('[0, 1.025] W')&&!iron.textContent.includes('声明已核实')&&
   !iron.textContent.includes('声明未核实')&&iron.textContent.includes('conservative'),'declaration-iron');
  check(row('reported.Tw').textContent.includes('[49.5, 50.125] C')&&!row('reported.Tw_unc').textContent.includes('interval'),'declaration-reported');
  expect('Pcu.conservatism','params.Pcu');expect('CONSERVATIVE','params.Pfe');
  expect('Pfe.low','params.Pfe');expect('params.Pcu.high','params.Pcu');
  expect('0.011','params.Pcu');expect('50.125','reported.Tw');expect('Tw.low');
  expect('interval','params.Pcu','params.Pfe','reported.Tw');
  const partial=structuredClone(next),input=partial.engineering_audit.original_input;
  delete input.reported.Tw.value;
  input.params.Pcu.verified=true;
  input.params.Pfe={value:1,unit:'W',palette:{conservatism:'neutral',interval:'unrelated'}};
  await open(partial);
  check(row('reported.Tw').textContent.includes('空值 C')&&row('reported.Tw').textContent.includes('[49.5, 50.125] C'),'declaration-no-point');
  check(row('params.Pcu').textContent.includes('声明已核实')&&row('params.Pcu').textContent.includes('偏乐观'),'declaration-verified');
  check(!row('params.Pfe').querySelector('.rawAttr')&&row('params.Pfe').textContent.includes('palette.conservatism=neutral'),'declaration-palette');
  expect('Tw.interval','reported.Tw');expect('Pfe.conservatism');expect('Pfe.low');
  const tamper=structuredClone(next),p=tamper.engineering_audit.original_input.params.Pcu;
  p.conservatism='<input id="wrong" value="SYN-TAG">';p.interval=['not-a-number',2];
  await open(tamper);
  check(!find('#wrong')&&row('params.Pcu').textContent.includes('SYN-TAG')&&
   row('params.Pcu').textContent.includes('区间格式待核')&&!row('params.Pcu').textContent.includes('not-a-number'),'declaration-format');
  p.conservatism='D:'+String.fromCharCode(92)+'SYN-HIDDEN';p.interval=null;
  await open(tamper);
  check(!row('params.Pcu').textContent.includes('SYN-HIDDEN')&&!row('params.Pcu').textContent.includes('interval'),'declaration-hidden');
  await open(block);
  check(!find('#rawFilter').value&&!row('params.Pcu').textContent.includes('optimistic')&&
   !row('params.Pcu').textContent.includes('0.011'),'declaration-reset');
 }
 await open({reports:[block,invalid,pass],failures:[{stage:'execution',sequence:4}]});
 const gap=find('#displayGaps'),list=find('#choose');
 check(gap?.textContent.includes('可展示 2 / 3')&&gap.textContent.includes('列表 2 · 输入 #2')&&
  gap.textContent.includes('params.Pcu.palette.baseline')&&!find('#pane').textContent.includes('SYN-HIDDEN'),'batch-gap');
 check(find('#pane').textContent.includes('1 项执行失败')&&list.options.length===2&&
  list.options[1].textContent.startsWith('列表 3 ·')&&find('[data-v="BLOCK"]').textContent.includes('1'),'batch-counts');
 click('[data-action="filter"][data-v="PASS"]');
 check(item().case_id===pass.case_id&&find('#choose').selectedOptions[0].textContent.startsWith('列表 3 ·'),'batch-filter');
 change(find('#rawFilter'),'Pcu');
 await open({reports:[invalid]});
 check(find('#importNotice').textContent.includes('无法展示')&&find('#rawFilter').value==='Pcu'&&
  item().case_id===pass.case_id&&find('#displayGaps')?.isConnected,'batch-all-invalid');
 await open({kind:'mdca.query-bundle',version:'1.0',cases:[{}],reports:[block],failures:[]});
 check(find('#importNotice').textContent.includes('读取失败')&&item().case_id===pass.case_id,'batch-no-fallback');
 await open({reports:[block,pass]});
 check(!find('#displayGaps')&&!find('.case-note')&&item().case_id===block.case_id,'batch-clear');
 const stale=find('#file');
 await open({reports:[block,{...invalid,input_sequence:1},{...pass,input_sequence:99}],
  batch_summary:{input_records:4},failures:[{sequence:1}]});
 check(find('#sequenceWarning')&&!find('#choose').textContent.includes('输入 #')&&
  !find('#displayGaps').textContent.includes('输入 #'),'batch-conflict');
 const generation=loadId;
 await stale.onchange();
 check(loadId===generation,'batch-stale');
 // 输入文件失败不一定有序号。用原始失败数组下标定位，阶段不从报错文案推断。
 const rows=[{stage:'input',sequence:7,source:'SYN-HIDDEN',reason:'SYN-HIDDEN'},
             {stage:'input',source:'SYN-HIDDEN'}, {stage:'execution',sequence:8},
             {stage:'SYN-HIDDEN',reason:'execution'}, {}, null, {stage:'input',sequence:1}];
 await open({reports:[block,invalid,pass],failures:rows});
 const panel=find('#batchIssues'),summary=panel.querySelector('summary').textContent;
 check(!panel.open&&summary.includes('3 项输入问题')&&summary.includes('1 项执行失败')&&
  summary.includes('3 项阶段未知')&&find('#displayGaps')?.isConnected,'stages');
 click('#batchIssues summary');
 const shown=()=>find('#issueRows').textContent;
 check(shown().includes('failures[0] · 输入 #7')&&shown().includes('failures[1] · 未记录输入序号')&&
  !find('#pane').textContent.includes('SYN-HIDDEN'),'hidden-origin');
 click('#issueRows button:last-child');
 check(shown().includes('failures[6] · 输入序号待核对'),'bad-sequence');
 change(find('#failureStage'),'execution');
 check(shown().includes('failures[2] · 输入 #8')&&find('#issueRows li:only-child'),'stage-filter');
 change(find('#failureStage'),'unknown');
 check(shown().includes('failures[3]')&&!shown().includes('输入 #'),'unknown-stage');
 await open({reports:[],failures:[{stage:'input'}]});
 check(find('#importNotice').textContent.includes('1 项输入问题')&&panel.isConnected&&panel.open&&
  find('#failureStage').value==='unknown','only-failures');
 const issue=(stage,at,problem)=>({stage,source:'SYN-HIDDEN.CSV:'+at,reason:'CSV 解析失败 '+problem});
 const notes=[issue('input','4','Pcu 数值不能含下划线'),issue('input','5','Pcu.low 非零数值下溢为零'),
  issue('input','7','SYN-HIDDEN 需要数字'),issue('execution','8','Ta 需要数字'),
  issue('input','9','Ta 需要数字 SYN-HIDDEN'),issue('input','10','Ta.verified 必须为 true 或 false')];
 await open({reports:[block,pass],failures:notes});
 click('#batchIssues summary');
 check(shown().includes('CSV 第 4 行 · Pcu')&&shown().includes('第 5 行 · Pcu.low')&&shown().includes('下溢为零')&&
  !shown().includes('第 7 行')&&!shown().includes('第 8 行')&&!shown().includes('第 9 行')&&
  !find('#pane').textContent.includes('SYN-HIDDEN'),'csv-diagnostic');
 change(find('#failureStage'),'input');
 check(shown().includes('第 10 行 · Ta.verified')&&!shown().includes('执行失败'),'csv-filter');
 // 物理行号、输入序号与 JSON 数组位置是三个独立坐标。来源前缀永不进入页面。
 const csvSample={case_id:'SAME',status:'AUDIT_PASS',source:'SYN-HIDDEN.csv:3'};
 const originals=[{...csvSample,input_sequence:1},{...csvSample,input_sequence:3,source:' SYN-HIDDEN.csv:3'}];
 const sheets={schema:'1.0',generated_by:'review.py',rows:[originals[0],{},originals[1]],
  failures:[{...notes[0],sequence:2,source:' SYN-HIDDEN.csv:4'}]};
 await open(sheets);
 check(find('#csvSource')?.textContent.includes('本批表 1 · CSV 第 3 行')&&
  find('#csvSource').textContent.includes('rows[0].source')&&shown().includes('本批表 2 · CSV 第 4 行'),'csv-origin');
 change(find('#choose'),'1');
 check(find('#csvSource')?.textContent.includes('本批表 2 · CSV 第 3 行')&&
  find('#csvSource').textContent.includes('rows[2].source')&&find('#choose').selectedOptions[0].textContent.includes('表 2 · 第 3 行')&&
  !find('#pane').textContent.includes('SYN-HIDDEN'),'csv-origin-selection');
 const singleCsv={...block,source_file:'SYN-HIDDEN.csv:7',engineering_audit:{...block.engineering_audit,source:'SYN-HIDDEN.csv:7'}};
 await open(singleCsv);
 check(find('#csvSource')?.textContent.includes('本批表 1 · CSV 第 7 行')&&
  find('#csvSource').textContent.includes('source_file')&&!find('#pane').textContent.includes('SYN-HIDDEN'),'csv-single');
 // CSV 中的口径列与判据路径不同。缺少主值、来源冲突或已声明时不能提示只补口径。
 {
  const fields=()=>Array.from(document.querySelectorAll('#checks [data-csv-column]'),n=>n.textContent);
  check(!fields().length&&find('#checks').textContent.includes('Kt[mN.m/A]')&&
   find('#checks').textContent.includes('R_phase[Ohm]'),'csv-before-value');
  const example=structuredClone(singleCsv),eng=example.engineering_audit;
  Object.assign(eng.original_input.params,{Kt:{unit:'mN·m/A',value:30},R_phase:{unit:'Ω',value:0.024}});
  for(const x of eng.checks)if(['C1b_kt_flux','C2b_turn_scaling_R'].includes(x.check))
   x.missing_fields=x.missing_fields.filter(k=>!['Kt','R_phase'].includes(k));
  await open(example);
  check(fields().join() === 'Kt.current_basis,R_phase.winding_constraint'&&
   find('#checks').textContent.includes('Kt.palette.current_basis'),'csv-basis');
  await open({...example,source_file:'other.csv:2'});
  check(!find('#checks .csvGuide')&&find('#csvSource')?.textContent.includes('来源不一致'),'csv-basis-source');
  const other=structuredClone(example);other.engineering_audit.original_input.case_id='OTHER';
  await open(other);
  check(!find('#checks .csvGuide')&&find('#csvSource')?.textContent.includes('第 7 行'),'csv-basis-id');
  eng.original_input.params.Kt.palette={current_basis:'peak'};
  await open(example);
  check(fields().join()==='R_phase.winding_constraint','csv-basis-present');
  await open(singleCsv);
 }
 const oldCsv={...singleCsv,source_file:'Dept/SYN-HIDDEN.csv:9'};
 delete oldCsv.engineering_audit;
 await open(oldCsv);
 check(!item().engineering_audit&&find('#csvSource')?.textContent.includes('第 9 行')&&
  find('#pane .proof')?.textContent.includes('CSV 文件名已隐藏')&&!find('#pane').textContent.includes('SYN-HIDDEN'),'csv-legacy-redact');
 await open({reports:[]});
 check(find('#importNotice').textContent.includes('保留原报告')&&find('#csvSource')?.textContent.includes('第 9 行'),'csv-preserve');
 await open({...singleCsv,source_file:'other.csv:8'});
 check(find('#csvSource')?.textContent.includes('来源不一致')&&!find('#csvSource').textContent.includes('第 8 行'),'csv-conflict');
 for(const source of ['x.csv:0','x.csv:1','x.csv:9999999999999999','x.csv:7\n','x.csv:5x','x.json:3']){
  await open({...sheets,rows:[{...csvSample,source}],failures:[]});
  check(!find('#csvSource'),'csv-no-inference');
 }
 // 同一编号和工程输入，原表可能一份留空、一份缺列。固定摘要来自预审的 v1 绑定顺序。
 {
  const digests=['d0d72efd4c5eaedd42468d13685128ef23ac1f4875a5ae04facfc8de8949cce0',
   'a98d7dfe27eec8355c3d44bcd36d559e605f6775cafa3dbb2f25c7bd3d441b97'];
  const rows=['fill','add'].map((action,i)=>{
   const e=structuredClone(block.engineering_audit),series=['N_series[turns]',action];
   e.source=i?'SYN-HIDDEN-B.csv:2':'SYN-HIDDEN.csv:2';e.case_hash='a'.repeat(64);
   e.original_input={schema:'1.0',case_id:'SAME',params:{Pcu:{unit:'W',value:10},Pfe:{unit:'W',value:1},Ta:{unit:'C',value:20}},limits:{Tw_max:155}};
   return {case_id:'SAME',source:e.source,status:e.legacy_status??block.audit.overall_status,input_sequence:i+1,engineering_audit:e,
    csv_numeric_plan:{version:1,direct:[series,['tau_p[mm]','check_unit']],
     alternatives:{C2b:[series,['N_coil[turns]','add']]},series_for_c1a:true},csv_numeric_plan_sha256:digests[i]};
  });
  const report={schema:'1.0',generated_by:'review.py',report_id:'R-'+'8'.repeat(32),duplicate_ids:['SAME'],rows,
   trace:rows.map(r=>({source:r.source,case_id:r.case_id,case_hash_version:2,case_hash:r.engineering_audit.case_hash,sources:[]}))};
  const hint=(col,action)=>[...document.querySelectorAll('#sheetGuide [data-sheet-column]')].some(x=>x.textContent===col&&x.dataset.sheetColumn===action);
  const warned=()=>!find('#sheetGuide')&&find('#sheetUnknown')&&find('#checks')&&find('#csvSource');
  await open(report);
  check(hint('N_series[turns]','fill')&&hint('tau_p[mm]','check_unit')&&!hint('N_series[turns]','add'),'sheet-fill');
  change(find('#choose'),'1');
  check(hint('N_series[turns]','add')&&!hint('N_series[turns]','fill'),'sheet-add');
  // 记录中明确的 verified=false 仍是未核实。来源、保守方向和一致性复算都不能替代证据。
  const proof=structuredClone(report),first=proof.rows[0],e=first.engineering_audit;
  Object.assign(e.original_input.params.Pcu,{verified:false,conservatism:'conservative'});
  e.original_input.params.Ta.verified=false;e.original_input.params.Pfe.verified=true;
  first.block_codes=['V2_unverified'];e.anomalies=['V2_unverified'];
  first.csv_numeric_plan_sha256='e6ffdee078251e8ee8c562664592b3130acc010dabf66b2566047416b3ce853c';
  await open(proof);
  const section=find('#sheetEvidence');
  const caution=find('#reviewConservative');
  check(caution?.textContent.includes('按保守方向申报')&&caution.textContent.includes('未核实')&&
   caution.querySelector('[data-raw="params.Pcu"]')&&!caution.textContent.includes('Ta')&&
   !caution.textContent.includes('SYN-HIDDEN'),'review-direction');
  click('#reviewConservative [data-raw="params.Pcu"]');
  check(document.activeElement?.dataset.path==='params.Pcu','review-direction-link');
  check(section&&find('#v2Note')&&section.querySelectorAll('[data-evidence-column]').length===6&&
   section.textContent.includes('Ta.verified')&&section.textContent.includes('Pcu.source')&&
   section.textContent.includes('Pcu.conservatism')&&!section.textContent.includes('Pfe.'),'sheet-evidence');
  section.open=true;
  click('#sheetEvidence [data-raw="params.Ta"]');
  check(document.activeElement.dataset.path==='params.Ta','sheet-raw-target');
  change(find('#choose'),'1');
  check(!find('#sheetEvidence')&&!find('#v2Note')&&!find('#reviewConservative'),'sheet-evidence-scope');
  e.original_input.params.Ta.verified=true;
  await open(proof);
  check(warned()&&!find('#sheetEvidence'),'sheet-evidence-invalid');
  const special=structuredClone(proof),r0=special.rows[0],params=r0.engineering_audit.original_input.params;
  delete r0.csv_numeric_plan;delete r0.csv_numeric_plan_sha256;
  params['SYN-HIDDEN']={value:3,unit:'W',verified:false,conservatism:'conservative'};
  delete params.Pcu.verified;
  await open(special);
  const notice=()=>find('#reviewConservative');
  check(notice()?.textContent.includes('有 1 项输入')&&!notice().textContent.includes('另有')&&
   !notice().textContent.includes('SYN-HIDDEN')&&!notice().querySelector('[data-raw]')&&
   notice().querySelector('a')?.hash==='#original','review-direction-custom');
  params.Pcu.verified=null;
  params['SYN-HIDDEN-2']=params['SYN-HIDDEN'];
  await open(special);
  check(notice()?.textContent.includes('有 3 项输入')&&notice().textContent.includes('其中 2 项')&&
   notice().textContent.includes('null')&&notice().querySelectorAll('[data-raw]').length===1&&
   notice().querySelector('[data-raw="params.Pcu"]')&&!notice().textContent.includes('SYN-HIDDEN'),'review-direction-null');
  await open({...report,batch_summary:{input_records:1}});
  check(hint('N_series[turns]','fill'),'sheet-neighbor');
  change(find('#choose'),'1');
  check(warned(),'sheet-sequence');
  for(const k of ['csv_numeric_plan','csv_numeric_plan_sha256'])rows[0][k]=rows[1][k];
  await open(report);
  check(warned()&&!find('#pane').textContent.includes('SYN-HIDDEN'),'sheet-misplaced');
  change(find('#choose'),'1');
  check(hint('N_series[turns]','add'),'sheet-intact');
  delete rows[0].csv_numeric_plan;delete rows[0].csv_numeric_plan_sha256;
  await open(report);
  check(!find('#sheetUnknown')&&!find('#sheetGuide')&&find('#csvSource'),'sheet-legacy');
 }
 // 输入和证据另列。没有判据差异时，逐案仍能核对本轮的两轮摘要。
 {
  const versions={code_digest:'demo'},rows=['A','B','C'].map((id,i)=>{
   const e=structuredClone(pass.engineering_audit);
   e.case_hash=String(i+1).repeat(64);e.original_input.case_id=id;e.source='SYN-HIDDEN.csv:'+(i+2);
   return {case_id:id,source:e.source,input_sequence:i+1,engineering_audit:e,status:e.legacy_status??pass.audit.overall_status};
  });
  const cmp={partial:false,unidentified_failures:{reference:0,current:0},failed_ids:[],ambiguous:[],added:[],absent:[],
   changes:[],unchanged_count:3,input_changed:['A'],input_unknown:['B'],evidence_changed:['A'],
   reference_report_id:'R-'+'a'.repeat(32),current_version:versions,reference_version:versions};
  const pair={schema:'1.0',generated_by:'review.py',report_id:'R-'+'b'.repeat(32),versions,comparison:cmp,
   failures:[],duplicate_ids:[],rows,trace:rows.map(r=>({source:r.source,case_id:r.case_id,
    case_hash_version:2,case_hash:r.engineering_audit.case_hash,sources:[]}))};
  const signals=()=>[...document.querySelectorAll('#reviewSignals [data-review-signal]')].map(el=>el.dataset.reviewSignal).join(',');
  await open(pair);
  check(signals()==='input,evidence'&&find('#reviewSignals a')?.hash==='#original'&&
   !find('#reviewSignals').textContent.includes('SYN-HIDDEN'),'signals-both');
  change(find('#choose'),'1');check(signals()==='unknown','signals-unknown');
  change(find('#choose'),'2');check(!find('#reviewSignals'),'signals-untouched');
  for(const alternate of [{input_unknown:['A','B']},{added:['A']},{input_changed:['A','A']},
   {partial:true,unidentified_failures:{reference:1,current:0}},{current_version:{code_digest:'other'}}]){
   await open({...pair,comparison:{...cmp,...alternate}});
   check(!signals()&&find('#original')&&find('#checks'),'signals-unpaired');
   if(!alternate.partial&&!alternate.current_version){
    change(find('#choose'),'1');check(signals()==='unknown','signals-neighbor');
   }
  }
  const single=structuredClone(pair);
  single.rows[0].source=single.trace[0].source='A/SYN-HIDDEN.json';
  single.rows[0].engineering_audit.source='root\\A\\SYN-HIDDEN.json';
  await open(single);
  check(signals()==='input,evidence'&&!find('#reviewSignals').textContent.includes('SYN-HIDDEN'),'signals-json');
  single.rows[0].engineering_audit.source='root/BA/SYN-HIDDEN.json';
  await open(single);check(!signals(),'signals-wrong-folder');
  const current={case_id:'A',after:rows[0].status,engineering:{after:{status:rows[0].engineering_audit.status}}};
  for(const changes of [[current,current],[{...current,after:'OTHER'}],[{...current,engineering:{after:{status:'OTHER'}}}]]){
   await open({...pair,comparison:{...cmp,changes,unchanged_count:2}});
   check(!signals()&&find('#reviewSignals')&&find('#original'),'signals-mismatched-results');
   change(find('#choose'),'1');check(signals()==='unknown','signals-isolated');
  }
  await open({...pair,comparison:undefined});check(!find('#reviewSignals'),'signals-legacy');
 }
 const duplicateBatch={schema:'1.0',generated_by:'review.py',duplicate_ids:['B','SYN-HIDDEN'],
  rows:[{case_id:'B',status:'AUDIT_PASS',input_sequence:1},{case_id:'C',status:'AUDIT_PASS',input_sequence:2}],
  failures:[{...notes[0],case_id:'B',sequence:3},{...notes[1],case_id:'SYN-HIDDEN',sequence:4}]};
 await open(duplicateBatch);
 click('#batchIssues summary');
 check(find('#pane').textContent.includes('编号重复')&&shown().includes('同编号 B')&&
  shown().includes('CSV 第 4 行 · Pcu')&&!find('#pane').textContent.includes('SYN-HIDDEN'),'duplicate-input');
 change(find('#choose'),'1');
 click('#batchIssues summary');
 check(item().case_id==='C'&&!find('#pane').textContent.includes('编号重复')&&shown().includes('同编号 B'),'duplicate-scope');
 change(find('#choose'),'0');
 check(item().case_id==='B'&&find('#pane').textContent.includes('编号重复'),'duplicate-return');
 await open({...duplicateBatch,duplicate_ids:undefined});
 check(!find('#pane').textContent.includes('编号重复')&&!shown().includes('同编号'),'duplicate-cleared');
 const compareBatch=(counts,failed=[],extra={})=>({...duplicateBatch,duplicate_ids:[],failures:failed,
  comparison:{partial:true,unidentified_failures:counts,...extra}});
 const unknown={stage:'input',case_id:'SYN-HIDDEN/invalid',reason:'SYN-HIDDEN'};
 for(const [reference,current,rounds] of [[1,0,'基准轮'],[0,1,'本轮'],[1,2,'两轮']]){
  await open(compareBatch({reference,current},Array(current).fill(unknown)));
  const risk=find('#pairingRisk');
  check(risk?.getClientRects().length&&risk.textContent.includes('基准轮 '+reference+' 条')&&
   risk.textContent.includes('本轮 '+current+' 条')&&risk.textContent.includes('重跑'+rounds)&&
   !find('#pane').textContent.includes('SYN-HIDDEN'),'pairing-counts');
  change(find('#choose'),'1');
  check(document.querySelectorAll('#pairingRisk').length===1&&find('#pairingRisk').textContent.includes('不能据此认定异常已解决'),'pairing-switch');
 }
 for(const counts of [undefined,null,{reference:true,current:1},{reference:1,current:0},
  {reference:1e18,current:1},{reference:'SYN-HIDDEN',current:1},{reference:-1,current:1}]){
  await open(compareBatch(counts,[unknown]));
  check(find('#pairingRisk')?.textContent.includes('编号情况待核实')&&!find('#pane').textContent.includes('SYN-HIDDEN'),'pairing-unknown');
 }
 await open(compareBatch({reference:0,current:0},[{case_id:'K',stage:'input'},{case_id:'K',stage:'input'}],
  {ambiguous:['B','SYN-HIDDEN'],failed_ids:['C']}));
 check(!find('#pairingRisk')&&find('#pane').textContent.includes('两轮对照中有重复编号')&&
  !find('#pane').textContent.includes('SYN-HIDDEN'),'pairing-reference');
 change(find('#choose'),'1');
 check(find('#pane').textContent.includes('其中一轮读取或审计失败')&&
  !find('#pane').textContent.includes('两轮对照中有重复编号'),'pairing-single');
 await open({...duplicateBatch,comparison:{partial:true,ambiguous:['B'],unidentified_failures:{reference:0,current:0}}});
 check(find('#pane').textContent.includes('编号重复')&&!find('#pane').textContent.includes('两轮对照中有重复编号'),'pairing-unique');
 await open(compareBatch({reference:0,current:1},[unknown,{case_id:'B',stage:'execution'}]));
 check(find('#pairingRisk')?.textContent.includes('重跑本轮'),'pairing-mixed');
 await open(compareBatch(undefined));
 check(find('#pairingRisk')?.textContent.includes('编号情况待核实')&&!find('#batchIssues'),'pairing-legacy');
 await open({reports:[]});
 check(find('#importNotice').textContent.includes('保留原报告')&&find('#pairingRisk')?.textContent.includes('编号情况待核实'),'pairing-preserve');
 await open(compareBatch({reference:0,current:0},[],{partial:false}));
 check(!find('#pairingRisk')&&!find('#pane').textContent.includes('按此编号配对'),'pairing-clear');
 await open({reports:[block,invalid,pass],failures:rows});
 const legacy=__LEGACY__;
 await open({...legacy.cases[0].locate,kind:legacy.kind,version:legacy.version,cases:[{}]});
 check(find('#importNotice').textContent.includes('读取失败')&&!query&&find('#sequenceWarning'),'mixed-routing');
 const partial=structuredClone(legacy);
 partial.cases[0].report.failures=[{reason:'SYN-HIDDEN'}];
 partial.failures=[{stage:'input',source:'SYN-HIDDEN'}];
 await open(partial);
 check(find('#batchIssues summary').textContent.includes('1 项输入问题')&&
  !find('#pane').textContent.includes('SYN-HIDDEN'),'legacy-failure');
 await open(legacy);
 check(!find('#batchIssues')&&item().case_id==='LEG-A'&&find('#pane h2').textContent.includes('LEG-A')&&!find('#sequenceWarning')&&
  !find('#importNotice').textContent.includes('读取失败'),'limited-package');
 click('[data-action="section"][data-v="locate"]');
 check(query.case_id==='LEG-A','limited-locate');
 click('[data-action="section"][data-v="audit"]');
 check(!query&&find('#pane h2').textContent.includes('LEG-A'),'limited-back');
 // 原工程摘要不变也可能夹入另一轮来源。先导入独立解释，再用同一报告核对聚合包。
 const sample=JSON.parse(find('#engineering-samples').textContent)[0],engine=sample.engineering_audit;
 const preRow={case_id:sample.case_id,input_sequence:1,status:engine.legacy_status||'AUDIT_BLOCKED',
  block_codes:['I1_kcl_violation'],engineering_audit:engine,source:'SYN-HIDDEN'};
 // 同码涉及字段变化只读现有两轮摘要。旧字段不可跳到本轮，未知、错案或不完整归属不据此下结论。
 {
  const versions={code_digest:'SYN-version'},id=sample.case_id,reason='BLOCK:V2_optimistic';
  const delta={severity:'BLOCK',code:'V2_optimistic',before:[['Pcu']],after:[['Pfe']]};
  const row={...preRow,block_codes:['V2_optimistic'],finding_fields:{[reason]:[['Pfe']]}};
  const revision={case_id:id,before:row.status,after:row.status,engineering:{comparison:'same_scope',after:{status:engine.status}},
   finding_field_changes:[delta]};
  const pair={generated_by:'review.py',schema:'1.0',rows:[row],duplicate_ids:[],versions,failures:[],
   comparison:{current_version:versions,reference_version:versions,changes:[revision],partial:false,failed_ids:[],ambiguous:[],
    unidentified_failures:{reference:0,current:0},added:[],absent:[],engineering_scope_changed:[],engineering_unknown:[]}};
  await open(pair);
  check(find('#findingDelta')?.textContent.includes('Pcu')&&find('#findingDelta [data-raw="params.Pfe"]')&&
   !find('#findingDelta [data-raw="params.Pcu"]')&&!find('#findingUnknown'),'move-present');
  change(find('#rawFilter'),'Pcu');click('#findingDelta [data-raw="params.Pfe"]');
  check(document.activeElement?.dataset.path==='params.Pfe'&&!find('#rawFilter').value,'move-focus');
  const extra=structuredClone(pair);
  extra.rows[0].review_codes=['D1_out_of_domain','V2_benchmark_exempt'];
  for(const key of extra.rows[0].review_codes){
   extra.rows[0].finding_fields['REVIEW:'+key]=[['Pfe']];
   extra.comparison.changes[0].finding_field_changes.push({...delta,severity:'REVIEW',code:key});
  }
  await open(extra);
  check(!find('#findingUnknown')&&extra.rows[0].review_codes.every(key=>find('#findingDelta')?.textContent.includes('REVIEW:'+key)),'move-review');
  const multi=structuredClone(pair);
  multi.rows[0].engineering_audit.original_input.operating_points=[{Pfe:{value:1,unit:'kW'}}];
  multi.rows[0].block_codes=['V1_unit'];multi.rows[0].finding_fields={'BLOCK:V1_unit':[['Pfe']]};
  multi.comparison.changes[0].finding_field_changes[0].code='V1_unit';
  await open(multi);
  check(find('#findingDelta')?.textContent.includes('完整输入')&&!find('#findingDelta [data-raw]'),'move-ambiguous-source');
  const moved=structuredClone(multi),now=moved.rows[0],pointChange=moved.comparison.changes[0];
  const points=[{Pfe:{unit:'W',value:1}},{Pfe:{unit:'kW',value:2}}],path='operating_points[1].Pfe';
  now.engineering_audit.original_input.operating_points=points;
  const evidence={'BLOCK:V1_unit':{count:1,positions:[path]}};
  now.finding_point_evidence=evidence;
  now.finding_point_evidence_sha256=await alHash(alEncoder.encode(JSON.stringify([id,points,evidence])));
  delete pointChange.finding_field_changes;
  pointChange.finding_point_changes=[{severity:'BLOCK',code:'V1_unit',point_assignment:'unresolved',
    before:{count:1,positions:['operating_points[0].Pfe']},after:evidence['BLOCK:V1_unit']}];
  await open(moved);
  check(find('#pointDelta')?.textContent.includes('工况归属待核')&&find('#pointDelta [data-raw]')?.dataset.raw===path&&
   find('#pointDelta').querySelectorAll('button').length===1,'point-compare');
  points.reverse();
  await open(moved);
  check(!find('#pointDelta')&&find('#pointUnknown')&&!find('tr[data-path^="operating_points"]'),'point-stale');
  // 同一 V1_unit 从申报栏换到参数栏。只有本轮的位置能回查，证据失配时保留待核。
  const units=structuredClone(pair),unitRow=units.rows[0],changeRow=units.comparison.changes[0];
  const source={count:1,positions:['params.Tw']};
  const sections={params:{Tw:{unit:'K',value:53}},reported:{Tw:{unit:'C',value:53}}};
  unitRow.block_codes=['V1_unit'];unitRow.finding_fields={'BLOCK:V1_unit':[['Tw']]};
  unitRow.engineering_audit.original_input={case_id:id,...sections};
  unitRow.finding_unit_sources=source;
  unitRow.finding_unit_sources_sha256=await alHash(alEncoder.encode(JSON.stringify([id,sections,source])));
  delete changeRow.finding_field_changes;
  changeRow.finding_unit_source_changes=[{severity:'BLOCK',code:'V1_unit',before:{count:1,positions:['reported.Tw']},after:source}];
  await open(units);
  check(find('#unitSources')?.textContent.includes('reported.Tw')&&find('#unitSources [data-raw="params.Tw"]')&&
    !find('#unitSources [data-raw="reported.Tw"]')&&!find('#unitUnknown'),'unit-revision');
  change(find('#rawFilter'),'reported.Tw');click('#unitSources [data-raw]');
  check(document.activeElement?.dataset.path==='params.Tw'&&!find('#rawFilter').value,'unit-current');
  for(const mutate of [
   d=>{d.rows[0].engineering_audit.original_input.params.Tw.unit='C'},
   d=>{d.rows[0].finding_unit_sources.count=true},
   d=>{d.comparison.changes[0].finding_unit_source_changes[0].before.positions[0]='meta.Tw'},
   d=>{d.comparison.ambiguous=[id]},
  ]){
   const damaged=structuredClone(units);mutate(damaged);await open(damaged);
   check(!find('#unitSources')&&find('#unitUnknown')&&!find('#importNotice').textContent.includes('读取失败'),'unit-pending');
  }
  const mixed=structuredClone(pair);
  mixed.comparison.finding_fields_unknown=[id];
  await open(mixed);
  check(find('#findingUnknown')&&find('#findingDelta'),'move-mixed');
  for(const mutate of [
   d=>{d.comparison.changes[0].finding_field_changes[0].before=[['SYN-HIDDEN']]},
   d=>{d.rows[0].finding_fields[reason]=[['Pcu']]},
   d=>{d.comparison.changes.push(d.comparison.changes[0])},
   d=>{d.comparison.reference_version={code_digest:'other'}},
   d=>{d.comparison.ambiguous=[id]},
   d=>{d.comparison.failed_ids=[id]},
   d=>{d.duplicate_ids=[id]},
   d=>{d.comparison.changes[0].engineering.comparison='scope_changed'},
   d=>{d.comparison.unidentified_failures.reference=1;d.comparison.partial=true},
   d=>{d.comparison.changes[0].finding_field_changes[0].before=[['Pfe'],['Pfe']]},
  ]){
   const altered=structuredClone(pair);mutate(altered);
   await open(altered);
   check(!find('#findingDelta')&&find('#findingUnknown')&&!find('#pane').textContent.includes('SYN-HIDDEN')&&
    !find('#importNotice').textContent.includes('读取失败'),'move-unavailable');
  }
  const other=structuredClone(pair);
  other.comparison.changes[0].case_id='OTHER';
  await open(other);
  check(!find('#findingDelta')&&!find('#findingUnknown'),'move-nomatch');
 }
 const pre={generated_by:'review.py',schema:'1.0',rows:[preRow,
  {case_id:sample.case_id,input_sequence:3,status:'AUDIT_PASS'}],
  failures:[{stage:'input',sequence:2,source:'SYN-HIDDEN.csv:3',reason:'CSV 解析失败 Pcu 数值不能含下划线'}]};
 await open(pre);
 check(find('.verdict')?.dataset.state===engine.status&&find('#original')&&find('#checks')&&!find('#svg')&&
  !find('#pane').textContent.includes('SYN-HIDDEN')&&find('#batchIssues').textContent.includes('第 3 行'),'review-file');
 change(find('#choose'),'1');
 check(!find('.verdict')&&!find('#original')&&find('#pane').textContent.includes('未记录工程三态')&&
  find('#choose').selectedOptions[0].textContent.includes('输入 #3'),'review-old');
 const mismatched=structuredClone(pre);
 mismatched.rows[0].engineering_audit.original_input.case_id='SYN-HIDDEN';
 await open(mismatched);
 check(find('#displayGaps')&&D.cases.length===1&&!find('#pane').textContent.includes('SYN-HIDDEN'),'review-isolated');
 const plugin=structuredClone(pre);
 const first=plugin.rows[0],meta=first.engineering_audit;
 first.status=meta.legacy_status='MODEL_REVIEW';
 first.review_codes=['SYN-HIDDEN/path','V2_unverified'];
 const trace={case_id:first.case_id,source:first.source,case_hash_version:1,case_hash:'a'.repeat(64),sources:[]};
 meta.case_hash=trace.case_hash;
 plugin.trace=[trace,{...trace,source:null,case_hash:'b'.repeat(64)}];
 await open(plugin);
 check(D.cases.length===2&&find('.verdict')&&find('#pane').textContent.includes('MODEL_REVIEW')&&
  !find('#pane').textContent.includes('SYN-HIDDEN'),'review-plugin');
 meta.case_hash='b'.repeat(64);
 await open(plugin);
 check(D.cases.length===1&&find('#displayGaps')&&!find('.verdict'),'review-trace');
 const last=D.cases[0];
 for(const attrs of [{trace:[]},{mode:'locate'},{kind:'mdca.query-bundle'},{reports:[sample]},{schema:'2.0'}]){
  await open({...pre,...attrs});
  check(D.cases[0]===last&&find('#importNotice').textContent.includes('读取失败'),'review-routing');
 }
 const make=(mode,row)=>({mode,case_id:sample.case_id,input_sequence:sample.input_sequence??null,
  case_hash:sample.provenance?.case_hash??null,status:engine.status,coverage:engine.coverage,findings:[],
  inputs:engine.original_input,declarations:engine.declarations,original_inputs_available:true,
  ...(row?{check:row,comparison:row.evidence?.comparison}:{} )});
 const thermal='I1_thermal_kcl';
 const one={case_id:sample.case_id,input_sequence:sample.input_sequence??null,case_hash:sample.provenance?.case_hash??null,
  report:sample,locate:make('locate'),explain:Object.fromEntries(engine.checks.map(r=>[r.check,make('explain',r)]))};
 const cmp=one.explain[thermal];
 cmp.comparison={...cmp.comparison};
 for(const name of ['Tw','Tr'])if(!Object.hasOwn(cmp.comparison,name+'_residual_K')){
  for(const k of Object.keys(cmp.comparison))if(k.startsWith(name+'_'))delete cmp.comparison[k];
 }
 const single=one.explain[thermal],pack={kind:'mdca.query-bundle',version:'1.0',cases:[one],failures:[]};
 const blank={...one.locate,status:'INCOMPLETE',purpose:null,required_configuration:null,
  coverage:{...engine.coverage,required_total:0,required_executed:0,required_fully_executed:[],required_unreviewed:[]}};
 const hint=()=>find('#pane').textContent.includes('--scope thermal');
 await open({...blank,status_reasons:['purpose_unspecified']});
 check(hint()&&find('.scopeLine').textContent.includes('未指定必审范围')&&
  !find('.verdict').textContent.includes('必审未执行0'),'scope-unspecified');
 for(const probe of [blank,{...blank,status:null},{...blank,purpose:'thermal',status_reasons:['purpose_unspecified']}]){
  await open(probe);
  check(!hint()&&find('.scopeLine').textContent.includes('必审范围未记录'),'scope-unknown');
 }
 await open({...one.locate,purpose:'thermal'});
 check(!hint()&&find('.verdict').textContent.includes('必审未执行0'),'scope-defined');
 // I2 对照不能把推算的定子温度当成申报值，也不借用前一案字段。
 const cooling={...one.locate,inputs:{...one.locate.inputs,meta:{A_case:0.01,cooling_type:'natural'}},
  findings:[{code:'I2_cooling_regime_mismatch',severity:'REVIEW',params:['Rsa'],message:'SYN-cooling',candidates:[],
   detail:{implied_h_eff_W_m2K:50,multiplier_vs_natural_convection:8.4,comparison:{Rsa_declared:2,Ts_from_Rsa:47}}}]};
 await open(cooling);
 check(find('.coolingNote')?.textContent.includes('50 W')&&find('.coolingNote [data-raw="meta.cooling_type"]')&&
  find('.coolingNote [data-raw="params.Rsa"]')&&!find('.coolingNote [data-raw="reported.Ts"]'),'cooling-declared');
 change(find('#rawFilter'),'no-result');click('.coolingNote [data-raw="meta.A_case"]');
 check(document.activeElement.dataset.path==='meta.A_case'&&!find('#rawFilter').value,'cooling-area');
 await open({...cooling,original_inputs_available:false});
 check(!find('.coolingNote [data-raw]'),'cooling-legacy');
 await open(one.locate);
 check(!find('.coolingNote'),'cooling-clear');
 checkCoolingQuery({mode:'explain',check:{check:'I1_thermal_kcl'},findings:cooling.findings},
  {consistency:{issues:cooling.findings}});
 checkCoolingQuery({mode:'explain',check:{check:'I2_implied_resistance'},findings:[]},
  {consistency:{issues:cooling.findings}});
 const sourceButton='.query dl [data-raw="reported.Tw"]';
 await open(single);
 check(query?.mode==='explain'&&find(sourceButton)&&find('.query').textContent.includes('比较用不确定度 K'),'query-default');
 change(find('#rawFilter'),'no-row');click(sourceButton);
 check(document.activeElement.dataset.path==='reported.Tw'&&!find('#rawFilter').value,'query-source');
 await open({...single,original_inputs_available:false});
 check(!find(sourceButton)&&!find('#original'),'no-query-input');
 await open(pack);click('[data-action="section"][data-v="explain"]');
 check(find(sourceButton)&&query.case_id===sample.case_id,'bundle-declared');
 const keeper=query;
 for(const patch of [
  c=>{c.locate.purpose=null;c.locate.coverage=blank.coverage;c.locate.status_reasons=['purpose_unspecified']},
  c=>{c.locate.findings=cooling.findings},
  c=>{c.locate.coverage.required_total=0},
  c=>{c.locate.purpose='SYN-OTHER'},
  c=>{c.explain[thermal].required_configuration='SYN-OTHER'},
  c=>{c.explain[thermal].status_reasons=['SYN-OTHER']},
  c=>{c.locate.inputs.params.Pcu.source='SYN-OTHER'},
  c=>{c.explain[thermal].declarations={Tw:[]}},
  c=>{c.explain[thermal].check.executed=false},
  c=>{c.explain[thermal].comparison.Tw_model_C=999}
 ]){
  const copy=JSON.parse(JSON.stringify(pack));patch(copy.cases[0]);await open(copy);
  check(query===keeper&&find('#importNotice').textContent.includes('不符')&&!find('#pane').textContent.includes('SYN-OTHER'),'bundle-origin');
 }
 for(const flag of [true,'true']){
  const wrong=structuredClone(legacy);
  Object.assign(wrong.cases[0].locate,{original_inputs_available:flag,inputs:{reported:{Tw:999}}});
  await open(wrong);
  check(query===keeper&&find('#importNotice').textContent.includes('不符'),'forged-input');
 }
 const skipped=__SKIPPED__,old=skipped.cases[0].explain[thermal];
 await open(skipped);
 check(bundle?.[0]?.case_id==='LEG-SKIP','skipped-read');
 const previous=bundle;
 for(const [key,val] of Object.entries({required:true,reason:'SYN-OTHER',missing_fields:['Pcu'],invalid_units:['Pcu']})){
  const wrong=structuredClone(skipped);
  wrong.cases[0].explain[thermal].check[key]=val;
  await open(wrong);
  check(bundle===previous&&find('#importNotice').textContent.includes('不符'),'old-'+key);
 }
 await open(old);
 check(query?.case_id==='LEG-SKIP'&&query?.check.executed===false,'standalone-skip');
 const kept=query;
 for(const wrong of [{...old,comparison:{Tw_model_C:999,Tw_residual_K:-949,Tw_reported_C:50,Tw_limit_K:0.5}},
                     {...single,inputs:{...single.inputs,case_id:'SYN-OTHER'}}]){
  await open(wrong);
  check(query===kept&&find('#importNotice').textContent.trim(),'single-origin');
 }
 window.fetch=realFetch;
 check(requests===0,'batch-offline');
}
""".replace("__LEGACY__", json.dumps(build_query_bundle({
    "schema": "1.0", "case_id": "LEG-A", "audit": {"overall_status": "AUDIT_PASS"},
}))).replace("__SKIPPED__", json.dumps(build_query_bundle({
    "schema": "1.0", "case_id": "LEG-SKIP", "audit": {"overall_status": "AUDIT_PASS"},
    "consistency": {"coverage": {"audited": [], "skipped": [
        {"check": "I1_thermal_kcl", "missing": ["Tw"], "reason": "旧报告未执行"}]}},
})))
_VIEW = r"""
check(find('#verdict').textContent==='全套验收通过','summary');
change(find('#filter'),'INCOMPLETE');
check(Array.from(document.querySelectorAll('.entry'),x=>x.dataset.id).join(',')==='T10,U2','missing');
change(find('#filter'),'all');
click('[data-id="T04"]');
const actual=label=>Array.from(document.querySelectorAll('#detail table:last-of-type tbody tr'))
 .find(row=>row.cells[0].textContent===label).cells[2].textContent;
check(actual('诊断候选')==='kcl_missing_peddy、unconverged_cold','pair');
check(Math.abs(Number(actual('绕组复算 / °C'))-160/3)<1e-9,'model');
click('[data-id="T11"]');
check(actual('I1 热平衡')==='部分执行'&&actual('异常码').includes('I1_feedback_unstable')&&
 actual('残差 / K')==='—'&&!find('.graph'),'unstable');
click('[data-id="T12"]');click('.tabs button:nth-child(2)');
const raw=()=>JSON.parse(find('#detail > pre:last-child').textContent);
check(raw().params.Pcu.unit==='kW'&&raw().params.Pcu.value===10,'raw');
click('.tabs button:nth-child(3)');
check(raw().anomalies.includes('V1_unit')&&raw().checks.I1_thermal_kcl.evidence===null,'unit');
change(find('#search'),'T09');
check(find('#detail h2').textContent.includes('T09')&&actual('诊断候选')==='无','outside');
"""
_NEGATIVE = r"""
check(find('#verdict').textContent==='全套验收未通过','negative');
const diff=find('#detail tbody tr').cells;
check(diff[0].textContent.includes('/actual/model_C')&&Number(diff[1].textContent)===160/3+1&&
 Number(diff[2].textContent)===160/3,'pointer');
check(find('#detail').textContent.includes('T04'),'firstIssue');
change(find('#filter'),'issue');
check(document.querySelectorAll('.entry').length===1,'isolate');
"""


def _instrument(page, script):
    # --dump-dom 可能早于异步文件读取和本机响应。让测试副本中的空白子文档
    # 暂缓页面 load，直到顶层 body 写入结果。异常、缺标记和进程超时仍按失败处理。
    code = """<script>(async()=>{
const gate=document.createElement('iframe');
gate.hidden=true;
document.body.appendChild(gate);
const pending=gate.contentDocument;
pending.open();
try{
""" + _COMMON + script + """
 document.body.dataset.p40='pass';
}catch(e){
 document.body.dataset.p40='fail';
}finally{
 pending.close();
}
})()</script>"""
    end = page.rfind("</body>")
    if end == -1:
        raise ValueError("页面缺少结束标记")
    return (page[:end] + code + page[end:]).encode("utf-8")


def _browser(given):
    names = ("google-chrome", "chromium", "chromium-browser", "chrome", "msedge")
    # Windows 的短名称可能命中同名 .py 等脚本，使已安装的浏览器无法启动。
    windows = sys.platform == "win32"
    choices = [shutil.which(name + ".exe" if windows else name) for name in names]
    for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if os.environ.get(key):
            for exe in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
                choices.append(Path(os.environ[key]) / exe)
    choices.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    for candidate in ([given] if given else choices):
        if windows and not given and candidate and Path(candidate).suffix.lower() != ".exe":
            continue
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise FileNotFoundError("需要 Chrome、Chromium 或 Edge，可用 --browser 指定可执行文件")


def _seed_trace(folder):
    """合成两轮。坏件不入归档，输入序号与归档条目号不同。"""
    def seed(keys, version, tw):
        docs = {r["id"]: r["input"] for r in cases()}
        docs["T04"]["reported"]["Tw"] = tw
        # 依据按路径排在申报之前。以四处依据变化复现旧摘要看不到 Tw 的问题。
        docs["T04"]["audit_draft"] = {"fields": {
            "params." + k: {"mode": "manual", "method": "analytic",
                            "value": str(docs["T04"]["params"][k]["value"]),
                            "unit": docs["T04"]["params"][k]["unit"], "evidence": "SYN-" + k + "-" + version}
            for k in ("Pcu", "Pfe", "Rws", "Rsa")}}
        docs["T10"]["description"] = "SYN-" + version
        docs["T10"]["audit_draft"] = {"fields": {
            "params.Pcu": {"mode": "manual", "value": "10", "unit": "W", "method": "analytic",
                           "evidence": "SYN-CU-" + version}}}
        docs["bad"] = {"schema": "1.0", "case_id": "not-formal", "preview_version": 1}
        # 同一工况标识下只换铜耗单位，回查路径不能替代数值比较的门控。
        changed = json.loads(json.dumps(docs["T04"]))
        changed["case_id"] = "SYN-UNIT"
        changed["reported"]["Tw"] = 50
        changed.pop("audit_draft", None)
        if version == "vB":
            changed["params"]["Pcu"]["unit"] = "kW"
        docs["SYN-UNIT"] = changed
        rows = []
        # 本轮 PASS 不保证原实测异常消除，跨字段混工况不能作为同工况修正。
        for key in ("SYN-METHOD", "SYN-LOAD"):
            row = json.loads(json.dumps(docs["T04"]))
            row.pop("audit_draft", None)
            row["case_id"] = key
            row["params"]["Pcu"]["palette"]["load_case"] = "continuous"
            row["reported"]["Tw"] = {
                "value": 50 if version == "vA" else 53.39, "unit": "C", "source": key+"-"+version,
                "palette": {"method": "analytic" if key == "SYN-METHOD" and version == "vB" else "measured",
                            "load_case": "peak" if key == "SYN-LOAD" and version == "vB" else "continuous"}}
            docs[key] = row
        for key in [*keys, "SYN-UNIT", "SYN-METHOD", "SYN-LOAD"]:
            text = json.dumps(docs[key], ensure_ascii=False)
            rows.append({"text": text, "sha256": hashlib.sha256(text.encode()).hexdigest()})
        request = {"action": "run", "confirmed": True, "design_id": "SYN",
                   "version": version, "point_id": "P1", "cases": rows}
        return audit_loop(folder, json.dumps(request).encode())["run"]["ref"]

    return [seed(["bad", "T04", "T10", "T01"], "vA", 50),
            seed(["T10", "bad", "T04"], "vB", 50.15)]


def _archive_hashes(folder):
    return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).digest()
            for p in folder.rglob("*") if p.is_file()}


@contextmanager
def _local_copy(folder, flow=_FLOW):
    with create_server(audit_root=folder / "runs") as server:
        server.page = _instrument(server.page.decode("utf-8"), flow)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.url
        finally:
            server.shutdown()
            thread.join()


class _PageResult(HTMLParser):
    """只取浏览器序列化文档的顶层 body，不在脚本、注释或正文中搜索标记。"""

    # 验收启用脚本。兼容仍无 scripting 参数的 Python 3.9 解析器。
    CDATA_CONTENT_ELEMENTS = (*HTMLParser.CDATA_CONTENT_ELEMENTS, "noscript", "title")

    def __init__(self):
        super().__init__()
        self.head_element = None
        self.part = "start"
        self.attrs = {}
        self.wrapped = False
        self.invalid = False

    def handle_starttag(self, tag, attrs):
        if tag == "html" and self.part == "start":
            self.part = "document"
            self.wrapped = True
        elif tag == "head" and self.part == "document":
            self.part = "head"
        elif self.part == "head":
            if self.head_element:
                self.invalid = True
            elif tag in ("title", "script", "style", "noscript"):
                self.head_element = tag
            elif tag not in ("meta", "base", "link"):
                self.invalid = True
        elif tag == "body" and self.part in ("start", "document", "ready"):
            self.part = "body"
            for name, value in attrs:
                if name in self.attrs and name.startswith("data-p40"):
                    self.invalid = True
                self.attrs[name] = value
        elif tag in ("html", "head", "body") or self.part not in ("head", "body"):
            self.invalid = True

    def handle_startendtag(self, tag, attrs):
        if tag in ("html", "head", "body") or (
                self.part == "head" and tag not in ("meta", "base", "link")):
            self.invalid = True
        else:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.part == "head" and self.head_element:
            if tag != self.head_element:
                self.invalid = True
            self.head_element = None
        elif tag == "head" and self.part == "head":
            self.part = "ready"
        elif tag == "body" and self.part == "body":
            self.part = "tail" if self.wrapped else "done"
        elif tag == "html" and self.part == "tail":
            self.part = "done"
        elif tag in ("html", "head", "body") or self.part != "body":
            self.invalid = True

    def handle_data(self, data):
        # 标准库不模拟浏览器脚本的双重转义。遇到可能改变脚本边界的旧式写法就拒绝。
        if self.head_element == "script" and "<!--" in data:
            self.invalid = True
        if self.part != "body" and not self.head_element and data.strip():
            self.invalid = True


def _page_result(output):
    page = _PageResult()
    try:
        page.feed(output.decode("utf-8-sig"))
        page.close()
    except (ValueError, AssertionError):
        return "marker_invalid", ""
    if page.invalid or page.part not in ("start", "done"):
        return "marker_invalid", ""
    attrs = page.attrs
    marker = attrs.get("data-p40") or ""
    phase = attrs.get("data-p40-phase")
    seq = attrs.get("data-p40-seq") or ""
    site = attrs.get("data-p40-site")
    # 日志只接收固定词表和有限位数的步骤序号。旧驱动的 fail-标签仍能识别。
    detail = ""
    if phase in ("start", "wait", "wait-limit", "click", "change", "check"):
        detail += f" 阶段={phase}"
    if re.fullmatch("[1-9][0-9]{0,4}", seq):
        detail += f" 步骤={seq}"
    if marker.startswith("fail-"):
        site = marker[5:]
    if site in ("examples", "batch-ready", "editor", "ready", "C2a", "button", "input"):
        detail += f" 位置={site}"
    if "data-p40" not in attrs:
        return "marker_missing", detail
    if marker == "pass":
        return "pass", ""
    if marker == "fail" or re.fullmatch("fail-[A-Za-z0-9-]+", marker):
        return ("wait_limit" if phase == "wait-limit" else "scenario_failed"), detail
    return "marker_invalid", detail


def _run(browser, url, profile, label):
    cmd = [browser, "--headless", "--no-first-run", "--disable-background-networking",
           "--disable-extensions", "--disable-sync", "--no-default-browser-check",
           "--user-data-dir=" + str(profile), "--dump-dom", url]
    started = monotonic()
    detail = ""
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=65)
    except subprocess.TimeoutExpired:
        state = "process_timeout"
    except (OSError, subprocess.SubprocessError, ValueError):
        state = "launch_failed"
    else:
        if proc.returncode:
            state, detail = "nonzero_exit", f" 退出码={proc.returncode}"
        else:
            state, detail = _page_result(proc.stdout)
    elapsed = round((monotonic() - started) * 1000)
    if state != "pass":
        raise RuntimeError(f"{label} 检查未完成，{state}{detail} 耗时={elapsed}ms")
    print(f"{label} 通过，耗时={elapsed}ms")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="本机 Chromium 系浏览器可执行文件")
    args = parser.parse_args(argv)
    try:
        browser = _browser(args.browser)
        with tempfile.TemporaryDirectory(prefix="mdca-gui-") as temp:
            folder = Path(temp)
            with _local_copy(folder) as url:
                _run(browser, url, folder / "workflow", "十项粘贴、确认送审、队列换稿与报告回查")
            if len(list((folder / "runs").glob("[0-9a-f]" * 32))) != 2:
                raise RuntimeError("单案与换稿批次没有各产生一份归档")
            inspected = folder / "inspection"
            with _local_copy(inspected, _INSPECT) as url:
                _run(browser, url, folder / "precheck", "可选输入检查、过期响应与混合批次归档")
            if len(list((inspected / "runs").glob("[0-9a-f]" * 32))) != 1:
                raise RuntimeError("格式检查与一次手工送审未得到唯一归档")
            trace = folder / "trace"
            refs = _seed_trace(trace / "runs")
            before = _archive_hashes(trace)
            with _local_copy(trace, _TRACE.replace("__REFS__", json.dumps(refs))) as url:
                _run(browser, url, folder / "lookup", "跨轮原案回查、补件来源与错配拦截")
            if not before or _archive_hashes(trace) != before:
                raise RuntimeError("回查时归档发生变化")
            # 单独打开报告导入页，沿用同一组归档和只读核对基线。
            with _local_copy(trace, _BATCH) as url:
                _run(browser, url, folder / "report-browser", "批次展示隔离、失败阶段及旧版报告切换")
            if _archive_hashes(trace) != before:
                raise RuntimeError("打开本地报告时归档发生变化")
            suite = cases()
            for negative, script in ((False, _VIEW), (True, _NEGATIVE)):
                if negative:
                    next(c for c in suite if c["id"] == "T04")["expected"]["model_C"] += 1
                report = build_report(suite)
                html = _instrument(render_html(report), script)
                page = folder / ("negative.html" if negative else "report.html")
                page.write_bytes(html)
                _run(browser, page.as_uri(), folder / page.stem,
                     "错误预期的字段定位" if negative else "合成报告筛选、候选和停审证据")
        return 0
    except (FileNotFoundError, RuntimeError) as error:
        print(f"GUI 验收失败，{error}" if isinstance(error, RuntimeError) else
              "GUI 验收失败，请检查源码和浏览器位置，可通过 --browser 指定浏览器。", file=sys.stderr)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"GUI 验收未完成，{type(error).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
