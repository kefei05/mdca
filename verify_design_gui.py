"""在临时回环服务中检查方案对比，不读写工作台的既有归档。"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from subprocess import SubprocessError

from mdca.local_server import create_server
from verify_gui import _archive_hashes, _browser, _instrument, _local_copy, _run, _seed_trace


_WORKFLOW = r"""
await wait(()=>find('#drBody'),'editor');
click('#tabs [data-v="8"]');click('#pcSamples');
await wait(()=>!al.busy&&al.files.length===4,'examples');
click('#alApprove');click('#alRun');
await wait(()=>!al.busy&&find('#alSave'),'archive');
click('#tabs [data-v="8"]');
const all=s=>Array.from(document.querySelectorAll(s));
for(let i=0;i<4;i++){
 all('[data-pc-item]')[i].click();
 await wait(()=>!pcState.waiting,'read');
}
const row=label=>all('.pcScroll tbody tr').find(tr=>tr.cells[0].textContent.startsWith(label));
const cells=label=>[...row(label).cells].slice(1);
const source=()=>all('.pcScroll thead b').map(b=>b.textContent).join(',');
check(source()==='SYN-A,SYN-B,SYN-C,SYN-D','order');
check(cells('工程判定').map(td=>td.textContent).join(',')==='PASS,PASS,BLOCK,INCOMPLETE','status');
check(!find('.pcDelta')&&!find('.pcScore'),'unconfirmed');
const input=(k,v)=>change(find('[data-pcf="'+k+'"]'),v);
const tick=k=>click('[data-pcc="'+k+'"]');
for(const [k,v] of Object.entries({speed_rpm:'3000',torque_Nm:'8',cooling:'water',evidence:'SYN-P1'}))input(k,v);
tick('confirmed');click('#pcScales summary');
input('version','V1');
for(const [k,dir,lo,hi,w] of [['margin_K','higher','65','115','0.6'],['abs_residual_K','lower','0','0.5','0.4']]){
 tick(k);
 input(k+'_direction',dir);input(k+'_low',lo);input(k+'_high',hi);input(k+'_weight',w);
}
click('#pcRun');await wait(()=>!pcState.waiting,'compare');
check(cells('按权重计分').map(td=>td.querySelector('.pcScore')?.textContent||'x').join(',')==='72,78,x,x','scores');
check(cells('按权重计分')[0].textContent.includes('80 × 0.6 = 48')&&
 cells('按权重计分')[0].textContent.includes('60 × 0.4 = 24'),'contributions');
check(cells('相对参考案')[3].textContent.includes('失去覆盖'),'lost');
// 原反推项需复核时，仍保留另一项新异常，区分两种反推依据。
{
 const event={check_id:'I2_implied_resistance',path:'/checks/I2_implied_resistance',review_required:true,
  code:'anomaly_resolution_needs_review',finding_code:'I2_negative_implied_Rws',reason:'i2_rws_basis_changed'};
 const added={check_id:event.check_id,code:'anomaly_added',finding_code:'I2_negative_implied_R'};
 const show=events=>{const p=document.createElement('div');p.innerHTML=pcEvents({events});return p};
 const out=show([event,added,event]);
 check(out.textContent.includes('对照案改按申报 Ts')&&out.textContent.includes('参考案 Rsa')&&out.textContent.includes('Rws')&&out.textContent.includes('需复核')&&
  out.textContent.includes('新增异常')&&!out.textContent.includes('异常消除')&&
  !out.textContent.includes(event.code)&&out.querySelectorAll('[data-rws-review]').length===1,'rws-design');
 for(const [reason,label] of [['i2_rws_before_unavailable','参考案按 Rsa'],['i2_rws_after_unavailable','对照案按 Rsa']])
  check(show([{...event,reason}]).textContent.includes(label),'rws-design-reason');
 for(const mod of [{check_id:'I1_thermal_kcl'},{path:event.path+'/nodes/Tw'},{finding_code:'I2_negative_implied_Rrs'},
  {reason:'not_a_reason'},{review_required:false}])
  check(!show([{...event,...mod}]).querySelector('[data-rws-review]'),'rws-design-scope');
}
// 保留轮次和输入序号，单独改变归档标识、覆盖、工况、规则或贡献。
const reference=structuredClone(pcState.result),choice=pcState.items,submitted=pcPayload();
for(const patch of [
 d=>{d.baseline_index=1},d=>{d.cases[0].entry=9},d=>{d.cases[0].case_id='SYN-Z'},
 d=>{d.cases[0].input_sha256='a'.repeat(64)},d=>{d.cases[0].case_hash=null},
 d=>{d.cases[0].point_id='P2'},d=>{d.cases[0].design_id='old'},d=>{d.cases[0].design_version='old'},
 d=>{d.cases[0].archive_status='failed'},d=>{d.cases[0].engineering_status='BLOCK'},
 d=>{d.cases[0].required_executed=0},d=>{d.cases[0].required_total='2'},d=>{d.cases[0].coverage.partial=8},
 d=>{d.context.value.speed_rpm=1},d=>{d.context.value.cooling='other'},d=>{d.context.value.steady=false},
 d=>{d.scoring.version='V2'},d=>{d.scoring.rules[0].low=0},d=>{d.scoring.rules[0].direction='lower'},
 d=>{d.cases[0].score.contributions[0].weight=0.9},d=>{d.cases[0].score.contributions[0].value=7},
 d=>{d.cases[0].evidence.complete=false},d=>{d.cases[0].risks.push({code:'unverified_input'})},
 d=>{d.cases[0].checks=[]},d=>{d.cases[0].checks[0].status='PARTIAL'},
 d=>{d.cases[0].input_basis=null},d=>{d.cases[0].input_basis[0].source='default'},
 d=>{d.cases[0].score.total=999},d=>{d.cases[0].score.total=68},
 d=>{d.cases[0].score.contributions[0].standard_score=-1},
 d=>{d.cases[0].score.contributions[0].standard_score=12},
 d=>{d.cases[0].metrics.margin_K.unit='W'},d=>{d.cases[0].deltas.margin_K=1},d=>{d.cases[0].metrics=null}
]){
 const copy=structuredClone(reference);patch(copy);
 let caught=false;
 try{pcCheckComparison(copy,choice,submitted)}catch(e){caught=true}
 check(caught,'mutated');
}
// 旧档摘要未记录案例哈希时只接受相同的空值。
const oldRows=structuredClone(reference),oldChoice=structuredClone(choice);
oldRows.cases[1].case_hash=null;oldChoice[1].c.case_hash=null;
pcCheckComparison(oldRows,oldChoice,submitted);
const staleReply=async doc=>{
 const original=window.fetch;
 window.fetch=async()=>new Response(JSON.stringify({comparison:doc}));
 try{
  click('#pcRun');await wait(()=>!pcState.waiting,'rejected');
  check(!pcState.result&&pcState.error&&pcState.items===choice&&find('#pcExport').disabled&&
   !find('.pcDelta')&&!find('.pcScore')&&!find('#pcRun').disabled,'no-stale');
 }finally{window.fetch=original}
};
const narrow=structuredClone(reference);narrow.scoring.rules[0].high=101;
input('margin_K_high','101');await staleReply(narrow);
input('margin_K_high','115');
const wrong=structuredClone(reference);wrong.cases[1].entry=1;
await staleReply(wrong);
input('version','V2');await staleReply(reference);
check(pcState.fields.version==='V2','keep-draft');
input('version','V1');tick('confirmed');await staleReply(reference);
tick('confirmed');tick('margin_K');tick('abs_residual_K');await staleReply(reference);
click('#pcRun');await wait(()=>!pcState.waiting,'without-score');
check(find('.pcDelta')&&!find('.pcScore'),'unscored-delta');
const limited=structuredClone(pcState.result);
limited.cases[0].comparability.reasons=[{code:'speed_conflict'}];
await staleReply(limited);
const partial=structuredClone(reference);partial.cases[0].checks=[null];
tick('margin_K');tick('abs_residual_K');await staleReply(partial);
click('#pcRun');await wait(()=>!pcState.waiting,'response-retry');
check(pcState.result?.scoring.version==='V1'&&all('.pcScore').map(e=>e.textContent).join(',')==='72,78','score-retry');
const delta='[data-pc-delta="1:margin_K"]';
check(find(delta).textContent==='-5','margin');
click(delta);
check(all('#pcDialog .pcFigure').map(x=>x.textContent).join(',')==='105 K,100 K','sources');
click('#pcDialog header button');
click('#pcScales summary');
input('margin_K_weight','-1e-500');input('abs_residual_K_weight','1');
click('#pcRun');await wait(()=>!pcState.waiting,'invalid-score');
check(!find('.pcScore')&&pcState.result.scoring.status==='invalid','underflow');
input('margin_K_weight','0.6');input('abs_residual_K_weight','0.4');
click('#pcRun');await wait(()=>!pcState.waiting,'valid-score');
const savedFetch=window.fetch;
try{
 window.fetch=async()=>new Response(JSON.stringify({error:'audit_archive_mismatch'}),{status:409});
 click('[data-pc-report="1"]');await wait(()=>!pcState.waiting,'unavailable');
 check(!find('.pcDelta')&&!find('.pcScore')&&find('#pcExport').disabled,'invalid-archive');
}finally{window.fetch=savedFetch}
click('#pcRun');await wait(()=>!pcState.waiting,'recover');
check(find(delta).textContent==='-5','checked-again');
click('[data-pc-base="1"]');await wait(()=>!pcState.waiting,'reference');
check(source()==='SYN-B,SYN-A,SYN-C,SYN-D'&&find(delta).textContent==='+5','reverse');
click('#pcContext summary');input('speed_rpm','3050');
check(!find('.pcDelta')&&!find('.pcScore')&&find('#pcExport').disabled,'invalidate');
click('#pcRun');await wait(()=>!pcState.waiting,'unknown');
check(!find('.pcDelta')&&!find('.pcScore'),'stale');
click('[data-pc-report="1"]');
await wait(()=>find('#pane .fileSource')&&find('#pane').textContent.includes('SYN-A'),'report');
check(D.cases[caseIndex].engineering_audit.original_input.reported.Tw===50.2,'exact');
"""


_RESTORE = r"""
await wait(()=>find('#drBody'),'ready');
click('#tabs [data-v="8"]');
const ref=__REF__,old=await alPost({action:'compare_designs',items:[2,1,4,3].map(sequence=>({ref,sequence})),
 context:{speed_rpm:3000,torque_Nm:8,cooling:'water',steady:true,evidence:'SYN-P1'},scoring:null});
const saved=old.comparison,original=window.fetch,calls=[];
check(saved.cases[0].case_id==='SYN-B'&&saved.context.status==='confirmed','fixture');
saved.cases[0].engineering_status='BLOCK';saved.cases[0].metrics.margin_K.value=-600;
saved.cases[0].score={status:'scored',total:99};saved.context.value.evidence='SYN-DISCARD';
window.fetch=(url,init)=>{calls.push(JSON.parse(init.body));return original(url,init)};
const open=doc=>{
 const input=find('#pcRestoreFile'),data=new DataTransfer();
 data.items.add(new File([JSON.stringify(doc)],'comparison.json'));
 input.files=data.files;input.dispatchEvent(new Event('change',{bubbles:true}));
};
const ready=()=>find('#pcRestoreDialog').open&&!find('#pcApplyRestore').hidden;
const rejected=()=>find('#pcRestoreDialog').open&&find('#pcRestoreBody').textContent.includes('未恢复选案');
const staleTick=find('[data-pcc="confirmed"]');
open(saved);
await wait(ready,'preview');
check(calls.length===1&&calls[0].action==='open'&&pcState.items.length===0&&
 find('#pcRestoreBody li b').textContent==='SYN-B'&&!find('#pane').textContent.includes('SYN-DISCARD'),'only-source');
click('#pcApplyRestore');
await wait(()=>!pcState.waiting,'restored');
check(calls.length===2&&calls[1].action==='compare_designs'&&calls[1].context===null&&calls[1].scoring===null,'review-only');
check(pcState.items.map(x=>x.c.case_id).join(',')==='SYN-B,SYN-A,SYN-D,SYN-C'&&
 pcState.result.cases[0].metrics.margin_K.value===100&&pcState.result.cases[0].engineering_status==='PASS'&&
 !find('.pcScore')&&!find('.pcDelta')&&!find('[data-pcc="confirmed"]').checked,'fresh');
staleTick.checked=true;
staleTick.dispatchEvent(new Event('change',{bubbles:true}));
check(!pcState.checked.confirmed&&pcState.result&&!find('[data-pcc="confirmed"]').checked,'old-controls');
const neutral=structuredClone(pcState.result);
for(const patch of [
 d=>{d.scoring.rules=[{}]},d=>{d.scoring.version='OLD'},
 d=>{d.cases[0].required_total=7},d=>{d.cases[1].required_executed=0},d=>{d.cases[1].coverage.partial=9},
 d=>{d.cases[0].metrics.residual_K.unit='W'},d=>{d.cases[0].score.total=0},
 d=>{d.cases[1].score.contributions=[{points:99}]},d=>{d.cases[1].events.push({code:'anomaly_resolved'})}
]){
 const copy=structuredClone(neutral);patch(copy);
 let blocked=false;
 try{pcCheckRestored(copy,pcState.items)}catch(e){blocked=!!e.display}
 check(blocked,'stale-details');
}
for(const [key,value] of Object.entries({speed_rpm:'3000',torque_Nm:'8',cooling:'water',evidence:'SYN-P1'}))
 change(find('[data-pcf="'+key+'"]'),value);
click('[data-pcc="confirmed"]');click('#pcRun');await wait(()=>!pcState.waiting,'new-settings');
const prior=pcState.items,previous=pcState.result;
check(previous?.context.status==='confirmed'&&find('.pcDelta'),'current-result');
open(saved);await wait(ready,'again');click('#pcCancelRestore');
check(!pcState.waiting&&pcState.items===prior&&pcState.fields.speed_rpm==='3000','cancel');
for(const patch of [d=>{d.baseline_index=1},d=>{d.cases[0].ref.sha256='0'.repeat(64)},
 d=>{d.cases[1]=d.cases[0]},d=>{d.cases[0].sequence=1},d=>{d.cases[1].input_sha256='0'.repeat(64)},
 d=>{d.cases[1].case_hash='0'.repeat(64)},d=>{d.cases[1].point_id='SYN-X'}]){
 const copy=structuredClone(saved);patch(copy);open(copy);
 await wait(rejected,'invalid');click('#pcCancelRestore');
 check(pcState.items===prior&&pcState.fields.speed_rpm==='3000','preserve');
}
// 冲突来自已打开的另一份回执，待恢复文件内部本身一致。
const conflict={ref:{run_id:ref.run_id,sha256:'0'.repeat(64)}};
const knownCount=calls.length;
al.history.unshift(conflict);
open(saved);await wait(rejected,'known-ref');click('#pcCancelRestore');
al.history.shift();
check(calls.length===knownCount&&pcState.items===prior,'conflict-before-read');
open(saved);await wait(ready,'before-conflict');
pcState.runs.unshift(conflict);
click('#pcApplyRestore');await wait(rejected,'conflict-after-preview');click('#pcCancelRestore');
pcState.runs.shift();
check(calls.length===knownCount+1&&pcState.items===prior,'conflict-before-apply');
open(saved);await wait(ready,'before-response');
window.fetch=async()=>new Response(JSON.stringify(old));
click('#pcApplyRestore');await wait(rejected,'not-fresh');click('#pcCancelRestore');
check(pcState.items===prior&&pcState.fields.speed_rpm==='3000','no-change');
window.fetch=original;
open(saved);await wait(ready,'before-delay');
let resume;
window.fetch=()=>new Promise(resolve=>{resume=()=>resolve(new Response(JSON.stringify({comparison:neutral})))});
click('#pcApplyRestore');await wait(()=>resume,'pending');click('#pcCancelRestore');resume();
await new Promise(resolve=>setTimeout(resolve,40));
check(!find('#pcRestoreDialog').open&&!pcState.waiting&&pcState.items===prior&&
 pcState.result===previous&&pcState.checked.confirmed&&find('.pcDelta')&&!find('#pcExport').disabled,'stale');
resume=null;click('#pcRun');await wait(()=>resume,'interrupted');
change(find('[data-pcf="speed_rpm"]'),'3010');resume();
await new Promise(resolve=>setTimeout(resolve,40));
check(!pcState.waiting&&!pcState.result&&!find('#pcRestore').disabled,'retry');
window.fetch=original;
"""


_DRAFT = r"""
await wait(()=>find('#drBody'),'ready');
click('#tabs [data-v="8"]');
const ref=__REF__,items=[1,2,3,4].map(sequence=>({ref,sequence}));
const context={speed_rpm:3000,torque_Nm:8,cooling:'water',steady:true,evidence:'SYN-P1'};
const scoring={version:'SYN-V1',rules:[
 {metric:'margin_K',direction:'higher',low:65,high:115,weight:0.6},
 {metric:'abs_residual_K',direction:'lower',low:0,high:0.5,weight:0.4}]};
const {comparison:saved}=await alPost({action:'compare_designs',items,context,scoring});
const open=async(doc)=>{
 const input=find('#pcRestoreFile'),data=new DataTransfer();
 data.items.add(new File([JSON.stringify(doc,null,2)],'comparison.json'));
 input.files=data.files;input.dispatchEvent(new Event('change',{bubbles:true}));
 await wait(()=>find('#pcRestoreDialog').open&&!find('#pcApplyRestore').hidden,'preview');
};
const restore=async()=>{
 click('#pcApplyRestore');await wait(()=>!pcState.waiting,'restore');
 check(!find('#pcRestoreDialog').open&&pcState.result?.scoring.status==='not_requested'&&
  pcState.result.context.status==='missing'&&!find('.pcScore')&&!find('.pcDelta')&&
  !pcPayload().scoring&&!pcPayload().context,'no-automatic');
};
const field=k=>find('[data-pcf="'+k+'"]');
const tick=k=>click('[data-pcc="'+k+'"]');
const run=async()=>{click('#pcRun');await wait(()=>!pcState.waiting,'recheck')};
const draft=text=>pcDraftScale(text,JSON.parse(text));
const text=JSON.stringify(saved),key='"low":65';
check(text.includes(key)&&draft(text).fields.version==='SYN-V1','source');
for(const value of ['1e-500','1e999','0.50000000000000001','-9007199254740993','-9007199254740992','3,"low":65'])
 check(!draft(text.replace(key,'"low":'+value)),'unsafe-number');
for(const patch of [
 d=>{d.version='unknown'},d=>{d.version='C:/SYN-PRIVATE'},d=>{d.version='<img src=x>'},
 d=>{d.rules=[]},d=>{d.rules[0]=null},d=>{d.status='invalid'},d=>{d.rules.push(d.rules[1])},
 d=>{d.rules[0].metric=d.rules[1].metric},d=>{d.rules[0].metric='Pcu_W'},d=>{d.rules[0].direction='auto'},
 d=>{d.rules[0].extra=true},d=>{d.rules[1].low=false},d=>{d.rules[1].high='1'},
 d=>{d.rules[1].low=0.5},d=>{d.rules[0].weight=0.3},d=>{d.rules[0].weight=-1},
 d=>{d.rules[0].weight=1;d.rules[1].weight=1e-20}
]){
 const copy=structuredClone(saved);patch(copy.scoring);
 check(!draft(JSON.stringify(copy)),'reject-scale');
}
const one=structuredClone(saved);
one.scoring.rules.shift();
Object.assign(one.scoring.rules[0],{low:-2e-8,high:0.5000000000000001,weight:1});
await open(one);
check(find('#pcRestoreBody').textContent.includes('-2e-8 至 0.5000000000000001 K'),'original-scale');
click('#pcDraftScale');click('#pcCancelRestore');
check(!pcState.items.length&&!pcState.fields.version,'discard');
await open(saved);
check(!find('#pcDraftScale').checked,'default-off');
await restore();
check(!Object.keys(pcState.fields).length,'skipped');
for(const scoring of [undefined,null,{...saved.scoring,version:'C:/SYN-PRIVATE'}]){
 await open({...saved,scoring});
 check(!find('#pcDraftScale')&&!find('#pcRestoreBody').textContent.includes('SYN-PRIVATE'),'no-leak');
 await restore();
 check(!Object.keys(pcState.fields).length,'independent');
}
const original=window.fetch,requests=[];
window.fetch=(url,init)=>{requests.push(JSON.parse(init.body));return original(url,init)};
await open(saved);click('#pcDraftScale');await restore();
check(requests.length===2&&requests[1].context===null&&requests[1].scoring===null,'read-only');
check(find('#pcScales').open&&field('version').value==='SYN-V1'&&!field('evidence').value&&
 Object.keys(pcState.fields).length===9&&!Object.keys(pcState.checked).length,'draft');
for(const r of scoring.rules)for(const k of ['low','high','direction','weight'])
 check(field(r.metric+'_'+k).value===String(r[k]),'field');
for(const k of ['speed_rpm','torque_Nm','cooling','evidence'])change(field(k),String(context[k]));
tick('confirmed');await run();
check(find('.pcDelta')&&!find('.pcScore')&&!requests.at(-1).scoring,'no-ticks');
change(field('version'),'S2');tick('margin_K');tick('abs_residual_K');await run();
check(requests.at(-1).scoring.version==='S2'&&pcState.result.scoring.version==='S2'&&
 [...document.querySelectorAll('.pcScore')].map(e=>e.textContent).join(',')==='72,78','new-score');
// 在已回填并计分的四案上编辑。核实原文、实际发送的数据、回包与显示。
const set=(k,v)=>change(field(k),v);
const hint=k=>{
 const el=field(k);
 if(!el.hasAttribute('aria-invalid'))return '';
 return document.getElementById(el.getAttribute('aria-describedby')).textContent;
};
const scores=()=>[...document.querySelectorAll('.pcScore')].map(e=>e.textContent).join(',');
for(const invalid of ['1e-500','-1e-500','1e500','3e'+'9'.repeat(30),'9007199254740993','1'.repeat(129),'8.0000000000000001']){
 set('torque_Nm',invalid);tick('confirmed');
 check(pcPayload().context.torque_Nm===null&&hint('torque_Nm'),'invalid-torque');
}
set('torque_Nm','+8.00');set('speed_rpm','3000.00000000000001');
check(!pcPayload().context&&!hint('speed_rpm')&&!find('.pcScore'),'confirmation-cleared');
tick('confirmed');await run();
check(field('speed_rpm').value==='3000.00000000000001'&&hint('speed_rpm').includes('有效位')&&
 requests.at(-1).context.speed_rpm===null&&pcState.result.context.status==='invalid'&&
 pcState.result.cases[0].metrics.margin_K.value===105&&!find('.pcDelta')&&!scores(),'speed-rejected');
set('speed_rpm','+03.00e+3');tick('confirmed');tick('abs_residual_K');
set('margin_K_weight','1.0000000000000001');await run();
check(requests.at(-1).context.speed_rpm===3000&&requests.at(-1).context.torque_Nm===8&&
 !hint('speed_rpm')&&field('margin_K_weight').value==='1.0000000000000001'&&hint('margin_K_weight')&&
 requests.at(-1).scoring.rules[0].weight===null&&pcState.result.scoring.status==='invalid'&&
 find('.pcDelta')&&!scores(),'weight-rejected');
set('margin_K_weight','1');set('abs_residual_K_high','1e500');
await run();
check(!hint('abs_residual_K_high')&&requests.at(-1).scoring.rules.length===1&&scores()==='80,70','unchecked');
tick('abs_residual_K');check(hint('abs_residual_K_high'),'checked-high');
set('abs_residual_K_high','0.0');check(hint('abs_residual_K_high').includes('上界'),'range');
set('abs_residual_K_high','+.5');set('abs_residual_K_low','-0.00');
set('margin_K_weight','.6');set('abs_residual_K_weight','0.4000000000000001');await run();
check(hint('margin_K_weight').includes('合计')&&hint('abs_residual_K_weight').includes('合计')&&
 requests.at(-1).scoring.rules.every(r=>r.weight===null)&&pcState.result.scoring.status==='invalid'&&
 find('.pcDelta')&&!scores(),'sum-rejected');
set('abs_residual_K_weight','4E-1');await run();
check(!find('.pcSetup [aria-invalid]')&&scores()==='72,78','precision-recovered');
// 仅凭当前页面恢复的轮次，无其他目录覆盖。回包若只改必审数，也不能沿用旧评分。
const source=pcState.items[0].r;
check(!al.history.length&&source.cases[0].required_executed===2&&source.cases[0].required_total===2,'receipt-source');
for(const [key,bad] of [['required_executed',0],['required_total',3]]){
 const runCopy=structuredClone(source),tracked=window.fetch;
 runCopy.cases[0][key]=bad;
 const control=find('#pcFile'),dt=new DataTransfer();
 dt.items.add(new File([JSON.stringify(ref)],'SYN.json'));
 control.files=dt.files;
 window.fetch=async()=>new Response(JSON.stringify({run:runCopy}));
 control.dispatchEvent(new Event('change',{bubbles:true}));
 await wait(()=>!pcState.waiting,'read-counts');
 check(pcRuns()[0]===source&&find('#pcReceipts li').dataset.state==='failed'&&!pcState.checked.confirmed&&
  !pcState.result&&!scores()&&find('#pcExport').disabled,'counts-rejected');
 window.fetch=tracked;
 tick('confirmed');await run();
 check(scores()==='72,78','counts-recovered');
}
const restored=pcState.result,trackFetch=window.fetch;
let release;
window.fetch=()=>new Promise(resolve=>{release=()=>resolve(new Response(JSON.stringify({comparison:restored})))});
click('#pcRun');await wait(()=>release,'in-flight');
set('margin_K_low','65.000000000000001');release();
await new Promise(resolve=>setTimeout(resolve,40));
check(!pcState.waiting&&!pcState.result&&hint('margin_K_low')&&!scores()&&find('#pcExport').disabled,'late-score');
window.fetch=trackFetch;
await open(one);click('#pcDraftScale');await restore();
check(!field('margin_K_weight').value&&field('abs_residual_K_weight').value==='1'&&
 !field('cooling').value&&Object.keys(pcState.fields).length===5,'one-rule');
window.fetch=original;
"""


_RECEIPTS = r"""
await wait(()=>find('#drBody'),'ready');
click('#tabs [data-v="8"]');
const [a,b,manifest]=__RECEIPTS__,original=window.fetch,requests=[];
const receive=files=>{
 const input=find('#pcFile'),dt=new DataTransfer();
 check(input.multiple,'picker');
 files.forEach((x,i)=>dt.items.add(new File([typeof x==='string'?x:JSON.stringify(x)],'SYN-PRIVATE-'+i+'.json')));
 input.files=dt.files;input.dispatchEvent(new Event('change',{bubbles:true}));
};
const read=async files=>{receive(files);await wait(()=>!pcState.waiting,'read')};
const rows=()=>[...document.querySelectorAll('#pcReceipts li')].map(e=>e.dataset.state).join(',');
const count=()=>requests.length;
window.fetch=(url,init)=>{requests.push(JSON.parse(init.body));return original(url,init)};
const conflict={...a,sha256:'f'.repeat(64)};
await read([a,conflict,b]);
check(rows()==='failed,failed,opened'&&count()===1&&requests[0].ref.run_id===b.run_id&&pcRuns().length===1,'conflict');
await read([manifest,'{SYN-PRIVATE',b,a,{...b,run_id:[b.run_id]}]);
check(count()===3&&requests.every(x=>x.action==='open')&&rows()==='opened,failed,opened,duplicate,failed'&&
 !find('#pcReceipts').textContent.includes('SYN-PRIVATE')&&pcState.items.length===0&&
 pcRuns().map(x=>x.ref.run_id).join(',')===a.run_id+','+b.run_id,'mixed');
for(const [ref,n] of [[a,2],[b,3]]){
 click('[data-pc-item="'+ref.run_id+':'+n+'"]');
 await wait(()=>!pcState.waiting,'select');
}
const selected=pcState.items,prior=pcState.result;
check(prior?.cases.map(x=>x.case_id).join(',')==='T04,T04'&&selected[0].r!==selected[1].r,'same-name');
change(find('#pcFind'),'T04');
const before=count();
await read([conflict,{},'not-json']);
check(count()===before&&rows()==='failed,failed,failed'&&pcState.result===prior&&
 !find('#pcExport').disabled&&pcState.items===selected&&pcState.find==='T04','preserved');
await read([a]);
check(count()===before+1&&rows()==='opened'&&pcState.result===prior&&pcRuns().length===2,'reopen');
let release;
const delay=()=>new Promise(resolve=>{release=()=>resolve(new Response(JSON.stringify({run:selected[0].r})))});
window.fetch=delay;
receive([a,b]);await wait(()=>release,'pending');
change(find('[data-pcf="speed_rpm"]'),'2300');release();
await new Promise(resolve=>setTimeout(resolve,40));
check(!pcState.result&&!pcState.waiting&&!find('#pcReceipt').disabled&&rows()==='opened'&&
 pcState.fields.speed_rpm==='2300','stale-receipt');
window.fetch=original;
click('#pcRun');await wait(()=>!pcState.waiting,'again');
check(!!pcState.result,'rechecked');
window.fetch=(url,init)=>JSON.parse(init.body).ref.run_id===a.run_id?
 new Response(JSON.stringify({error:'audit_archive_mismatch'}),{status:409}):original(url,init);
await read([a,b]);
check(!pcState.result&&find('#pcExport').disabled&&rows()==='failed,opened'&&pcState.items===selected,'used-archive');
window.fetch=original;
click('#pcRun');await wait(()=>!pcState.waiting,'retry');
check(!!pcState.result,'recovered');
const changed=structuredClone(selected[1].r);
changed.report_view_sha256[2]='0'.repeat(64);
window.fetch=async()=>new Response(JSON.stringify({run:changed}));
await read([b]);
check(!pcState.result&&find('#pcExport').disabled&&rows()==='failed','body-changed');
window.fetch=original;
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="指定本机 Chrome、Chromium 或 Edge")
    args = parser.parse_args(argv)
    try:
        browser = _browser(args.browser)
        with TemporaryDirectory(prefix="mdca-design-") as td:
            folder = Path(td)
            with create_server(audit_root=folder / "runs") as server:
                source = server.page.decode("utf8")
                server.page = _instrument(source, _WORKFLOW)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    _run(browser, server.url, folder / "browser", "四方案、评分、切换参考案和回查")
                    # 换全新浏览器配置，回读上一段测试生成的唯一临时归档。
                    root = folder / "runs"
                    receipts = list(root.glob("*/audit-loop.json"))
                    if len(receipts) != 1:
                        raise RuntimeError("恢复测试需要一份临时回执")
                    receipt = receipts[0]
                    ref = {"run_id": receipt.parent.name, "sha256": hashlib.sha256(receipt.read_bytes()).hexdigest()}
                    before = _archive_hashes(root)
                    server.page = _instrument(source, _RESTORE.replace("__REF__", json.dumps(ref)))
                    _run(browser, server.url, folder / "restore", "从对比文件找回选案、确认与拒绝错配")
                    if _archive_hashes(root) != before:
                        raise RuntimeError("恢复对比时归档发生变化")
                    server.page = _instrument(source, _DRAFT.replace("__REF__", json.dumps(ref)))
                    _run(browser, server.url, folder / "draft", "评分草稿自选、精度与重新确认")
                    if _archive_hashes(root) != before:
                        raise RuntimeError("复用评分草稿时归档发生变化")
                finally:
                    server.shutdown()
                    thread.join()
            if len(list((folder / "runs").glob("[0-9a-f]" * 32))) != 1:
                raise RuntimeError("本次流程未恰好生成一份归档")
            # 另加两轮同名案例。原始清单按字节还原，保留行尾与缩进。
            a, b = _seed_trace(root)
            native = (root / a["run_id"] / "audit-loop.json").read_bytes().decode("utf8")
            before = _archive_hashes(root)
            with _local_copy(folder, _RECEIPTS.replace("__RECEIPTS__", json.dumps([a, b, native]))) as url:
                _run(browser, url, folder / "receipts", "多轮回执、独立失败与所选归档失效")
            if before != _archive_hashes(root):
                raise RuntimeError("打开多轮回执时归档发生变化")
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1
    except (SubprocessError, OSError, ValueError) as error:
        print("方案对比界面回归未完成", type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
