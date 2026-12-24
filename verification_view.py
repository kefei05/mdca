"""P4.0 离线验收报告。只呈现报告里的结果，不执行物理计算或回写基准。"""
import json


def render_html(report):
    """生成可直接打开的 HTML。数据不得结束 script 标签或拼入可执行代码。"""
    # 原值与完整证据直接用 Python 序列化，保留 -0.0、1.0 等记录，避免 JS 重写。
    def annotated(diff):
        # 区分 JSON 的整数、浮点数、字符串和 null。
        return {**diff, "display": [json.dumps(diff[key], ensure_ascii=False, allow_nan=False)
                                    for key in ("before", "after")]}

    baseline = report["baseline"]
    if baseline:
        baseline = {**baseline, "differences": [annotated(d) for d in baseline["differences"]]}
    rows = []
    for case in report["cases"]:
        row = {**case, "differences": [annotated(d) for d in case["differences"]]}
        for key in ("input", "evidence"):
            if row[key] is not None:
                row[key] = json.dumps(row[key], ensure_ascii=False, allow_nan=False, indent=2)
        rows.append(row)
    data = json.dumps({**report, "cases": rows, "baseline": baseline}, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    data = data.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return _PAGE.replace("__REPORT_DATA__", data)


_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>自动验收 · MDCA</title>
<style>
*{box-sizing:border-box}
:root{--ink:#152b42;--hint:#536981;--line:#dbe3eb;--blue:#1558aa;--green:#096857;--red:#b2293c;--amber:#925100}
body{margin:0;background:#f2f5f8;color:var(--ink);font:14px/1.55 "Segoe UI","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
header{background:#132e48;color:white}
.frame{max-width:1560px;margin:auto;padding:0 clamp(14px,3vw,48px)}
header .frame,.row,.flex{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header .frame{min-height:54px;padding-block:8px;gap:14px}
header b{font-size:19px;letter-spacing:1px}header small{font-size:13px;color:#c7d9e8;border-left:1px solid #54718c;padding-left:16px}
.logo{width:28px;height:28px}
header span{margin-left:auto;color:#d4e4f4}
h1,h2,p{margin:0}h1{font-size:25px;line-height:1.3}h2{font-size:18px}
main{padding-bottom:32px!important}
.lead{padding:23px 0 18px}.row{justify-content:space-between}
sub,.muted{color:var(--hint);font-size:13px}
.pill{font-size:13px;font-weight:600;border-radius:5px;padding:4px 9px;display:inline-flex;align-items:center;gap:5px}
.good,.PASS{background:#def4ea;color:var(--green)}
.bad,.BLOCK{background:#ffeaeb;color:var(--red)}
.warn,.INCOMPLETE{background:#fff0d6;color:var(--amber)}
.lead p{margin-top:7px;color:var(--hint)}.lead .pill{font-size:14px}
button,input,select{font:inherit;color:inherit;min-width:0}button{cursor:pointer}
button,select,input,.link{background:#fff;border:1px solid #c4d1df;border-radius:6px;padding:6px 11px}
button:hover,.link:hover{background:#eff6ff;border-color:#8baeda}
:focus-visible{outline:3px solid #438ce0;outline-offset:-3px}
.link{color:var(--blue);text-decoration:none}
.panel{border:1px solid #d6e0ea;background:white;border-radius:9px;min-width:0;overflow:hidden}
.stats{display:grid;grid-template-columns:1fr 1fr 1fr 1.35fr;margin-bottom:17px}
.stat{padding:14px 21px;min-width:0;position:relative}
.stat+.stat:before{content:"";position:absolute;left:0;top:20%;bottom:20%;border-left:1px solid var(--line)}
.stat>span{color:var(--hint);font-size:13px}.stat strong{font-size:25px;line-height:1.4;display:block;margin:2px 0}
.stat strong.zero{color:var(--green)}.hot{color:var(--red)}
.counts{display:flex;gap:12px;flex-wrap:wrap;font-size:12px;color:var(--hint)}
.dot{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:5px}
.segments{height:9px;display:flex;gap:2px;margin:14px 0 11px}
.segments i{border-radius:2px}
.workspace{display:grid;grid-template-columns:minmax(385px,0.92fr) minmax(0,1.48fr);align-items:start;gap:16px}
.tools{padding:16px 17px 13px;border-bottom:1px solid var(--line)}
.filters{display:flex;margin-top:11px;gap:8px}
.filters input{flex:1;width:0}.filters select{max-width:55%}
#list{max-height:clamp(424px,58vh,790px);overflow:auto;scrollbar-width:thin}
.entry{width:100%;display:grid;grid-template-columns:53px 1fr auto;gap:8px;border:0;border-radius:0;border-bottom:1px solid #e7edf3;padding:12px 16px;text-align:left;align-items:center}
.entry b{font-family:Consolas,monospace;font-size:14px}.entry small{display:block;font-size:12px;color:var(--hint);margin-bottom:3px}
.entry strong{font-weight:500}.entry[aria-pressed="true"]{background:#eaf3ff;box-shadow:inset 3px 0 var(--blue)}
.entry .pill{font-size:12px;padding:3px 6px}.entry[aria-pressed="true"] b{color:var(--blue)}
#detail{padding:19px 22px;overflow-wrap:anywhere}
#note{margin-top:6px;color:var(--hint)}#note span{font-weight:600;color:var(--blue)}
.tabs{display:flex;gap:18px;margin:11px 0 15px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.tabs button{border:0;border-radius:0;padding:9px 1px;color:var(--hint);border-bottom:3px solid transparent}
.tabs button[aria-pressed="true"]{color:var(--blue);font-weight:600;border-bottom-color:var(--blue)}
table{width:100%;border-collapse:collapse;table-layout:fixed;text-align:left;overflow-wrap:anywhere;font-size:13px}
td,th{padding:8px 10px;vertical-align:top;border-bottom:1px solid #e6ebf1}th{font-weight:500;color:var(--hint);background:#f2f6fa}
td:first-child{color:#41576e}tr.changed{background:#fff1f1}
td+td{font-family:Consolas,"Microsoft YaHei",monospace}code,pre,.mono{font:13px/1.6 Consolas,monospace;overflow-wrap:anywhere;white-space:pre-wrap}
pre{padding:12px 14px;background:#f4f7fa;border:1px solid var(--line);border-radius:6px;max-height:440px;overflow:auto}
details{min-width:0}summary{cursor:pointer;color:var(--blue);padding:10px 0}
#history,#meta{padding:4px 18px;margin:0 0 16px;overflow-wrap:anywhere}#meta{margin:16px 0 0}
#history.warnbox{border-color:#e9b4af}#history.warnbox summary{color:var(--red);font-weight:600}
#history table{margin-bottom:14px}.muted{overflow-wrap:anywhere}
.callout{border-radius:6px;padding:11px 14px;background:#eaf3ff;color:#224c7a;margin:0 0 13px}
.callout.error{background:#fff0ed;color:#9c2534}
.graph{margin:0 0 14px;background:#f5f8fb;border-radius:7px;padding:12px 15px}
.graph b{font-size:15px}.axis{position:relative;margin:17px 5px 6px;height:8px;border-radius:3px;background:#d8e1eb}
.axis i{position:absolute}.band{background:#a4ddcd;top:0;height:100%}.axis .mid{background:#52786a;width:1px;height:14px;top:-3px;left:50%}
.pin{background:var(--blue);height:16px;top:-4px;width:5px;transform:translateX(-50%);border-radius:2px;outline:2px solid white}
.pin.out{background:var(--red)}.negative{color:var(--red)}
#empty{padding:30px 12px;text-align:center}
@media(max-width:980px){.workspace{grid-template-columns:1fr}#list{max-height:260px}.stat{padding:12px}.stats{grid-template-columns:1fr 1fr}.stat:nth-child(3):before{display:none}.stat:nth-child(n+3){border-top:1px solid var(--line)}}
@media(max-width:600px){header span{display:none}.lead{padding:17px 0}.lead p{font-size:13px}h1{font-size:22px}h2{font-size:16px}
#detail,.tools{padding:13px}.stat strong{font-size:21px}.row,.flex{gap:7px}.entry{grid-template-columns:40px 1fr auto;padding:10px}
.tabs{gap:12px;font-size:13px}.counts{gap:6px}td,th{padding:6px 4px;font-size:12px}#history,#meta{padding:3px 10px}.graph{padding:9px}}
@media print{body{background:white}.filters,.tabs,.link,#catalog{display:none}.workspace{display:block}pre{max-height:none}}
</style></head>
<body>
<header><div class="frame"><svg class="logo" viewBox="0 0 32 32" aria-hidden="true" fill="none">
<circle cx="16" cy="16" r="14" stroke="#84c5ff" stroke-width="3" stroke-dasharray="8 3"/>
<circle cx="16" cy="16" r="9" stroke="white" stroke-width="2"/><path d="m11 16 3 3 7-7" stroke="#7be4cf" stroke-width="2.3"/></svg>
<b>MDCA</b><small>内核验证</small><span id="rev" class="mono"></span></div></header>
<main class="frame">
<noscript>请在本机启用 JavaScript，或直接查看同目录下的 report.json。</noscript>
<section class="lead row"><div><div class="flex"><h1>热审自动验收</h1><span id="verdict" class="pill"></span></div>
<p>合成案例 · 核对程序行为。工程判定为 BLOCK 的案例也可以符合预期。</p></div>
<a class="link" href="report.json" download>下载 JSON ↓</a></section>
<div id="stats" class="stats panel"></div>
<details id="history" class="panel"><summary></summary><div></div></details>
<div class="workspace">
<section id="catalog" class="panel"><div class="tools"><div class="row"><h2>验收案例</h2><span class="muted" id="count" aria-live="polite"></span></div>
<div class="filters"><input type="search" id="search" aria-label="搜索案例" placeholder="编号、判据或关键词">
<select id="filter" aria-label="筛选案例">
<option value="all">全部案例</option><option value="issue">待复核</option>
<option>BLOCK</option><option>INCOMPLETE</option><option>PASS</option>
</select></div></div><div id="list"></div></section>
<section id="detail" class="panel" aria-label="案例核对"></section></div>
<details class="panel" id="meta"><summary>版本信息与验收口径</summary><div></div></details>
</main>
<script type="application/json" id="report">__REPORT_DATA__</script>
<script>
'use strict';
const r=JSON.parse(document.getElementById('report').textContent), s=r.summary, old=r.baseline;
const $=id=>document.getElementById(id), el=(tag,text,cls)=>{
 const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n};
const pretty=v=>JSON.stringify(v,null,2), raw=v=>v==null?'—':Object.is(v,-0)?'-0.0':typeof v==='string'?v:JSON.stringify(v);
const val=v=>Array.isArray(v)?v.length?v.join('、'):'无':raw(v);
const short=v=>v?String(v).slice(0,10):'未记录';
const differences=old?.differences||[], affected=new Set(differences.map(x=>x.case_id));
const issue=c=>c.outcome!=='pass'||affected.has(c.id);
const err=e=>[e.stage,e.type,e.message].join(' · ');
function table(labels,rows){
 const t=el('table'),h=t.createTHead().insertRow(),body=t.createTBody();
 labels.forEach(k=>h.append(el('th',k)));
 for(const [values,changed] of rows){const tr=body.insertRow();if(changed)tr.className='changed';
 for(const v of values)tr.insertCell().append(v instanceof Node?v:document.createTextNode(val(v)))}
 return t
}
function edits(changes,baseline){
 return table([baseline?'案例 / 字段':'字段',baseline?'上版':'独立预期','本次实得'],
 changes.map(x=>[[[baseline?x.case_id:'',x.path,x.kind].filter(Boolean).join(' '),...x.display],true]))
}
function overview(){
 $('rev').textContent='Git '+short(r.version.git_commit)+'  /  Python '+r.version.python;
 $('verdict').textContent=(r.selection?'单案':'全套')+(s.ok?'验收通过':'验收未通过');
 $('verdict').classList.add(s.ok?'good':'bad');
 const stat=(title,v,sub,cls='')=>{const a=el('div',undefined,'stat');a.append(el('span',title),el('strong',v,cls),el('div',sub,'muted'));$('stats').append(a)};
 stat('符合独立预期',s.passed+' / '+s.total,'包含符合预期的拦截和未审',s.passed===s.total?'zero':'hot');
 const pending=r.cases.filter(issue).length;
 stat('待复核案例',pending,'预期不符 '+s.failed+' · 错误 '+s.errors+' · 仅版本 '+(pending-s.failed-s.errors),pending?'hot':'');
 stat('版本对比',!old?'未指定':old.error?'不可比':differences.length+' 项差异',old?'同输入对照 '+old.compared+' 案':'可用 --baseline 指定上版报告',old&&!old.ok?'hot':'');
 const box=el('div',undefined,'stat'),bar=el('div',undefined,'segments'),counts=el('div',undefined,'counts');
 for(const [k,label,color] of [['PASS','通过','#168674'],['BLOCK','拦截','#ca4857'],['INCOMPLETE','未完整','#d28a16'],[null,'无结果','#7a8b9e']]){
 const n=r.cases.filter(c=>(c.actual?.status??null)===k).length;if(!n)continue;
 const b=el('i'),dot=el('i',undefined,'dot');dot.style.background=b.style.background=color;b.style.flex=n;bar.append(b);
 const count=el('span');count.append(dot,label+' '+n);counts.append(count)}
 box.append(el('span','工程判定分布'),bar,counts);$('stats').append(box);
 const panel=$('history');panel.hidden=!old;
 if(old){panel.open=!old.ok;panel.classList.toggle('warnbox',!old.ok);
 panel.querySelector('summary').textContent= '内核摘要 · '+(old.error?'基准载入失败':short(old.version?.audit_digest)+' → '+short(r.version.audit_digest)+' · '+differences.length+' 项差异');
 const content=panel.querySelector('div');
 if(old.error)content.append(el('div',err(old.error),'callout error'));
 if(differences.length)content.append(edits(differences,true));
 if(old.ok)content.append(el('div','同输入的工程证据与独立预期均无变化。','callout'));
 if(old.version)content.append(el('pre',pretty(old.version)))}
 $('meta').querySelector('div').append(el('p','仅核对固定合成案例。独立复算先求温修铜损，再叠加两段温升。数值绝对误差上限 1e−9。跨版逐字段检查，差异需人工复核。','muted'),el('pre',pretty(r.version)));
}
const fields=[['status','工程判定'],['i1','I1 热平衡'],['i2','I2 反推热阻'],['model_C','绕组复算 / °C'],['residual_K','残差 / K'],['threshold_K','阈值 / K'],['gain','反馈增益'],['rws_KpW','反推 Rws / (K/W)'],['codes','异常码'],['candidates','诊断候选'],['defaults','默认取值'],['basis','I1 / I2 取值依据']];
const states={EXECUTED:'完整执行',PARTIAL:'部分执行',SKIPPED:'未执行'};
function graph(a){
 const v=a.residual_K,t=a.threshold_K;
 if(!Number.isFinite(v)||!Number.isFinite(t)||t<=0)return null;
 const box=el('div',undefined,'graph'),line=el('div',undefined,'row'),axis=el('div',undefined,'axis');
 const limit=Math.max(t*1.6,Math.abs(v)*1.15),pad=50*(1-t/limit),band=el('i',undefined,'band');
 band.style.left=band.style.right=pad+'%';
 const pin=el('i',undefined,'pin'+(Math.abs(v)>t?' out':''));
 pin.style.left=(50+50*v/limit)+'%';axis.append(band,el('i',undefined,'mid'),pin);
 line.append(el('b','绕组温差 '+(v>0?'+':'')+Number(v.toPrecision(7))+' K'),el('span','阈内区间 ±'+t+' K','muted'));
 box.append(line,axis);return box
}
function detail(c,tab='核对结果'){
 const target=$('detail');target.replaceChildren();
 if(!c){target.append(el('div','暂无匹配案例，请调整筛选条件。'));return}
 const a=c.actual,diffs=differences.filter(x=>x.case_id===c.id);
 const title=el('div',undefined,'flex'),note=el('p',c.note);note.id='note';
 title.append(el('h2',c.id+' · '+c.group));
 if(a)title.append(el('span',a.status,'pill '+a.status));
 if(diffs.length)title.append(el('span','跨版差异 '+diffs.length,'pill warn'));
 const tabs=el('div',undefined,'tabs');
 for(const name of ['核对结果','输入原值','执行证据','复现']){
 const b=el('button',name);b.setAttribute('aria-pressed',String(tab===name));
 b.onclick=()=>{detail(c,name);target.querySelector('button[aria-pressed=true]').focus({preventScroll:true})};tabs.append(b)}
 target.append(title,note,tabs);
 if(tab==='输入原值'||tab==='执行证据'){
 const input=tab==='输入原值',text=input?c.input:c.evidence,data=text?JSON.parse(text):null;
 if(!input&&data?.checks){
 for(const k of ['I1_thermal_kcl','I2_implied_resistance']){
 const row=data.checks[k];if(!row)continue;
 const x=el('details');x.append(el('summary',k+' · '+(states[row.status]||row.status)+(row.reason?' · '+row.reason:'')),el('pre',pretty(row)));target.append(x)}
 const basis=el('details');basis.append(el('summary','取值依据 · input_basis'),el('pre',pretty(data.input_basis)));target.append(basis);
 target.append(el('p','完整工程记录','muted'))}
 target.append(el('pre',text||'没有可用记录'));return}
 if(tab==='复现'){
 target.append(el('p','在源码根目录运行，使用新的输出目录。单案复现只核对独立预期。','muted'),el('pre',c.reproduce||'该输入不可单独复现。'),el('p','输入 SHA-256','muted'),el('code',c.input_digest||'无'));return}
 if(c.error)target.append(el('div',err(c.error),'callout error'));
 if(c.differences.length){target.append(el('p','预期不符 · '+c.differences.length+' 项','hot'),edits(c.differences,false))}
 if(diffs.length)target.append(el('p','与基准的差异','hot'),edits(diffs,true));
 if(a){
 const plot=graph(a);
 if(plot)target.append(plot);
 else target.append(el('div',a.codes.includes('I1_feedback_unstable')?'反馈失稳，无有限稳态。仅比较增益，未比较绕组温差。':'未执行绕组温差比较。请查看执行证据中的缺项或拒收原因。','callout'))}
 const format=(k,v)=>k==='i1'||k==='i2'?states[v]||v:k==='basis'&&Array.isArray(v)?el('code',v.join('\n')):v;
 if(c.expected)target.append(table(['核对项','独立预期','程序实得 · 容差 1e−9'],fields.map(([k,label])=>[
 [label,format(k,c.expected[k]),format(k,a?.[k])],c.differences.some(d=>d.path.split('/').includes(k))])));
 if(a?.candidates.length>1)target.append(el('p','多条线索同时命中，需用分项损耗及收敛记录进一步核对。','muted'));
 if(a?.defaults.length)target.append(el('p','含默认取值。补件前请核实来源，不能据此认定异常已消除。','muted'));
}
let selected=r.cases.find(issue)||r.cases[0];
function filter(){
 const term=$('search').value.trim().toLowerCase(),f=$('filter').value;
 const rows=r.cases.filter(c=>(f==='all'||(f==='issue'?issue(c):c.actual?.status===f))&&
 [c.id,c.group,c.note,c.actual&&'I1 I2',c.actual?.codes,c.actual?.candidates,c.actual?.defaults,c.error?.message].join(' ').toLowerCase().includes(term));
 if(!rows.includes(selected))selected=rows[0];
 $('count').textContent=rows.length+' / '+r.cases.length;
 const list=$('list');list.replaceChildren();
 rows.forEach(c=>{
 const item=el('button',undefined,'entry'),txt=el('div');
 const label=c.outcome==='error'?'执行错误':c.outcome==='fail'?'预期不符':affected.has(c.id)?'版本差异':'符合';
 txt.append(el('small',c.group+' · '+(c.actual?.status||'无结果')),el('strong',c.note));
 item.append(el('b',c.id),txt,el('span',label,'pill '+(issue(c)?'bad':'good')));
 item.setAttribute('aria-pressed',String(c===selected));item.dataset.id=c.id;
 item.onclick=()=>{selected=c;list.querySelector('[aria-pressed=true]')?.setAttribute('aria-pressed','false');item.setAttribute('aria-pressed','true');detail(c)};
 list.append(item)});
 if(!rows.length)list.append(el('p','无匹配项','muted'));
 const pick=list.querySelector('[aria-pressed=true]');if(pick)list.scrollTop=pick.offsetTop-list.firstChild.offsetTop;
 detail(selected)
}
$('filter').onchange=filter;$('search').oninput=filter;overview();filter();
</script></body></html>"""
