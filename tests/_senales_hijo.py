"""Hijo de tests/test_senales.py: una cuenta con cookies de sesión persistentes recibe Ctrl+C o SIGTERM a mitad de
una espera del navegador. Uso: <int|term> <carpeta> <uno|dos> <graceful 1|0>."""
import http.server
import os
import signal
import sys
import threading
from pathlib import Path

from talos import Config, Headless
from talos.browser import TalosBrowser

modo, base, fase, graceful = sys.argv[1], Path(sys.argv[2]), sys.argv[3], sys.argv[4] == "1"
if modo == "int" and signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
    # Lanzado con SIGINT ignorada (un `cmd &` en un script de shell): Python no pone su manejador. Se pone, como en
    # la terminal donde alguien pulsa Ctrl+C.
    signal.signal(signal.SIGINT, signal.default_int_handler)


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        if fase == "uno":
            self.send_header("Set-Cookie", "sid=valor_de_sesion; Path=/")
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<h1>hola</h1>")

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_address[1]}/"
cfg = Config(headless=Headless.NEW, storage_dir=base, persist_session_cookies=True, graceful_signals=graceful,
             min_delay_ms=0, max_delay_ms=0)
try:
    browser = TalosBrowser(cfg).start()
    try:
        with browser.context("cuenta") as ctx:
            page = ctx.new_page()
            page.goto(url)
            if fase == "uno":
                print("LISTO", flush=True)
                sig = signal.SIGINT if modo == "int" else signal.SIGTERM
                # Como docker stop o Ctrl+C en la terminal: en POSIX a todo el proceso (os.kill; raise_signal desde un
                # hilo se la manda solo a ese hilo). En Windows os.kill mataría con TerminateProcess: raise_signal.
                enviar = (lambda: os.kill(os.getpid(), sig)) if os.name == "posix" else (lambda: signal.raise_signal(sig))
                threading.Timer(1.0, enviar).start()
                page.wait_for_timeout(30000)
                print("SIN_SEÑAL", flush=True)
            else:
                print(f"SID={len([c for c in ctx.cookies() if c['name'] == 'sid'])}", flush=True)
    finally:
        browser.stop()
except KeyboardInterrupt:
    print("INTERRUMPIDO", flush=True)
    sys.exit(7)
