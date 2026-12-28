"""用临时合成归档验证修订副本、确认与回查，不接触现有工作目录的账本。"""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from subprocess import SubprocessError
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from mdca.audit_draft import _EVIDENCE_PLACEHOLDERS
from mdca.audit_loop import audit_loop
from mdca.local_server import create_server
from verification_cases import cases
from verify_gui import _browser, _instrument, _run


_SETUP = r"""
await wait(()=>find('#drBody'),'ready');
click('#tabs [data-v="6"]');
const origin=__REF__;
// 所有服务端明确拒收的占位词，在六列表格预览时也不能填入草稿。
check(__PLACEHOLDERS__.every(term=>!rvProof(term)),'known-placeholders');
check(['N-A','n_a','T.B.D.','待补','mißing','MIẞING'].every(term=>!rvProof(term))&&
 ['N.A.042','无载测量','TBD-74','mißing-74'].every(rvProof),'proof-boundaries');
await alTask(()=>alOpen(origin));
const open=async seq=>{
 click('[data-rv-start="'+seq+'"]');
 await wait(()=>find('.rvGrid'),'loaded');
};
const field=k=>click('[data-rv-field="'+k+'"]');
const edit=(n,code)=>{
 change(find('#rvValue'),n);change(find('#rvMethod'),'measured');
 change(find('#rvEvidence'),code);change(find('#rvReason'),'SYN-record');
};
const preview=async()=>{
 click('#rvPreview');await wait(()=>find('#rvConfirm'),'preview');
 check(find('#rvRun').disabled,'confirm-required');
};
const run=async()=>{
 click('#rvConfirm');click('#rvRun');
 await wait(()=>find('#rvSee'),'saved');
};
const restore=async()=>{
 click('#rvParent');await wait(()=>!al.busy,'parent');
 check(al.current.ref.run_id===origin.run_id,'parent-id');
};
const originalFetch=window.fetch;
const bad=async(transform,action)=>{
 window.fetch=async(...args)=>{
  const response=await originalFetch(...args),data=await response.json();
  transform(data);return new Response(JSON.stringify(data),{status:200});
 };
 try{
  action();
  await wait(()=>find('#rvNotice.bad')&&!find('#rvClose').disabled,'invalid-response');
  check(!find('#rvSee')&&!find('#rvRun')&&al.current.ref.run_id===origin.run_id,'no-stale-run');
 }finally{window.fetch=originalFetch}
};
// 回填表只在当前修订窗口核对。保存用内存截取，表格预览和应用均不能发起请求。
const originalBodySave=rpSave,sheets=[];
rpSave=(name,mime,body)=>sheets.push({name,mime,body});
const openSheet=async()=>{
 click('#rvSheet');await wait(()=>find('#rvCheck')&&!find('#rvCheck').disabled,'sheet-ready');
 check(find('#rvPaste').value===''&&!find('#rvPreview'),'no-old-paste');
};
const template=async()=>{
 await openSheet();
 const n=sheets.length;click('#rvBlank');
 check(sheets.length===n+1,'one-download');
 const {name,mime,body}=sheets[n];
 check(/^MDCA-reply-[0-9a-f]{10}\.tsv$/.test(name)&&mime==='text/tab-separated-values'&&body.startsWith('\uFEFF'),'sheet-name');
 check(!/SYN-|https?:|[/\\]|[a-f0-9]{64}/i.test(body+name)&&!body.includes(origin.run_id),'sheet-minimal');
 const lines=body.replace(/\r\n/g,'\n').trimEnd().split('\n');
 check(lines[0]==='\uFEFFfield\tunit\tvalue\tmethod\tevidence\tbinding','sheet-header');
 for(const line of lines.slice(1))check(/^(reported\.Tw\tC|params\.Pcu\tW)\t\t\t\tMDCA-[a-f0-9]{32}$/.test(line),'blank-values');
 return lines;
};
const filled=(line,v,proof)=>line.replace('\t\t\t\t','\t'+v+'\tmeasured\t'+proof+'\t');
const show=lines=>{
 change(find('#rvPaste'),lines.join('\n'));click('#rvCheck');
};
const reject=(lines,reason)=>{
 show(lines);
 check(!find('#rvChecked')&&find('#rvApply').disabled&&find('#rvNotice.bad')&&find('#rvRows').textContent.includes(reason),'reject-'+reason);
};
const fillSheet=lines=>{
 show(lines);
 check(find('#rvApply').disabled&&!find('#rvPreview'),'no-auto-fill');
 click('#rvChecked');click('#rvApply');
 check(!find('#rvPaste')&&!find('#rvRun'),'draft-only');
};
const denied=async label=>{
 click('#rvPreview');
 await wait(()=>find('#rvNotice.bad')&&!find('#rvClose').disabled,label);
 check(!find('#rvConfirm')&&!find('#rvRun')&&!find('#rvRetry'),'no-invalid-confirmation');
};
"""


_CORRECTIONS = _SETUP + r"""
await open(5);
const otherSheet=await template();
click('#rvCancelSheet');click('#rvClose');
await open(6);
const [head,copper,temp]=await template();
check(copper.startsWith('params.Pcu')&&temp.startsWith('reported.Tw')&&sheets.at(-1).body.trim().split('\n').length===3,'multi');
const temp70=filled(temp,'70.000','SYN-TEMP-70'),cu10=filled(copper,'10.00','SYN-CU-10');
const nativeFetch=window.fetch;let forwarded=0;
window.fetch=(...a)=>{forwarded++;return nativeFetch(...a)};
reject([head,temp,copper],'没有已填写');
reject([head,cu10,'',temp70],'空行');
reject([head,cu10,'',''],'空行');
reject([head,cu10,...Array(66).fill('')],'64 行');
show([head,cu10,'']);check(find('#rvChecked'),'end-newline');
reject([head,cu10,cu10],'同一字段');
reject([head,cu10,temp70.replace('\tC\t','\tK\t')],'单位须为 C');
reject([head,cu10,temp70.replace('reported.Tw','params.Ta')],'不在本案');
reject([head,cu10,temp70.replace('reported.Tw','reported.Tr')],'不在本案');
reject([head,filled(otherSheet[1],'70','SYN-OTHER')],'对照码');
reject([head,cu10,temp70.replace('70.000','=35*2')],'有限数字');
reject([head,cu10,temp70.replace('70.000','1e-999')],'有限数字');
reject([head,cu10,temp70.replace('70.000','0e'+'9'.repeat(100))],'有限数字');
for(const [field,unit,v] of [['reported.Tw_unc','K','-2'],['limits.Tw_max','C','0']]){
 const values=[field,unit,v,'measured','SYN-VAL','MDCA-x'];
 const rows=[{field,target_unit:unit}];
 const parsed=rvParseSheet([head,values.join('\t')].join('\n'),rows,new Map([[field,'MDCA-x']]),new Map());
 check(!parsed.items.length&&parsed.issues.length===1,'numeric-domain');
}
reject([head,cu10,temp70.replace('measured','constructor')],'方法代码');
for(const v of ['待确认','无','待补','待定','未填','暂无','N.A.','T.B.D.','\u3164','\u115F','N/A','unknown','@SYN','＝SYN','<img>','SYN:/test','']){
 reject([head,cu10,temp70.replace('SYN-TEMP-70',v)],'脱敏编号');
}
reject([temp70],'原表头');reject([head,cu10+'\t'],'六列');
show([head,temp70,copper]);
check(find('#rvRows').textContent.includes('仍待补件')&&find('#rvRows').textContent.includes('70.000'),'partial');
click('#rvChecked');change(find('#rvPaste'),'');
check(find('#rvApply').disabled&&!find('#rvChecked'),'reset-on-change');
show([head,temp70]);click('#rvChecked');find('#rvPaste').value='';click('#rvApply');
check(find('#rvNotice.bad')&&find('#rvApply').disabled,'reset-before-write');
click('#rvCancelSheet');
check(find('#rvPreview').disabled&&find('#rvNotice').textContent.includes('已改 0'),'cancel-no-write');
{
 await openSheet();fillSheet([head,temp70,cu10]);
 check(find('#rvValue').value==='70.000'&&find('#rvPreview').disabled,'raw-preserved');
 field('params.Pcu');check(find('#rvValue').value==='10.00','second-value');
 click('#rvUndo');field('reported.Tw');click('#rvUndo');
}
change(find('#rvFilter'),'all');field('reported.Tw');
change(find('#rvMethod'),'measured');
await openSheet();show([head,cu10,temp]);
check(find('#rvRows').textContent.includes('已有草稿，待核对　reported.Tw')&&
 find('#rvNotice').textContent.includes('草稿待核对 1 项')&&!find('#rvNotice').textContent.includes('仍待补 0'),'partial-edit');
click('#rvCancelSheet');
check(!find('#rvValue').value&&!find('#rvEvidence').value&&find('#rvMethod').value==='measured','partial-preserved');
edit('68.1','SYN-EDIT');
await openSheet();
reject([head,cu10,temp70],'已有草稿');
fillSheet([head,cu10,temp]);
field('reported.Tw');check(find('#rvValue').value==='68.1'&&find('#rvReason').value==='SYN-record','no-overwrite');
check(forwarded===0,'no-sheet-request');window.fetch=nativeFetch;
// 说明和多字段分别拒收。未改的字段不能因修复另一项而丢失提示。
change(find('#rvReason'),'待补');
await denied('invalid-note');
check(document.activeElement===find('#rvReason')&&find('#rvNotice').textContent.includes('本轮补件说明')&&
 find('#rvValue').value==='68.1','reason-focus');
change(find('#rvReason'),'SYN-record');
change(find('#rvEvidence'),'T.B.D.');
field('params.Pcu');change(find('#rvEvidence'),'\u3164');
await denied('invalid-manual');
check(document.querySelectorAll('#rvIssues button').length===2,'two-issues');
click('#rvIssues [data-rv-field="params.Pcu"]');
check(document.activeElement===find('#rvEvidence')&&find('#rvValue').value==='10.00','proof-focus');
change(find('#rvEvidence'),'SYN-CU-10');
change(find('#rvReason'),'待补');
await denied('note-with-outstanding-field');
check(document.activeElement===find('#rvReason')&&find('#rvIssues [data-rv-field="reported.Tw"]'),'note-keeps-field');
change(find('#rvReason'),'SYN-record 2');
check(document.querySelectorAll('#rvIssues button').length===1,'other-issue');
click('#rvIssues [data-rv-field="reported.Tw"]');
check(document.activeElement===find('#rvEvidence')&&find('#rvEvidence').value==='T.B.D.','second-focus');
change(find('#rvEvidence'),'SYN-EDIT');
await preview();
check(document.querySelectorAll('.rvChange').length===2&&find('.rvReview').textContent.includes('SYN-CU-10'),'multi-review');
click('#rvBack');field('reported.Tw');click('#rvUndo');field('params.Pcu');click('#rvUndo');change(find('#rvReason'),'');
click('#rvClose');
await bad(r=>{delete r.checks},()=>click('[data-rv-start="1"]'));
click('#rvClose');
await open(1);
check(!find('#rvSheet'),'no-request');
const details=find('.rvFacts').textContent;
check(details.includes('kcl_missing_peddy')&&details.includes('unconverged_cold'),'two-candidates');
click('#rvClose');
await open(3);
check(find('.rvFacts').textContent.includes('反馈增益 1')&&find('.rvFacts').textContent.includes('部分执行'),'gain');
click('#rvClose');
click('[data-al-report="2"]');await wait(()=>!al.busy&&find('.fileSource'),'report');
await open(2);
check(find('[data-rv-field][aria-pressed="true"]').dataset.rvField==='reported.Tw','missing');
// 隐藏上次查看的铜耗后，原值、选中行与实际送审字段必须一致。
field('params.Pcu');change(find('#rvFilter'),'needs');
const activeField=key=>find('.rvQueue [aria-pressed="true"]')?.dataset.rvField===key&&
 find('.rvFocus .rvBar code')?.textContent===key;
check(activeField('reported.Tw'),'visible-editor');
edit('70','SYN-TEMP-70');await preview();
check(document.querySelectorAll('.rvChange').length===1&&find('.rvChange').textContent.includes('70 °C'),'visible-preview');
click('#rvBack');change(find('#rvFilter'),'edited');click('#rvUndo');
check(!find('.rvQueue button')&&!find('#rvValue')&&!find('#rvEvidence')&&find('#rvPreview').disabled,'empty-edit-filter');
change(find('#rvFilter'),'all');check(activeField('reported.Tw'),'first-visible');
change(find('#rvReason'),'');
const t10=await template();
check(t10.length===2&&t10[1].startsWith('reported.Tw'),'single-tw');
const reply=[t10[0],filled(t10[1],'70','SYN-TEMP-70')];
reject([head,temp70],'对照码');
fillSheet(reply);
check(find('#rvValue').value==='70'&&find('#rvMethod').value==='measured'&&find('#rvEvidence').value==='SYN-TEMP-70'&&find('#rvPreview').disabled,'copied-tw');
change(find('#rvReason'),'SYN-record');
await bad(r=>{r.changes[0].after.value=17},()=>click('#rvPreview'));
check(find('#rvValue').value==='70','edit-kept');
await preview();click('#rvBack');
check(!find('#rvConfirm')&&find('#rvValue').value==='70','back');
await preview();
click('#rvConfirm');
await bad(r=>{r.comparison.entries[0].after.case_sequence=9},()=>click('#rvRun'));
check(find('#rvRetry')&&!find('#rvReceipt'),'mismatch');
click('#rvRetry');await wait(()=>find('#rvSee'),'same-receipt');
check(find('.rvPair').textContent.includes('BLOCK')&&find('.rvReview').textContent.includes('新增覆盖'),'coverage-gain');
check(find('.rvReview').innerText.includes('I1 热平衡残差超限'),'gain-still-blocked');
const fullReview=rvOutcome({engineering_status:'INCOMPLETE',required_total:2,required_executed:2,
 status_reasons:['I2_cooling_regime_mismatch']});
check(fullReview.includes('仍需复核')&&fullReview.includes('冷却方式')&&!fullReview.includes('必审未完成'),'review-2-of-2');
const zero=rvOutcome({engineering_status:'BLOCK',status_reasons:['I2_negative_implied_Rws']});
check(zero.includes('热阻非正')&&!zero.includes('热阻为负'),'zero-resistance');
const partial={status:'PARTIAL',reason:'thermal_nodes_unreviewed'};
const simultaneous=rvOutcome({engineering_status:'BLOCK',status_reasons:['I1_kcl_violation','SYN-PRIVATE'],issues:[partial]});
check(simultaneous.includes('I1 热平衡残差超限')&&simultaneous.includes('存在未审热节点')&&
 !simultaneous.includes('SYN-PRIVATE')&&!rvOutcome({engineering_status:'PASS'}),'receipt-scope');
check(rvOutcome({engineering_status:'INCOMPLETE',status_reasons:['required_nodes_not_executed']}).includes('存在未审热节点')&&
 !rvOutcome({engineering_status:'INCOMPLETE'}).includes('存在未审热节点'),'unrecorded-node');
click('#rvSee');await restore();
await open(4);
check(find('.rvOriginal').textContent.includes('10 kW'),'original-unit');
edit('10','SYN-COPPER');
await preview();
check(find('.rvChange').textContent.includes('10 W'),'evidence-unit');
await run();
check(find('.rvReview').textContent.includes('受限'),'unit-scope');
find('#rvDialog').dispatchEvent(new Event('cancel',{cancelable:true}));
check(!find('#rvDialog')&&find('#rvParent')&&document.querySelectorAll('[data-al-report]').length===1,'escape');
await restore();await open(2);
const prior=await template();
check(prior.join('\n')===t10.join('\n'),'prior-binding');
click('#rvCancelSheet');click('#rvClose');
// 在这个浏览器中也实际打开撤回组的原回执，再由新浏览器按该回执重开。
const reopenRef=__WITHDRAWAL_REF__;
await alTask(()=>alOpen(reopenRef));
check(al.current.ref.run_id===reopenRef.run_id,'withdrawal-parent');
await open(2);
const reopenSheet=await template();
check(reopenSheet.length===2&&reopenSheet[1].startsWith('reported.Tw'),'withdrawal-source');
click('#rvCancelSheet');click('#rvClose');
rpSave=originalBodySave;
"""


# 在新浏览器中从同一份原回执取回缺温度的表格，再做撤回和离线核对。
_WITHDRAWAL = _SETUP + r"""
await open(2);
const t10=await template();
check(t10.length===2&&t10[1].startsWith('reported.Tw'),'reopen-tw');
const reply=[t10[0],filled(t10[1],'70','SYN-TEMP-70')];
click('#rvCancelSheet');click('#rvClose');
await open(1);
field('reported.Tw');edit('53.333','SYN-FIX');click('#rvRemove');click('#rvRemove');
check(find('#rvValue').value==='53.333'&&find('#rvEvidence').value==='SYN-FIX','kept');
click('#rvRemove');change(find('#rvEvidence'),'待定');
await denied('invalid-withdrawal');
click('#rvIssues [data-rv-field="reported.Tw"]');
check(!find('#rvValue')&&document.activeElement===find('#rvEvidence')&&find('#rvEvidence').value==='待定','remove-focus');
change(find('#rvEvidence'),'SYN-WITHDRAWN');await preview();
await run();
const changes=find('.rvReview').innerText;
check(changes.includes('失去覆盖')&&!changes.includes('异常消除'),'coverage-lost');

// 截取本地生成的正文，验证保存前再核对、关闭后丢弃迟到响应。
click('#rvSee');
const showPacket=async()=>{
 click('#rpShow');await wait(()=>find('#rpHtml'),'preview-report');
};
const originalSave=rpSave,downloads=[];
rpSave=(name,mime,body)=>downloads.push({name,mime,body});
await showPacket();
const sheet=find('.rpSheet').textContent;
check(sheet.includes('失去覆盖')&&sheet.includes('撤回申报')&&sheet.includes('50 °C')&&
 sheet.includes('漏计涡流损耗')&&sheet.includes('沿用冷态铜耗'),'packet-detail');
check(downloads.length===0,'manual-only');
click('#rpCsv');await wait(()=>downloads.length===1,'csv');
click('#rpHtml');await wait(()=>downloads.length===2,'html');
const [csv,html]=downloads.map(d=>d.body);
check(csv.includes('绕组温度')&&csv.includes('I1')&&csv.includes('I2')&&csv.trim().split('\n').length===2,'dedup');
const offline=new DOMParser().parseFromString(html,'text/html');
check(offline.querySelector('.rpSheet').textContent===sheet&&!offline.querySelector('script,img,a,link,iframe,form'),'offline');
check(!/SYN-|[a-f0-9]{32}|https?:/i.test(html+csv),'privacy');
const intercept=change=>{
 window.fetch=async(...args)=>{
  const r=await originalFetch(...args);
  if(JSON.parse(args[1].body).action!=='review_packet')return r;
  const d=await r.json();change(d);
  return new Response(JSON.stringify(d),{status:200});
 };
};
const blocked=async()=>{
 await wait(()=>find('#rpDialog [role=alert]'),'stale-rejected');
 check(!find('#rpCsv')&&!find('#rpHtml')&&!find('.rpSheet')&&downloads.length===2,'clear-stale');
 click('#rpClose');window.fetch=originalFetch;
};
intercept(d=>{d.binding.sequence=2});click('#rpHtml');await blocked();
intercept(d=>{d.packet.requests[0].reason='=SYN-PRIVATE'});click('#rpShow');await blocked();
intercept(d=>{d.packet.changes[0].before.value=17});click('#rpShow');await blocked();
// 当前离线模板不能表达归档警告。已预览的干净报告，在保存前重新核对。
for(const k of ['source','pair','server']){
 const saved=k==='source';
 if(saved)await showPacket();
 window.fetch=async(...args)=>{
  const action=JSON.parse(args[1].body).action;
  if(k==='server'&&action==='review_packet')return Response.json({error:'audit_packet_archive_conflict'},{status:409});
  const response=await originalFetch(...args);
  if(action!==(saved?'open':'compare')||k==='server')return response;
  const data=await response.json();
  if(saved)data.run.cases[0].archive_warning='invalid_thermal_equilibrium';
  else data.comparison.entries[0].archive_warnings=[{side:'before',path:'/report',code:'audit_view_evidence_conflict'}];
  return Response.json(data);
 };
 click(saved?'#rpCsv':'#rpShow');
 await wait(()=>find('#rpDialog [role=alert]')?.textContent.includes('归档冲突'),'archive-export');
 await blocked();
}
// 复核包直接拒收时，仅显示经验证的侧别、原案序和工程节点，错位详情不得冒用。
for(const which of ['before','after','mixed','wrong']){
 const saved=which==='after';
 if(saved)await showPacket();
 window.fetch=async(...args)=>{
  const request=JSON.parse(args[1].body);
  if(request.action!=='review_packet')return originalFetch(...args);
  const issue={code:'audit_archive_structure_unavailable',check_id:'I1_thermal_kcl',node:'Tw',
   path:'/checks/I1_thermal_kcl/nodes/Tw',sources:['/engineering_audit/checks/9/nodes/Tw']};
  return Response.json({error:which==='mixed'?'audit_packet_archive_conflict':issue.code,details:{
   side:saved?'after':'before',sequence:which==='wrong'?19:saved?1:request.sequence,archive_structure_issues:[issue]}},{status:409});
 };
 click(saved?'#rpHtml':'#rpShow');
 await wait(()=>find('#rpDialog [role=alert]'),'structure-export-hold');
 const note=find('#rpDialog [role=alert]').textContent;
 check(note.includes('已停止导出')&&(which==='wrong'?!note.includes('#')&&!note.includes('Tw'):
  note.includes(saved?'本轮输入 #1':'原轮输入 #1')&&note.includes('I1')&&note.includes('Tw')&&
  (!saved||!note.includes('原轮'))&&(which!=='mixed'||note.includes('归档冲突'))),'structure-export-side');
 await blocked();
}
// 取包后重新读取的两侧摘要与比较轨迹应对应。仅比较响应新增警告也不能继续保存。
for(const area of ['source','current','before','after','mirror']){
 window.fetch=async(...args)=>{
  const response=await originalFetch(...args);
  if(JSON.parse(args[1].body).action!=='compare')return response;
  const d=await response.json();
  const target=area==='source'?d.before.cases[0]:area==='current'?d.after.cases[0]:
   d.comparison.entries[0][area==='mirror'?'before':area];
  target.archive_structure_issues=[{code:'audit_archive_structure_unavailable',check_id:'I2_implied_resistance',node:'Tw',
   path:'/checks/I2_implied_resistance/nodes/Tw',sources:[(area==='mirror'?'/consistency/execution/':'/engineering_audit/checks/')+'10/nodes/Tw']}];
  return Response.json(d);
 };
 click('#rpShow');
 await wait(()=>find('#rpHtml')||find('#rpDialog [role=alert]'),'structure-packet-refresh');
 check(!find('#rpHtml')&&!!find('#rpDialog [role=alert]'),'structure-packet-guard');
 await blocked();
}
for(const change of [
 d=>{d.packet.after.anomalies=['I1_kcl_violation']},
 d=>{d.packet.changes[0].before.unit=null},
 d=>{d.packet.requests[0].reason='anomaly_resolved'},
 d=>{d.packet.events[0].code='anomaly_resolved'},
 // 仅比较结果给出的 Tw 缺标事件可携带该原因，补件要求和撤回记录不能冒用。
 d=>{d.packet.requests[0].reason='declaration_evidence_missing'},
 d=>{d.packet.requests[0].reason='declaration_evidence_invalid'},
 d=>{d.packet.requests[0].reason='i2_rws_after_unavailable'},
 d=>{d.packet.events.find(e=>e.code==='coverage_lost'&&e.node==='Tw'&&e.check_id==='I2_implied_resistance').reason='declaration_evidence_invalid'},
 d=>{d.packet.events.find(e=>e.code==='coverage_lost'&&e.node==='Tw').reason='declaration_evidence_missing'},
 d=>{d.packet.after.checks[0].nodes.find(n=>n.node==='Tw').comparison=d.packet.before.checks[0].comparison}
]){
 intercept(change);click('#rpShow');await blocked();
}
// 在异步保存的四个边界分别关闭预览。旧请求不得继续回查，也不得下载。
for(const delayedAction of ['review_packet','open','compare','report']){
 await showPacket();
 let release,held=false,unexpected=0;
 const gate=new Promise(r=>{release=r});
 window.fetch=async(...args)=>{
  const response=await originalFetch(...args);
  if(JSON.parse(args[1].body).action===delayedAction){held=true;await gate}
  return response;
 };
 click('#rpHtml');await wait(()=>held,'hold-save-'+delayedAction.replaceAll('_','-'));
 click('#rpClose');window.fetch=originalFetch;await showPacket();
 window.fetch=(...args)=>{unexpected++;return originalFetch(...args)};
 release();await new Promise(r=>setTimeout(r,80));
 window.fetch=originalFetch;
 check(downloads.length===2&&unexpected===0&&document.querySelectorAll('#rpDialog').length===1&&
  find('.rpSheet').textContent===sheet,'stale-save-'+delayedAction.replaceAll('_','-'));
 click('#rpClose');
}
rpSave=originalSave;
// 同样缺 Tw，旧轮表格仍须拒收，原案重新打开时则可复用。
await open(1);
const withdrawn=await template();
check(withdrawn.length===2&&withdrawn[1].startsWith('reported.Tw')&&withdrawn[1]!==t10[1],'withdrawn-tw');
reject(reply,'对照码');
click('#rvCancelSheet');click('#rvClose');
await restore();await open(2);
const reopened=await template();
check(reopened.join('\n')===t10.join('\n'),'stable-binding');
click('#rvCancelSheet');click('#rvClose');
rpSave=originalBodySave;
"""


_VERIFICATION = _SETUP + r"""
// 格式检查保留原始数值文本。一个非零量下溢，不得影响同批的显式零和语法错误。
{
 const raw='{"schema":"1.0","case_id":"SYN-SMALL","params":{"Peddy":{"value":-1e-500,"unit":"W"}},"limits":{}}';
 const items=await Promise.all([raw,raw.replace('SMALL','ZERO').replace('-1e-500','0'),'{"broken":}'].map(s=>alReadItem(new File([s],'syn.json'))));
 const result=await alPost({action:'inspect_inputs',cases:items.map(alCaseData)});
 const codes=alInspectionRows(result,items);
 check(items[0].text===raw&&codes[0]==='unrepresentable_case_number'&&codes[1]===null&&codes[2]==='invalid_case_json','underflow-isolated');
 check(alFormatTips[codes[0]].includes('指数')&&alLabel(codes[0]).includes('非零'),'underflow-tip');
}
// 旧档只读可查。服务确认原件不能无损修订时，保留草稿供回查，不能当作回执丢失而重试。
for(const step of ['preview_revision','run_revision']){
 await open(1);field('reported.Tw');edit('53.333','SYN-SMALL-SOURCE');
 if(step==='run_revision')await preview();
 const savedConfirm=window.confirm;
 let calls=0;
 window.fetch=async(...args)=>{
  if(JSON.parse(args[1].body).action!==step)return originalFetch(...args);
  calls++;
  return Response.json({error:'audit_revision_unrepresentable_source'},{status:409});
 };
 try{
  if(step==='run_revision'){click('#rvConfirm');click('#rvRun')}else click('#rvPreview');
  await wait(()=>find('#rvNotice.bad')&&!find('#rvClose').disabled,'underflow-rejected');
  check(find('#rvNotice').textContent.includes('非零')&&find('#rvNotice').textContent.includes('新案'),'underflow-source');
  check(!find('#rvRun')&&!find('#rvRetry')&&!find('#rvPreview')&&!find('#rvSheet')&&!find('#rvSee'),'underflow-no-retry');
  check(find('#rvValue')?.value==='53.333'&&find('#rvValue').readOnly&&find('#rvEvidence')?.value==='SYN-SMALL-SOURCE'&&
        find('#rvReason')?.value==='SYN-record'&&find('#rvReason').readOnly,'underflow-keeps-draft');
  field('params.Pcu');field('reported.Tw');
  check(find('#rvValue')?.value==='53.333'&&find('#rvValue').readOnly&&calls===1&&al.current.ref.run_id===origin.run_id,'underflow-local-only');
  window.confirm=()=>true;click('#rvClose');
 }finally{window.fetch=originalFetch;window.confirm=savedConfirm}
}
// 两次独立解码的错误申报仍可通过原轮证据核对，允许用标量纠正。
click('[data-rv-start="12"]');
await wait(()=>find('#rvNotice.bad')||find('.rvGrid'),'malformed-loaded');
check(find('.rvGrid')&&find('.rvIntervalAudit')?.textContent.includes('点值待核'),'malformed-point');
field('reported.Tw');edit('53.333','SYN-REPORTED');
await preview();
check(find('.rvReview .rvIntervalAudit')?.textContent.includes('[52, 55] °C'),'malformed-preview');
click('#rvBack');click('#rvUndo');change(find('#rvReason'),'');click('#rvClose');
// 即使区间只存在于只读声明中，遗漏整个投影也必须拒收。
window.fetch=async(...args)=>{
 const response=await originalFetch(...args);
 if(JSON.parse(args[1].body).action!=='revision')return response;
 const data=await response.json();delete data.interval_reviews;
 return new Response(JSON.stringify(data),{status:response.status});
};
click('[data-rv-start="11"]');
await wait(()=>find('#rvNotice.bad')||find('.rvGrid'),'readonly-guard');
check(!find('.rvGrid')&&!find('#rvPreview')&&find('#rvNotice').textContent.includes('区间'),'readonly-omission');
window.fetch=originalFetch;click('#rvClose');await open(11);
check(find('.rvIntervalAudit')?.textContent.includes('params.A_case')&&
 !find('[data-rv-jump="params.A_case"]')&&!find('[data-rv-field="params.A_case"]')&&
 !find('.rvIntervalAudit').textContent.includes('V5_interval'),'readonly-indicator');
click('#rvClose');
// 原案仍为 PASS。未编辑的字段也必须在填写和确认前显示原档警告。
await open(10);
const flagged=()=>find('.rvIntervalAudit')?.textContent||'';
check(flagged().includes('params.Pcu')&&flagged().includes('[7, 8] W')&&flagged().includes('V5_interval WARN')&&
 !flagged().includes('跨单位')&&!flagged().includes('params.A_case'),'prior-interval');
field('reported.Tw');edit('53.334','SYN-POINT');
change(find('#rvFilter'),'edited');
click('.rvIntervalAudit [data-rv-jump="params.Pcu"]');
check(find('#rvFilter').value==='all'&&find('.rvFocus code').textContent==='params.Pcu','interval-jump');
field('reported.Tw');check(find('#rvValue').value==='53.334','interval-retain');
await bad(r=>{delete r.interval_reviews},()=>click('#rvPreview'));
check(find('#rvRefresh')&&!find('#rvRun'),'stale-interval');
click('#rvRefresh');await wait(()=>find('#rvPreview')&&!find('#rvPreview').disabled,'interval-refreshed');
check(find('#rvValue').value==='53.334'&&find('#rvEvidence').value==='SYN-POINT'&&flagged().includes('V5_interval WARN'),'refresh-keeps-draft');
await preview();
check(find('.rvReview .rvIntervalAudit')&&flagged().includes('[7, 8] W')&&flagged().includes('params.Pcu'),'prior-at-confirm');
click('#rvBack');click('#rvUndo');change(find('#rvReason'),'');click('#rvClose');
await open(9);
const scoped=await template();
check(scoped.length===2&&scoped[1].startsWith('reported.Tw'),'interval-locked-excluded');
click('#rvCancelSheet');click('#rvClose');
await open(8);field('params.Pcu');
check(find('.rvOriginal').textContent.includes('原区间 [0.009, 0.011] kW')&&
 find('.rvLocked')?.textContent.includes('目标单位 W')&&find('.rvLocked').textContent.includes('原表副本')&&
 !find('#rvValue')&&!find('#rvSheet')&&find('#rvPreview').disabled,'interval-locked');
field('reported.Tw');
check(find('#rvValue')&&!find('.rvLocked'),'interval-isolated');
field('params.Peddy');
check(find('#rvValue')&&!find('#rvRemove')&&find('.rvOriginal').textContent.includes('[1, 2] W'),'interval-no-remove');
edit('1.6','SYN-EDDY');
await bad(r=>{delete r.changes[0].after.raw.interval},()=>click('#rvPreview'));
await preview();
check(find('.rvReview').textContent.includes('本轮区间 [1, 2] W'),'interval-unverified');
click('#rvBack');click('#rvUndo');change(find('#rvReason'),'');
click('#rvClose');
await open(7);field('params.Pcu');
check(!find('.rvIntervalAudit'),'no-false-interval-alert');
check(find('.rvOriginal').textContent.includes('原区间 [9, 13] W')&&
 find('.rvFocus').textContent.includes('保留原区间'),'interval-same');
const pick=v=>change(find('#rvVerified'),v);
const cleared=msg=>check(find('#rvVerified')?.value==='',msg);
cleared('old-verification-not-carried');
edit('12','SYN-NEW-001');
await denied('verification-required');
click('#rvIssues [data-rv-field="params.Pcu"]');
check(document.activeElement.id==='rvVerified','verification-target');
for(const [key,value] of [['rvValue','12.00'],['rvMethod','analytic'],['rvEvidence','SYN-NEW-002'],['rvConvergence','converged']]){
 pick('true');change(find('#'+key),value);cleared('stale-'+key);
}
pick('true');field('reported.Tw');check(!find('#rvVerified'),'unrelated-row');
field('params.Pcu');check(find('#rvVerified')?.value==='true','own-selection');
await preview();
check(find('.rvReview').textContent.includes('本轮声明已验证')&&
 find('.rvReview').textContent.includes('本轮区间 [9, 13] W'),'affirmed');
click('#rvBack');pick('false');
for(const mutate of [
 v=>{delete v.interval},v=>{v.interval=[1,2]},
 v=>{v.verified=true},v=>{v.conservatism='optimistic'},v=>{v.source='SYN-ORIGINAL'},
 v=>{v.value=10},v=>{v.unit='kW'},v=>{v.palette.method='measured'},v=>{delete v.palette.convergence}
])await bad(r=>mutate(r.changes[0].after.raw),()=>click('#rvPreview'));
await preview();
check(find('.rvReview').textContent.includes('本轮未验证'),'unverified-preview');
await run();
const item=al.current.revision.changes[0],raw=item.after.raw;
check(JSON.stringify(raw.interval)==='[9,13]'&&find('.rvReview').textContent.includes('本轮区间 [9, 13] W'),'interval-after');
check(item.before.raw.verified===true&&raw.verified===false&&raw.value===12&&
 !Object.hasOwn(raw,'conservatism')&&item.after.evidence.verified===false&&
 find('.rvReview').textContent.includes('本轮未验证'),'explicit-unverified');
click('#rvSee');
const savedReceipt=al.current.ref;
await alTask(()=>alOpen(savedReceipt));
check(find('.rvLine').textContent.includes('选择了“未验证”'),'verification-lineage');
let report=null;
rpSave=(name,mime,body)=>{report=body};
click('#rpShow');await wait(()=>find('#rpHtml'),'verification-packet');
check(find('.rpPane').textContent.includes('本轮未验证')&&
 find('.rpSheet').textContent.includes('申报区间与单位')&&!find('.rpSheet .rpWarn'),'verification-preview');
click('#rpHtml');await wait(()=>report,'verification-save');
check(report.includes('本轮未验证')&&!report.includes('SYN-NEW-002')&&
 report.split('[9, 13] W').length===3,'verification-offline');
report=null;
window.fetch=async(...args)=>{
 const response=await originalFetch(...args),data=await response.json();
 if(data.packet)data.packet.changes[0].verification='declared_verified';
 return new Response(JSON.stringify(data),{status:response.status});
};
click('#rpHtml');
await wait(()=>!find('#rpHtml')||report,'verification-recheck');
check(!report&&!find('.rpSheet'),'verification-mismatch');
click('#rpClose');click('#rpShow');
await wait(()=>find('#rpDialog [role="alert"]')||find('#rpHtml'),'verification-first');
check(!report&&!find('#rpHtml')&&!find('.rpSheet'),'verification-first-mismatch');
window.fetch=originalFetch;
for(const mutate of [
 r=>{delete r.interval_review},r=>{r.interval_review.bounds[0]=8},
 r=>{r.interval_review.origin='unit_change'},r=>{r.interval_review.v5='WARN'}
]){
 click('#rpClose');
 window.fetch=async(...args)=>{
  const response=await originalFetch(...args);
  if(JSON.parse(args[1].body).action!=='review_packet')return response;
  const data=await response.json();
  mutate(data.packet.after.declarations.find(v=>v.field==='params.Pcu'));
  return new Response(JSON.stringify(data),{status:response.status});
 };
 click('#rpShow');
 await wait(()=>find('#rpDialog [role="alert"]')||find('#rpHtml'),'interval-guard');
 check(!report&&!find('#rpHtml')&&!find('.rpSheet'),'interval-mismatch');
 window.fetch=originalFetch;
}
"""


# 故意让第二案的节点记录损坏。第一案预检失败，输入序号与归档序号相差一位。
_ISOLATION = _SETUP + r"""
const a=find('#al-case-1'),b=find('#al-case-2');
check(a&&b&&a.querySelector('[data-archive-structure="primary"]')&&
 a.textContent.includes('原记录 PASS')&&a.textContent.includes('I1')&&a.textContent.includes('Tw')&&
 !a.querySelector('[data-rv-start]')&&!b.querySelector('[data-archive-structure]')&&
 b.querySelector('[data-rv-start="3"]'),'structure-isolation');
const limited=al.current.cases[1],primary=limited.archive_structure_issues[0];
check(limited.entry===1&&limited.sequence===2&&primary.sources.length===2,'structure-index');
for(const edit of [x=>x.path='/checks/I2_implied_resistance/nodes/Tw',x=>x.sources=['SYN-UNBOUND'],
                   x=>x.sources.push(x.sources[0])]){
 const doc=structuredClone(al.current);
 edit(doc.cases[1].archive_structure_issues[0]);
 let stopped=false;
 try{alCheckRun(doc)}catch{stopped=true}
 check(stopped,'structure-bad-summary');
}
click('[data-al-report="2"]');
await wait(()=>!al.busy,'structure-read');
const peek=find('#alOriginal');
check(peek?.open&&peek.textContent.includes('reported.Tw')&&peek.textContent.includes('53.333')&&
 peek.textContent.includes(primary.sources[0])&&!peek.querySelector('[data-rv-start]'),'structure-readonly');
click('#alOriginal button');
// 主节点损坏时，仍须由原报告核对执行冲突。两处摘要同时漏报也不能显示成无冲突。
const disputed=al.current.cases[3],stripped=structuredClone(al.current);
check(disputed.execution_archive_conflicts?.length&&structureHeld(disputed),'structure-conflict-summary');
delete stripped.cases[3].execution_archive_conflicts;
window.fetch=async(...args)=>{
 const response=await originalFetch(...args),data=await response.json();
 delete data.execution_archive_conflicts;
 return Response.json(data);
};
let refused=false;
try{await alReadReport(stripped,4,true)}catch{refused=true}finally{window.fetch=originalFetch}
check(refused,'structure-conflict-omitted');
click('[data-al-report="4"]');
await wait(()=>!al.busy,'structure-both');
check(find('#alOriginal [data-execution-warning]')?.textContent.includes('/consistency/ran')&&
 !!find('#alOriginal [data-archive-structure]'),'structure-both-open');
click('#alOriginal button');
// 兼容副本异常不授予新的修订、导出权限。主记录原值可以独立回查。
check(find('#al-case-4 [data-archive-structure="mirror"]')&&find('#al-case-4 [data-rv-start="5"]'),'structure-mirror');
click('[data-al-report="5"]');
await wait(()=>!al.busy,'structure-mirror-open');
check(find('#alOriginal [data-archive-structure="mirror"]')&&find('#alOriginal')?.textContent.includes('53.333')&&
 !find('#alOriginal [data-rv-start]'),'structure-mirror-original');
click('#alOriginal button');
await open(3);
field('reported.Tw');edit('53.334','SYN-B-UPDATE');
await preview();await run();click('#rvSee');
check(al.current.cases[0].case_id==='SYN-INTACT'&&al.diff.data.entries.length===1&&
 al.diff.data.entries[0].before.case_sequence===3&&!find('#al-pair-0 [data-archive-structure]'),'structure-binding');
click('#rpShow');await wait(()=>find('#rpDialog .rpSheet')||find('#rpDialog [role=alert]'),'structure-packet');
check(find('#rpHtml')&&find('.rpSheet')?.textContent.includes('53.334'),'structure-intact-package');
click('#rpClose');await restore();
check(!!find('#al-case-1 [data-archive-structure]')&&!!find('[data-rv-start="3"]'),'structure-return');
// 重新打开归档，从真实比较、复核包与另存 HTML 验证 I2 空标志的含义。
await alTask(()=>alOpen(__INVALID_REF__));
let offline='';
rpSave=(name,mime,body)=>{offline=body};
click('#rpShow');
await wait(()=>find('#rpHtml')||find('#rpDialog [role=alert]'),'invalid-packet');
const warning=find('.rpSheet .rpEvent[data-tone="risk"]')?.textContent||'';
check(find('#rpHtml')&&warning.includes('I2')&&warning.includes('申报标志无效')&&
 warning.includes('null')&&!warning.includes('撤回申报'),'invalid-preview');
click('#rpHtml');await wait(()=>offline,'invalid-save');
check(offline.includes('申报标志无效')&&!offline.includes('撤回申报')&&offline.includes('53.335'),'invalid-offline');
click('#rpClose');
// 普通补件只增加 Ts。新 Rws 为正，不能替代原来的 Rws_given_Rsa。
await alTask(()=>alOpen(origin));
await open(6);change(find('#rvFilter'),'all');field('reported.Ts');edit('35','SYN-TS');
await preview();await run();
check(find('.rvReview [data-rws-review]')?.textContent.includes('改按申报 Ts')&&
 !find('.rvReview').innerText.includes('I2 · 异常消除'),'rws-revision');
click('#rvSee');
check(find('#al-pair-0 [data-rws-review]')?.textContent.includes('Rws'),'rws-after-revision');
offline='';
click('#rpShow');await wait(()=>find('#rpHtml')||find('#rpDialog [role=alert]'),'rws-preview');
const matching='.rpSheet .rpEvent[data-tone="risk"]';
const evidence=[...document.querySelectorAll(matching)].some(x=>x.innerText.includes('改按申报 Ts')&&x.innerText.includes('Rws'));
check(!!find('#rpHtml')&&evidence&&!find('.rpSheet').innerText.includes('异常消除 · I2'),'rws-review-sheet');
click('#rpHtml');await wait(()=>offline,'rws-save');
check(offline.includes('改按申报 Ts')&&offline.includes('按 Rsa 反推')&&offline.includes('按 Ts 反推')&&
 !offline.includes('异常消除 · I2')&&!offline.includes('SYN-TS'),'rws-paper');
// 旧档缺阈值，或原值无可用数值投影时，保留原接口的空值语义。有效值被替换仍拒绝。
for(const key of ['Rws_given_Rsa','Rws']){
 const mirror=(value_K_per_W,threshold_K_per_W)=>({value_K_per_W,threshold_K_per_W});
 check(rwsPacketMatches({[key]:0},mirror(0,null))&&
  rwsPacketMatches({[key]:'missing',threshold:0},mirror(null,0))&&
  rwsPacketMatches({[key]:false,threshold:false},mirror(null,null))&&
  rwsPacketMatches({[key]:null},null)&&!rwsPacketMatches({[key]:null},mirror(null,null))&&
  !rwsPacketMatches({[key]:1},mirror(1,0))&&!rwsPacketMatches({[key]:0},mirror(null,null)), 'rws-projection');
}
// 比较事件与包中原因或异常码不一致时，不使用此前预览。
for(const modify of [x=>x.reason='i2_rws_after_unavailable',x=>x.finding_code='I2_negative_implied_R',
 x=>delete x.finding_code,x=>x.node='Tw',
 (_,p)=>p.after.checks.find(c=>c.check_id==='I2_implied_resistance').resistance.value_K_per_W=3,
 (_,p)=>p.before.checks.find(c=>c.check_id==='I2_implied_resistance').resistance=null]){
 offline='';
 window.fetch=async(...args)=>{
  const resp=await originalFetch(...args);
  if(JSON.parse(args[1].body).action!=='review_packet')return resp;
  const data=await resp.json();modify(data.packet.events.find(e=>e.reason==='i2_rws_basis_changed'),data.packet);
  return Response.json(data);
 };
 click('#rpHtml');await wait(()=>find('#rpDialog [role=alert]')||offline,'rws-recheck');
 window.fetch=originalFetch;
 check(!offline&&!find('#rpHtml')&&!find('.rpSheet'),'rws-no-mismatch');
 click('#rpClose');click('#rpShow');await wait(()=>find('#rpHtml'),'rws-reopen');
}
click('#rpClose');
// 损坏的行码不应阻止查看原值或补件，不能按字符、对象属性或嵌套值解释。
const rwsID='I2_negative_implied_Rws',i2ID='I2_implied_resistance';
for(const raw of [7,false,null,rwsID,{[rwsID]:true},[0,[rwsID],'I1_kcl_violation','SYN-INVALID']]){
 const row={check:i2ID,finding_codes:raw},snapshot=JSON.stringify(row),q=rowFindingList(row,[rwsID]);
 check(!q.codes.length&&q.omitted&&snapshot===JSON.stringify(row),'i2-list-isolation');
}
const codeOrigin=__CODE_REF__;
for(const [key,kind] of [[3,'type'],[4,'mixed'],[5,'cooling']]){
 await alTask(()=>alOpen(codeOrigin));await open(key);
 const row=[...document.querySelectorAll('.rvFacts section')].find(x=>x.textContent.includes(i2CodeWarning));
 const note=row?.querySelector('.rvProblem')?.textContent||'';
 check(note.includes(i2CodeWarning)&&!note.includes('[object Object]')&&!note.includes('SYN-INVALID')&&
  !note.includes('I1')&&note.includes(rvLabel(rwsID))===(kind==='mixed'),'i2-projected-codes');
 if(kind==='cooling')check(note.includes(rvLabel('I2_cooling_regime_mismatch')),'i2-cooling-retained');
 change(find('#rvFilter'),'all');field('reported.Ts');edit('35','SYN-CODE-TEST');
 await preview();await run();
 check(find('.rvReview [data-rws-review]')?.textContent.includes('改按申报 Ts'),'i2-damaged-response');
 click('#rvSee');offline='';
 click('#rpShow');await wait(()=>find('#rpHtml')||find('#rpDialog [role=alert]'),'i2-damaged-packet');
 check(!!find('#rpHtml')&&find('.rpSheet').innerText.includes('原绕组热阻异常需复核'),'i2-damaged-held');
 click('#rpHtml');await wait(()=>offline,'i2-damaged-save');
 check(offline.includes('原绕组热阻异常需复核')&&!offline.includes('异常消除 · I2')&&
  !offline.includes('SYN-INVALID')&&!offline.includes('[object Object]'),'i2-damaged-paper');
 for(const changePacket of [p=>p.notices=p.notices.filter(n=>n!=='details_omitted'),
                           p=>p.before.checks.find(c=>c.check_id===i2ID).anomalies=kind==='type'?[rwsID]:[]]){
  offline='';
  window.fetch=async(...args)=>{
   const resp=await originalFetch(...args);
   if(JSON.parse(args[1].body).action!=='review_packet')return resp;
   const data=await resp.json();changePacket(data.packet);return Response.json(data);
  };
  click('#rpHtml');await wait(()=>find('#rpDialog [role=alert]')||offline,'i2-damaged-recheck');
  window.fetch=originalFetch;
  check(!offline&&!find('#rpHtml')&&!find('.rpSheet'),'i2-damaged-rejected');
  click('#rpClose');click('#rpShow');await wait(()=>find('#rpHtml'),'i2-damaged-reopen');
 }
 click('#rpClose');
}
"""


def _isolation_seed(folder):
    from unittest.mock import patch
    from mdca import replay

    valid = next(r["input"] for r in cases() if r["id"] == "T01")
    rws = deepcopy(next(r["input"] for r in cases() if r["id"] == "T02"))
    rws["params"]["Peddy"]["value"] = 0
    items = []
    for doc in ({}, dict(valid, case_id="SYN-INCOMPLETE-RECORD"), dict(valid, case_id="SYN-INTACT"),
                dict(valid, case_id="SYN-DAMAGED-CONFLICT"), dict(valid, case_id="SYN-OLD-COPY"), rws,
                dict(rws, case_id="SYN-I2-TYPE"), dict(rws, case_id="SYN-I2-MIXED"), dict(rws, case_id="SYN-I2-COOLING")):
        text = json.dumps(doc, ensure_ascii=False)
        items.append({"text": text, "sha256": sha256(text.encode()).hexdigest()})
    audit = replay.audit

    def altered(*args, **kwargs):
        report = audit(*args, **kwargs)
        if report["case_id"] in ("SYN-INCOMPLETE-RECORD", "SYN-DAMAGED-CONFLICT"):
            for rows in (report["engineering_audit"]["checks"], report["consistency"]["execution"]):
                next(c for c in rows if c["check"] == "I1_thermal_kcl")["nodes"]["Tw"] = None
        if report["case_id"] == "SYN-DAMAGED-CONFLICT":
            report["consistency"]["ran"] = False
        if report["case_id"] in ("SYN-I2-TYPE", "SYN-I2-MIXED", "SYN-I2-COOLING"):
            for rows in (report["engineering_audit"]["checks"], report["consistency"]["execution"]):
                i2 = next(c for c in rows if c["check"] == "I2_implied_resistance")
                i2["finding_codes"] = {
                    "SYN-I2-TYPE": 7,
                    "SYN-I2-MIXED": [{}, ["I2_negative_implied_R"], "I1_kcl_violation",
                                     "I2_negative_implied_Rws", "SYN-INVALID-ENTRY", None],
                    "SYN-I2-COOLING": ["I2_boglietti_cooling_ref", "I2_cooling_regime_mismatch",
                                        ["I2_negative_implied_Rws"], None],
                }[report["case_id"]]
        if report["case_id"] == "SYN-OLD-COPY":
            report["engineering_audit"]["checks"] = deepcopy(report["engineering_audit"]["checks"])
            rows = report["consistency"]["execution"]
            next(c for c in rows if c["check"] == "I2_implied_resistance")["nodes"]["Tw"] = None
        return report

    request = dict(action="run", confirmed=True, design_id="SYN", version="v1", point_id="P1", cases=items)
    # 两组都保留首项预检失败和正常案。异常码组另用短批次，反复核对复核包时不读取无关档案。
    with patch.object(replay, "audit", side_effect=altered):
        ref = audit_loop(folder, json.dumps(dict(request, cases=items[:6])).encode())["run"]["ref"]
        code_items = [items[0], items[2], *items[6:]]
        code_ref = audit_loop(folder, json.dumps(dict(request, cases=code_items)).encode())["run"]["ref"]

    # 只在合成副本归档前注入空标志，保留两处执行记录及原始申报。
    def empty_flag(*args, **kwargs):
        report = audit(*args, **kwargs)
        for rows in (report["engineering_audit"]["checks"], report["consistency"]["execution"]):
            next(c for c in rows if c["check"] == "I2_implied_resistance")["nodes"]["Tw"]["declared"] = None
        return report

    data = dict(ref=ref, sequence=3, reason="SYN-CHECK", edits={"reported.Tw": {
        "mode": "manual", "value": "53.335", "unit": "C", "method": "measured", "evidence": "SYN-FLAG"}})
    with patch.object(replay, "audit", side_effect=empty_flag):
        draft = audit_loop(folder, json.dumps(dict(data, action="preview_revision")).encode())
        saved = dict(data, action="run_revision", confirmed=True, preview_token=draft["preview_token"])
        return ref, code_ref, audit_loop(folder, json.dumps(saved).encode())["run"]["ref"]


def _intact(before, after):
    # 允许另起新轮。每个已有轮次内，文件集合和内容都应完全一致。
    roots = {p.parts[0] for p in before}
    return before == {p: digest for p, digest in after.items() if p.parts[0] in roots}


def _isolation_flow(folder, browser, server, original, prior):
    runs = folder / "runs"
    ref, code_ref, invalid = _isolation_seed(runs)
    before = _snapshot(runs)
    if not _intact(prior, before):
        raise RuntimeError("混合批次造档时改动了已有归档")
    count = len(list(runs.glob("[0-9a-f]" * 32)))
    flow = _ISOLATION.replace("__REF__", json.dumps(ref)).replace("__INVALID_REF__", json.dumps(invalid))
    flow = flow.replace("__CODE_REF__", json.dumps(code_ref))
    server.page = _instrument(original, flow.replace("__PLACEHOLDERS__", json.dumps(sorted(_EVIDENCE_PLACEHOLDERS))))
    _run(browser, server.url, folder / "isolation", "受损案回查、正常案补件与复核包绑定")
    after = _snapshot(runs)
    if len(list(runs.glob("[0-9a-f]" * 32))) != count + 5 or not _intact(before, after):
        raise RuntimeError("补件归档轮数不符或旧档发生变化")


def _seed(folder):
    records = {r["id"]: r["input"] for r in cases()}
    items = []
    extra = dict(records["T10"], case_id="SYN-OTHER")
    multi = deepcopy(dict(records["T10"], case_id="SYN-MULTI"))
    del multi["params"]["Pcu"]
    verified = deepcopy(dict(records["T04"], case_id="SYN-VERIFIED"))
    verified["params"]["Pcu"].update(verified=True, source="SYN-ORIGINAL", conservatism="conservative")
    verified["params"]["Pcu"]["interval"] = [9, 13]
    different = deepcopy(dict(records["T01"], case_id="SYN-INTERVAL"))
    different["params"]["Pcu"].update(value=.010, unit="kW", interval=[.009, .011], verified=True, source="SYN-OLD-KW")
    different["params"]["Peddy"].update(verified=False, interval=[1, 2])
    mixed = deepcopy(dict(different, case_id="SYN-MIXED"))
    del mixed["reported"]["Tw"]
    warned = deepcopy(dict(records["T01"], case_id="SYN-INTERVAL-WARNING"))
    warned["params"]["Pcu"]["interval"] = [7, 8]
    warned["params"]["A_case"] = {"value": .2, "unit": "m²", "interval": [.1, .3],
                                     "source": "SYN-AREA", "verified": True, "palette": {"method": "measured"}}
    readonly = deepcopy(dict(records["T01"], case_id="SYN-INTERVAL-ONLY"))
    readonly["params"]["A_case"] = {**warned["params"]["A_case"], "unit": "SYN-UNIT"}
    rejected = deepcopy(dict(records["T01"], case_id="SYN-INTERVAL-MALFORMED"))
    rejected["reported"]["Tw"] = {"value": [53, 54], "unit": "C", "interval": [52, 55]}
    variants = [extra, multi, verified, different, mixed, warned, readonly, rejected]
    for case in [records[key] for key in ("T04", "T10", "T11", "T12")] + variants:
        text = json.dumps(case, ensure_ascii=False)
        items.append({"text": text, "sha256": sha256(text.encode()).hexdigest()})
    request = dict(action="run", confirmed=True, design_id="SYN", version="v1", point_id="P1", cases=items)
    # 回填只使用前六案，撤回只使用前两案，验证声明组使用全部十二案。
    # 各组都走正式写档入口。同一组内的操作始终沿用同一份原案。
    def seed(length):
        payload = dict(request, cases=items[:length])
        return audit_loop(folder, json.dumps(payload).encode())["run"]["ref"]
    return seed(6), seed(2), seed(12)


def _snapshot(folder):
    return {p.relative_to(folder): sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="本机 Chromium 系浏览器")
    args = parser.parse_args(argv)
    try:
        browser = _browser(args.browser)
        with TemporaryDirectory(prefix="mdca-revision-") as td:
            folder = Path(td)
            runs = folder / "runs"
            correction, withdrawal, verification = _seed(runs)
            old = _snapshot(runs)
            with create_server(audit_root=runs) as server:
                original = server.page.decode("utf8")
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    for flow, ref, profile, label, expected in (
                            (_CORRECTIONS, correction, "corrections", "补件回填、错配拒收与两次重跑", 5),
                            (_WITHDRAWAL, withdrawal, "withdrawal", "重开原案、撤回、离线复核与迟到响应", 6),
                            (_VERIFICATION, verification, "verification", "补件验证声明、失效与独立证据", 7)):
                        flow = flow.replace("__REF__", json.dumps(ref))
                        flow = flow.replace("__WITHDRAWAL_REF__", json.dumps(withdrawal))
                        flow = flow.replace("__PLACEHOLDERS__", json.dumps(sorted(_EVIDENCE_PLACEHOLDERS)))
                        server.page = _instrument(original, flow)
                        _run(browser, server.url, folder / profile, label)
                        saved = _snapshot(runs)
                        if (len(list(runs.glob("[0-9a-f]" * 32))) != expected
                                or not _intact(old, saved)):
                            raise RuntimeError("原案不一致或新轮次数不符")
                        old = saved
                    _isolation_flow(folder, browser, server, original, old)
                finally:
                    server.shutdown()
                    thread.join()
            print("原归档未变，四次常规重跑和五次混合批次补件各生成一轮")
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1
    except (SubprocessError, OSError, ValueError) as error:
        print("补件工作流未完成", type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
