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
from mdca.audit_result import PURPOSES
from mdca.check_catalog import CHECK_REQUIREMENTS, OPTIONAL_CHECK_REQUIREMENTS
from mdca.local_server import create_server
from mdca.query_bundle import build_query_bundle
from mdca.verification import build_report
from verification_cases import cases
from verification_view import render_html


def _loss_reports():
    """通过正式接口生成峰值、双申报和多工况分母样本。"""
    from mdca import audit, parse_case_doc
    from mdca.grading import load_config
    from mdca.review import review_one

    def value(x, unit):
        return {"value": x, "unit": unit, "verified": True, "palette": {}}

    doc = {"schema": "1.0", "case_id": "SYN-LOSS", "source_type": "human",
           "params": {k: value(v, u) for k, v, u in
                      (("Pcu", 3, "W"), ("Pfe", 2, "W"), ("Ta", 7, "C"), ("Rws", 1, "K/W"),
                       ("Rsa", 2, "K/W"), ("R_phase", .25, "Ohm"), ("I_peak", 1, "A"))},
           "limits": {"Tw_max": 150}, "reported": {"Tw": 20},
           "operating_points": [
               {"Ta": 20, "Ts": 30, "Tw": 40, "Pcu": 10, "Ptot": 5, "Pfe": 2},
               {"Ta": 20, "Ts": 40, "Tw": 60, "Pcu": 20, "Pfe": value(4, "W"), "Peddy": None}]}
    case = parse_case_doc(doc, "synthetic")
    audit_case = audit(case, plugins=(), purpose="thermal")
    review = review_one("synthetic", case, load_config(), None, purpose="thermal")
    entry = build_query_bundle(audit_case)["cases"][0]
    doc["params"]["I_rms"] = value(2, "A")
    doc.pop("operating_points")
    return {"peak": audit_case, "locate": entry["locate"],
            "current": entry["explain"]["C2a_copper_loss_ohm"],
            "points": entry["explain"]["I3_multipoint_consistency"],
            "review": {"schema": "1.0", "generated_by": "review.py", "rows": [review]},
            "both": audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")}


def _electrical_reports():
    """用正式入口生成双电流、拒收和效率证据，显示层不臆测原始口径。"""
    from mdca import audit, parse_case_doc
    from mdca.grading import load_config
    from mdca.review import review_one

    def value(number, unit, **tags):
        return {"value": number, "unit": unit, "verified": True, "palette": tags}

    def make(eta=90, rms="A", peak="A", tagged=False, loss="W", current=.21, output=300, losses=30):
        params = {key: value(x, unit) for key, x, unit in (
            ("Pcu", .1323, "W"), ("Pfe", 1, "W"), ("Ta", 20, "C"), ("Rws", 1, "K/W"),
            ("Rsa", 2, "K/W"), ("Tref", 20, "C"), ("alpha", 0, "1/K"),
            ("R_phase", 1, "Ohm"), ("P_out", output, "W"), ("eta", eta, "%"))}
        params["I_rms"] = value(current, rms, method="measured")
        params["I_peak"] = value(.31, peak, method="analytic")
        if tagged:
            for key in ("I_rms", "I_peak"):
                params[key]["palette"]["current_basis"] = key[2:]
        if loss is not None:
            params["P_loss"] = value(losses, loss)
        doc = {"schema": "1.0", "case_id": "SYN-ELECTRIC", "source_type": "human", "params": params,
               "limits": {"Tw_max": 155, "temperature_type": "mean"}, "reported": {"Tw": 22.6}}
        return parse_case_doc(doc, "synthetic")

    case = make()
    def report(**kwargs):
        return audit(make(**kwargs), plugins=(), purpose="thermal")
    bundle = build_query_bundle(report())["cases"][0]
    def review_row(scenario):
        row = review_one("synthetic", scenario, load_config(), (), purpose="thermal")
        return {"schema": "1.0", "generated_by": "review.py", "rows": [row]}
    return {"precise": report(output=300.12345, losses=30.0625),
            "currentLocate": build_query_bundle(report(current=0))["cases"][0]["locate"],
            "currentExplain": bundle["explain"]["C2a_copper_loss_ohm"],
            "dual": report(), "zero": report(current=0), "rejected": report(rms="mA"),
            "unused_bad": report(peak="mA"), "tagged": report(tagged=True),
            "wrong": report(eta=80), "closed": report(eta=1000 / 11),
            "loss_unit": report(loss="kW"), "loss_missing": report(loss=None),
            "explain": bundle["explain"]["C3b_efficiency_closure"], "locate": bundle["locate"],
            "review": review_row(case), "blocked": review_row(make(eta=80, current=0))}


def _thermal_source_reports():
    """经真实审计和查询接口生成 Tr 单节点、Ts 反推与 I3 参考温度样例。"""
    from mdca import audit, parse_case_doc

    def single(name, **temperatures):
        def p(v, u):
            return {"value": v, "unit": u, "verified": True, "palette": {}}
        data = {k: p(v, u) for k, v, u in (("Ta", 20, "C"), ("Pcu", 10, "W"), ("Pfe", 2, "W"),
                ("Peddy", 0, "W"), ("alpha", 0, "1/K"), ("Rws", 1, "K/W"), ("Rsa", 2, "K/W"))}
        doc = {"schema": "1.0", "case_id": "SYN-" + name, "source_type": "human", "params": data,
               "_ai_reported": temperatures, "limits": {"Tw_max": 100, "Tr_max": 100}}
        if name in ("TS", "INFO"):
            data.update(Ts=p(30, "C"), Rsa=p(2, "kW" if name == "TS" else "K/W"))
            doc["meta"] = {"A_case": .5}
            if name == "TS":
                doc["meta"]["cooling_type"] = "natural"
        if name == "SERIES":
            doc["limits"]["Tw_max"] = 40
            doc["operating_points"] = [
                {"P_kW": i, "Tw_calc": a, "Tw_exp": b} for i, (a, b) in enumerate(
                    [(30.002, 32.002), (40, 40.00000000000001), (39.5, 44.001)], 1)]
        return audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")

    def views(doc, key):
        entry = build_query_bundle(doc)["cases"][0]
        return [doc, entry["locate"], entry["explain"][key]]
    return {"rotor": single("TR", Tr=45), "cool": views(single("TS", Tw=40), "I2_implied_resistance"),
            "info": views(single("INFO", Tw=40), "I2_implied_resistance"),
            "residual": views(single("SERIES", Tw=54), "I3_multipoint_consistency")}


def _temperature_limit_reports():
    """同一热网络分别申报平均温度和热点温度，并保留一项独立的 I1 拦截。"""
    from mdca import audit, parse_case_doc

    rows = []
    for source, tw_type, limit_type, value in (
            ("params", "hotspot", "mean", 20), ("reported", "mean", "hotspot", "２０"),
            ("_ai_reported", "hotspot", "mean", "2_2"), ("reported", "mean", "mean", 20)):
        params = {k: {"value": v, "unit": u, "verified": True, "palette": {}}
                  for k, v, u in (("Pcu", 3, "W"), ("Pfe", 2, "W"), ("Ta", 7, "C"), ("Tref", 20, "C"),
                                  ("alpha", 0.004, "1/K"), ("Rws", 1, "K/W"), ("Rsa", 2, "K/W"))}
        doc = {"schema": "1.0", "case_id": f"SYN-LIMIT-{len(rows)}", "source_type": "human",
               "params": params, "limits": {"Tw_max": 150, "temperature_type": limit_type},
               "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0}}
        doc.setdefault(source, {})["Tw"] = {"value": value, "unit": "C", "verified": True,
                                            "palette": {"temp_basis": tw_type}}
        rows.append(audit(parse_case_doc(doc, "synthetic"), plugins=("thermal",), purpose="thermal"))
    from mdca.grading import load_config
    from mdca.review import review_one
    case = parse_case_doc(rows[0]["engineering_audit"]["original_input"], "synthetic")
    row = review_one("synthetic", case, load_config(), "thermal", purpose="thermal")
    bundle = build_query_bundle({"schema": "1.0", "reports": rows[:3]})
    return {"reports": rows, "review": {"schema": "1.0", "generated_by": "review.py", "rows": [row]},
            "bundle": bundle}


def _compact_thermal_reviews(bundle=None):
    """同一申报的预审摘要。冲突来自显式注入的报告副本，比较仍走正式接口。"""
    from unittest.mock import patch
    from mdca import parse_case_doc, review
    from mdca.review_compare import compare_reports

    def project(report):
        case = parse_case_doc(report["engineering_audit"]["original_input"], "synthetic")
        with patch.object(review, "audit", return_value=report):
            row = review.review_one("synthetic", case, review.load_config(), "thermal", purpose="thermal")
        return {"schema": "1.0", "generated_by": "review.py", "versions": row["versions"],
                "trace": [row["trace"]], "rows": [review._review_json_row(row, None)],
                "failures": [], "duplicate_ids": []}

    normal, held = [project(item["report"]) for item in (bundle or _disputed_bundle())["cases"]]
    return [{**held, "comparison": compare_reports(normal, held)},
            {**normal, "comparison": compare_reports(held, normal)}]


def _execution_examples():
    """同一合成输入。第二份仅改变执行声明，保留审计记录和原始工程状态。"""
    from copy import deepcopy
    from mdca import audit, parse_case_doc

    first = _interval_reports()[1]
    second = deepcopy(first)
    first["input_sequence"], second["input_sequence"] = 1, 2
    second["consistency"]["ran"] = False
    bundle = build_query_bundle({"schema": "1.0", "reports": [first, second]})
    doc = next(row["input"] for row in cases() if row["id"] == "T11")
    partial = audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")
    old = deepcopy(next(row["input"] for row in cases() if row["id"] == "T10"))
    old["operating_points"] = [{"P_kW": 1, "Tw_calc": 30, "Tw_exp": 30},
                               {"P_kW": 2, "Tw_calc": 31, "Tw_exp": 31}]
    old["topology_spec"] = {"Req_w": 1, "Req_sr": 2, "Rfc": 0.2}
    optional = audit(parse_case_doc(old, "synthetic"), plugins=(), purpose="thermal")
    optional.pop("engineering_audit")
    return {"bundle": bundle, "reviews": _compact_thermal_reviews(bundle),
            "optional": optional,
            "partialCase": build_query_bundle(partial)["cases"][0]["locate"]}


def _disputed_bundle():
    """同一输入重复归档，第二份报告的转子显示值与判定副本不同。"""
    from copy import deepcopy

    original = _interval_reports()[1]
    changed = deepcopy(original)
    original["input_sequence"], changed["input_sequence"] = 1, 2
    changed["temperature"]["rotor_point_C"] = 999
    return build_query_bundle({"schema": "1.0", "reports": [original, changed]})


def _interval_reports():
    """从两份合成申报生成完整热审计记录。预期独立写在下方浏览器检验里。"""
    from mdca import audit, parse_case_doc

    rows = []
    for label, bounds in (("partial", [0, 9]), ("fixed", [1, 1]), ("rotor", [1, 1]),
                          ("zero-cu", [1, 1]), ("zero-cu-alpha", [1, 1])):
        params = {k: {"value": v, "unit": unit, "palette": {}, "verified": True}
                  for k, v, unit in (("Pcu", 3, "W"), ("Pfe", 2, "W"), ("Ta", 20, "C"),
                                     ("Tref", 20, "C"), ("Rws", 1, "K/W"), ("Rsa", 2, "K/W"),
                                     ("alpha", 0.004, "1/K"), ("Peddy", 1, "W"), ("Rrs", 3, "K/W"))}
        if label == "rotor":
            params["Ta"]["interval"] = [20, 32]
        else:
            params["Rws"]["interval"] = [1, 1] if label == "fixed" else [0.99, 1.01]
        params["Peddy"]["interval"] = bounds
        doc = {"schema": "1.0", "case_id": "SYN-" + label, "source_type": "human", "params": params,
               "limits": {"Tw_max": 46, "temperature_type": "mean", "Tr_max": 150},
               "reported": {"Tw": 35.56}, "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0}}
        if label == "rotor":
            doc["limits"].update(Tw_max=85, Tr_max=42)
        if label.startswith("zero-cu"):
            params["Pcu"]["value"] = 0
            doc["reported"]["Tw"] = 26
            if label == "zero-cu-alpha":
                del params["Rws"]["interval"]
                params["alpha"]["interval"] = [0, 0.004]
        rows.append(audit(parse_case_doc(doc, "synthetic"), plugins=("thermal",), purpose="thermal"))
    # 上界旧迭代值与精确定点分处限值两侧，用于检查显示来源。
    params = {key: {"value": val, "unit": unit, "verified": True}
              for key, val, unit in (("Pcu", 25, "W"), ("Pfe", 5, "W"), ("Rws", 1, "K/W"),
                                     ("Rsa", 2, "K/W"), ("Ta", 20, "C"), ("Tref", 20, "C"), ("alpha", 0.004, "1/K"))}
    params["Ta"]["interval"] = [20, 50]
    doc = {"schema": "1.0", "case_id": "SYN-precision", "source_type": "human", "params": params,
           "limits": {"Tw_max": 184.28570118948963, "temperature_type": "mean"}, "reported": {"Tw": 990 / 7},
           "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0}}
    rows.append(audit(parse_case_doc(doc, "synthetic"), plugins=("thermal",), purpose="thermal"))
    return rows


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
// 仅使用后端给出的本轮 Tw 缺证原因。失去覆盖与执行冲突分别呈现。
{
 const show=events=>{
  const node=document.createElement('div');
  node.innerHTML=alChange({...entry,coverage_events:events},idx);
  return node;
 };
 const mark={code:'coverage_lost',reason:'declaration_evidence_missing',path:'/checks/I1_thermal_kcl/nodes/Tw'};
 const other={...mark,path:'/checks/I2_implied_resistance/nodes/Tw'};
 for(const events of [[mark],[other],[mark,other]]){
  const card=show(events),tips=card.querySelectorAll('[data-tw-declaration]');
  check(tips.length===1&&!tips[0].closest('details')&&tips[0].textContent.includes('申报标志缺失')&&
   !tips[0].textContent.includes('撤回申报')&&card.textContent.includes('失去覆盖')&&
   !card.querySelector('[data-execution-warning]'),'missing-tw-flag');
 }
 const invalid={...other,reason:'declaration_evidence_invalid'};
 for(const events of [[invalid],[invalid,invalid],[mark,invalid]]){
  const card=show(events),tips=card.querySelectorAll('[data-tw-declaration="invalid"]');
  check(tips.length===1&&!tips[0].closest('details')&&tips[0].textContent.includes('I2')&&
   tips[0].textContent.includes('申报标志无效')&&tips[0].textContent.includes('null')&&
   !card.textContent.includes('撤回申报')&&card.textContent.includes('失去覆盖')&&
   !!card.querySelector('[data-tw-declaration="missing"]')===events.includes(mark)&&
   !card.querySelector('[data-execution-warning]'),'invalid-tw-flag');
 }
 for(const e of [{...invalid,path:mark.path},{...invalid,code:'coverage_gained'},
   {...invalid,path:'/checks/I2_implied_resistance/nodes/Tr'},{...invalid,path:other.path+'/extra'},
   {...mark,reason:null},{...mark,reason:'declaration_withdrawn'},
   {...mark,code:'coverage_gained'},{...mark,path:'/checks/I1_thermal_kcl/nodes/Tr'},
   {...mark,path:'/checks/I1_thermal_kcl/nodes/Tw/extra'},{...mark,path:'/checks/other/nodes/Tw'}])
  check(!show([e]).querySelector('[data-tw-declaration]'),'tw-flag-scope');
}
// 原来依赖 Rsa 的反推异常需要单独说明，不能把其他异常或节点当成这个结论。
{
 const probe=document.createElement('div');
 const issue={path:'/checks/I2_implied_resistance',code:'anomaly_resolution_needs_review',
  finding_code:'I2_negative_implied_Rws',reason:'i2_rws_basis_changed',original_code:'anomaly_resolved'};
 for(const [reason,word] of [['i2_rws_basis_changed','改按申报 Ts'],['i2_rws_before_unavailable','原轮按 Rsa'],
  ['i2_rws_after_unavailable','本轮按 Rsa']]){
  const event={...issue,reason};
  probe.innerHTML=alChange({...entry,coverage_events:[event,event,{code:'anomaly_resolved',path:'/checks/I1_thermal_kcl'}]},idx);
  const warnings=probe.querySelectorAll('[data-rws-review]');
  check(warnings.length===1&&warnings[0].textContent.includes(word)&&warnings[0].textContent.includes('Rws')&&
   !warnings[0].closest('details')&&probe.textContent.includes('I1_thermal_kcl')&&probe.textContent.includes('异常消除'),'rws-pair');
 }
 for(const mod of [{path:issue.path+'/nodes/Tw'},{code:'coverage_lost'},{finding_code:'I2_negative_implied_R'},
   {path:'/checks/I1_thermal_kcl'},{reason:'input_basis_weakened'}]){
  probe.innerHTML=alChange({...entry,coverage_events:[{...issue,...mod}]},idx);
  check(!probe.querySelector('[data-rws-review]'),'rws-pair-scope');
 }
}
// 用已回查的 T04 副本检查归档冲突的展示。清单声明与热插件凭据分别处理。
{
 const shadow=structuredClone(pair),record=shadow.data.entries[idx];
 const seq=record.after.case_sequence,summary=shadow.after.cases[seq-1];
 const heat='invalid_thermal_equilibrium',projection='audit_view_evidence_conflict';
 check(sameQueryRecord([...alCopyChecks].sort(),__ARCHIVE_CHECKS__),'archive-paths');
 summary.archive_warning=heat;
 shadow.data.comparable=false;
 record.engineering_comparability='archive_evidence_conflict';
 record.archive_warnings=[{side:'after',code:heat,path:'/report'},
  {side:'before',code:projection,path:'/checks/I1_thermal_kcl/nodes/Tw'}];
 const probe=document.createElement('div'),original=al.current;
 try{
  al.current=alCheckRun(shadow.after);
  al.diff=shadow;
  probe.innerHTML=alCase(summary,seq-1);
  check(probe.querySelector('[data-archive-warning]')?.textContent.includes('暂缓送审')&&
   probe.querySelector('h4').textContent.includes('原记录 BLOCK'),'archive-loop-block');
  probe.innerHTML=alChange(record,idx);
  const note=probe.querySelector('[data-al-archive="bound"]');
  check(note?.textContent.includes('原轮 · 归档摘要冲突')&&note.textContent.includes('本轮 · 热凭据冲突')&&
   note.textContent.includes('/checks/I1_thermal_kcl/nodes/Tw')&&
   probe.querySelectorAll('[data-al-side]').length===2,'archive-paired');
  const missing=structuredClone(record);
  Object.assign(missing,{before:[],after:[record.after],comparison:'unpaired',engineering_comparability:'context_unavailable',
   changes:[],basis_changes:null,coverage_events:[]});
  delete missing.archive_warnings;
  probe.innerHTML=alChange(missing,idx);
  check(probe.querySelector('[data-al-archive="single"]')?.textContent.includes('本轮 · 热凭据冲突')&&
   probe.querySelector('.alhead small').textContent.includes('原记录 BLOCK')&&probe.querySelectorAll('[data-al-side]').length===1,
   'archive-one-side');
  record.archive_warnings[0].side='before';
  probe.innerHTML=alChange(record,idx);
  check(probe.querySelector('[data-al-archive="unbound"]')&&!probe.querySelector('[data-al-side]'),'archive-swap');
  record.archive_warnings[0].side='after';
  record.archive_warnings[1].path='/checks/untrusted';
  probe.innerHTML=alChange(record,idx);
  check(probe.querySelector('[data-al-archive="unbound"]')&&!probe.innerHTML.includes('untrusted'),'archive-path');
  // 执行警告与热警告可同时出现。设计或工况改变只限制比较，不撤掉两侧回查。
  const receipt={code:'execution_receipt_conflict',path:'/consistency/ran',check:'I1_thermal_kcl'};
  const field='execution_archive_conflicts';
  const orphan=structuredClone(pair.data.entries[idx]);
  orphan.after[field]=[receipt];
  orphan.coverage_events=[{code:'anomaly_resolved',path:'/checks/I1_thermal_kcl'}];
  al.diff=pair;
  probe.innerHTML=alChange(orphan,idx);
  check(probe.querySelector('[data-al-archive="unbound"]')&&!probe.textContent.includes('异常消除'),'receipt-trace-only');
  al.diff=shadow;
  summary[field]=[receipt];
  record.after[field]=[structuredClone(receipt)];
  record.archive_warnings[1]={side:'after',...receipt};
  Object.assign(record,{changes:[],coverage_events:[],basis_changes:null,comparison:'needs_review'});
  alCheckRun(shadow.after);
  probe.innerHTML=alCase(summary,seq-1);
  check(probe.querySelector('[data-execution-warning]')?.textContent.includes('/consistency/ran')&&
    probe.querySelector('[data-archive-warning]'),'execution-and-thermal');
  for(const mode of ['archive_evidence_conflict','operating_context_changed','design_changed']){
   record.engineering_comparability=mode;
   probe.innerHTML=alChange(record,idx);
   check(probe.querySelector('[data-al-archive="bound"]')?.textContent.includes('暂缓送审')&&
     probe.querySelectorAll('[data-al-side]').length===2,'receipt-context-'+mode);
  }
  record.coverage_events=[{code:'anomaly_resolved',path:'/checks/I1_thermal_kcl'}];
  probe.innerHTML=alChange(record,idx);
  check(probe.querySelector('[data-al-archive="unbound"]')&&!probe.textContent.includes('已消除'),'receipt-forged-event');
  record.coverage_events=[];
  record.after[field][0].path='/consistency/checks_run';
  probe.innerHTML=alChange(record,idx);
  check(probe.querySelector('[data-al-archive="unbound"]'),'receipt-wrong-trace');
  delete summary[field];
  delete summary.archive_warning;
  summary.archive_warnings=[{code:projection,path:'/report'}];
  probe.innerHTML=alCase(summary,seq-1);
  check(probe.textContent.includes('归档摘要冲突')&&!probe.querySelector('[data-archive-warning]'),'archive-summary');
  summary.archive_warnings[0].path='/untrusted';
  let refused=false;
  try{alCheckRun(shadow.after)}catch{refused=true}
  check(refused,'archive-invalid-summary');
 }finally{
  al.current=original;al.diff=pair;
 }
}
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
{
 const copy=structuredClone(matrix);
 copy.cases[1].engineering_status='PASS';
 copy.cases[1].risks=[{code:'invalid_thermal_equilibrium',path:'/report'}];
 const cell=document.createElement('div');
 cell.innerHTML=pcMatrix(copy);
 const warning=cell.querySelector('tbody tr:first-child td:last-child');
 check(warning?.textContent.includes('原记录 PASS')&&warning.textContent.includes('热凭据冲突')&&
  !warning.querySelector('.alok'),'matrix-archived-warning');
}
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
""".replace("__ARCHIVE_CHECKS__", json.dumps(sorted(CHECK_REQUIREMENTS.keys() | OPTIONAL_CHECK_REQUIREMENTS.keys())))
_BATCH = r"""
await wait(()=>find('#drBody'),'batch-ready');
check(sameQueryRecord(reportScopes,__SCOPES__),'engineering-scopes');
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
 // 执行凭据冲突只影响送审资格，保留同一条记录原来的状态和证据。
 {
  const {bundle:source,reviews,partialCase,optional}=__EXECUTION_EXAMPLES__;
  const [clean,held]=source.cases,key='execution_archive_conflicts',i1='I1_thermal_kcl';
  const alert=()=>find('#pane [data-execution-warning][role=alert]'),verdict=()=>find('#pane .verdict');
  const stopped=(path,state='PASS')=>alert()?.textContent.includes('暂缓送审')&&
   alert().textContent.includes(path)&&verdict()?.dataset.state===state&&
   verdict().textContent.includes('原记录 '+state)&&!verdict().textContent.includes('通过');
  await open(held.report);
  check(stopped('/consistency/ran')&&alert().textContent.includes(i1)&&
   alert().textContent.includes('false')&&find('#pane [data-thermal-scope]'),'receipt-run');
  const tone=getComputedStyle(verdict()).getPropertyValue('--tone');
  for(const [side,removed,total] of [['audited','skipped',1],['skipped','audited',1]]){
   const cv={[side+'_count']:2,total};
   const raw={consistency:{coverage:cv}};
   const paths=executionIssues(raw).map(x=>x.path);
   check(paths.includes('/consistency/coverage/total')&&paths.includes('/consistency/coverage/'+side+'_count'),
    'receipt-bounds-'+removed);
   cv.total=11;
   check(!executionIssues(raw).length,'receipt-sparse-'+side);
  }
  check(executionIssues({consistency:{ran:false,coverage:{audited_count:2}}})
    .some(x=>x.path==='/consistency/ran'&&x.check===null),'receipt-only-count');
  const duplicateRequired=structuredClone(clean.report);
  duplicateRequired.engineering_audit.required_checks.push(i1);
  check(executionIssues(duplicateRequired).some(x=>x.path==='/engineering_audit/required_checks'&&x.check===i1),
   'receipt-required-id');
  for(const id of [i1,'I2_implied_resistance']){
   const raw=structuredClone(clean.report),e=raw.engineering_audit;
   e.checks.find(x=>x.check===id).executed=false;
   const local=executionIssues(raw);
   check(local.length&&local.every(x=>x.check===id),'receipt-local-count');
   e.coverage.required_executed=0;
   check(executionIssues(raw).some(x=>x.path==='/engineering_audit/coverage/required_executed'&&x.check===null),
    'receipt-also-global');
  }
  for(const [coverage,field] of [[{total:1},'total'],[{audited_count:1},'audited_count'],
   [{skipped_count:8},'skipped_count'],[{total:11,skipped_count:10},'total'],[{total:11},null],[{},null]]){
   const raw=structuredClone(clean.report);
   raw.consistency.coverage=coverage;
   const issues=executionIssues(raw);
   check(field?issues.some(x=>x.path==='/consistency/coverage/'+field):!issues.length,'receipt-sparse-details');
  }
  for(const [field,value] of [['declared',false],['declared',0],['declared','false'],['required',1],['status','FAIL']]){
   const raw=structuredClone(clean.report);
   for(const rows of [raw.consistency.execution,raw.engineering_audit.checks]){
    rows.find(x=>x.check===i1).nodes.Tw[field]=value;
   }
   const paths=executionIssues(raw).filter(x=>x.check===i1&&x.path.endsWith('/nodes/Tw/'+field)).map(x=>x.path);
   check(paths.some(x=>x.startsWith('/consistency/execution/'))&&paths.some(x=>x.startsWith('/engineering_audit/checks/')),
    'receipt-node-'+field);
  }
  for(const [k,change] of Object.entries({
   empty:r=>r.checks_run=[],duplicate:r=>r.checks_run.push(i1),missing:r=>r.checks_run.pop(),
   extra:r=>r.checks_run.push('C3b_efficiency_closure'),invalid:r=>r.checks_run=true
  })){
   const raw=structuredClone(clean.report);
   change(raw.consistency);await open(raw);
   check(stopped('/consistency/checks_run'),'receipt-'+k);
  }
  for(const keep of [true,false]){
   const raw=structuredClone(clean.report),r=raw.consistency;
   if(keep)r.checks_run.reverse();
   else {delete r.checks_run;delete r.ran;delete r.execution}
   await open(raw);
   check(!alert()&&verdict()?.innerText.includes('通过')&&tone!==getComputedStyle(verdict()).getPropertyValue('--tone'),
    'receipt-compatible');
  }
  for(const q of [held.locate,held.explain[i1]]){
   await open(q);
   check(stopped('/consistency/ran')&&query?.mode===q.mode,'receipt-single-'+q.mode);
  }
  for(const q of [clean.locate,clean.explain[i1]]){
   const older=structuredClone(q);
   older.coverage.executed=[];
   await open(older);
   check(stopped('/coverage/executed')&&query?.mode===q.mode,'receipt-standalone-'+q.mode);
   await open(q);
   check(!alert()&&verdict()?.textContent.includes('通过'),'receipt-standalone-clean');
  }
  const countClash=structuredClone(clean.locate);
  countClash.coverage.required_total=9;
  await open(countClash);
  check(stopped('/coverage/required_total'),'receipt-query-count');
  const badFlag=structuredClone(clean.explain[i1]);
  badFlag.check.executed='false';
  await open(badFlag);
  check(stopped('/check/executed'),'receipt-query-flag');
  for(const [field,value] of [['declared',false],['required',1],['status','FAIL']]){
   const copy=structuredClone(clean.explain[i1]);
   delete copy.coverage.required_nodes;
   copy.check.nodes.Tw[field]=value;
   await open(copy);
   check(stopped('/check/nodes/Tw/'+field),'receipt-query-node-'+field);
  }
  {
   const copy=structuredClone(clean.explain[i1]);
   delete copy.check.nodes.Tw.required;
   await open(copy);
   check(!alert()&&verdict()?.textContent.includes('通过'),'receipt-node-absent');
   copy.check.nodes.Tw.status='SKIPPED';
   await open(copy);
   check(stopped('/coverage/required_nodes_executed'),'receipt-query-inventory');
   delete copy.check.nodes.Tw.status;
   copy.check.nodes.Tw.declared=false;
   await open(copy);
   check(stopped('/check/nodes/Tw/declared'),'receipt-query-completed-undeclared');
  }
  await open(partialCase);
  check(!alert()&&query?.coverage.executed.includes(i1)&&query.unreviewed_checks.includes(i1),'receipt-partial');
  const falseFull=structuredClone(partialCase);
  falseFull.coverage.required_fully_executed.push(i1);
  await open(falseFull);
  check(stopped('/unreviewed_checks','BLOCK'),'receipt-false-full');
  const legacy=structuredClone(held.report);
  delete legacy.engineering_audit;
  legacy.audit.overall_status='AUDIT_PASS';
  await open(legacy);
  check(alert()&&find('#pane .metrics').textContent.includes('AUDIT_PASS')&&
   !find('#pane .metrics').textContent.includes('通过'),'receipt-legacy');
  await open(optional);
  check(!alert()&&find('#pane .metrics').textContent.includes('I3、I4 启动'),'receipt-legacy-optional');
  const missing=structuredClone(optional);
  for(const key of ['ran','checks_run','execution'])delete missing.consistency[key];
  await open(missing);
  check(!alert()&&find('#pane .metrics').textContent.includes('其他执行情况未记录'),'receipt-legacy-missing');
  const mismatch=structuredClone(clean.report);
  mismatch.engineering_audit.coverage.required_executed=0;
  await open(mismatch);
  check(find('#importNotice').textContent.includes('执行凭据冲突')&&
   find('#importNotice').textContent.includes('暂缓送审'),'receipt-strict-pass');
  await open(source);
  check(bundle?.length===2&&!alert()&&find('[data-action="filter"][data-v="PASS"]').textContent.includes('待核 1'),
   'receipt-batch');
  change(find('#choose'),'1');
  for(const tab of ['locate','explain','audit']){
   click('[data-action=section][data-v="'+tab+'"]');
   check(stopped('/consistency/ran')&&section===tab&&!find('#pane [data-archive-warning]'),'receipt-view-'+tab);
  }
  const prior=bundle;
  for(const kind of ['missing','path','check']){
   const bad=structuredClone(source),q=bad.cases[1].explain[i1];
   if(kind==='missing')delete q[key];
   else q[key][0][kind]='SYN-INJECT';
   await open(bad);
   check(bundle===prior&&stopped('/consistency/ran')&&!find('#importNotice').textContent.includes('SYN-INJECT'),'receipt-bind');
  }
  const both=structuredClone(block);
  both.consistency.ran=false;
  await open(both);
  check(stopped('/consistency/ran','BLOCK')&&find('#pane #checks'),'receipt-block');
  for(const [idx,doc] of reviews.entries()){
   await open(doc);
   const side=idx?'before':'after';
   check(find('#pane [data-review-execution="'+side+'"]')&&!!alert()===!idx,'receipt-review-'+side);
  }
  const slim=structuredClone(reviews[1]);
  delete slim.comparison;slim.rows[0].checks_run=[];
  await open(slim);
  check(stopped('/checks_run'),'receipt-review-compact');
  delete slim.rows[0].checks_run;
  await open(slim);
  check(!alert()&&verdict()?.dataset.state==='PASS','receipt-review-legacy');
 }
 // 同一案例名、输入哈希和原状态，归档冲突必须只出现在第二条。
 {
  const archived=__DISPUTED__,[a,b]=archived.cases;
  const held=()=>find('#pane [data-archive-warning][role=alert]')?.dataset.archiveWarning==='invalid_thermal_equilibrium';
  const state=()=>find('#pane .verdict');
  const title=()=>state()?.innerText.includes('原记录 PASS')&&!state().innerText.includes('通过');
  check(a.case_hash===b.case_hash&&a.case_id===b.case_id&&a.locate.status==='PASS','archive-identity');
  {
  // 从原始字节导入。相同字符串出现在不同对象时合法，同一对象内的别名要按解码后比较。
  const openText=async body=>{
   const el=find('#file'),dt=new DataTransfer();
   dt.items.add(new File([body],'audit-synthetic.json'));
   el.files=dt.files;await el.onchange();
  };
  const saved=JSON.stringify(a.locate);
  const changed=(s,patch)=>'{'+patch+','+s.slice(1);
  const unique=changed(saved, String.raw`"SYN1":{"a":1,"A":2,"aa":3,"a\\":4,"x":[{"a":8},{"a":10}],"s":"\"a\":5, { \"a\":6 }"},"SYN2":{"a":"\u00e9","e\u0301":1,"é":2}`);
  await openText('\ufeff'+unique);
  check(query?.mode==='locate'&&query.status==='PASS'&&query.SYN1.x[1].a===10&&query.SYN1['a\\']===4,'literal-keys');
  const keptQuery=query,previousState=find('#pane .verdict'),prior=previousState.innerText;
  const dupe='{"k":1,"\\u006b":2}';
  const noLeak='SYN-HIDDEN-KEY';
  const badKeys=[
   changed(saved,'"status":"BLOCK"'),changed(saved,'"\\u0073tatus":"PASS"'),
   changed(saved,'"note":[{"a":0},'+dupe+']'),
   changed(saved,'"emoji":{"\\ud83d\\ude00":1,"😀":2}'),
   changed(saved,'"object":{"__proto__":9,"__proto__":9}'),
   changed(saved,'"object":{"'+noLeak+'":"A","'+noLeak+'":"B"}'),
   changed(saved,'"object":{"":1,"" \r\n:\t2}'),
   changed(JSON.stringify(b.explain.I1_thermal_kcl),'"status":"PASS"'),
   changed(JSON.stringify(archived),'"cases":[]'),
   changed(JSON.stringify(block),'"engineering_audit":{}'),
   changed(JSON.stringify({reports:[block,pass]}),'"reports":[]'),
   changed(saved,'"csv_numeric_plan":null,"row":'+dupe),
   '{"generated_by":"review.py","schema":"1.0","rows":[],"rows":[]}'
  ];
  for(const [ix,body] of badKeys.entries()){
   await openText(body);
   const hint=find('#importNotice').textContent;
   check(query===keptQuery&&find('#pane .verdict')===previousState&&previousState.innerText===prior&&hint.includes('重复键')&&
    !hint.includes(noLeak)&&!find('#file').value,'ambiguous-report-'+ix);
  }
  const broken=new TextEncoder().encode(changed(saved,'"x":"!"'));
  broken[broken.indexOf(33)]=255;
  await openText(broken);
  check(query===keptQuery&&find('#importNotice').textContent.includes('UTF-8'),'strict-report-encoding');
  for(const [ix,token] of ['1e309','-1.8E+308','9'.repeat(320),'1E309'].entries()){
   const prefix=ix===3?'"csv_numeric_plan":[],' : '';
   await openText(changed(saved,prefix+'"private_tag":{"'+noLeak+'":[0,{"n":'+token+'}]}'));
   const hint=find('#importNotice').textContent;
   check(query===keptQuery&&previousState===find('#pane .verdict')&&previousState.innerText===prior&&hint.includes('非有限数值')&&
    !hint.includes(noLeak)&&!find('#file').value,'invalid-report-number-'+ix);
  }
  await openText(changed(saved,'"csv_numeric_plan":null,"samples":[1.7976931348623157e308,-5e-324,0e9999,"1e309"]'));
  check(query?.samples?.[0]===Number.MAX_VALUE&&query.samples[1]===-Number.MIN_VALUE&&query.samples[2]===0&&
   query.samples[3]==='1e309'&&query.status==='PASS','valid-report-numbers');
  }
  for(const q of [b.locate,b.explain.I1_thermal_kcl]){
   await open(q);
   check(held()&&title()&&query?.mode===q.mode,'archive-single-'+q.mode);
  }
  await open(archived);
  check(bundle?.length===2&&!held()&&state()?.dataset.state==='PASS','archive-clean');
  const color=getComputedStyle(state()).getPropertyValue('--tone');
  change(find('#choose'),'1');
  check(held()&&title()&&color!==getComputedStyle(state()).getPropertyValue('--tone')&&
   find('[data-action="filter"][data-v="PASS"]').textContent.includes('待核 1'),'archive-dispute');
  check(!find('#pane [data-thermal-scope]')&&find('#pane .thermalstrip')&&
   find('#pane [data-disputed-report] pre').textContent.includes('"rotor_point_C": 999'),'archive-origin');
  for(const tab of ['locate','explain','audit']){
   click('[data-action=section][data-v="'+tab+'"]');
   check(held()&&title()&&section===tab,'archive-'+tab);
  }
  change(find('#choose'),'0');
  check(!held()&&find('#pane [data-thermal-scope]'),'archive-reset');
  const kept=bundle,bad=structuredClone(archived);
  delete bad.cases[1].explain.I1_thermal_kcl.archive_warning;
  for(const location of ['audit','verdict_point','verdict_box']){
   const refused=structuredClone(archived),r=refused.cases[1].report;
   r[location]={...r[location],reasons:['equilibrium_evidence_invalid']};
   await open(refused);
   check(bundle===kept&&!held()&&find('#importNotice').textContent.includes('读取失败'),'archive-rejection-'+location);
  }
  for(const wrong of [bad,{...b.locate,archive_warning:null},{...b.report,archive_warning:b.locate.archive_warning}]){
   await open(wrong);
   check(bundle===kept&&!held()&&find('#importNotice').textContent.includes('读取失败'),'archive-refuse');
  }
 }
 // 预审只有精简行。本轮没有记录警告时，不据此推断基准轮的问题已解除。
 {
  const [now,prior]=__THERMAL_REVIEWS__;
  const hold=()=>find('#pane [data-archive-warning]')?.dataset.archiveWarning==='invalid_thermal_equilibrium';
  const pair=()=>find('#pane [data-review-archive]');
  await open(now);
  check(hold()&&pair()?.dataset.reviewArchive==='after'&&!find('#pane [data-thermal-scope]')&&
   !find('#pane [data-disputed-report]')&&find('#pane .thermalstrip'),'review-archive-current');
  await open(prior);
  check(!hold()&&pair()?.dataset.reviewArchive==='before'&&pair().textContent.includes('未记录')&&
   find('#pane [data-thermal-scope]'),'review-archive-baseline');
  for(const change of [
   d=>{d.comparison.unidentified_failures.reference=1;d.comparison.partial=true},
   d=>d.report_id=d.comparison.reference_report_id='R-'+'c'.repeat(32),
   d=>{delete d.versions;delete d.comparison.current_version},
   d=>d.comparison.changes.push({case_id:d.rows[0].case_id,after:'AUDIT_BLOCKED'}),
  ]){
   const stale=structuredClone(prior);
   change(stale);
   await open(stale);
   check(!hold()&&pair()?.dataset.reviewArchive==='unbound'&&pair().textContent.includes('暂缓送审')&&
    find('#pane .thermalstrip'),'review-archive-unbound');
  }
  const wrong=structuredClone(now);
  wrong.comparison.archive_warnings[0].case_id='SYN-UNRELATED';
  await open(wrong);
  check(hold()&&pair()?.dataset.reviewArchive==='unbound','review-archive-not-linked');
  const invalid=structuredClone(prior);
  invalid.rows[0].archive_warning=null;
  await open(invalid);
  check(find('#importNotice').textContent.includes('读取失败')&&hold(),'review-archive-invalid');
 }
 // 混入 B 路报告仍须逐案展示。分级与工程结论分开，两个来源重复保存的异常只列一次。
 {
  const thermal=structuredClone(block),normal=structuredClone(pass);
  thermal.audit.overall_status=thermal.engineering_audit.legacy_status='POINT_PASS';
  thermal.consistency.issues=thermal.validation.issues;
  thermal.validation={issues:[],blocked:false,block_count:0,review_count:0};
  normal.audit.overall_status=normal.engineering_audit.legacy_status='BOX_PASS';
  normal.input_sequence=2;
  await open({reports:[thermal,normal]});
  check(!find('#displayGaps')&&D.cases.length===2&&find('.verdict')?.dataset.state==='BLOCK'&&
   find('#pane').textContent.includes('旧版 POINT_PASS')&&D.cases[0].issues.filter(x=>x.code==='I1_kcl_violation').length===1,'thermal-dual');
  change(find('#choose'),'1');
  check(find('.verdict')?.dataset.state==='PASS'&&find('#pane').textContent.includes('BOX_PASS'),'thermal-box');
  const temp=__TEMPERATURE_SOURCES__;
  await open(temp.rotor);
  check([...document.querySelectorAll('#pane .finding')].some(t=>t.textContent.includes('转子')&&
    t.querySelector('.readings')?.textContent.includes('45')&&t.querySelector('.readings')?.textContent.includes('44')),
    'rotor-only-brief');
  for(const [i,sample] of temp.cool.entries()){
   await open(sample);
   const area=find('.coolingNote');
   check(area?.querySelector('[data-raw="params.Ts"]')&&!area.querySelector('[data-raw="params.Rsa"]')&&
    area.textContent.includes('反推 Rsa'),'cooling-ts-source-'+i);
   change(find('#rawFilter'),'no-result');
   area.querySelector('[data-raw="params.Ts"]').click();
   check(document.activeElement?.dataset.path==='params.Ts'&&!find('#rawFilter').value,'cooling-ts-link-'+i);
  }
  const tempAlerts=r=>r.findings??[...r.consistency.issues,...r.validation.issues];
  for(const [i,sample]of temp.cool.entries()){
   const old=structuredClone(sample);
   for(const f of tempAlerts(old))if(f.code===coolingMismatch)f.params=['Rsa'];
   await open(old);
   let panel=i===1?[...document.querySelectorAll('.query article')].find(x=>x.querySelector('h2')?.textContent===coolingMismatch):find('.query');
   if(!i){
    const idx=reportIssues(old).findIndex(f=>f.code===coolingMismatch);
    if(!find('#evidence-'+idx)?.textContent)click('[data-action="issue"][data-v="'+idx+'"]');
    panel=find('#evidence-'+idx);
   }
   check(panel?.querySelector('[data-raw="params.Ts"]')&&!panel.querySelector('[data-raw="params.Rsa"]'),'cooling-ts-body-'+i);
  }
  for(const i of [0,2]){
   const old=structuredClone(temp.info[i]),refCode='I2_boglietti_cooling_ref';
   check(tempAlerts(old).some(f=>f.code===refCode),'cooling-info-present-'+i);
   for(const f of tempAlerts(old))if(f.code===refCode)f.params=['Rsa'];
   await open(old);
   let panel=find('.query');
   if(!i){
    const idx=reportIssues(old).findIndex(f=>f.code===refCode);
    if(!find('#evidence-'+idx)?.textContent)click('[data-action="issue"][data-v="'+idx+'"]');
    panel=find('#evidence-'+idx);
   }
   check(panel?.querySelector('[data-raw="params.Ts"]')&&!panel.querySelector('[data-raw="params.Rsa"]'),'cooling-info-body-'+i);
  }
  const oldTs=structuredClone(temp.cool[1]);oldTs.inputs.params.Ts.value=32;
  await open(oldTs);
  check(!find('.coolingNote [data-raw="params.Ts"]')&&!find('.coolingNote [data-raw="params.Rsa"]'),'cooling-ts-stale');
  check(!find('.query [data-raw="params.Ts"]')&&find('.query').textContent.includes('字段位置待核'),'cooling-ts-stale-body');
  for(const [i,sample] of temp.residual.entries()){
   await open(sample);
   const series=find('[data-reference-points]');
   check(series&&series.querySelectorAll('[data-raw]').length===6&&
    ['30.002','40.00000000000001','44.001','计算值','基准值'].every(v=>series.textContent.includes(v)),
    'thermal-series-'+i);
   series.closest('details').open=true;
   change(find('#rawFilter'),'not-a-field');
   series.querySelector('[data-raw="operating_points[1].Tw_exp"]').click();
   check(document.activeElement?.dataset.path==='operating_points[1].Tw_exp'&&!find('#rawFilter').value,'thermal-series-link-'+i);
  }
  for(const [i,edit] of [
   c=>c.inputs.operating_points[1].Tw_exp=40,
   c=>c.findings.find(f=>f.code==='I3_missed_violation_detected').detail.source_paths[0]='operating_points[1].Ta',
   c=>c.findings.find(f=>f.code==='I3_systematic_underestimation').detail.worst_point.index=1
  ].entries()){
   const alt=structuredClone(temp.residual[1]);edit(alt);
   await open(alt);
   check(!find('[data-reference-points]')&&!find('[data-raw^="operating_points["]'),'thermal-series-unbound-'+i);
  }
  for(const [i,sample]of temp.residual.entries()){
   for(const mode of ['missed','worst']){
    const alt=structuredClone(sample);
    for(const f of tempAlerts(alt)){
     if(f.code!==(mode==='missed'?'I3_missed_violation_detected':'I3_systematic_underestimation'))continue;
     const d=f.detail,point=d.rows[0];
     if(mode==='missed'){d.missed_violations=[point];d.missed_violation_count=1}
     else d.worst_point=point;
     d.source_paths=point.source_paths;
    }
    await open(alt);
    check(!find('[data-reference-points]')&&!find('[data-raw^="operating_points["]')&&
     find('#pane').textContent.includes('与工况原值的对应关系待核'),'thermal-series-owner-'+mode+'-'+i);
   }
  }
  // 电流取值与来源提示必须和判据记录一致，不能升级为配对或来源核验。
  {
   const set=__ELECTRICAL__;
   const show=async payload=>{
    await open(payload);
    check(!find('#importNotice').textContent.includes('读取失败'),'input');
   };
   const at=sel=>find('#pane '+sel);
   for(const name of ['dual','zero','unused_bad']){
    await show(set[name]);
    const used=at('[data-copper-source]'),other=at('[data-current-unused]');
    check(used?.dataset.copperSource==='params.I_rms'&&used.textContent.includes('实测')&&
     used.textContent.includes(name==='zero'?'0 A':'0.21 A'),'C2a');
    check(other?.textContent.includes('I_peak')&&other.textContent.includes('未采用')&&
     other.textContent.includes('配对未核')&&other.textContent.includes(name==='unused_bad'?'0.31 mA':'0.31 A'),'C2a');
    check(!used.textContent.includes('峰值')&&!used.textContent.includes('√2'),'C2a');
   }
   for(const name of ['rejected','tagged']){
    await show(set[name]);
    check(!at('[data-copper-source]')&&!at('[data-current-unused]')&&
     at('[data-current-held]')?.textContent.includes('未采用'),'C2a');
   }
   for(const name of ['dual','explain','locate','review','wrong','closed']){
    await show(set[name]);
    const d=at('[data-efficiency-basis]');
    check(d&&['P_out','P_loss','300 W','30 W','申报','%'].every(k=>d.textContent.includes(k))&&
     d.textContent.includes('分母')&&!d.textContent.includes('330 W'),'denominator');
    check(d.textContent.includes('误用')===!['wrong','closed'].includes(name),'candidate');
    if(name==='dual'){
     for(const group of d.closest('#pane').querySelectorAll('details'))group.open=true;
     d.querySelector('[data-raw="params.P_loss"]').click();
     check(document.activeElement?.dataset.path==='params.P_loss','link');
    }
   }
   for(const name of ['loss_missing','loss_unit']){
    await show(set[name]);
    check(!at('[data-efficiency-basis]')&&at('[data-efficiency-held]')?.textContent.includes('未执行'),'loss');
   }
   for(const [name,code,proper,wrong,marker] of [
    ['review','C3_efficiency_denom_bug','review_codes','block_codes','[data-efficiency-basis]'],
    ['blocked','C3_efficiency_mismatch','block_codes','review_codes','[data-efficiency-basis]'],
    ['blocked','C2_copper_loss_mismatch','block_codes','review_codes','[data-copper-source]']]){
    await show(set[name]);
    check(at(marker),'valid-grade');
    const copy=structuredClone(set[name]),row=copy.rows[0];
    check(row[proper].includes(code),'grade-input');
    row[proper]=row[proper].filter(k=>k!==code);
    row[wrong].push(code);
    await open(copy);
    check(find('#importNotice').textContent.includes('读取失败')||!at(marker),'grade-disagreement');
   }
   const corrupted=structuredClone(set.locate);
   const hit=corrupted.findings.find(x=>x.code==='C3_efficiency_denom_bug');
   hit.code='C3_efficiency_mismatch';hit.severity='BLOCK';
   await open(corrupted);
   check(find('#importNotice').textContent.includes('读取失败')||!at('[data-efficiency-basis]'),'efficiency-code');
   const old=structuredClone(set.locate);
   old.findings.find(f=>f.code==='C3_efficiency_denom_bug').params=['eta','P_out'];
   await show(old);
   check(!at('[data-efficiency-basis]')&&at('[data-efficiency-held]'),'legacy');
   const mixed=structuredClone(set.dual);
   mixed.params.I_rms.value=7;
   mixed.params.P_loss.value=700;
   await open(mixed);
   check(find('#importNotice').textContent.includes('读取失败')||
    !at('[data-copper-source]')&&!at('[data-efficiency-basis]'),'mirrors');
   // 输入副本相同也不代表本判据用过这些数；同时检查执行清单和功率摘要。
   for(const field of ['P_out','P_loss']){
    for(const name of ['dual','review']){
     const copy=structuredClone(set[name]),base=name==='review'?copy.rows[0]:copy;
     base.engineering_audit.original_input.params[field].value=700;
     if(base.params)base.params[field].value=700;
     await open(copy);
     check(find('#importNotice').textContent.includes('读取失败')||
       !at('[data-efficiency-basis]')&&at('[data-efficiency-held]'),'summary');
    }
   }
   await show(set.precise);
   check(at('[data-efficiency-basis]')?.textContent.includes('30.0625 W')&&
     at('[data-efficiency-basis]').textContent.includes('300.12345 W'),'precision');
   for(const [query,id,selector] of [[set.locate,'C3b_efficiency_closure','[data-efficiency-basis]'],
      [set.currentLocate,'C2a_copper_loss_ohm','[data-copper-source]']]){
    const copy=structuredClone(query);
    copy.coverage.executed=copy.coverage.executed.filter(x=>x!==id);
    copy.coverage.unreviewed.push(id);copy.unreviewed_checks.push(id);
    await open(copy);
    check(find('#importNotice').textContent.includes('读取失败')||!at(selector),'coverage');
   }
   // 执行与不适用、必审未执行清单或适用性冲突时，只撤下对应取值旁注。
   for(const [id,bad,good] of [['C2a_copper_loss_ohm','[data-copper-source]','[data-efficiency-basis]'],
      ['C3b_efficiency_closure','[data-efficiency-basis]','[data-copper-source]']]){
    for(const field of ['applicable','required_unreviewed','not_applicable','required_fully_executed']){
     const copy=structuredClone(set.dual),e=copy.engineering_audit;
     if(field==='applicable')e.checks.find(x=>x.check===id).applicable=false;
     else e.coverage[field].push(id);
     const issues=executionIssues(copy);
     check(issues.length&&issues.every(x=>x.check===id),'receipt-local-only');
     await open(copy);
     check(find('#importNotice').textContent.includes('读取失败')||!at(bad)&&at(good),'coverage-clash');
     if(field.startsWith('required_')){
      for(const source of id.startsWith('C2a')?[set.explain,set.locate]:[set.currentExplain]){
       const q=structuredClone(source);
       q.coverage[field].push(id);
       q.execution_archive_conflicts=issues;
       const warnings=queryReceipts(q);
       check(warnings.length&&warnings.every(x=>x.check===id),'receipt-query-local-only');
       await open(q);
       check(!find('#importNotice').textContent.includes('读取失败')&&at(good)&&
        at('[data-execution-warning]')?.textContent.includes(id),'receipt-query-evidence');
       q.coverage.required_executed=0;
       check(queryReceipts(q).some(x=>x.check===null&&x.path==='/coverage/required_executed'),
        'receipt-query-real-count');
      }
     }
    }
   }
   const projection=structuredClone(set.zero);
   for(const row of [...projection.consistency.execution,...projection.engineering_audit.checks]){
    if(row.check==='C2a_copper_loss_ohm')row.evidence.current_input.effective_value_A=0;
   }
   projection.consistency.electromagnetic.C2a_copper_loss_ohm.current_input.effective_value_A=0;
   projection.consistency.issues.find(i=>i.code==='C2_copper_loss_mismatch').detail.current_input.effective_value_A=0;
   await open(projection);
   check(find('#importNotice').textContent.includes('读取失败')||
     !at('[data-copper-source]')&&at('[data-efficiency-basis]'),'projection');
   const disputed=structuredClone(set.dual);
   disputed.params.I_peak.value=77;
   await show(disputed);
   check(at('[data-copper-source]')&&at('[data-current-unused]')?.textContent.includes('待核')&&
    !at('[data-current-unused]').textContent.includes('0.31'),'other');
   const legacyCopy=structuredClone(set.dual);
   legacyCopy.consistency.ran=false;
   await open(legacyCopy);
   check(find('#importNotice').textContent.includes('读取失败')||
    (!at('[data-copper-source]')&&!at('[data-efficiency-basis]')),'conflict');
   const method=(path,before,after)=>({path,before,after,before_present:true,after_present:after!==null});
   const path='/input/fields/params/I_rms/palette';
   const change=method(path+'/method','measured','analytic');
   const cancel=method(path,{method:'measured'},null);
   const resolved={code:'anomaly_resolved',path:'/checks/C2a_copper_loss_ohm'};
   const note=(changes,events=[resolved])=>{
    const el=document.createElement('div');
    el.innerHTML=alCurrentTrace({changes,coverage_events:events,engineering_comparability:'comparable'});
    return el;
   };
   const mirror={...change,path:'/report/params/I_rms/palette/method'};
   const seen=note([change,mirror]);
   check(seen.textContent.includes('实测')&&seen.textContent.includes('解析计算')&&
    seen.textContent.includes('连续性未核')&&seen.querySelectorAll('[data-method-change]').length===1,'change');
   check(note([cancel]).textContent.includes('未申报')&&note([]).textContent.includes('连续性未核'),'withdraw');
   check(!note([],[{...resolved,code:'coverage_lost'}]).textContent&&!note([change],[]).textContent.includes('消除'),'coverage');
   check(!note([{...change,after:'<img src=x>'}]).querySelector('img')&&
    !note([change,{...mirror,after:'fem'}]).textContent.includes('解析计算')&&
    !note([change,{...mirror,after:'measured'}]).textContent.includes('解析计算'),'conflict');
  }
  const copper=__LOSS_REPORTS__;
  for(const name of ['peak','locate','review','current','points']){
   await open(copper[name]);
   check(!find('#importNotice').textContent.includes('读取失败')&&find('.verdict')?.dataset.state==='BLOCK','loss-import-'+name);
   if(name!=='points'){
    const detail=find('#pane [data-copper-source]');
    check(detail?.dataset.copperSource==='params.I_peak'&&detail.textContent.includes('正弦波')&&
     detail.textContent.includes('1 A')&&!detail.textContent.includes('复算铜耗'),'loss-peak-'+name);
    for(const el of [...document.querySelectorAll('#pane details')])el.open=true;
    detail.querySelector('[data-raw]').click();
    check(document.activeElement?.dataset.path==='params.I_peak','loss-current-link-'+name);
   }
   if(name!=='current'){
    const group=find('#pane [data-point-loss]');
    check(group&&['取 Ptot','5 W','Ptot 缺失','20 W','4 W','Peddy 空值按 0 W'].every(s=>group.textContent.includes(s))&&
     !group.textContent.includes('[0].Pfe')&&!group.querySelector('[data-raw$=".Peddy"]'),'loss-origin-'+name);
    group.closest('details').open=true;
    change(find('#rawFilter'),'params.Pcu');
    group.querySelector('[data-raw="operating_points[1].Pfe"]').click();
    check(document.activeElement?.dataset.path==='operating_points[1].Pfe'&&!find('#rawFilter').value,'loss-point-link-'+name);
   }
  }
  for(const name of ['peak','locate','review']){
   const test=structuredClone(copper[name]);
   const records=name==='locate'?test.findings.map(f=>f.detail):
    (name==='review'?test.rows[0]:test).engineering_audit.checks.map(x=>x.evidence);
   for(const r of records){
    if(r?.current_input)r.comparison.reference=999;
    if(r?.points?.[0]?.loss_basis)r.points[0].loss_basis.Rsa.denominator_exact_W='123';
   }
   await open(test);
   const source=find('#pane [data-point-loss]'),amps=find('#pane [data-copper-source]');
   check(!find('#importNotice').textContent.includes('读取失败')&&source&&amps&&
    !source.textContent.includes('123')&&!amps.textContent.includes('999'),'loss-raw-'+name);
  }
  for(const name of ['locate','current','peak']){
   const copy=structuredClone(copper[name]);
   if(name==='peak'){
    const row=copy.engineering_audit.checks.find(x=>x.check==='C2a_copper_loss_ohm');
    row.status='SKIPPED';row.executed=false;row.evidence=null;
   }else copy.findings.find(x=>x.code==='C2_copper_loss_mismatch').params=['Pcu','I_rms','R_phase'];
   await open(copy);
   check(find('#importNotice').textContent.includes('读取失败')||
    (!find('#pane [data-copper-source]')&&!find('#pane [data-raw="params.I_peak"]')),'loss-status-'+name);
  }
  await open(copper.both);
  check(find('[data-copper-source]')?.dataset.copperSource==='params.I_rms'&&
   !find('#pane [data-point-loss]')&&!find('[data-copper-source]').textContent.includes('正弦波'),'loss-choose-rms');
  for(const bad of [false,true]){
   const r=structuredClone(copper.peak);
   for(const x of r.engineering_audit.checks){
    if(x.check==='C2a_copper_loss_ohm'){
     if(bad)x.evidence.current_input.path='params.Pfe';
     else delete x.evidence.current_input;
    }
    if(x.check==='I3_multipoint_consistency')for(const p of x.evidence.points){
     if(bad)p.loss_basis.Rsa.inputs[0].path='operating_points[0].Pfe';
     else delete p.loss_basis;
    }
   }
   await open(r);
   check(!find('#importNotice').textContent.includes('读取失败')&&!find('#pane [data-copper-source]')&&
    !find('#pane [data-point-loss]')&&!find('#original tr[data-path^="operating_points"]'),'loss-no-source-'+bad);
  }
  const sample=__LIMIT_REPORTS__,limits=sample.reports;
  for(const [i,path] of ['params.Tw','reported.Tw','_ai_reported.Tw'].entries()){
   await open(limits[i]);
   const badge=find('#pane [data-limit-basis="UNAVAILABLE"]'),buttons=badge?.querySelectorAll('[data-raw]');
   check(!find('#importNotice').textContent.includes('读取失败')&&
    find('.verdict')?.dataset.state===(i===2?'BLOCK':'INCOMPLETE')&&
    ['绕组裕量不可用','暂缓送审','申报 Tw · '+(i===1?'平均温度':'热点温度'),'绕组限值 · '+(i===1?'热点温度':'平均温度'),
     path+'.palette.temp_basis','limits.temperature_type'].every(s=>badge?.textContent.includes(s))&&
    buttons?.length===2&&find('.thermalstrip')?.textContent.includes('复算'),'winding-limit-'+i);
   check(find('[data-thermal-exact]')?.textContent.includes('定点复算')&&
    !find('[data-thermal-exact]')?.textContent.includes('定点判定'),'winding-disabled-equilibrium');
   for(const [j,field] of [path,'limits.temperature_type'].entries()){
    buttons[j].click();
    check(document.activeElement?.dataset.path===field,'winding-source-'+i+'-'+j);
   }
  }
  for(const alter of [
   (x,e)=>x.winding[0].path='reported.Tw.palette.temp_basis',x=>x.limit.temperature_type='hotspot',
   x=>x.winding[0].temperature_type='mean',x=>x.reason='unverified',x=>x.winding=[],
   (_,e)=>e.original_input.limits.temperature_type='hotspot',(_,e)=>e.status_reasons=[],
   (_,e)=>delete e.thermal_limit_comparison,(_,e)=>e.status='PASS',(_,e)=>e.status='BLOCK',
   (_,e)=>e.original_input.params.Tw.value=120,(_,e)=>delete e.original_input.params.Tw.value,
   (_,e)=>e.original_input.params.Tw.unit='kW',(_,e,r)=>r.temperature.winding_precision.point.margin_K=130
  ]){
   const copy=structuredClone(limits[0]),record=copy.engineering_audit;
   alter(record.thermal_limit_comparison,record,copy);await open(copy);
   check(find('#importNotice').textContent.includes('读取失败'),'winding-reject');
  }
  const lower=structuredClone(limits[2]);
  lower.engineering_audit.status='INCOMPLETE';await open(lower);
  check(find('#importNotice').textContent.includes('读取失败'),'winding-block-priority');
  await open(sample.review);
  check(!find('#importNotice').textContent.includes('读取失败')&&find('#pane [data-limit-basis]'),'winding-review');
  sample.review.rows[0].plugins=[];await open(sample.review);
  check(find('#importNotice').textContent.includes('读取失败'),'winding-review-off');
  await open(sample.bundle);
  check(!find('#importNotice').textContent.includes('读取失败')&&D.cases.length===3,'winding-bundle');
  for(const read of [entry=>entry.locate,entry=>entry.explain.I1_thermal_kcl]){
   const changed=structuredClone(sample.bundle);
   delete read(changed.cases[0]).status_reasons;
   await open(changed);
   check(find('#importNotice').textContent.includes('读取失败'),'winding-bundle-reason');
   for(const [i,entry] of sample.bundle.cases.entries()){
    const q=read(entry);await open(q);
    check(!find('#importNotice').textContent.includes('读取失败')&&find('#pane [data-limit-basis]')&&
     !find('#pane').textContent.includes('仍有未审项'),'winding-query');
    const flip=structuredClone(q);flip.status=i===2?'INCOMPLETE':'BLOCK';await open(flip);
    check(find('#importNotice').textContent.includes('读取失败'),'winding-query-state');
   }
   for(const alter of [x=>x.status_reasons.push(1),x=>x.inputs.params.Tw.palette.temp_basis='mean']){
    const copy=structuredClone(read(sample.bundle.cases[0]));alter(copy);await open(copy);
    check(find('#importNotice').textContent.includes('读取失败'),'winding-query-reject');
   }
  }
  await open(limits[3]);
  check(find('.verdict')?.dataset.state==='PASS'&&!find('#pane [data-limit-basis]'),'winding-clear');
  const [partial,fixed,rotor,...noCopper]=__INTERVAL_REPORTS__,e=partial.engineering_audit;
  await open(partial);
  const scope=find('[data-thermal-scope="INCOMPLETE"]');
  check(find('.verdict')?.dataset.state==='INCOMPLETE'&&scope&&
   ['未审全','Peddy','[0, 9] W','固定值 1 W','Rws','转子仅点值','35.5932'].every(v=>scope.textContent.includes(v)),'partial-interval');
  await open(rotor);
  const missingRotor=find('[data-thermal-scope="INCOMPLETE"]');
  check(missingRotor&&find('.verdict')?.dataset.state==='INCOMPLETE'&&
   ['已展开 Tw','区间未审 Tr','35.373','绕组区间','48.008'].every(s=>missingRotor.textContent.includes(s))&&
   !missingRotor.textContent.includes('绕组仅覆盖部分区间'),'rotor-uncovered');
  const crossing=noCopper.pop();
  await open(crossing);
  const exact=find('[data-thermal-exact="v1"]'),detail=exact?.closest('details');
  check(!find('#importNotice').textContent.includes('读取失败')&&detail&&
   crossing.verdict_box.status==='MODEL_REVIEW'&&
   ['定点判定区间上界','1290/7','184.2857142857','990/7'].every(x=>exact.textContent.includes(x))&&
   detail.textContent.includes('校正后迭代区间')&&detail.textContent.includes('184.285688093')&&
   !detail.textContent.includes('校正后比较值'),'equilibrium-near-limit');
  detail.querySelector('summary').click();
  check(detail.open&&exact.getClientRects().length,'equilibrium-evidence-visible');
  for(const alter of [
   (r,w)=>w.corrected_interval_exact_C.reverse(),(r,w)=>w.corrected_point_exact_C='20',
   (r,w)=>w.corrected_interval_exact_C[1]='1290/0',(r,w)=>w.corrected_interval_exact_C[0]='990/7\n',
   (r,w)=>w.corrected_interval_exact_C[1]='2580/14',(r,w)=>w.comparison_basis='custom',
   (r,w)=>delete w.corrected_point_exact_C,(r,w)=>delete r.engineering_audit.thermal_equilibrium,
   r=>r.engineering_audit.thermal_equilibrium.branches=['point'],
   r=>r.verdict_box.winding_precision.equilibrium.limit_exact_C='185',
   r=>delete r.temperature.winding_precision.interval.equilibrium,
   r=>{for(const p of [r.verdict_box.winding_precision,r.temperature.winding_precision.interval])
    p.equilibrium.margin_exact_K='0'},
   r=>{for(const p of [r.verdict_box.winding_precision,r.temperature.winding_precision.interval])
    p.equilibrium.uncorrected_exact_C[0]='0'},
   (r,w)=>{const a='0'.repeat(4200);w.corrected_interval_exact_C[1]=a}
  ]){
   const broken=structuredClone(crossing);
   alter(broken,broken.engineering_audit.thermal_interval_coverage.winding);await open(broken);
   check(find('#importNotice').textContent.includes('读取失败'),'equilibrium-reject');
  }
  check(noCopper.length===2,'zero-fixtures');
  for(const empty of noCopper){
   await open(empty);
   check(find('.verdict')?.dataset.state==='BLOCK'&&find('[data-thermal-scope="COVERED"]')?.textContent.includes('铜耗恒为零'),
    'no-copper-loss');
  }
  await open(fixed);
  check(find('.verdict')?.dataset.state==='PASS'&&find('[data-thermal-scope="COVERED"]')?.textContent.includes('两端等于标称值'),'fixed-axis');
  for(const [original,tamper] of [
   [rotor,c=>c.axes.Ta.uncovered_temperatures=[]],[rotor,c=>c.axes.Ta.covered_temperatures=['Tw','Tr']],
   [rotor,c=>c.axes.Ta.status='EXPANDED'],[rotor,c=>c.node_coverage_version=true],
   [partial,c=>c.uncovered_axes=[]],[partial,c=>c.axes.Rws.effective_interval=[1,2]],
   [fixed,c=>c.axes.Peddy.effective_interval=[0,9]],[fixed,c=>c.axes.Peddy.fixed_value=400],
   [fixed,c=>c.winding.compared_interval_C=[35.0625,52.19]],[fixed,c=>c.rotor.point_C=900],
   [fixed,c=>{for(const k of ['raw_interval_C','compared_interval_C','corrected_interval_C'])c.winding[k]=[1,2]}],
   [fixed,(_,r)=>r.plugins.active=[]],[fixed,c=>c.reason='thermal_interval_uncovered'],
   [fixed,c=>c.winding.box_reason='g_interval_crosses_instability'],
   [fixed,(_,r)=>r.engineering_audit.thermal_equilibrium.extra=true],
   [fixed,(_,r)=>delete r.engineering_audit.thermal_equilibrium],
   [fixed,(_,r)=>r.verdict_box.reasons=['equilibrium_evidence_invalid']],
   [fixed,(_,r)=>r.verdict_point.reasons=['equilibrium_evidence_invalid']],
   [fixed,(c,r)=>{
     delete r.verdict_box.winding_precision.equilibrium;
     delete r.temperature.winding_precision.interval.equilibrium;
     c.winding.corrected_interval_exact_C=null;
     r.engineering_audit.thermal_equilibrium.branches=['point'];
   }],
   [fixed,(c,r)=>{
     delete r.verdict_point.winding_precision.equilibrium;
     delete r.temperature.winding_precision.point.equilibrium;
     c.winding.corrected_point_exact_C=null;
     r.engineering_audit.thermal_equilibrium.branches=['interval'];
   }],
   [fixed,(c,r)=>{
     delete r.box_coupling.equilibrium_check;
     delete r.verdict_box.winding_precision.equilibrium;
     const p=r.temperature.winding_precision.interval;
     delete p.equilibrium;
     p.uncorrected_C=p.corrected_C=c.winding.raw_interval_C=c.winding.compared_interval_C=[35,47];
     c.winding.corrected_interval_exact_C=null;
     r.temperature.winding_corrected_interval_C=c.winding.corrected_interval_C=[35,47];
     r.engineering_audit.thermal_equilibrium.branches=['point'];
   }],
   [fixed,(c,r)=>{
     delete r.verdict_point.rotor_equilibrium;
     delete r.verdict_point.winding_precision.equilibrium;
     delete r.temperature.winding_precision.point.equilibrium;
     c.winding.corrected_point_exact_C=null;
     r.temperature.winding_corrected_C=c.winding.corrected_point_C=47;
     r.engineering_audit.thermal_equilibrium.branches=['interval'];
   }],
   [fixed,(_,r)=>r.audit.overall_status=r.engineering_audit.legacy_status='AUDIT_PASS']
  ]){
   const altered=structuredClone(original);tamper(altered.engineering_audit.thermal_interval_coverage,altered);
   await open(altered);check(find('#importNotice').textContent.includes('读取失败'),'mismatched-interval');
  }
  const damaged=structuredClone(partial);
  delete damaged.engineering_audit.thermal_interval_coverage;await open(damaged);
  check(find('#importNotice').textContent.includes('读取失败'),'equilibrium-missing-coverage');
  // 模拟精确回执出现前的旧报告。先保留当时实际的迭代区间，再模拟更早没有覆盖段的版本。
  delete e.thermal_equilibrium;
  const w=e.thermal_interval_coverage.winding;
  for(const key of ['comparison_basis','corrected_point_exact_C','corrected_interval_exact_C'])delete w[key];
  for(const rec of [partial.temperature.winding_precision.point,partial.temperature.winding_precision.interval,
    partial.verdict_point.winding_precision,partial.verdict_box.winding_precision])delete rec.equilibrium;
  delete partial.verdict_point.rotor_equilibrium;
  delete partial.box_coupling.equilibrium_check;
  await open(partial);
  check(!find('#importNotice').textContent.includes('读取失败')&&!find('[data-thermal-exact]')&&
    find('[data-thermal-scope]')?.textContent.includes('校正后比较值'),'legacy-iteration');
  delete e.thermal_interval_coverage;
  await open(partial);check(find('#pane').textContent.includes('热区间覆盖未记录'),'historical-interval');  const both=structuredClone(block);
  both.consistency.issues=structuredClone(both.validation.issues);
  await open(both);
  check(D.cases.length===1&&D.cases[0].issues.filter(x=>x.code==='I1_kcl_violation').length===1,'thermal-once');
  for(const update of [
   x=>{x.engineering_audit.legacy_status='MODEL_FAIL'},
   x=>{x.engineering_audit.checks=[]},
   x=>{x.engineering_audit.purpose=null},
   x=>{x.engineering_audit.evidence.unresolved={Tw:'pending'}},
   x=>{x.engineering_audit.coverage.executed=[]},
   x=>{x.engineering_audit.coverage.unreviewed.push('I1_thermal_kcl')},
   x=>{x.engineering_audit.coverage.not_applicable.push('I2_implied_resistance')},
   x=>{x.engineering_audit.required_configuration='other'},
   ...['execution','evidence','input_status','legacy_status'].map(k=>x=>{x.engineering_audit[k]=null}),
   x=>{x.engineering_audit.coverage.required_fully_executed=['X','Y']},
   x=>{x.consistency.issues=thermal.consistency.issues}
  ]){
   const copy=structuredClone(normal);update(copy);await open(copy);
   check(find('#importNotice').textContent.includes('读取失败')&&find('.verdict')?.dataset.state==='BLOCK','thermal-contradiction');
  }
  delete normal.engineering_audit;
  await open(normal);
  check(!find('section.verdict')&&find('#pane').textContent.includes('工程三态未记录')&&find('#pane').textContent.includes('BOX_PASS'),'thermal-history');
 }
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
  check(!find('#checks .csvGuide')&&find('#csvSource')?.textContent.includes('第 7 行')&&
    find('#pane').textContent.includes('先核实归属'),'csv-basis-id');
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
  // 参数区和申报区都出现相同温度时，只认补件清单明确绑定的参数位置。
  for(const section of ['reported','_ai_reported']){
   const twin=structuredClone(pair),r=twin.rows[0],v=twin.comparison.changes[0],e=r.engineering_audit;
   r.source=e.source='SYN-twins.jsonl:1';r.plugins=[];
   e.original_input.params.Tw={value:50,unit:'C',verified:false,conservatism:'optimistic'};
   e.original_input[section]={Tw:{value:50,unit:'C'}};
   r.finding_fields[reason]=[['Tw']];r.finding_parameter_paths={[reason]:['params.Tw']};
   v.finding_field_changes[0].after=[['Tw']];
   v.finding_parameter_path_changes=[{severity:'BLOCK',code:'V2_optimistic',before:['params.Pcu'],after:['params.Tw']}];
   await open(twin);
   check(find('#parameterSources')?.textContent.includes('基准轮 params.Pcu')&&find('#parameterSources [data-raw="params.Tw"]')&&
    !find('#parameterSources [data-raw="'+section+'.Tw"]')&&!find('#parameterSources [data-raw="params.Pcu"]'),'parameter-target');
   change(find('#rawFilter'),section+'.Tw');click('#parameterSources [data-raw]');
   check(document.activeElement?.dataset.path==='params.Tw'&&!find('#rawFilter').value,'parameter-focus');
   for(const edit of [t=>t.finding_parameter_paths[reason]=[section+'.Tw'],t=>t.finding_parameter_paths[reason].push('params.Tw'),
    t=>t.plugins=['scaling'],t=>t.engineering_audit.original_input.params.Tw.verified=true,
    t=>{t.block_codes.push('V1_unit');t.finding_unit_sources={count:1,positions:[section+'.Tw']};
        t.engineering_audit.original_input[section].Tw.unit='K/W'},
    t=>{t.block_codes.push('V1_unit');t.finding_unit_sources={count:0,positions:[]};t.finding_fields['BLOCK:V1_unit']=[['Tw']];
        t.engineering_audit.original_input[section].Tw.unit='K/W';t.engineering_audit.checks[0].rejected_fields={Tw:['invalid_unit']}},
    t=>{t.block_codes.push('V3_palette_mix');t.engineering_audit.original_input[section].Tw.value=51;
        t.engineering_audit.checks[0].rejected_fields={Tw:['conflicting_declarations']}}]){
    const bad=structuredClone(twin);edit(bad.rows[0]);await open(bad);
    check(!find('#parameterSources')&&find('#parameterUnknown')&&!find('#findingDelta [data-raw]'),'parameter-pending');
   }
   delete r.finding_parameter_paths;delete v.finding_parameter_path_changes;
   await open(twin);
   check(!find('#parameterSources')&&!find('#findingDelta [data-raw]')&&find('#findingDelta'),'old-no-guess');
  }
  const oldChange=structuredClone(pair);
  oldChange.rows[0].source=oldChange.rows[0].engineering_audit.source='changes.json';oldChange.rows[0].plugins=[];
  for(const edit of [
   t=>t.rows[0].source=t.rows[0].engineering_audit.source='old.CSV:2',
   t=>t.rows[0].plugins=['scaling'],t=>t.rows[0].engineering_audit.source='other.json',
   t=>t.rows[0].engineering_audit.original_input.operating_points=[{Pfe:1}],
   t=>t.comparison.finding_parameter_paths_unknown=[id]
  ]){
   const legacy=structuredClone(oldChange);edit(legacy);await open(legacy);
   check(find('#findingDelta')&&!find('#findingDelta [data-raw]'),'legacy-ambiguous');
  }
  const benchmark=structuredClone(oldChange),ben=benchmark.rows[0],benInput=ben.engineering_audit.original_input;
  ben.block_codes=[];ben.review_codes=['V2_benchmark_exempt'];benInput.benchmark='SYN-01';benInput.params.Pfe.verified=false;
  ben.engineering_audit.source='folder/changes.json';delete benchmark.comparison;
  ben.finding_fields={'REVIEW:V2_benchmark_exempt':[['Pfe']]};ben.finding_parameter_paths={'REVIEW:V2_benchmark_exempt':['params.Pfe']};
  await open(benchmark);
  check(find('#parameterSources [data-raw="params.Pfe"]'),'benchmark-label');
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
 const edgeCase=structuredClone(cooling),detail=edgeCase.findings[0].detail;
 edgeCase.inputs.meta.A_case=0.03819709702062643;detail.multiplier_vs_natural_convection=2.2;detail.implied_h_eff_W_m2K=13.09;
 detail.comparison.cooling={multiplier:2.2,range:{operator:'<=',lower:0.5,upper:2.2,lower_exact:'1/2',upper_exact:'11/5',within:false},
  exact:{multiplier:'1000000000000000000/454545454545454517'}};
 await open(edgeCase);
 check(['原倍率高于上限','1000000000000000000/454545454545454517','11/5'].every(s=>find('[data-cooling-edge]')?.textContent.includes(s)),'upper-rounding');
 for(const edit of [c=>c.exact.multiplier='3',c=>c.range.upper_exact='1/2',c=>c.multiplier=0.5]){
  const mismatch=structuredClone(edgeCase);
  edit(mismatch.findings[0].detail.comparison.cooling);
  await open(mismatch);
  check(!find('[data-cooling-edge]')&&find('.coolingNote')?.textContent.includes('不一致'),'unbound-cooling');
 }
 detail.comparison.cooling.exact.multiplier='11/5';
 await open(edgeCase);
 check(!find('[data-cooling-edge]')&&find('.coolingNote')?.textContent.includes('不一致'),'contradictory-fraction');
 detail.multiplier_vs_natural_convection=0.5;detail.comparison.cooling.multiplier=0.499999999;detail.comparison.cooling.exact.multiplier='499999999/1000000000';
 await open(edgeCase);
 check(find('[data-cooling-edge]')?.textContent.includes('原倍率低于下限'),'lower-rounding');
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
""".replace("__TEMPERATURE_SOURCES__", json.dumps(_thermal_source_reports())).replace(
            "__ELECTRICAL__", json.dumps(_electrical_reports())).replace(
            "__LOSS_REPORTS__", json.dumps(_loss_reports())).replace(
    "__LIMIT_REPORTS__", json.dumps(_temperature_limit_reports())).replace(
    "__THERMAL_REVIEWS__", json.dumps(_compact_thermal_reviews())).replace(
    "__EXECUTION_EXAMPLES__", json.dumps(_execution_examples())).replace(
    "__DISPUTED__", json.dumps(_disputed_bundle())).replace(
    "__INTERVAL_REPORTS__", json.dumps(_interval_reports())).replace("__SCOPES__", json.dumps(PURPOSES)).replace("__LEGACY__", json.dumps(build_query_bundle({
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
