"""Proceso hijo de las pruebas de temporales huérfanos: escribe en una caché o descarga y se queda a mitad (el padre
lo mata). Uso: ``_huerfano_child.py httpcache|resourcecache <carpeta>`` o ``_huerfano_child.py download <url> <carpeta>``.

En las cachés, ``os.replace`` se cuelga: el temporal queda escrito entero y sin renombrar, que es lo que deja un
proceso que muere entre escribirlo y publicarlo. En la descarga, el servidor del padre se detiene a mitad del cuerpo."""
import hashlib
import os
import sys
import time


def _colgar(*_a, **_k):
    print("escrito", flush=True)
    time.sleep(300)


modo = sys.argv[1]
if modo == "httpcache":
    from talos.httpcache import HttpCache
    os.replace = _colgar
    HttpCache(sys.argv[2]).guardar("a" * 64, url="http://127.0.0.1/x", cuerpo=b"x" * 50_000, headers={},
                                   etag='"e"', last_modified=None, vary={}, sellar=False)
elif modo == "resourcecache":
    from talos.resourcecache import _Disco, _Entrada
    d = _Disco(sys.argv[2], 10_000_000)
    cuerpo = b"y" * 50_000
    os.replace = _colgar
    d.put("k" * 64, _Entrada(200, {}, {}, time.time() + 3600, hashlib.sha256(cuerpo).hexdigest(), cuerpo))
elif modo == "download":
    from talos.download import download
    print("empieza", flush=True)
    download(None, sys.argv[2], sys.argv[3], timeout=120, accept_types=("*/*",))
