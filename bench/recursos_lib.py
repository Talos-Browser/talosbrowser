"""Utilidades de medicion de recursos (RAM del arbol de procesos del navegador). Solo para bench/, no es API.

Uso: servidor local 127.0.0.x con una pagina con JS, USS/commit por proceso con psutil y commit global del SO
(GetPerformanceInfo = el contador '\\Memory\\Committed Bytes')."""
from __future__ import annotations

import ctypes
import http.server
import json
import os
import socketserver
import statistics
import sys
import threading
from ctypes import wintypes

import psutil

PAGE = """<!doctype html><meta charset=utf-8><title>t</title><body><h1 id=h>pagina de prueba</h1><div id=r></div>
<canvas id=c width=600 height=400></canvas>
<script>
const r=document.getElementById('r');
const nf=+(new URLSearchParams(location.search).get('filas')||3000);
for(let i=0;i<nf;i++){const d=document.createElement('div');d.className='f';d.textContent='fila '+i+' '+Math.random();r.appendChild(d);}
window.big=new Float64Array(300000).map(()=>Math.random());
const g=document.getElementById('c').getContext('2d');for(let i=0;i<200;i++){g.fillStyle='hsl('+(i*7)+',70%,50%)';g.fillRect(i*3,i*2,80,40);}
fetch('/api').then(x=>x.json()).then(j=>{window.data=j;document.getElementById('h').textContent='ok '+j.n;});
try{const q=indexedDB.open('t',1);q.onupgradeneeded=()=>q.result.createObjectStore('s');q.onsuccess=()=>{q.result.transaction('s','readwrite').objectStore('s').put({a:1},'k');};}catch(e){}
setInterval(()=>{window.big[0]=Math.random();},1000);
</script></body>"""
API = json.dumps({"n": 5000, "rows": [{"id": i, "v": "x" * 30} for i in range(5000)]}).encode()


class _H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body, ct = (API, "application/json") if self.path.startswith("/api") else (PAGE.encode(), "text/html")
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class _S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):   # el navegador aborta conexiones al cerrar: ruido
        pass


def servidores(hosts=("127.0.0.1", "127.0.0.2", "127.0.0.3")):
    """Un servidor por IP loopback (cada IP es un 'sitio' distinto para el aislamiento de sitios). -> (urls, cerrar)."""
    ss = [_S((h, 0), _H) for h in hosts]
    for s in ss:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    urls = [f"http://{h}:{s.server_address[1]}/" for h, s in zip(hosts, ss)]

    def cerrar():
        for s in ss:
            s.shutdown()
            s.server_close()
    return urls, cerrar


class _PI(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD)] + [(n, ctypes.c_size_t) for n in (
        "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal", "PhysicalAvailable", "SystemCache",
        "KernelTotal", "KernelPaged", "KernelNonpaged", "PageSize")] + [
        ("HandleCount", wintypes.DWORD), ("ProcessCount", wintypes.DWORD), ("ThreadCount", wintypes.DWORD)]


def sistema() -> dict:
    """Commit (= Committed Bytes), pool no paginado, handles, RAM fisica libre, en MB. Linux: Committed_AS/MemAvailable."""
    if sys.platform == "win32":
        pi = _PI()
        pi.cb = ctypes.sizeof(pi)
        ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb)
        p = pi.PageSize / 1048576
        return {"commit_mb": pi.CommitTotal * p, "kernel_nonpaged_mb": pi.KernelNonpaged * p,
                "libre_mb": pi.PhysicalAvailable * p, "handles": pi.HandleCount, "procesos": pi.ProcessCount}
    m = {ln.split(":")[0]: int(ln.split()[1]) / 1024 for ln in open("/proc/meminfo")}
    return {"commit_mb": m["Committed_AS"], "libre_mb": m["MemAvailable"]}


def arbol(raiz: psutil.Process | None = None, marca: str | None = None) -> dict:
    """Suma USS y commit privado de los descendientes de ``raiz`` (default: este proceso). ``marca``: solo los
    procesos Chrome cuyo cmdline la contiene. El driver node se separa."""
    raiz = raiz or psutil.Process()
    chrome = {"n": 0, "uss": 0.0, "priv": 0.0, "thr": 0, "handles": 0}
    node = {"n": 0, "uss": 0.0, "priv": 0.0}
    tipos: dict = {}
    for p in raiz.children(recursive=True):
        try:
            nm = (p.name() or "").lower()
            if not nm.startswith("node") and not ("chrom" in nm or "headless" in nm):
                # En Linux el driver de Playwright se llama 'MainThread' (/proc/<pid>/comm): se reconoce por su exe.
                cl = p.cmdline()
                if os.path.basename(cl[0] if cl else "").lower().startswith("node"):
                    nm = "node"
            mf = p.memory_full_info()
            uss = mf.uss / 1048576
            priv = getattr(mf, "private", mf.uss) / 1048576
            if nm.startswith("node") or (sys.platform != "win32" and os.path.basename(p.exe() or "").startswith("node")):
                # en Linux el nombre del hilo principal del driver no es "node" (comm); se mira el ejecutable
                node["n"] += 1
                node["uss"] += uss
                node["priv"] += priv
            elif "chrom" in nm or "headless" in nm:
                if marca and marca not in " ".join(p.cmdline()):
                    continue
                chrome["n"] += 1
                chrome["uss"] += uss
                chrome["priv"] += priv
                chrome["thr"] += p.num_threads()
                chrome["handles"] += p.num_handles() if sys.platform == "win32" else 0
                t = next((a.split("=", 1)[1] for a in p.cmdline() if a.startswith("--type=")), "browser")
                tipos[t] = tipos.get(t, 0) + 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return {"chrome": chrome, "node": node, "tipos": tipos}


def mediana(xs):
    return statistics.median(xs)


def resumen(filas: list[dict], claves) -> dict:
    return {k: round(mediana([f[k] for f in filas]), 1) for k in claves}
