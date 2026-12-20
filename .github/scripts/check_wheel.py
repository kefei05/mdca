"""Install a wheel outside the checkout and exercise its public entry points."""
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.request import ProxyHandler, build_opener
from zipfile import ZipFile


def main():
    wheel, sample = (Path(value).resolve() for value in sys.argv[1:])
    assets = {"grading.json", "mdca_schema.json", "MDCA-graphite-review.html"}
    with ZipFile(wheel) as archive:
        names = set(archive.namelist())
    if assets & names or {f"mdca/_data/{name}" for name in assets} - names:
        raise RuntimeError("Wheel runtime assets must be under mdca/_data/")

    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)

    with TemporaryDirectory(prefix="mdca-wheel-") as temporary:
        work = Path(temporary)
        venv = work / "venv"
        scripts = venv / ("Scripts" if os.name == "nt" else "bin")
        suffix = ".exe" if os.name == "nt" else ""
        python = scripts / ("python" + suffix)
        cli = scripts / ("mdca" + suffix)

        def run(*args):
            subprocess.run(args, cwd=work, env=env, check=True, timeout=120)

        run(sys.executable, "-m", "venv", venv)
        run(python, "-m", "pip", "install", "--no-index", "--no-deps", wheel)
        shutil.copyfile(sample, work / "AI01.json")
        for output, command in (("module", (python, "-m", "mdca")), ("console", (cli,))):
            run(*command, "audit", "AI01.json", "--scope", "thermal", "--out-dir", output)
            report = json.loads((work / output / "audit.json").read_text(encoding="utf-8"))
            if report["engineering_audit"]["status"] != "BLOCK":
                raise RuntimeError("Installed audit did not reproduce the AI01 BLOCK")

        run(python, "-c", "from mdca.grading import load_config; load_config()")
        with subprocess.Popen(
            [python, "-m", "mdca.local_server", "--no-browser"],
            cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
        ) as server:
            lines = Queue()
            Thread(target=lambda: lines.put(server.stdout.readline()), daemon=True).start()
            try:
                try:
                    line = lines.get(timeout=15).strip()
                except Empty as exc:
                    raise RuntimeError("Installed local server did not start in 15 seconds") from exc
                if not line.startswith("MDCA: http://127.0.0.1:"):
                    raise RuntimeError(f"Unexpected local server startup: {line!r}")
                url = line.removeprefix("MDCA: ")
                with build_opener(ProxyHandler({})).open(url, timeout=5) as response:
                    if response.status != 200 or response.headers.get_content_type() != "text/html":
                        raise RuntimeError("Installed local server did not return the HTML page")
                    if b"<!doctype html>" not in response.read(256).lower():
                        raise RuntimeError("Installed local server returned unexpected HTML")
            finally:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
    print("Wheel install, both audit entry points and local HTML: OK")


if __name__ == "__main__":
    main()
