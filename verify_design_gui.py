"""在临时回环服务中检查方案对比，不读写工作台的既有归档。"""
import argparse
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from subprocess import SubprocessError

from mdca.local_server import create_server
from verify_gui import _browser, _instrument, _run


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="指定本机 Chrome、Chromium 或 Edge")
    args = parser.parse_args(argv)
    try:
        browser = _browser(args.browser)
        with TemporaryDirectory(prefix="mdca-design-") as td:
            folder = Path(td)
            with create_server(audit_root=folder / "runs") as server:
                server.page = _instrument(server.page.decode("utf8"), _WORKFLOW)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    _run(browser, server.url, folder / "browser", "四方案、评分、切换参考案和回查")
                finally:
                    server.shutdown()
                    thread.join()
            if len(list((folder / "runs").glob("[0-9a-f]" * 32))) != 1:
                raise RuntimeError("本次流程未恰好生成一份归档")
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1
    except (SubprocessError, OSError, ValueError) as error:
        print("方案对比界面回归未完成", type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
