"""用合成电磁 CSV 验证本机浏览器中的来源、依赖、原值回查与撤销。"""
import argparse
from dataclasses import replace
import json
from pathlib import Path
from subprocess import SubprocessError
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from mdca.em_evidence import _PLACEHOLDER_TOKENS
from mdca.local_server import create_server
from mdca.motorcad import parse_mot
from mdca.motorcad_mapping import MAPPING_RULES, MAPPING_VERSION, MappingConfirmation, preview_mapping
from verify_gui import _browser, _instrument, _run


_EM_SETUP = r"""
await wait(()=>find('#drBody'),'ready');
click('#tabs [data-v="5"]');
const csv="驱动\n相电流有效值;2;Amps;\n转速[RPM];600;rpm;\n电磁\n输出功率;100;Watts;\n总损耗(额定);25;Watts;\n系统效率;80;%;\n轴转矩;1.5915494309189535;Nm;\n矢量图\n输出功率;999;Watts;\n等效电路\n相电阻;99;Ohms;\n损耗\n电枢直流铜耗 （带载）;12.00;Watts;\n绕组\n相电阻;1;Ohms;\n";
const count=s=>document.querySelectorAll('#emHost '+s).length;
const loaded=async()=>wait(()=>!mrBusy&&count('.emCheck')===3,'preview');
const load=async input=>{
 await mrRead('EMagnetic',new File([input],'example.csv',{type:'text/csv'}));
 await loaded();
 check(count('[data-result=wait]')===3&&!find('#emSame'),'initial');
};
const declare=async (src='existing_solution')=>{
 click('#emSource');change(find('#mrOrigin'),src);click('#mrApply');
 await loaded();
};
const run=async()=>{
 click('#emSame');
 check(find('#emRun').disabled,'two-declarations');
 click('#emBasis');
 check(!find('.emMeasure'),'no-auto-review');
 click('#emRun');await loaded();
};
window.confirm=prompt=>prompt.startsWith('更换此表');
const original=window.fetch;
"""

_PAIR_SETUP = r"""
// 两表原值相同而脉动不同。另设工况只在原值末位变化的反例。
const one=csv.replace('驱动\n','驱动\n直流母线电压;48;Volts;\n')
 .replace('电磁\n','电磁\n转矩脉动(MsVw);0.2;Nm;\n转矩脉动(MsVw) [%];20;%;\n齿槽转矩脉动(Vw);0.08;Nm;\n')
 .replace('绕组\n','绕组\n电枢导体温度;40;°C;\n');
const two=one.replace(';0.2;',';0.1;').replace(';20;%;',';10;%;');
await load(one);await declare();await run();click('#emPair');
const pair=async()=>wait(()=>find('#abEvidence'),'two-files');
const openB=async text=>{
 const dt=new DataTransfer();dt.items.add(new File([text],'other.csv'));
 const input=find('#abInput');input.files=dt.files;input.dispatchEvent(new Event('change'));
 await pair();check(!find('#abContext').checked&&find('#abRun').disabled,'context-reset');
};
const mark=async()=>{
 change(find('#abOrigin'),'existing_solution');await pair();
 click('#abSame');await pair();click('#abBasis');await pair();
 check(find('#abRun').disabled,'context');
};
const compare=async()=>{click('#abContext');click('#abRun');await pair()};
const value=k=>find('[data-ab-key="'+k+'"]');
"""

_FLOW = _EM_SETUP + r"""
await load('\ufeff'+csv);
await declare();
await run();
check(count('[data-result=ok]')===3&&count('.emExact')===3,'review');
check(find('#emRow-R_phase').textContent.includes('1 Ohms')&&
      !find('#emRow-R_phase').textContent.includes('99 Ohms')&&
      find('#emRow-Pcu').textContent.includes('12.00'),'verbatim');
click('[data-em-key="R_phase"]');
check(find('#emRow-R_phase').classList.contains('emFocus'),'field-focus');
click('[data-em-line="16"]');
check(find('#mrSearch').value==='#16'&&find('#mrSide').textContent.includes('相电阻'),'line');
click('#emShow');click('#emBasis');await loaded();
check(!count('.emMeasure')&&find('#emRun').disabled,'revoke');
let release=null;
window.fetch=async (url,opts)=>{
 if(url.endsWith('/em-review')&&JSON.parse(opts.body).same_solution){
  const res=await original(url,opts),data=await res.json();
  return await new Promise(resolve=>{release=()=>resolve(Response.json(data))});
 }
 return original(url,opts);
};
click('#emBasis');click('#emRun');
await wait(()=>release,'request');
await load('\ufeff'+csv);
release();await new Promise(r=>setTimeout(r,50));
check(!find('#emRun')&&!count('.emMeasure'),'late-response');
window.fetch=async (url,opts)=>{
 const res=await original(url,opts);
 if(!url.endsWith('/em-review'))return res;
 const data=await res.json();
 data.fields[0].records[0].raw_value='123456';
 return Response.json(data);
};
await mrRead('EMagnetic',null,mrFiles.get('EMagnetic'),{result_origin:'existing_solution'});
await wait(()=>find('#emRetry'),'mismatch');
check(!count('.emCheck')&&!count('.emMeasure'),'closed');
window.fetch=original;click('#emRetry');await loaded();
await load(csv.replace('100;Watts','100;kW').replace('12.00','60'));
await declare();await run();
check(count('[data-result=risk]')===1&&count('[data-result=wait]')===2&&
      find('#emRow-P_out').textContent.includes('单位'),'dependency');
await load(csv+'相电阻;1;Ohms;\n');await declare();await run();
check(count('[data-result=ok]')===2&&count('[data-result=wait]')===1&&
      count('#emRow-R_phase button')===2,'duplicate');
// 两份残表恰好补全分区签名时，也不能把它们当作同一次运行。
const splitEarly=csv.replace('转速[RPM];','驱动\n转速[RPM];');
await load(splitEarly);await declare();await run();
check(count('[data-result=wait]')===3&&find('#emRow-n_rpm').textContent.includes('重复表头')&&
      !find('#emRow-I_rms').textContent.includes('重复表头'),'two-incomplete');
const initialOnly=csv.replace('驱动\n','驱动\n驱动;;;\n驱动\n');
await load(initialOnly);await declare();await run();
check(count('[data-result=ok]')===3&&mrFiles.get('EMagnetic').restartLine===null,'empty-starts');
// 没有新的驱动表头，第二个「电磁」段仍不能为第一段补总损耗。
for(const marker of ['电磁\n','电磁;;;\n','\u3000电磁\u0085\n','电磁\n电磁\n']){
 const late=csv.replace('总损耗(额定);25;Watts;\n','')+marker+'总损耗(额定);25;Watts;\n';
 await load(late);await declare();await run();
 check(count('[data-result=ok]')===2&&find('#emRow-P_loss').textContent.includes('重复表头')&&
       !find('#emRow-P_out').textContent.includes('重复表头'),'repeat-em-loss');
 click('#emRow-P_loss button');
 const selected=drCSV().find(r=>r.result_type==='EMagnetic');
 check(selected.value==='25'&&drOrigin(selected).blocked&&!drCanTranscribe(selected,'Watts')&&
       find('#mrSide').textContent.includes('重复表头'),'repeat-em-held');
}
// 异常表头一旦已有数据，同名标准表头不能恢复该段的取数资格。
for(const odd of ['损耗;;;',' 损耗 ','\u3000损耗\u0085']){
 const late=csv.replace('损耗\n',odd+'\n总损耗(额定);33;Watts;\n损耗\n');
 await load(late);await declare();await run();
 check(count('[data-result=ok]')===2&&find('#emRow-Pcu').textContent.includes('重复表头')&&
       find('#emRow-Pcu').textContent.includes('12.00')&&
       !find('#emRow-R_phase').textContent.includes('重复表头'),'malformed-first-loss');
 click('#emRow-Pcu button');
 const saved=drCSV().find(r=>r.result_type==='EMagnetic');
 check(saved.value==='12.00'&&drOrigin(saved).blocked&&!drCanTranscribe(saved,'Watts')&&
       find('#mrSide').textContent.includes('重复表头'),'malformed-first-held');
}
await load(csv.replace('损耗\n','损耗;;;\n损耗\n'));await declare();await run();
check(count('[data-result=ok]')===3,'empty-loss-before-exact');
// 同一有效段里的额外行、开头未填内容的重复段和后续独立绕组不受影响。
await load(csv.replace('电磁\n','电磁\n电磁\n电磁;12;Watts;\n'));await declare();await run();
check(count('[data-result=ok]')===3,'empty-em-header');
// 空白或导出工具补齐的空列不构成取数依据。有实值的同名字段仍是普通行。
for(const head of ['\u3000驱动\u00a0','驱动;;;','"\t温度\n"; ;\t;','\u0085温度\u001f']){
 const joined=csv.replace('电枢直流铜耗 （带载）;12.00;Watts;\n','')+head+'\n损耗\n电枢直流铜耗 （带载）;12.00;Watts;\n';
 await load(joined);await declare();await run();
 check(count('[data-result=ok]')===2&&find('#emRow-Pcu').textContent.includes('重复表头'),'restart-padded');
}
await load(csv.replace('损耗\n','驱动;320;Watts;\n损耗\n'));await declare();await run();
check(count('[data-result=ok]')===3&&mrFiles.get('EMagnetic').restartLine===null,'ordinary-data');
const heat='温度\n环境;35;°C;\nNode Temperatures\nNode to Node Thermal Resistances\nNode to Node Heat Flow\n端部\n轴[前]->环境;10;Watts;\n温度 \n损耗\n环境总散热;31;Watts;\n';
await mrRead('SteadyState',new File([heat],'thermal.csv',{type:'text/csv'}));
const importedHeat=mrFiles.get('SteadyState');
check(importedHeat?.restartLine===8&&importedHeat.rows.length===3,'restart-thermal-preview');
importedHeat.line=10;
const laterHeat=drCSV().find(r=>r.result_type==='SteadyState');
check(laterHeat.value==='31'&&!drCanTranscribe(laterHeat,'Watts')&&drOrigin(laterHeat).note.includes('重复表头'),'restart-thermal-transcribe');
importedHeat.line=7;
check(!drOrigin(drCSV().find(r=>r.result_type==='SteadyState')).blocked,'first-thermal');
const restoreConfirm=window.confirm;
window.confirm=prompt=>prompt.startsWith('从本页移除');
click('#mrRemove');window.confirm=restoreConfirm;
check(!mrFiles.has('SteadyState'),'removed-thermal');
// 第二张残表的驱动段没有数据行。保留表头才能知道随后的损耗行来自哪一段。
const reappeared=csv.replace('电枢直流铜耗 （带载）;12.00;Watts;\n','')+
  '驱动\n损耗\n电枢直流铜耗 （带载）;12.00;Watts;\n合成损耗;300;W;\n';
await load(reappeared);await declare();await run();
check(count('[data-result=ok]')===2&&count('[data-result=wait]')===1&&
      find('#emRow-Pcu').textContent.includes('重复表头')&&
      find('#emRow-Pcu').textContent.includes('12.00'),'restart-field');
click('#emRow-Pcu button');
check(find('#mrSide').textContent.includes('重复表头'),'restart-row');
const tailed=mrFiles.get('EMagnetic');
const tail=tailed.rows.find(r=>mrField(r)==='合成损耗');
tailed.line=tail.line;
const held=drCSV().find(r=>r.result_type==='EMagnetic');
check(held.value==='300'&&!drCanTranscribe(held,'W')&&drOrigin(held).note.includes('重复表头'),'restart-transcribe');
tailed.line=tailed.rows[0].line;
check(!drOrigin(drCSV().find(r=>r.result_type==='EMagnetic')).blocked,'restart-independent-row');
await load(csv.replace('转速[RPM];600;rpm;\n','')+'驱动\n转速[RPM];600;rpm;\n');
await declare();await run();
check(count('[data-result=ok]')===2&&find('#emRow-n_rpm').textContent.includes('重复表头'),'restart-rpm');
await load(csv.replace('系统效率;80','系统效率;75'));await declare();await run();
check(count('[data-result=review]')===1,'review-severity');
await load(csv.replace('相电阻;1;Ohms;',''));await declare();await run();
check(count('[data-result=ok]')===2&&!find('#emHost').textContent.includes('八项取数'),'missing');
await load(csv.replace('12.00','69.93'));await declare();
let fault='field';
window.fetch=async (url,opts)=>{
 const res=await original(url,opts);
 if(!url.endsWith('/em-review'))return res;
 const data=await res.json(),c=data.checks.find(c=>c.id==='C2a');
 if(fault==='field'){
  for(const f of data.fields){
   if(f.key==='I_rms')f.key='R_phase';else if(f.key==='R_phase')f.key='I_rms';
  }
 }else{
  c.findings=[];c.comparison.metric.value=0;
  if(fault==='ref'){c.comparison.reference=c.comparison.reported;c.comparison.residual=0}
 }
 return Response.json(data);
};
click('#emSame');click('#emBasis');
for(fault of ['field','metric','ref']){
 click('#emRun');await wait(()=>find('#emRetry'),'field-or-metric');
 check(!count('.emCheck'),'reject-misaligned');
}
window.fetch=original;click('#emRetry');await loaded();
const fileState=mrFiles.get('EMagnetic');
const oldDeclaration=fileState.origin;
window.fetch=async (url,opts)=>{
 const res=await original(url,opts);
 if(!url.endsWith('/results'))return res;
 const data=await res.json();data.result_origin=oldDeclaration;return Response.json(data);
};
if(!fileState.open)click('#mrEdit');
change(find('#mrOrigin'),'export_recalculation');click('#mrApply');
await wait(()=>!mrBusy,'apply-stale');
check(mrFailed&&fileState.draft.result_origin==='export_recalculation'&&!find('#emRun'),'stale-origin');
window.fetch=original;
window.fetch=async (url,opts)=>{
 const res=await original(url,opts);
 if(!url.endsWith('/results'))return res;
 const data=await res.json();data.result_origin.missing=[];return Response.json(data);
};
await mrRead('EMagnetic',null,fileState,{result_origin:'existing_solution'});
check(mrFailed&&fileState.draft.result_origin==='export_recalculation','missing-evidence');
window.fetch=original;
await load(csv);await declare('export_recalculation');
check(!find('#emRun')&&count('[data-result=wait]')===3,'recalculation');

""" + _PAIR_SETUP + r"""
await openB(two);await mark();await compare();
check(find('#abEvidence .abOK')&&count('[data-ab-key]')===13&&
      value('torque_ripple').cells[3].textContent.includes('-0.1')&&
      value('torque_ripple_pct').cells[3].textContent.includes('-10 个百分点')&&
      value('torque_ripple_pct').cells[4].textContent.includes('-50%'),'delta');
check(find('#abEvidence .abVerdict').textContent.includes('CSV 申报值严格相等')&&
      find('.abScope').textContent.includes('相电流')&&find('.abScope').textContent.includes('未核对更高精度读数'),'csv-only');
click('#abFilter');
check(value('eta').hidden&&!value('torque_ripple').hidden,'filter');
let report='';
const make=URL.createObjectURL,download=HTMLAnchorElement.prototype.click;
URL.createObjectURL=blob=>{report=blob;return 'blob:synthetic'};
HTMLAnchorElement.prototype.click=()=>{};
click('#abExport');URL.createObjectURL=make;HTMLAnchorElement.prototype.click=download;
const paper=new DOMParser().parseFromString(await report.text(),'text/html');
check(!paper.querySelector('button,input,script,iframe,[hidden]')&&paper.querySelectorAll('tbody tr').length===13&&
      paper.body.textContent.includes('-10 个百分点'),'report');
click('#abSame');await pair();
check(!find('#abContext').checked&&find('.abHold')&&value('eta').cells[3].textContent==='—','withdraw');
await openB(two.replace(';48;Volts',';48.000000000000000001;Volts'));await mark();await compare();
check(find('.abHold')&&find('.abBad').textContent.includes('48.000000000000000001'),'exact');
// 第二张表从另一个类型的表头开始。缺失的口径或脉动不从后半段取值。
await openB(two.replace('直流母线电压;48;Volts;\n','')+'驱动\n直流母线电压;48;Volts;\n');
await mark();await compare();
check(find('.abHold')&&value('U_bus').textContent.includes('重复表头')&&
      value('eta').cells[3].textContent==='—','restart-condition');
await openB(two.replace('转矩脉动(MsVw);0.1;Nm;\n','')+'温度\n电磁\n转矩脉动(MsVw);0.7;Nm;\n');
await mark();await compare();
check(find('.abOK')&&value('torque_ripple').textContent.includes('重复表头')&&
      value('torque_ripple').cells[3].textContent==='原值不可用'&&
      value('torque_ripple_pct').cells[3].textContent.includes('-10 个百分点'),'restart-metric');
// 补在后段的百分数不能用，前段的绝对峰峰值仍可列示。
for(const marker of ['电磁\n','电磁;;;\n']){
 await openB(two.replace('转矩脉动(MsVw) [%];10;%;\n','')+marker+'转矩脉动(MsVw) [%];6;%;\n');
 await mark();await compare();
 check(find('.abOK')&&value('torque_ripple_pct').textContent.includes('重复表头')&&
       value('torque_ripple_pct').cells[3].textContent==='原值不可用'&&
       !value('torque_ripple').textContent.includes('重复表头')&&
       value('torque_ripple').cells[3].textContent.includes('-0.1'),'repeat-em-metric');
}
await openB(one);await mark();await compare();
check(find('.abHold').textContent.includes('摘要相同'),'same-file');
await openB(two);await mark();
window.fetch=async (url,opts)=>{
 const res=await original(url,opts);
 if(!url.endsWith('/em-compare'))return res;
 const data=await res.json();
 data.metrics.find(m=>m.field==='torque_ripple').delta=111;
 return Response.json(data);
};
click('#abContext');click('#abRun');
await wait(()=>find('#abRetry'),'bad-delta');
check(!find('#abEvidence')&&!find('#abExport'),'blocked-report');
window.fetch=original;click('#abRetry');await pair();
let finish;
window.fetch=async (url,opts)=>{
 if(url.endsWith('/em-compare')&&JSON.parse(opts.body).context_confirmed){
  const data=await (await original(url,opts)).json();
  return new Promise(resolve=>{finish=()=>resolve(Response.json(data))});
 }
 return original(url,opts);
};
click('#abContext');click('#abRun');
await wait(()=>finish,'deferred');
change(find('#abMode'),'same_torque');await pair();
finish();await new Promise(resolve=>setTimeout(resolve,40));
check(!find('#abContext').checked&&!find('.abOK')&&find('.abHold').textContent.includes('等转矩'),'late-comparison');
window.fetch=original;
change(find('#abOrigin'),'export_recalculation');await pair();
check(find('#abOrigin').disabled&&find('#abRun').disabled,'isolated');
click('#emShow');click('#emBasis');await loaded();click('#emPair');
check(!find('#abLoad')&&!find('#abEvidence'),'reset');
// 两份表同时让铜耗、效率恰好等于阈值。只允许真实回执进入对照。
const edge=text=>text.replace(';2;Amps',';1;Amps').replace(';1;Ohms',';0.1;Ohms').replace(';12.00;',';0.291;')
 .replace(';100;Watts',';939;Watts').replace(';25;Watts',';61;Watts').replace(';80;%;',';93.98;%;')
 .replace('1.5915494309189535','14.945');
await load(edge(one));await declare();await run();
check(count('[data-result=ok]')===3,'decimal-boundaries');
click('#emPair');await openB(edge(two).replace(';0.291;',';0.309;'));await mark();await compare();
check(find('#abEvidence .abOK')&&value('Pcu').cells[3].textContent.includes('0.018'),'decimal-pair');
await load(edge(one));await declare();
window.fetch=async (url,opts)=>{
 const res=await original(url,opts);
 if(!url.endsWith('/em-review'))return res;
 const data=await res.json();
 data.checks.find(c=>c.id==='C3b').comparison.metric.value=0.07999999999999999;
 return Response.json(data);
};
click('#emSame');click('#emBasis');click('#emRun');await wait(()=>find('#emRetry'),'one-step-drift');
check(!count('.emCheck'),'bad-projection');
window.fetch=original;click('#emRetry');await loaded();
await load(csv.replace(';2;Amps',';1.25317420001135;Amps').replace(';1;Ohms',';0.1;Ohms')
 .replace(';12.00;',';0.4852676828523929;'));await declare();await run();
check(find('[data-em-check=C2a]').dataset.result==='risk'&&
 find('[data-em-check=C2a] .emExact').textContent.includes('精确比较超阈'),'rounded-to-limit');
await load(csv.replace(';80;%;',';74.92;%;'));await declare();await run();
check(count('[data-result=review]')===1,'denominator-edge');
// 机械功率边界相邻的四个申报值。复算浮点显示相同，原始比较结果仍有区别。
for(const [watt,expected]of [['0.9283406291357839','risk'],['0.928340629135784','ok'],
                            ['0.956614963018092','ok'],['0.9566149630180921','risk']]){
 await load(csv.replace(';600;rpm',';60;rpm').replace(';1.5915494309189535;',';0.15;').replace(';100;Watts',';'+watt+';Watts'));
 await declare();await run();
 const power=find('[data-em-check=C3a]');
 check(power.dataset.result===expected&&power.querySelector('.emExact').textContent.includes('高精度 π'),'power-adjacent');
}
// 同一浮点投影两侧的原表数字。校验时不能从 Number 拼回原文。
{
 const select=(input,eta)=>input.replace(';25;Watts',';100;Watts').replace(';80;%;',';'+eta+';%;');
 const precise='50.080000000000001';
 const watts='6.3774330867872803';
 const current='3.09000000000000001';
 for(const [body,key,raw] of [
  [select(one,precise),'C3b',precise],
  [one.replace(';1;Ohms',';0.25;Ohms').replace(';12.00;',';'+current+';'),'C2a',current],
  [one.replace(';600;rpm',';60;rpm').replace(';1.5915494309189535;',';1;').replace(';100;Watts',';'+watts+';Watts'),'C3a',watts]
 ]){
  await load(body);await declare();await run();
  const item=find('[data-em-check="'+key+'"]');
  check(item.dataset.result==='risk'&&item.querySelector('.emExact').textContent.includes(raw+' ')&&
   item.querySelector('.emExact').textContent.includes('残差（浮点显示）'),'csv-precision-'+key);
 }
 await load(select(one,'50.08'));await declare();await run();
 check(count('[data-result=ok]')===3,'csv-inclusive');
 click('#emPair');await openB(select(two,precise));await mark();await compare();
 check(find('#abEvidence .abHold')&&find('.abSources').textContent.includes(precise)&&
  find('.abSources').textContent.includes('C3b 异常')&&find('.abSources').textContent.includes('残差（浮点显示）')&&
  !find('.abOK'),'csv-pair-precision');
}
// 合法输入不能凭空变成停审，计算中间值越界也不能靠篡改响应变成正常。
async function badStatus(input,id,fake){
 let altered=false;
 await load(input);await declare();
 window.fetch=async (url,opts)=>{
  const res=await original(url,opts);
  if(!url.endsWith('/em-review'))return res;
  const data=await res.json(),row=data.checks.find(c=>c.id===id);
  if(fake==='metric-drift'){
   const z=row.comparison;
   check(z.reference===100&&z.metric.value>0&&!row.findings.length,'expected-precise-error');
   z.metric.value=0;
  }else if(fake==='reference-drift'){
   const z=row.comparison;
   check(z.reference===100&&z.metric.value===0.01499999999999991&&!row.findings.length,'expected-power-limit');
   z.reference=99.99999999999999;z.residual=z.reported-z.reference;
   z.metric.value=z.residual/z.reference;
  }else if(fake===null){
   check(row.status==='EXECUTED','expected-executed');
   Object.assign(row,{status:'SKIPPED',comparison:null,reasons:['numeric_comparison_unavailable']});
  }else{
   check(row.status==='SKIPPED'&&row.reasons.includes('numeric_comparison_unavailable'),'expected-skipped');
   Object.assign(row,{status:'EXECUTED',comparison:fake,reasons:[]});
  }
  altered=true;return Response.json(data);
 };
 click('#emSame');click('#emBasis');click('#emRun');
 await wait(()=>find('#emRetry'),'contradictory-status-'+id);
 check(altered&&!count('.emCheck'),'reject-contradictory-status');
 window.fetch=original;click('#emRetry');await loaded();click('#emRun');await loaded();
 check(find('[data-em-check="'+id+'"]').dataset.result===(fake===null||fake==='reference-drift'||fake==='metric-drift'?'ok':'wait'),'restore-status');
}
const forged=(v,eff)=>({reported:v,reference:v,residual:0,unit:eff?'%':'W',residual_unit:eff?'percentage_point':'W',
 metric:{kind:eff?'absolute_difference':'relative_error',value:0,threshold:eff?0.08:0.03,
 unit:eff?'percentage_point':'ratio',display_factor:eff?1:100,operator:'>'}});
await badStatus(csv,'C2a',null);
await badStatus(csv,'C3a',null);
await badStatus(csv,'C3a','metric-drift');
await badStatus(csv.replace(';100;Watts',';101.5;Watts'),'C3a','reference-drift');
await badStatus(csv.replace(';2;Amps',';1e155;Amps').replace(';1;Ohms',';1e-310;Ohms').replace(';12.00;',';3;'),'C2a',forged(3,false));
await badStatus(csv.replace(';100;Watts',';1e-310;Watts').replace(';25;Watts',';1;Watts')
 .replace(';80;%;',';1e-308;%;'),'C3b',forged(1e-308,true));
"""


_TOLERANCE = _EM_SETUP + _PAIR_SETUP + r"""
const rule=kind=>change(find('#abRule'),kind);
const set=(v,ref='TOL-SPEC-001')=>{change(find('#abLimitValue'),v);change(find('#abLimitRef'),ref)};
const approve=()=>click('#abApproved');
const verdict=()=>find('#abEvidence .abVerdict')?.dataset.qualification;
const bound=()=>find('.abBound')?.textContent||'';
const cleared=()=>!find('#abEvidence')&&!find('#abExport')&&!find('#abContext').checked&&find('#abRun').disabled;
const mode=async m=>{change(find('#abMode'),m);await pair()};
const near=two.replace('1.5915494309189535','1.5914494309189535');
await openB(near);await mark();await mode('same_torque');await compare();
check(verdict()==='NOT_COMPARABLE'&&bound().includes('0.0001 N·m')&&find('#abRule').value==='strict','strict-torque');
check(bound().includes('CSV |B − A|')&&find('.abScope').textContent.includes('轴转矩'),'scope-torque');
rule('absolute');
check(cleared()&&find('#abApproved').disabled&&find('#abContext').disabled,'tolerance-start');
for(const raw of ['',' 0.1','-1','1e-4','0x1','0.'.padEnd(65,'0'),'NaN','0.0001%']){
 set(raw);check(find('#abApproved').disabled&&cleared(),'malformed-limit');
}
// 用后端词表生成合法分段的占位编号，同一词中多插一个短横线也不能成为依据。
const invalidRefs=__AB_PLACEHOLDER_TOKENS__.map(s=>s.slice(0,2)+'-'+s.slice(2));
for(const ref of ['','N-A','UN-KNOWN','path/file','<b>TOL-1</b>','NO-SOURCE','NOT-YET-CONFIRMED',...invalidRefs]){
 set('0.0001',ref);check(find('#abApproved').disabled&&cleared(),'malformed-proof');
}
set('0.00010','LAB-NO-DATA-01');
check(!find('#abApproved').disabled,'allowed-provenance-token');
set('0.00010');check(!find('#abApproved').disabled&&find('#abContext').disabled,'needs-approval');
approve();await compare();
check(verdict()==='EQUIVALENT'&&find('.abWithin')&&bound().includes('0.00010 N·m')&&
      bound().includes('TOL-SPEC-001')&&value('T_out').cells[3].textContent.includes('-0.0001'),'inclusive-limit');
const oldButton=find('#abExport'),save=URL.createObjectURL,download=HTMLAnchorElement.prototype.click;
let file=null;URL.createObjectURL=blob=>{file=blob;return 'blob:synthetic'};HTMLAnchorElement.prototype.click=()=>{};
click('#abExport');
const doc=new DOMParser().parseFromString(await file.text(),'text/html');
check(!doc.querySelector('script,button,input')&&doc.querySelector('[data-qualification=EQUIVALENT]')&&
      ['工程等效','未核对更高精度读数','磁钢温度','CSV |B − A|','TOL-SPEC-001','0.00010 N·m','0.0001 N·m','1.5914494309189535','1.5915494309189535'].every(x=>doc.body.textContent.includes(x)),'paper');
file=null;change(find('#abLimitRef'),'TOL-SPEC-002');oldButton.click();
check(cleared()&&!find('#abApproved').checked&&file===null,'changed-ref');
URL.createObjectURL=save;HTMLAnchorElement.prototype.click=download;
set('0.00009999999999999999999999');approve();await compare();
check(verdict()==='NOT_COMPARABLE'&&value('eta').cells[3].textContent==='—'&&bound().includes('0.00009999999999999999999999'),'one-digit');
change(find('#abLimitValue'),'0.0001');approve();await compare();approve();
check(cleared()&&!find('#abApproved').checked,'withdraw-approval');
await mode('same_current');
check(find('#abRule').value==='strict'&&!find('#abApproved'),'reset-mode');
const other=two.replace('相电流有效值;2;','相电流有效值;2.001;');
await openB(other);await mark();rule('relative_pct');set('0.05');approve();await compare();
check(verdict()==='EQUIVALENT'&&bound().includes('0.001 A')&&bound().includes('0.05%')&&find('.abWithin').textContent.includes('2.001'),'relative-current');
rule('strict');check(cleared()&&!find('#abApproved'),'restore-strict');
await compare();check(verdict()==='NOT_COMPARABLE','strict-current');
await openB(other.replace(';48;Volts',';48.000000000000000001;Volts'));await mark();
rule('absolute');set('0.001');approve();await compare();
check(verdict()==='NOT_COMPARABLE'&&find('.abWithin')&&find('.abBad').textContent.includes('48.000000000000000001')&&
      value('Pcu').cells[3].textContent==='—','other-conditions-strict');
await openB(other);check(find('#abRule').value==='strict'&&!find('#abApproved'),'new-table');await mark();
for(const field of ['qualification','evidence_ref','allowed_difference','absolute_difference','value',
                     'basis','fields','higher_precision_checked','other_conditions','empty_scope','unexpected_scope']){
 rule('relative_pct');set('0.05');approve();
 window.fetch=async (url,opts)=>{
  const res=await original(url,opts);
  if(!url.endsWith('/em-compare'))return res;
  const data=await res.json(),c=data.comparability;
  if(field==='evidence_ref'||field==='value')c.tolerance[field]=field==='value'?'0.050':'OTHER-1';
  else if(field==='empty_scope')c.scope=null;
  else if(field==='unexpected_scope')c.scope.extra_condition='Tmag';
  else if(Object.hasOwn(c.scope,field))c.scope[field]=field==='fields'?['n_rpm','U_bus','T_conductor','T_out']:
    field==='higher_precision_checked'?true:'verified';
  else c[field]=field==='qualification'?'EXACT':'0';
  return Response.json(data);
 };
 click('#abContext');click('#abRun');await wait(()=>find('#abRetry'),'wrong-policy');
 check(cleared()&&!find('#abApproved').checked,'reject-wrong');
 window.fetch=original;click('#abRetry');await pair();
}
// 旧接口无 scope 时，仍明确标出显示的是 CSV 读数。
window.fetch=async (url,opts)=>{
 const res=await original(url,opts);
 if(!url.endsWith('/em-compare'))return res;
 const data=await res.json();delete data.comparability.scope;
 return Response.json(data);
};
await compare();
check(find('.abScope').textContent.includes('旧接口')&&find('.abScope').textContent.includes('未核对更高精度读数'),'legacy-scope');
window.fetch=original;
let finish;
window.fetch=async (url,opts)=>{
 const response=await original(url,opts);
 if(!url.endsWith('/em-compare')||!JSON.parse(opts.body).context_confirmed)return response;
 const data=await response.json();
 return new Promise(resolve=>{finish=()=>resolve(Response.json(data))});
};
rule('absolute');set('0.001');approve();click('#abContext');click('#abRun');
await wait(()=>finish,'late-rule');
const picker=find('#abInput'),loadButton=find('#abLoad');let opened=false;
picker.click=()=>{opened=true};loadButton.click();
check(!opened&&loadButton.disabled&&picker.disabled,'no-picker-during-reply');
change(find('#abLimitValue'),'0.0009');
finish();await new Promise(resolve=>setTimeout(resolve,40));
check(cleared()&&!find('#abApproved').checked&&find('#abLimitValue').value==='0.0009'&&
      !find('#abLoad').disabled&&!find('#abInput').disabled,'discard-late');
window.fetch=original;
""".replace("__AB_PLACEHOLDER_TOKENS__", json.dumps(sorted(_PLACEHOLDER_TOKENS)))


_MODEL = "[Miscellaneous]\nAmbient_Temperature=22.00\nShaftSpeed=6000\n"


def _mapping_cases(folder):
    """原件、声明和预览使用真实接口构建。反例只在浏览器副本内改动。"""
    model = folder / "SYN.mot"
    model.write_bytes(_MODEL.encode())
    doc = parse_mot(model.resolve())
    rule = next(r for r in MAPPING_RULES if r.target == "params.Ta")
    first = MappingConfirmation(doc.file_sha256, MAPPING_VERSION, rule.target, 2, "Ambient_Temperature",
                                rule.unit, "input", "SYN-P1", rule.basis, "SYN-DEFINITION", ("SYN-A",))
    second = replace(first, evidence_refs=("SYN-B", "SYN-C"), palette=(("load_case", "peak"),))
    partial = replace(first, operating_point="", evidence_refs=())
    conflict = replace(second, operating_point="SYN-P2")
    cases = [(), (first, conflict), (first,), (first, partial, second)]
    previews = [json.loads(preview_mapping(doc, rows).to_json()) for rows in cases]
    # 两条同值来源只能靠各自的排除依据区分。仅第二条确认已排除第 4 行。
    other = folder / "SYN-OTHER.mot"
    other.write_bytes((_MODEL + "Ambient_Temperature=22.00\n").encode())
    repeated = parse_mot(other.resolve())
    ambiguous = replace(first, file_sha256=repeated.file_sha256)
    chosen = replace(ambiguous, disambiguates=(4,))
    previews.append(json.loads(preview_mapping(repeated, (ambiguous, chosen)).to_json()))
    previews.append(json.loads(preview_mapping(doc, (first, ambiguous)).to_json()))
    hot = replace(first, palette=(("load_case", "peak"),))
    speed = replace(hot, target="params.n_rpm", line_number=3, key="ShaftSpeed", source_unit="rpm",
                    basis="shaft_speed")
    previews.append(json.loads(preview_mapping(doc, (hot, speed)).to_json()))
    # 重复分区即使没有第二个同名字段，确认也必须排除另一分区头。
    split = folder / "SYN-SECTIONS.mot"
    split.write_bytes(_MODEL.replace("ShaftSpeed", "[Miscellaneous]\nShaftSpeed").encode())
    doc2 = parse_mot(split.resolve())
    loose = replace(first, file_sha256=doc2.file_sha256)
    exact = replace(loose, disambiguates=(3,))
    previews.append(json.loads(preview_mapping(doc2, (loose, exact)).to_json()))
    previews.extend(json.loads(preview_mapping(d).to_json()) for d in (repeated, doc2))
    varied = folder / "SYN-VARIANTS.mot"
    varied.write_bytes((_MODEL + "Ambient_Temperature=SYN-RESTRICTED\n[Through_Vent]\nShaft_Speed=3000\n"
                        "[Magnetics]\nRMSCurrent=6\n[BPM_Rating_Test]\nIph_[1pu]=7\n").encode())
    previews.append(json.loads(preview_mapping(parse_mot(varied.resolve())).to_json()))
    return json.dumps(previews)


_OPEN_MAPPING = r"""
await wait(()=>find('#tabs [data-v="5"]'),'ready');
click('#tabs [data-v="5"]');
const tempIndex=mcKeys.indexOf('params.Ta');
const choose=i=>click('#mcBody [data-mi="'+i+'"]');
const temp=d=>d.targets[tempIndex];
const upload=async (input,file)=>{
 const dt=new DataTransfer();
 dt.items.add(file);input.files=dt.files;
 input.dispatchEvent(new Event('change',{bubbles:true}));
 await wait(()=>!mcBusy,'loaded');
};
const declare=(line,unit,role='input')=>{
 for(const [key,value] of Object.entries({Line:line,Role:role,Unit:unit,Point:'SYN-P1',Def:'SYN-DEF',Ref:'SYN-A'}))
  change(find('#mc'+key),value);
 click('#mcKeep');
};
window.confirm=()=>true;
"""

_MAPPING_FILE = _OPEN_MAPPING + r"""
const [pending,conflict,single,merged,repeated,stale,pair,split,again,headers,varied]=__CASES__;
const openFile=d=>upload(find('#mcFile'),new File([JSON.stringify(d)],'SYN.json',{type:'application/json'}));
const read=async (doc,status)=>{
 const prev=mcDoc;
 await openFile(doc);
 check(mcDoc&&mcDoc!==prev&&temp(mcDoc).status===status&&!drSelected('params.Ta'),'load-file');
 choose(tempIndex);
};
await read(split,'confirmed');
check(find('.mcinfo').textContent.includes('#2')&&!find('.mcinfo').textContent.includes('#1'),'section');
await read(pair,'confirmed');
check(mcDoc.targets[0].status==='confirmed','two-confirmed');
await read(pending,'pending');
await read(conflict,'conflict');
await read(repeated,'confirmed');
check(find('.mcinfo').textContent.includes('#2')&&!find('.mcinfo').textContent.includes('#1'),'resolved');
await read(stale,'confirmed');
check(find('.mcinfo').textContent.includes('#1')&&find('#mcBody').textContent.includes('stale_confirmation'),'stale');
await read(single,'confirmed');
check(find('.mcinfo').textContent.includes('22.00')&&find('.mcinfo').textContent.includes('#1'),'single');
const row=temp(merged);
row.candidates[0].confirmations.reverse();
for(const key of ['confirmation_indices','evidence_refs','physical_definition_refs'])row.selected.evidence[key].reverse();
await read(merged,'confirmed');
const info=find('.mcinfo').textContent;
check(info.includes('#1')&&info.includes('#3')&&!info.includes('#2')&&info.includes('op-1'),'merged');
// 旧预览中另建一条转速草稿。损坏的替换不得丢失原件和已填依据。
choose(0);declare('3','rpm');
const old=mcDoc,draft=mcDraft.get(0);
check(draft?.line_number===3,'draft');
const rejected=async (changed,key='params.Ta')=>{
 await openFile(changed);
 const msg=find('#mcNotice').textContent;
 check(mcDoc===old&&mcDraft.get(0)===draft&&msg.includes(key)&&msg.includes('仍显示')&&
       !msg.includes('SYN-UNBOUND')&&!find('#mcBody').inert,'reject-mismatch');
};
const wrongPoint=structuredClone(pair),rpm=wrongPoint.targets[0],src=rpm.candidates[0];
for(const row of [src,src.confirmations[0],rpm.selected.evidence])row.operating_point='op-2';
await rejected(wrongPoint);
for(const p of [temp(pair).candidates[0].confirmations[0],temp(pair).selected.evidence])p.palette[0][1]='continuous';
await rejected(pair,'params.n_rpm');
temp(repeated).selected.evidence=temp(repeated).candidates[0].confirmations[0];
await rejected(repeated);
temp(split).selected.evidence=temp(split).candidates[0].confirmations[0];
await rejected(split);
stale.confirmation_issues[0].confirmation_index=1;
await rejected(stale);
single.evidence_requests=pending.evidence_requests;
await rejected(single);
for(const edit of [
 t=>t.candidates[0].role='cache',
 t=>t.candidates[0].operating_point='op-2',
 t=>t.candidates[0].source_unit='W',
 t=>t.candidates[0].basis='other',
 t=>t.missing_evidence=['SYN-MISSING'],
 t=>t.selected.source.file_sha256='0'.repeat(64),
 t=>t.selected.source.section='Other',
 t=>t.selected.source.section_line_number=888,
 t=>t.candidates[0].confirmations=[],
 t=>t.selected.unit='W',
 t=>t.selected.value=212,
 t=>t.selected.evidence.evidence_refs=['SYN-UNBOUND'],
 t=>t.selected.conversion='other',
 t=>t.candidates.push(structuredClone(t.candidates[0])),
 t=>t.candidates[0].value_restricted=true,
 t=>t.selected.evidence.physical_definition_ref='confirmation/2/physical_definition',
 t=>t.selected.evidence.operating_point='op-2',
 t=>t.selected.evidence.confirmation_indices=[1,1],
 t=>t.selected.evidence.palette=[],
 t=>t.selected.evidence.evidence_refs.pop(),
 t=>t.selected.evidence.disambiguates=[999],
 t=>t.selected.value='22.00',
 t=>t.candidates[0].raw_value='22'
]){
 const changed=structuredClone(merged);edit(temp(changed));await rejected(changed);
}
choose(tempIndex);
check(find('.mcinfo').textContent===info&&!drSelected('params.Ta'),'unchanged');
// 离线预览与本机确认共用行号检查。无效输入不能替换已保存的草稿。
await read(again,'pending');
const exclude=v=>change(find('#mcExclude'),v),pick=n=>change(find('#mcLine'),String(n));
const alt=n=>find('[data-exclude="'+n+'"]'),panel=()=>find('#mclines').textContent;
pick(2);
check(panel().includes('采用行 2')&&panel().includes('候选行 4')&&find('#mcExclude').value==='','equal-lines');
for(const raw of ['4.0000000000000001','0x4','4e0']){
 exclude(raw);declare('2','C');
 check(!mcDraft.size&&find('#mcSave').disabled&&find('#mcExclude').value===raw,'offline-invalid');
}
exclude(' 4 ');click('#mcKeep');
const kept=mcDraft.get(tempIndex);
check(kept.line_number===2&&JSON.stringify(kept.disambiguates)==='[4]'&&!find('#mcSave').disabled,'offline-valid');
exclude('4， 4');click('#mcKeep');
check(mcDraft.get(tempIndex)===kept&&find('#mcLineHint').textContent.includes('第 2 项')&&
      find('#mcExclude').value==='4， 4','no-overwrite');
await read(headers,'pending');pick(2);
check(panel().includes('同名分区头')&&alt(3)&&!alt(1)&&!alt(4),'other-header');
alt(3).click();click('#mcKeep');
check(!mcDraft.size&&find('#mcExclude').value==='3','missing-definition');
declare('2','C');
check(mcDraft.get(tempIndex).disambiguates.join()==='3','header-draft');
await read(varied,'pending');pick(2);
check(panel().includes('原值受限')&&!panel().includes('SYN-RESTRICTED')&&alt(4)&&
      find('#mcLine').options.length===2,'restricted');
choose(0);pick(3);
check(find('#mcBody').textContent.includes('旁证')&&!alt(6),'reference');
exclude('6');declare('3','rpm');
check(!mcDraft.size&&find('#mcLineHint').textContent.includes('旁证'),'invalid-reference');
choose(mcKeys.indexOf('params.I_rms'));pick(8);
check(alt(10)&&!alt(7)&&!alt(9)&&panel().includes('BPM_Rating_Test'),'two-sections');
exclude('9， 10');
check(find('#mcLineHint').textContent.includes('回查原件'),'check-header');
declare('8','A');
check(mcDraft.get(mcIndex).disambiguates.join()==='9,10','legacy-header');
"""

_MAPPING_SESSION = _OPEN_MAPPING + r"""
await upload(find('#mcMotFile'),new File([__MODEL__],'SYN.mot'));
check(mcSession&&temp(mcDoc).status==='pending','model');
choose(tempIndex);declare('2','C');
await wait(()=>!mcBusy,'confirm');
check(drSelected('params.Ta')?.raw_value==='22.00'&&find('.mcinfo').textContent.includes('#1'),'confirmed');
click('#mcCheck');await wait(()=>!mcBusy,'revalidate');
const before=mcDoc,session=mcSession,realFetch=window.fetch;
window.fetch=async (...args)=>{
 const response=await realFetch(...args),data=await response.json();
 temp(data.preview).selected.source.section='Other';
 response.json=async()=>data;
 return response;
};
click('#mcSync');await wait(()=>!mcBusy,'sync-bad');
window.fetch=realFetch;
check(mcDoc===before&&mcSession===session&&find('#mcNotice').textContent.includes('params.Ta'),'reject-sync');
click('#mcSync');await wait(()=>!mcBusy,'sync');
check(mcDoc!==before&&drSelected('params.Ta')?.value===22,'sync-ok');
click('#mcBody [data-revoke]');await wait(()=>!mcBusy,'revoke');
check(temp(mcDoc).status==='pending'&&!drSelected('params.Ta'),'revoked');
// 合成不合法的排除行以产生真实的确认问题，随后只改同修订响应中的归属字段。
const claim={file_sha256:mcDoc.file_sha256,mapping_version:mcDoc.mapping_version,target:'params.Ta',
 line_number:2,key:'Ambient_Temperature',source_unit:'C',role:'input',operating_point:'SYN-P1',
 basis:temp(mcDoc).required_basis,physical_definition:'SYN-DEF',evidence_refs:['SYN-A'],disambiguates:[99]};
const posted=await realFetch('/api/motorcad/session',{method:'POST',headers:mcHeaders('application/json'),
 mode:'same-origin',credentials:'omit',body:JSON.stringify({action:'confirm',confirmation:claim})});
check(posted.ok,'issue-created');
click('#mcSync');await wait(()=>!mcBusy,'issue-sync');
choose(tempIndex);
const saved=mcDoc,owned=()=>find('#mcBody [data-revoke]');
check(saved.confirmation_issues[0]?.target==='params.Ta'&&owned(),'issue-bound');
for(const mutate of [d=>d.confirmation_issues[0].target='params.n_rpm',
                     d=>d.diagnostics.push({code:'SYN-EXTRA'}),d=>d.evidence_requests=[]]){
 window.fetch=async(...args)=>{
  const r=await realFetch(...args),data=await r.json();
  mutate(data.preview);r.json=async()=>data;return r;
 };
 click('#mcSync');await wait(()=>!mcBusy,'issue-wrong');window.fetch=realFetch;
 check(mcDoc===saved&&mcSession.needsSync&&owned(),'issue-locked');
}
click('#mcSync');await wait(()=>!mcBusy,'issue-restored');
check(!mcSession.needsSync&&owned()&&mcDoc.confirmation_issues[0].target==='params.Ta','issue-retained');
click('#mcClose');await wait(()=>!mcBusy,'close');
check(!mcDoc&&!mcSession,'closed');
"""


_DRAFT_SETUP = _OPEN_MAPPING + r"""
const model=__MODEL__+'[Magnetics]\nStatorConductor_Temperature=53.33\n';
const openModel=()=>upload(find('#mcMotFile'),new File([model],'SYN.mot'));
const draft=()=>click('#tabs [data-v="7"]'),motor=()=>click('#tabs [data-v="5"]');
const mode=k=>find('#dr'+k+' [data-prop="mode"]');
const value=k=>find('#dr'+k+' [data-prop="value"]').value;
const bind=k=>change(mode(k),'mapped');
const settle=async()=>wait(()=>!mcBusy,'model-update');
const confirmRow=async(i,line,unit,role)=>{
 choose(i);declare(line,unit,role);await settle();
 check(mcDoc.targets[i].status==='confirmed','confirmed');
};
const review=async()=>{
 click('#drPreview');await wait(()=>!dr.busy,'preview-ready');
 check(drCurrent()&&find('#drConfirm')&&!find('#drConfirm').checked&&find('#drRun').disabled,'unapproved');
};
const noApproval=()=>!dr.preview&&!dr.approved&&!find('#drConfirm')&&!find('#drRun');
await openModel();
await confirmRow(tempIndex,'2','C');
draft();click('#drDemo');
change(find('[data-ident="point_id"]'),'SYN-P1');
bind('Ta');
check(mode('Ta').value==='mapped'&&value('Ta')==='22.00','bound');
"""

_DRAFT_RETAIN = _DRAFT_SETUP + r"""
const manual=JSON.stringify(dr.fields['params.Pcu']);
change(mode('Tref'),'assumption');
change(find('#drTref [data-prop="evidence"]'),'SYN-REFERENCE');
const assumption=JSON.stringify(dr.fields['params.Tref']);
await review();
const oldApproval=find('#drConfirm'),staleMode=mode('Ta'),oldManual=find('#drPcu [data-prop="value"]');
click('#drConfirm');check(dr.approved,'approved-before-change');
motor();await confirmRow(0,'3','rpm');
draft();
check(mode('Ta').value==='mapped'&&value('Ta')==='22.00'&&noApproval()&&
      find('#drStatus').textContent.includes('重新校验'),'kept-ta');
await drSubmit(true);
check(!dr.busy&&noApproval(),'no-auto-submission');
await review();
oldApproval.checked=true;oldApproval.dispatchEvent(new Event('change',{bubbles:true}));
change(staleMode,'manual');change(oldManual,'999');
check(!dr.approved&&!find('#drConfirm').checked&&find('#drRun').disabled&&drCurrent()&&
      dr.fields['params.Ta'].mode==='mapped'&&JSON.stringify(dr.fields['params.Pcu'])===manual,'late-controls');
motor();
const tw=mcKeys.indexOf('reported.Tw');
await confirmRow(tw,'5','C','saved_result');
draft();bind('Tw');await review();
const oldProof=drSelected('reported.Tw').evidence.confirmation_index;
motor();choose(tempIndex);click('#mcBody [data-revoke]');await settle();
draft();
check(!dr.fields['params.Ta']&&mode('Ta').value==='manual'&&value('Ta')===''&&
      mode('Tw').value==='mapped'&&value('Tw')==='53.33'&&noApproval()&&
      drSelected('reported.Tw').evidence.confirmation_index!==oldProof&&
      find('#drStatus').textContent.includes('params.Ta'),'reindex');
check(JSON.stringify(dr.fields['params.Pcu'])===manual&&
      JSON.stringify(dr.fields['params.Tref'])===assumption,'manual-untouched');
motor();await openModel();draft();
check(!dr.fields['reported.Tw']&&!dr.fields['params.Ta']&&noApproval(),'reload-clears');
motor();click('#mcClose');await settle();
"""

_DRAFT_SYNC = _DRAFT_SETUP + r"""
await review();motor();
const fetchReal=window.fetch;
const previous=mcSession,doc=mcDoc;
for(const edit of [
 d=>d.confirmations=[],
 d=>d.confirmations.push({...d.confirmations[0]}),
 d=>d.confirmations[0].confirmation_id=true,
 d=>d.confirmations[0].confirmation_index=2,
 d=>d.confirmations[0].confirmation_id++,
 d=>temp(d.preview).selected.evidence.evidence_refs=[],
 d=>d.revision++
]){
 window.fetch=async (...args)=>{
  const r=await fetchReal(...args),d=await r.json();
  edit(d);r.json=async()=>d;return r;
 };
 click('#mcSync');await settle();window.fetch=fetchReal;
 check(mcSession===previous&&mcDoc===doc,'stale-rejected');
 draft();check(noApproval()&&find('#drPreview').disabled&&find('#drStatus').textContent.includes('同步状态')&&
      !find('[data-map="params.Ta"]')&&mode('Ta').selectedOptions[0].textContent.includes('待同步'),'blocked');
 motor();
}
click('#mcSync');await settle();draft();
check(noApproval()&&!find('#drPreview').disabled&&value('Ta')==='22.00','verified-again');
await review();motor();
// 新增一条待核对的缓存，原工况在脱敏名称表里顺移，温度所用的声明不变。
choose(0);
for(const [k,v] of Object.entries({Line:'3',Role:'cache',Unit:'rpm',Point:'AAA',Def:'SYN-DEF',Ref:'SYN-R'}))
 change(find('#mc'+k),v);
click('#mcKeep');await settle();
check(mcDoc.targets[0].status==='pending'&&drSelected('params.Ta').evidence.operating_point==='op-2','renumber');
draft();check(noApproval()&&mode('Ta').value==='mapped'&&value('Ta')==='22.00','point-kept');
motor();choose(0);click('#mcBody [data-revoke]');await settle();
check(drSelected('params.Ta').evidence.operating_point==='op-1','renumber-back');
draft();check(noApproval()&&mode('Ta').value==='mapped'&&value('Ta')==='22.00','point-back');
await review();motor();
const post=async (body,tag)=>{
 const headers=mcHeaders('application/json');
 headers['If-Match']=tag;
 if(body.action==='state')delete headers['If-Match'];
 const r=await fetchReal('/api/motorcad/session',{method:'POST',mode:'same-origin',credentials:'omit',
   redirect:'error',headers,body:JSON.stringify(body)});
 check(r.ok,'session-update');
 return r;
};
// 在同一会话的两次同步之间撤销后重新确认。同样的选值、来源行和序号不能复用旧身份。
const old=drSelected('params.Ta'),prior=mcSession.ids[0].confirmation_id;
const revoked=await post({action:'revoke',confirmation_id:prior},mcSession.tag);
const confirmation={file_sha256:mcDoc.file_sha256,mapping_version:mcDoc.mapping_version,target:'params.Ta',
 line_number:2,key:'Ambient_Temperature',source_unit:'C',role:'input',operating_point:'SYN-P1',
 basis:temp(mcDoc).required_basis,physical_definition:'SYN-DEF',evidence_refs:['SYN-NEW'],disambiguates:[]};
await post({action:'confirm',confirmation},revoked.headers.get('ETag'));
click('#mcSync');await settle();
check(JSON.stringify(old)===JSON.stringify(drSelected('params.Ta'))&&mcSession.ids[0].confirmation_id!==prior,'same-view');
draft();check(!dr.fields['params.Ta']&&noApproval(),'new-binding');
bind('Ta');await review();
mcFeedback=mcRepeatNotice('params.n_rpm');
await post({action:'close'},mcSession.tag);
click('#drPreview');await wait(()=>!dr.busy,'expired');
check(!mcSession&&!dr.fields['params.Ta']&&noApproval()&&find('#drStatus').textContent.includes('过期'),'detached');
motor();check(find('#mcNotice').textContent.includes('过期')&&!find('#mcNotice').textContent.includes('未重复添加'),'expired-feedback');
"""


_ENTRY_SETUP = _OPEN_MAPPING + r"""
const openModel=()=>upload(find('#mcMotFile'),new File([__MODEL__],'SYN.mot'));
const settle=()=>wait(()=>!mcBusy,'model');
const values={Line:'2',Role:'input',Unit:'C',Point:'SYN-P1',Def:'  SYN DEF  ',Ref:'SYN-A',Exclude:' 3， 7, '};
const fill=fields=>{for(const [k,v] of Object.entries(fields))change(find('#mc'+k),v)};
const matches=fields=>Object.keys(values).every(k=>find('#mc'+k)?.value===(fields[k]??''));
const label=()=>find('#mcEdit h3')?.textContent||'';
const actual=window.fetch;
let sent=0;
const observe=async (url,options)=>{
 if(url==='/api/motorcad/session'&&JSON.parse(options.body).action==='confirm')sent++;
 return actual(url,options);
};
window.fetch=observe;
await openModel();choose(tempIndex);
"""

_ENTRY_REPEAT = _ENTRY_SETUP + r"""
// 服务只为重复声明回显当前请求标识。页面不能把旧状态或上一次的回执认作本次结果。
const ready={...values,Exclude:''},attempts=new Set();
const echo='X-MDCA-Duplicate-Attempt',request='X-MDCA-Confirm-Attempt';
let prior='';
const submit=async kind=>{
 window.fetch=async (url,options)=>{
  const attempt=new Headers(options.headers).get(request);
  check(/^[0-9a-f]{32}$/.test(attempt)&&!attempts.has(attempt),'unique');
  attempts.add(attempt);
  const r=await observe(url,options),data=await r.json(),headers=new Headers(r.headers);
  const duplicate=kind!=='new';
  check(duplicate?headers.get(echo)===attempt:!headers.has(echo),'service-repeat');
  if(kind==='absent')headers.delete(echo);
  if(kind==='late')headers.set(echo,prior);
  if(kind==='changed')data.preview.diagnostics.push({code:'SYN-EXTRA'});
  if(kind==='wrong-id')data.confirmations[0].confirmation_id+=10;
  if(kind==='advanced'){data.revision++;headers.set('ETag',JSON.stringify(String(data.revision)))}
  prior=attempt;
  return new Response(JSON.stringify(data),{headers});
 };
 click('#mcKeep');await settle();window.fetch=observe;
};
fill(ready);await submit('new');
check(mcSession.ids.length===1&&!mcSession.needsSync&&temp(mcDoc).status==='pending','initial');
const first=mcSession.tag,one=mcSession.ids[0].confirmation_id;
fill(ready);
for(const kind of ['absent','late','changed','wrong-id','advanced']){
 await submit(kind);
 check(mcSession.needsSync&&matches(ready)&&find('#mcKeep').disabled&&mcSession.tag===first,'unbound');
 click('#mcSync');await settle();
 check(!mcSession.needsSync&&matches(ready)&&!find('#mcKeep').disabled,'restore');
}
const btn=find('#mcKeep');
await submit('repeat');
check(!mcSession.needsSync&&mcSession.tag===first&&mcSession.ids.length===1&&mcSession.ids[0].confirmation_id===one&&
 temp(mcDoc).status==='pending'&&matches(ready)&&label().includes('已记录')&&find('#mcKeep').disabled&&
 find('#mcMsg').textContent.includes('补充')&&find('#mcNotice').textContent.includes('未重复添加'),'repeated');
choose(0);choose(tempIndex);btn.click();
check(matches(ready)&&find('#mcKeep').disabled&&sent===7,'no-resend');
fill({Ref:'SYN-B'});check(!find('#mcKeep').disabled&&label().includes('未提交')&&!find('#mcNotice').textContent.includes('未重复添加'),'editable');
await submit('new');
check(mcSession.ids.length===2&&!mcSession.needsSync&&temp(mcDoc).status==='pending','other-evidence');
fill(ready);await submit('repeat');
check(matches(ready)&&find('#mcKeep').disabled&&mcSession.ids.length===2&&!mcSession.needsSync,'non-tail');
click('#mcDrop');
check(!find('#mcNotice').textContent.includes('未重复添加')&&matches({})&&mcSession.ids.length===2,'clear');
fill(ready);await submit('repeat');
click('#mcBody [data-revoke="'+one+'"]');await settle();
check(matches(ready)&&!find('#mcKeep').disabled&&mcSession.ids.length===1&&mcSession.ids[0].confirmation_id!==one,'revoked');
fill({Exclude:'4'});await submit('new');
check(temp(mcDoc).status==='confirmed'&&mcSession.ids.length===2&&sent===11&&attempts.size===11,'corrected');
click('#mcClose');await settle();
check(!mcSession&&!mcEntries.size,'cleared');
"""


_LINE_EDIT = _ENTRY_SETUP + r"""
const exclude=raw=>fill({Exclude:raw}),box=()=>find('#mcExclude'),hint=()=>find('#mcLineHint').textContent;
const alt=n=>find('[data-exclude="'+n+'"]');
fill({...values,Exclude:''});
check(alt(4)&&find('#mclines').textContent.includes('22.00')&&find('#mclines').textContent.includes('28')&&
      !box().value&&hint().includes('1 行未排除'),'review');
for(const raw of ['4.0000000000000001','0x4','4e0','4.0','+4','-4','04','0','４','4,,5','4，  ','2','1','3',
                  '9007199254740992','4， 4','SYN-INVALID']){
 exclude(raw);click('#mcKeep');await settle();
 check(!sent&&!mcSession.ids.length&&matches({...values,Exclude:raw})&&document.activeElement===box()&&
       hint().includes('第 ')&&!hint().includes('SYN-INVALID')&&alt(4).disabled,'reject-line');
}
exclude(' 4，  4 ');click('#mcKeep');
check(hint().includes('第 2 项')&&box().selectionStart===3&&box().selectionEnd===7,'range');
choose(0);choose(tempIndex);
check(box().value===' 4，  4 '&&alt(4).disabled&&hint().includes('第 2 项'),'restore-invalid');
exclude('');const late=alt(4);late.click();
check(box().value==='4'&&alt(4).textContent.includes('撤销'),'exclude-one');
fill({Line:'4'});late.click();click('#mcKeep');
check(!sent&&box().value==='4'&&hint().includes('所选来源')&&alt(2).disabled,'changed-source');
fill({Line:'2'});late.click();check(box().value==='4','old-button');
alt(4).click();check(!box().value&&hint().includes('未排除'),'remove');
exclude('  ');click('#mcKeep');await settle();
check(sent===1&&temp(mcDoc).status==='pending'&&mcSession.ids.length===1,'still-ambiguous');
click('#mcBody [data-revoke]');await settle();
fill({...values,Exclude:''});alt(4).click();choose(0);choose(tempIndex);
check(box().value==='4'&&!hint(),'restore-choice');
click('#mcKeep');await settle();
const adopted=temp(mcDoc).selected;
check(sent===2&&adopted.source.line_number===2&&adopted.raw_value==='22.00'&&
      JSON.stringify(adopted.evidence.disambiguates)==='[4]','exact-request');
click('#mcBody [data-revoke]');await settle();
const sections=__MODEL__+'[Miscellaneous]\nT_Ambient=30\n';
await upload(find('#mcMotFile'),new File([sections],'SYN-OTHER.mot'));choose(tempIndex);
fill({...values,Exclude:' 4， 5, 6 '});
check(!hint()&&alt(5)&&alt(6)&&find('#mclines').textContent.includes('同名分区头'),'all-lines');
alt(5).click();check(box().value===' 4, 6 ','remove-middle');
exclude(' 4， 5, 6 ');alt(4).click();check(box().value===' 5, 6 ','remove-first');
alt(6).click();check(box().value===' 5','remove-last');
exclude(' 4， 5, 6 ');click('#mcKeep');await settle();
check(sent===3&&temp(mcDoc).status==='confirmed'&&
      temp(mcDoc).selected.evidence.disambiguates.join()==='4,5,6','mixed-comma');
click('#mcClose');await settle();
"""


_ENTRY_EDIT = _ENTRY_SETUP + r"""
fill(values);
const stale=find('#mcKeep'),oldRef=find('#mcRef'),clearOld=find('#mcDrop');
check(matches(values)&&label().includes('未提交')&&!mcDraft.size,'entry');
choose(0);const speed={Line:'3',Unit:'rpm',Ref:'SYN-SPEED'};fill(speed);
check(matches(speed)&&find('#mcEntries').textContent.includes('2 项'),'separate');
click('#mcBody [data-mf="missing"]');click('#mcEntries');
check(matches(values)&&label().includes('未提交'),'filter');
click('#mcEntries');check(matches(speed),'next');
click('#tabs [data-v="7"]');click('#tabs [data-v="5"]');choose(tempIndex);
check(matches(values)&&temp(mcDoc).status==='pending','tab');
click('#mcCheck');await settle();
check(matches(values)&&!mcSession.ids.length,'revalidate');
change(oldRef,'SYN-LATE');stale.click();clearOld.click();
check(matches(values)&&!sent&&!mcBusy,'late');
let prompts=0;window.confirm=()=>{prompts++;return false};
click('#mcDrop');await openModel();
check(prompts===2&&matches(values),'cancel');
window.confirm=()=>true;
choose(0);click('#mcDrop');
check(matches({})&&find('#mcDrop').disabled,'clear');
choose(tempIndex);check(matches(values),'clear-one');
fill({Exclude:''});click('#mcKeep');await settle();
check(temp(mcDoc).status==='confirmed'&&sent===1&&find('#mcEntries').hidden,'submitted');
click('#mcBody [data-revoke]');await settle();
check(matches({})&&temp(mcDoc).status==='pending','not-restored');
fill({Ref:'SYN-RELOAD'});await openModel();choose(tempIndex);
check(matches({})&&find('#mcEntries').hidden,'reload');
fill({Ref:'SYN-CLOSE'});click('#mcClose');await settle();await openModel();choose(tempIndex);
check(matches({})&&sent===1&&!mcSession.ids.length,'close');
click('#mcClose');await settle();
"""

_ENTRY_SYNC = _ENTRY_SETUP + r"""
const ready={...values,Exclude:''};
fill(ready);
window.fetch=async()=>{throw Error('SYN')};
click('#mcKeep');await settle();
check(matches(ready)&&find('#mcKeep').disabled&&label().includes('待同步')&&!sent,'unverified');
click('#mcSync');await settle();
check(matches(ready)&&find('#mcKeep').disabled&&!sent,'sync-error');
window.fetch=observe;click('#mcSync');await settle();
check(matches(ready)&&!find('#mcKeep').disabled&&label().includes('未提交')&&!sent,'resume');
// 服务实际收到声明，但浏览器没有收到结果。只能同步，不得自动重发。
window.fetch=async (...args)=>{await observe(...args);throw Error('SYN')};
click('#mcKeep');await settle();window.fetch=observe;
check(matches(ready)&&sent===1&&find('#mcKeep').disabled,'receipt-lost');
click('#mcSync');await settle();
check(temp(mcDoc).status==='confirmed'&&sent===1&&find('#mcEntries').hidden,'no-resend');
click('#mcBody [data-revoke]');await settle();check(matches({}),'consumed');
fill({...ready,Role:'cache'});click('#mcKeep');await settle();
check(matches({})&&temp(mcDoc).status==='pending'&&mcSession.ids.length===1&&sent===2&&
      find('#mcNotice').textContent.includes('待确认')&&find('#mcEntries').hidden,'recorded-pending');
fill({Ref:'SYN-OLD'});
const r=await actual('/api/motorcad/session',{method:'POST',mode:'same-origin',credentials:'omit',
 redirect:'error',headers:mcHeaders('application/json'),body:JSON.stringify({action:'close'})});
check(r.ok,'expire');
click('#mcSync');await settle();
check(!mcSession&&!find('#mcEdit'),'expired');
await openModel();choose(tempIndex);
check(matches({})&&sent===2&&!mcDraft.size,'expired-inputs');
click('#mcClose');await settle();
"""


_ENTRY_WRONG = _ENTRY_SETUP + r"""
const ready={...values,Exclude:''};
fill(ready);
for(const kind of ['old-state','only-revalidated','old-model','claimed-model','other-file','not-closed','repeat-model']){
 const before=mcSession,doc=mcDoc;
 window.fetch=async()=>{
  const r=await actual('/api/motorcad/session',{method:'POST',headers:mcHeaders('application/json'),
    body:JSON.stringify({action:'state'})});
  const d=await r.json(),headers=new Headers(r.headers);
  if(!kind.startsWith('old-')){d.revision++;headers.set('ETag',JSON.stringify(String(d.revision)))}
  if(kind==='repeat-model')headers.set('X-MDCA-Duplicate-Attempt','a'.repeat(32));
  const result=kind==='claimed-model'?__CLAIMED__:['repeat-model','other-file','old-model'].includes(kind)?d.preview:d;
  return new Response(JSON.stringify(result),{headers});
 };
 if(kind==='not-closed'){click('#mcClose');await settle()}
 else if(kind==='old-state'||kind==='only-revalidated'){click('#mcKeep');await settle()}
 else await upload(find('#mcMotFile'),new File([__MODEL__+(kind==='other-file'?'; changed\n':'')],'SYN.mot'));
 check(mcSession===before&&mcDoc===doc&&mcSession.needsSync&&matches(ready)&&find('#mcKeep').disabled,'mismatch');
 window.fetch=observe;click('#mcSync');await settle();
 check(matches(ready)&&!find('#mcKeep').disabled&&!mcSession.ids.length&&!sent,'kept');
}
const r=await actual('/api/motorcad/session',{method:'POST',headers:mcHeaders('application/json'),
 body:JSON.stringify({action:'close'})});
check(r.ok,'expire');await openModel();
check(!mcSession&&!mcDoc&&!find('#mcEdit'),'expired-reload');
await openModel();choose(tempIndex);
check(matches({})&&!sent,'fresh');
click('#mcClose');await settle();
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="本机 Chromium 系浏览器")
    args = parser.parse_args(argv)
    try:
        browser = _browser(args.browser)
        with TemporaryDirectory(prefix="mdca-em-") as td:
            folder = Path(td)
            runs = folder / "runs"
            with create_server(audit_root=runs) as server:
                original = server.page.decode("utf8")
                offline = folder / "preview.html"
                cases = _mapping_cases(folder)
                offline.write_bytes(_instrument(original, _MAPPING_FILE.replace("__CASES__", cases)))
                _run(browser, offline.as_uri(), folder / "preview", "映射文件、合并声明、错配拒绝与草稿保留")
                server.page = _instrument(original, _FLOW)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    _run(browser, server.url, folder / "browser", "合成电磁表、三项核对、工况对照、离线报告与失效隔离")
                    server.page = _instrument(original, _TOLERANCE)
                    _run(browser, server.url, folder / "tolerance", "等效工况、边界精度、容差回执及离线依据")
                    server.page = _instrument(original, _MAPPING_SESSION.replace("__MODEL__", json.dumps(_MODEL)))
                    _run(browser, server.url, folder / "model", "模型确认、重新校验、错误同步隔离与撤销")
                    for profile, flow, title in (
                            ("preserve", _DRAFT_RETAIN, "模型逐项保留、声明重排与重新校验"),
                            ("synchronize", _DRAFT_SYNC, "错误同步、声明重建与过期隔离"),
                            ("lines", _LINE_EDIT.replace("__MODEL__", json.dumps(_MODEL + "Ambient_Temperature=28\n")),
                             "来源消歧、排除行原文、错误隔离与分区头"),
                            ("entry", _ENTRY_EDIT, "未提交输入、切换恢复、清空与重新载入"),
                            ("repeat", _ENTRY_REPEAT.replace("__MODEL__", json.dumps(_MODEL + "Ambient_Temperature=28\n")),
                             "重复声明、回执关联、撤销后补正"),
                            ("receipt", _ENTRY_SYNC, "提交中断、同步核实与不重复提交"),
                            ("wrong", _ENTRY_WRONG.replace("__CLAIMED__", json.dumps(json.loads(cases)[2])),
                             "未提交输入、操作回执与模型摘要核对")):
                        server.page = _instrument(original, flow.replace("__MODEL__", json.dumps(_MODEL)))
                        _run(browser, server.url, folder / profile, title)
                finally:
                    server.shutdown()
                    thread.join()
            if runs.exists() and any(runs.iterdir()):
                raise RuntimeError("只读核对意外写入审计目录")
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1
    except (SubprocessError, OSError, ValueError) as error:
        print("电磁表核对未完成", type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
