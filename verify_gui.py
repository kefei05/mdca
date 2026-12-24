"""用本机 Chromium 系浏览器回归合成录入和验收报告。仅在隔离的页面副本注入操作。"""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading

from mdca.local_server import create_server
from mdca.verification import build_report
from verification_cases import cases
from verification_view import render_html


_COMMON = r"""
let step='start';
const find=s=>document.querySelector(s);
const check=(ok,label)=>{step=label;if(!ok)throw new Error(label)};
const click=s=>{step='click';const b=find(s);check(b&&!b.disabled&&b.getClientRects().length>0,'button');b.click()};
const wait=async (fn,label)=>{
 step=label;
 for(let i=0;i<600;i++){if(fn())return;await new Promise(resolve=>setTimeout(resolve,25))}
 throw new Error(label)
};
const change=(el,v)=>{el.value=v;el.dispatchEvent(new Event('input',{bubbles:true}));
 el.dispatchEvent(new Event('change',{bubbles:true}))};
"""
_FLOW = r"""
await wait(()=>find('#drBody'),'editor');
click('#wfPaste');click('#wpExample');click('#wpCheck');
await wait(()=>find('#wpApply')&&!find('#wpApply').hidden&&!find('#wpApply').disabled,'paste');
click('#wpApply');
check(find('#wfStage').textContent.includes('合成示例'),'sample');
for(const [k,v] of Object.entries({case_id:'SYN-P40',design_id:'SYN-TEST',version:'v1',
 point_id:'P1',temperature_type:'mean'}))change(find('[data-ident='+k+']'),v);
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
"""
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
    code = ("<script>(async()=>{" + _COMMON + "try{" + script +
            "}catch(e){document.body.dataset.p40='fail-'+step;return}"
            "document.body.dataset.p40='pass'})()</script>")
    end = page.rfind("</body>")
    if end == -1:
        raise ValueError("页面缺少结束标记")
    return (page[:end] + code + page[end:]).encode("utf-8")


def _browser(given):
    names = ("google-chrome", "chromium", "chromium-browser", "chrome", "msedge")
    choices = [shutil.which(name) for name in names]
    for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if os.environ.get(key):
            for exe in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
                choices.append(Path(os.environ[key]) / exe)
    choices.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    for candidate in ([given] if given else choices):
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise FileNotFoundError("需要 Chrome、Chromium 或 Edge，可用 --browser 指定可执行文件")


@contextmanager
def _local_copy(folder):
    with create_server(audit_root=folder / "runs") as server:
        server.page = _instrument(server.page.decode("utf-8"), _FLOW)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.url
        finally:
            server.shutdown()
            thread.join()


def _run(browser, url, profile, label):
    cmd = [browser, "--headless", "--no-first-run", "--disable-background-networking",
           "--disable-extensions", "--disable-sync", "--no-default-browser-check",
           "--user-data-dir=" + str(profile), "--virtual-time-budget=20000", "--dump-dom", url]
    proc = subprocess.run(cmd, capture_output=True, timeout=65)
    marker = re.search(br'<body[^>]* data-p40="([A-Za-z-]+)"', proc.stdout)
    state = marker.group(1).decode("ascii") if marker else "no-result"
    if proc.returncode or state != "pass":
        raise RuntimeError(f"{label} 检查未完成，阶段 {state}")
    print(f"{label} 通过")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="本机 Chromium 系浏览器可执行文件")
    args = parser.parse_args(argv)
    try:
        browser = _browser(args.browser)
        with tempfile.TemporaryDirectory(prefix="mdca-gui-") as temp:
            folder = Path(temp)
            with _local_copy(folder) as url:
                _run(browser, url, folder / "workflow", "十项粘贴、确认送审与报告回查")
            if len(list((folder / "runs").glob("[0-9a-f]" * 32))) != 1:
                raise RuntimeError("合成送审没有恰好产生一份归档")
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
