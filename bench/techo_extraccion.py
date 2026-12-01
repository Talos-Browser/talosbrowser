"""Evaluación de techo de EXTRACCIÓN (docs/DISENO.md).

Corpus SINTÉTICO con respuestas conocidas, servido en 127.0.0.1 (puerto libre). Tres modos:

  talos  (venv del repo):   .venv/Scripts/python.exe bench/techo_extraccion.py talos --out talos.json
  ref    (venv con readability-lxml, trafilatura y tiktoken, SOLO para medir):
                            <rv>/Scripts/python.exe bench/techo_extraccion.py ref --out ref.json
  tokens (venv con tiktoken): lee los textos que dejó ``talos`` y cuenta tokens.

``talos`` mide: A) calidad de contenido principal (recall del oro / fuga de ruido / tokens) de ``to_markdown`` y
``read()``-HTTP; B) rendimiento (páginas/s) del fast-path con 1/4/8 hilos frente a Chromium; D) RN-02 de la
escalera con un modelo que INVENTA (¿acepta un valor que no está en la página?); C) tamaño del prompt LLM.
``ref`` mide A con trafilatura crudo, readability-lxml y selectolax-texto sobre el MISMO corpus.
Ningún paquete de referencia lo importa Talos. Puertos libres, nada de datos reales.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ------------------------------------------------------------------------------------------ corpus
_SIL = ["ka", "ro", "mi", "tel", "vu", "sa", "do", "len", "pri", "xa", "tor", "ben", "zu", "far", "nel", "qui"]


def _w(rng: random.Random) -> str:
    return "".join(rng.choice(_SIL) for _ in range(rng.randint(2, 3)))


def _frase(rng: random.Random, tag: str, n: int = 14) -> str:
    return (" ".join(_w(rng) for _ in range(n)) + f" {tag}.").capitalize()


NAV = ["Inicio", "Noticias del dia", "Deportes", "Contacto comercial", "Suscribete al boletin"]
RUIDO_BASE = ["Aceptar cookies", "Politica de privacidad", "Todos los derechos reservados", "Publicidad patrocinada",
              "Articulos relacionados", "Compartir en redes"]


def _shell(titulo: str, cuerpo: str, ruido: list[str], extra_head: str = "") -> str:
    nav = "".join(f"<li><a href='/{i}'>{t}</a></li>" for i, t in enumerate(NAV))
    return (f"<!doctype html><html lang=es><head><meta charset=utf-8><title>{titulo}</title>{extra_head}"
            f"<style>.x{{color:red}}</style><script>var a=1;</script></head><body>"
            f"<div class=cookie-banner>Aceptar cookies para continuar. Politica de privacidad</div>"
            f"<header><nav><ul>{nav}</ul></nav></header>"
            f"<aside class=ads><p>Publicidad patrocinada: compre ya</p></aside>"
            f"{cuerpo}"
            f"<section class=related><h3>Articulos relacionados</h3>"
            + "".join(f"<a href='/r{i}'>{r}</a> " for i, r in enumerate(ruido)) +
            "</section><footer><p>Todos los derechos reservados. Compartir en redes</p></footer></body></html>")


def crear_corpus(n_articulos: int = 6, seed: int = 7) -> list[dict]:
    """Cada caso: {id, html, gold:[frases que DEBEN salir], noise:[frases que NO deben salir], tipo}."""
    rng = random.Random(seed)
    casos: list[dict] = []
    ruido_com = [f"Comentario del lector numero {i}: {_frase(rng, f'cmt{i}x', 8)}" for i in range(3)]
    ruido_rel = [f"Titular relacionado {_frase(rng, f'rel{i}x', 5)}" for i in range(3)]
    ruido_all = ruido_com + ruido_rel + NAV + RUIDO_BASE

    for k in range(n_articulos):                                   # 1) artículo con <article>
        gold = [_frase(rng, f"art{k}p{j}g") for j in range(5 + k)]
        cuerpo = (f"<main><article><h1>Titular {k} {_w(rng)}</h1>"
                  + "".join(f"<p>{g}</p>" for g in gold) + "</article>"
                  "<section class=comments><h3>Comentarios</h3>" + "".join(f"<p>{c}</p>" for c in ruido_com) +
                  "</section></main>")
        casos.append(dict(id=f"articulo{k}", tipo="articulo", html=_shell(f"Art {k}", cuerpo, ruido_rel),
                          gold=gold, noise=ruido_all))
    for k in range(3):                                             # 2) post corto (2 párrafos): riesgo de sobre-poda
        gold = [_frase(rng, f"corto{k}p{j}g", 12) for j in range(2)]
        cuerpo = (f"<div id=content><h1>Nota breve {k}</h1>" + "".join(f"<p>{g}</p>" for g in gold) + "</div>"
                  "<div class=comments>" + "".join(f"<p>{c}</p>" for c in ruido_com) + "</div>")
        casos.append(dict(id=f"corto{k}", tipo="corto", html=_shell(f"Nota {k}", cuerpo, ruido_rel),
                          gold=gold, noise=ruido_all))
    for k in range(3):                                             # 3) sopa de div (sin article/main)
        gold = [_frase(rng, f"sopa{k}p{j}g") for j in range(6)]
        cuerpo = ("<div class=wrap><div class=col><div class=inner>" +
                  "".join(f"<div class=txt>{g}<br></div>" for g in gold) + "</div></div></div>"
                  "<div class=col2>" + "".join(f"<div>{c}</div>" for c in ruido_com) + "</div>")
        casos.append(dict(id=f"sopa{k}", tipo="sopa", html=_shell(f"Sopa {k}", cuerpo, ruido_rel),
                          gold=gold, noise=ruido_all))
    for k in range(3):                                             # 4) tabla de datos como contenido principal
        filas = [(f"SKU{k}{r:02d}{_w(rng)}", f"{rng.randint(10, 999)}.{rng.randint(10, 99)}") for r in range(8)]
        gold = [a for a, _ in filas] + [b for _, b in filas]
        cuerpo = (f"<main><h1>Catalogo {k}</h1><table><tr><th>Codigo</th><th>Precio</th></tr>" +
                  "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in filas) + "</table></main>")
        casos.append(dict(id=f"tabla{k}", tipo="tabla", html=_shell(f"Cat {k}", cuerpo, ruido_rel),
                          gold=gold, noise=NAV + RUIDO_BASE + ruido_rel))
    for k in range(3):                                             # 5) hilo de foro: posts cortos, TODOS son contenido
        gold = [_frase(rng, f"foro{k}p{j}g", 9) for j in range(7)]
        cuerpo = (f"<main><h1>Hilo {k}</h1>" +
                  "".join(f"<div class=post><b>usuario{j}</b><p>{g}</p></div>" for j, g in enumerate(gold)) +
                  "</main>")
        casos.append(dict(id=f"foro{k}", tipo="foro", html=_shell(f"Hilo {k}", cuerpo, ruido_rel),
                          gold=gold, noise=NAV + RUIDO_BASE + ruido_rel))
    for k in range(3):                                             # 6) documentación: lista + código
        gold = [_frase(rng, f"doc{k}p{j}g", 10) for j in range(3)]
        items = [f"paso{j}{_w(rng)} del procedimiento" for j in range(4)]
        cuerpo = (f"<main><h1>Guia {k}</h1><p>{gold[0]}</p><ul>" + "".join(f"<li>{i}</li>" for i in items) +
                  f"</ul><pre><code>cmd --opcion{k} valor</code></pre><p>{gold[1]}</p><p>{gold[2]}</p></main>")
        casos.append(dict(id=f"doc{k}", tipo="doc", html=_shell(f"Guia {k}", cuerpo, ruido_rel),
                          gold=gold + items + [f"cmd --opcion{k} valor"], noise=NAV + RUIDO_BASE + ruido_rel))
    return casos


def _norm(s: str) -> str:
    s = re.sub(r"[\*_`#>\[\]\(\)|\\-]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def puntuar(salida: str, caso: dict) -> dict:
    t = _norm(salida)
    g = [x for x in caso["gold"] if _norm(x) in t]
    n = [x for x in caso["noise"] if _norm(x) in t]
    return dict(recall=len(g) / len(caso["gold"]), fuga=len(n) / len(caso["noise"]), chars=len(salida))


def resumen(filas: list[dict]) -> dict:
    por_tipo: dict[str, list[dict]] = {}
    for f in filas:
        por_tipo.setdefault(f["tipo"], []).append(f)
    m = lambda xs, k: round(sum(x[k] for x in xs) / len(xs), 3)  # noqa: E731
    return {"global": dict(recall=m(filas, "recall"), fuga=m(filas, "fuga"), chars=int(m(filas, "chars"))),
            "por_tipo": {t: dict(recall=m(v, "recall"), fuga=m(v, "fuga"), chars=int(m(v, "chars")))
                         for t, v in por_tipo.items()}}


# ------------------------------------------------------------------------------------------ servidor
class _Srv:
    def __init__(self, paginas: dict[str, bytes], lat_ms: float = 0.0):
        paginas_ = paginas
        lat = lat_ms

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def do_GET(self):
                if lat:
                    time.sleep(lat / 1000)
                b = paginas_.get(self.path.split("?")[0])
                if b is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _listado(i: int, n: int = 20) -> str:
    filas = "".join(f"<li class=item><span class=nom>Prod {i}-{j}</span><span class=pre>${i}{j}.00</span></li>"
                    for j in range(n))
    return (f"<!doctype html><html><head><meta charset=utf-8><title>L{i}</title></head><body><h1 id=t>Lista {i}</h1>"
            f"<ul>{filas}</ul></body></html>")


# ------------------------------------------------------------------------------------------ difícil
def crear_corpus_dificil(seed: int = 11) -> list[dict]:
    """Casos difíciles para ``read_denoise`` (comentarios y relacionados DENTRO de ``<main>``). Todos sintéticos.
    El oro de cada caso debe sobrevivir a la poda; el ruido es lo que la poda debe quitar."""
    rng = random.Random(seed)
    casos: list[dict] = []

    def coms(k, n, tag="cmt"):
        return [f"Comentario del lector {tag}{k}n{i}: {_frase(rng, f'{tag}{k}n{i}x', 9)}" for i in range(n)]

    for k in range(3):                                   # a) post corto con MUCHOS comentarios en <main>
        gold = [_frase(rng, f"cm{k}p{j}g", 12) for j in range(2)]
        c = coms(k, 12)
        cuerpo = (f"<main><article><h1>Nota {k}</h1>" + "".join(f"<p>{g}</p>" for g in gold) + "</article>"
                  "<section id=comments class=comments><h3>Comentarios</h3>" + "".join(f"<div class=comment><p>{x}</p></div>" for x in c) +
                  "</section></main>")
        casos.append(dict(id=f"cortomuchos{k}", tipo="corto_muchos_com", html=_shell(f"CM {k}", cuerpo, []),
                          gold=gold, noise=c + NAV + RUIDO_BASE))
    for k in range(3):                                   # b) artículo con «relacionados» dentro de <main>
        gold = [_frase(rng, f"rl{k}p{j}g") for j in range(5)]
        rel = [f"Tambien te puede interesar {_frase(rng, f'rl{k}r{i}x', 6)}" for i in range(4)]
        cuerpo = (f"<main><article><h1>Reportaje {k}</h1>" + "".join(f"<p>{g}</p>" for g in gold) +
                  "</article><aside class='related-posts'><h3>Relacionados</h3><ul>" +
                  "".join(f"<li><a href='/x{i}'>{r}</a></li>" for i, r in enumerate(rel)) + "</ul></aside></main>")
        casos.append(dict(id=f"relacionados{k}", tipo="relacionados_en_main", html=_shell(f"R {k}", cuerpo, []),
                          gold=gold, noise=rel + NAV + RUIDO_BASE))
    for k in range(2):                                   # c) tabla de datos con comentarios debajo
        filas = [(f"SKU{k}{r:02d}{_w(rng)}", f"{rng.randint(10, 999)}.{rng.randint(10, 99)}") for r in range(8)]
        c = coms(k, 3, "tb")
        cuerpo = (f"<main><h1>Precios {k}</h1><table><tr><th>Codigo</th><th>Precio</th></tr>" +
                  "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in filas) + "</table>"
                  "<div class=comments>" + "".join(f"<p>{x}</p>" for x in c) + "</div></main>")
        casos.append(dict(id=f"tablacom{k}", tipo="tabla_con_comentarios", html=_shell(f"T {k}", cuerpo, []),
                          gold=[a for a, _ in filas] + [b for _, b in filas], noise=c + NAV + RUIDO_BASE))
    for k in range(2):                                   # d) lista de productos con «relacionados» al final
        prods = [(f"Producto{k}{i}{_w(rng)}", f"${rng.randint(10, 99)}.{rng.randint(10, 99)}") for i in range(10)]
        rel = [f"Otros compraron {_frase(rng, f'lp{k}r{i}x', 5)}" for i in range(3)]
        cuerpo = (f"<main><h1>Catalogo {k}</h1><ul class=productos>" +
                  "".join(f"<li class=item><span>{a}</span> <span>{b}</span></li>" for a, b in prods) + "</ul>"
                  "<div class=related>" + "".join(f"<p>{r}</p>" for r in rel) + "</div></main>")
        casos.append(dict(id=f"listaprod{k}", tipo="lista_productos", html=_shell(f"LP {k}", cuerpo, []),
                          gold=[a for a, _ in prods] + [b for _, b in prods], noise=rel + NAV + RUIDO_BASE))
    for k in range(3):                                   # e) foro: cada respuesta es class=comment y ES el contenido
        gold = [_frase(rng, f"fo{k}p{j}g", 10) for j in range(8)]
        cuerpo = (f"<main><h1>Hilo {k}</h1>" +
                  "".join(f"<div class=comment><b>usuario{j}</b><p>{g}</p></div>" for j, g in enumerate(gold)) + "</main>")
        casos.append(dict(id=f"foroclase{k}", tipo="foro_class_comment", html=_shell(f"F {k}", cuerpo, []),
                          gold=gold, noise=NAV + RUIDO_BASE))
    for k in range(2):                                   # f) foro con envoltorio .replies/.comment (todo es contenido)
        gold = [_frase(rng, f"fr{k}p{j}g", 10) for j in range(6)]
        cuerpo = (f"<main><h1>Pregunta {k}</h1><div class=replies>" +
                  "".join(f"<div class=reply><p>{g}</p></div>" for g in gold) + "</div></main>")
        casos.append(dict(id=f"foroenv{k}", tipo="foro_envoltorio", html=_shell(f"FE {k}", cuerpo, []),
                          gold=gold, noise=NAV + RUIDO_BASE))
    return casos


def crear_corpus_nuevo(seed: int = 23) -> list[dict]:
    """Tipos NUEVOS (no se usaron para afinar la poda), sintéticos: sopa de ``div`` con clases opacas y tablas con
    ruido propio. Cada tipo con su contraejemplo en que lo que parece ruido ES el contenido."""
    rng = random.Random(seed)
    casos: list[dict] = []

    def tarjetas(k, n=4):
        return [f"Mira tambien {_frase(rng, f'tj{k}x{i}', 5)}" for i in range(n)]

    for k in range(3):                                   # n1) sopa con tarjetas de enlaces repetidas (clases opacas)
        gold = [_frase(rng, f"st{k}p{j}g") for j in range(5)]
        tj = tarjetas(k)
        cuerpo = ("<div class=w1><div class=c2><div class=i3>" + "".join(f"<div class=t4>{g}</div>" for g in gold) +
                  "</div></div><div class=z9>" + "".join(f"<div class=k7><a href='/n{i}'>{t}</a></div>" for i, t in enumerate(tj)) +
                  "</div></div>")
        casos.append(dict(id=f"sopatarj{k}", tipo="sopa_tarjetas", html=_shell(f"ST {k}", cuerpo, []),
                          gold=gold, noise=tj + NAV + RUIDO_BASE))
    for k in range(3):                                   # n2) sopa con serie de respuestas (autor+fecha), clases opacas
        gold = [_frase(rng, f"sr{k}p{j}g") for j in range(5)]
        rs = [f"Opino {_frase(rng, f'sr{k}r{i}x', 7)}" for i in range(5)]
        cuerpo = ("<div class=w1><div class=c2>" + "".join(f"<div class=t4>{g}</div>" for g in gold) + "</div>"
                  "<div class=z9>" + "".join(f"<div class=q8><span class=a9>autor{i}</span> <time datetime='2026-01-0{i + 1}'>"
                                             f"{i + 1} ene 2026</time><div class=b6>{r}</div></div>" for i, r in enumerate(rs)) +
                  "</div></div>")
        casos.append(dict(id=f"sopaserie{k}", tipo="sopa_serie_respuestas", html=_shell(f"SR {k}", cuerpo, []),
                          gold=gold, noise=rs + NAV + RUIDO_BASE))
    for k in range(3):                                   # n3) contraejemplo: hilo en sopa, la serie autor+fecha ES el contenido
        gold = [f"Aporte {_frase(rng, f'sh{k}p{j}g', 9)}" for j in range(6)]
        cuerpo = ("<div class=w1><div class=z9><h1>Hilo</h1>" +
                  "".join(f"<div class=q8><span class=a9>autor{i}</span> <time datetime='2026-01-0{i + 1}'>{i + 1} ene 2026</time>"
                          f"<div class=b6>{g}</div></div>" for i, g in enumerate(gold)) + "</div></div>")
        casos.append(dict(id=f"sopahilo{k}", tipo="sopa_hilo_contenido", html=_shell(f"SH {k}", cuerpo, []),
                          gold=gold, noise=NAV + RUIDO_BASE))
    for k in range(3):                                   # n4) contraejemplo: indice de enlaces, las tarjetas SON el contenido
        gold = [f"Guia {_frase(rng, f'si{k}p{j}g', 4)}" for j in range(8)]
        cuerpo = ("<div class=w1><div class=z9><h1>Indice</h1>" +
                  "".join(f"<div class=k7><a href='/g{i}'>{g}</a></div>" for i, g in enumerate(gold)) + "</div></div>")
        casos.append(dict(id=f"sopaindice{k}", tipo="sopa_indice_contenido", html=_shell(f"SI {k}", cuerpo, []),
                          gold=gold, noise=NAV + RUIDO_BASE))
    for k in range(3):                                   # n5) tabla con «ver mas» y paginación al pie
        filas = [(f"REF{k}{r:02d}{_w(rng)}", f"{rng.randint(10, 999)}.{rng.randint(10, 99)}") for r in range(8)]
        pie = ["Ver mas resultados", "Pagina siguiente", "Pagina anterior", "Mostrando 1 a 8 de 400 registros"]
        cuerpo = (f"<main><h1>Registros {k}</h1><table class=datos><thead><tr><th>Ref</th><th>Valor</th></tr></thead><tbody>" +
                  "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in filas) +
                  f"</tbody><tfoot><tr><td colspan=2><a href='/m'>{pie[0]}</a></td></tr></tfoot></table>"
                  f"<div class=pagination><a href='/p0'>{pie[2]}</a> <a href='/p2'>{pie[1]}</a></div>"
                  f"<p class=info>{pie[3]}</p></main>")
        casos.append(dict(id=f"tablapie{k}", tipo="tabla_con_paginacion", html=_shell(f"TP {k}", cuerpo, []),
                          gold=[a for a, _ in filas] + [b for _, b in filas], noise=pie + NAV + RUIDO_BASE))
    for k in range(3):                                   # n6) tabla de maquetación: menú a la izquierda, texto a la derecha
        gold = [_frase(rng, f"tm{k}p{j}g") for j in range(4)]
        menu = [f"Seccion del menu {_w(rng)}{k}{i}" for i in range(4)]
        cuerpo = ("<table width=100%><tr><td class=m1>" + "".join(f"<div><a href='/s{i}'>{m}</a></div>" for i, m in enumerate(menu)) +
                  "</td><td class=m2>" + "".join(f"<p>{g}</p>" for g in gold) + "</td></tr></table>")
        casos.append(dict(id=f"tablamaq{k}", tipo="tabla_maquetacion", html=_shell(f"TM {k}", cuerpo, []),
                          gold=gold, noise=menu + NAV + RUIDO_BASE))
    for k in range(3):                                   # n7) sopa con publicidad y avisos en div de clase opaca/conocida
        gold = [_frase(rng, f"sp{k}p{j}g") for j in range(5)]
        ads = [f"Oferta imperdible {_frase(rng, f'sp{k}a{i}x', 4)}" for i in range(2)]
        cuerpo = ("<div class=w1><div class=ad-slot>" + ads[0] + "</div><div class=c2>" + "".join(f"<div class=t4>{g}</div>" for g in gold) +
                  f"</div><div class='sponsored box'>{ads[1]}</div></div>")
        casos.append(dict(id=f"sopapub{k}", tipo="sopa_publicidad", html=_shell(f"SP {k}", cuerpo, []),
                          gold=gold, noise=ads + NAV + RUIDO_BASE))
    return casos


def modo_denoise(a) -> dict:
    """Mide ``to_markdown(main)`` frente a ``to_markdown(main, denoise=True)`` en la MISMA tanda: recall, fuga y ms por
    página, por tipo. Dos corpus por separado: ``viejo`` (base + difícil, con el que se afinó) y ``nuevo``."""
    from talos.readable import to_markdown
    out: dict = {}
    for cnom, casos in (("viejo", crear_corpus() + crear_corpus_dificil()), ("nuevo", crear_corpus_nuevo())):
        for nombre, kw in (("apagado", {}), ("denoise", dict(denoise=True))):
            filas = []
            for c in casos:
                t0 = time.perf_counter()
                for _ in range(a.rep):
                    doc = to_markdown(c["html"], **kw)
                ms = (time.perf_counter() - t0) / a.rep * 1000
                filas.append(dict(tipo=c["tipo"], ms=ms, **puntuar(doc.markdown, c)))
            r = resumen(filas)
            r["ms_pagina"] = round(sum(f["ms"] for f in filas) / len(filas), 2)
            r["ms_por_tipo"] = {t: round(sum(f["ms"] for f in filas if f["tipo"] == t) / sum(1 for f in filas if f["tipo"] == t), 2)
                                for t in r["por_tipo"]}
            r["perdidas"] = [c["id"] for c, f in zip(casos, filas) if f["recall"] < 1.0]
            out[f"{cnom}_{nombre}"] = r
    return out


# ------------------------------------------------------------------------------------------ modo talos
def modo_talos(a) -> dict:
    import talos
    from talos.readable import to_markdown
    out: dict = {"talos_file": talos.__file__}
    casos = crear_corpus()

    # A) calidad de contenido principal
    res = {}
    for nombre, kw in (("to_markdown(main)", dict(main_content=True)), ("to_markdown(full)", dict(main_content=False))):
        filas = []
        for c in casos:
            doc = to_markdown(c["html"], **kw)
            filas.append(dict(tipo=c["tipo"], **puntuar(doc.markdown, c)))
            if nombre.endswith("(main)"):
                filas[-1]["engine"] = doc.engine
        res[nombre] = resumen(filas)
        res[nombre]["motores"] = {e: sum(1 for f in filas if f.get("engine") == e) for e in {f.get("engine") for f in filas}}
    out["A_calidad"] = res

    # B) rendimiento del fast-path (HTTP) con hilos
    from talos.fastpath import http_extract
    from talos.recipe import Field, Recipe
    srv = _Srv({f"/l{i}": _listado(i).encode() for i in range(400)}, lat_ms=a.lat)
    out["B_rendimiento"] = {"lat_ms": a.lat}
    try:
        def receta(i):
            return Recipe(name="b", start_url=f"{srv.url}/l{i}", fields=[
                Field(name="titulo", selector="#t", optional=False),
                Field(name="items", row_selector="li.item", item_fields=[
                    Field(name="nom", selector=".nom"), Field(name="pre", selector=".pre")])])
        r0 = http_extract(receta(0), timeout=20)
        out["B_rendimiento"]["probe"] = dict(ok=bool(r0 and r0.ok), items=len(((r0.data or {}).get("items") or [])) if r0 else None)
        for hilos in (1, 4, 8):
            n = a.paginas
            t0 = time.perf_counter()
            oks = []

            def trab(ids):
                for i in ids:
                    r = http_extract(receta(i), timeout=20)
                    oks.append(bool(r and r.ok))
            ts = [threading.Thread(target=trab, args=(range(h, n, hilos),)) for h in range(hilos)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            dt = time.perf_counter() - t0
            out["B_rendimiento"][f"fastpath_{hilos}h"] = dict(paginas=n, ok=sum(oks), seg=round(dt, 2), pag_s=round(n / dt, 1))
        # solo transporte + parseo crudo (sin Talos): cota del egreso HTTP
        from talos.http import make_fetcher
        f = make_fetcher()
        if f:
            _n, get = f
            t0 = time.perf_counter()
            for i in range(50):
                get(f"{srv.url}/l{i}", "en-US", 10)
            out["B_rendimiento"]["solo_get_seq"] = dict(pag_s=round(50 / (time.perf_counter() - t0), 1), cliente=_n)
        # Chromium: goto + extract_fields (escalera, selector cacheado) secuencial
        from playwright.sync_api import sync_playwright
        from talos.ladder import extract_fields
        campos = [Field(name="titulo", selector="#t"),
                  Field(name="items", row_selector="li.item", item_fields=[
                      Field(name="nom", selector=".nom"), Field(name="pre", selector=".pre")])]
        with sync_playwright() as p:
            br = p.chromium.launch(headless=True)
            ctx = br.new_context()
            pg = ctx.new_page()
            nb = min(a.paginas_chromium, a.paginas)
            t0 = time.perf_counter()
            t_goto = t_ext = 0.0
            for i in range(nb):
                a0 = time.perf_counter()
                pg.goto(f"{srv.url}/l{i}")
                a1 = time.perf_counter()
                v, _s, _p = extract_fields(pg, campos)
                t_goto += a1 - a0
                t_ext += time.perf_counter() - a1
            dt = time.perf_counter() - t0
            out["B_rendimiento"]["chromium_1_pagina_reusada"] = dict(paginas=nb, seg=round(dt, 2), pag_s=round(nb / dt, 1),
                                                                     items_ultimo=len(v.get("items") or []),
                                                                     ms_goto=round(t_goto / nb * 1000, 1), ms_ladder=round(t_ext / nb * 1000, 1))
            br.close()
    finally:
        srv.close()

    # D) RN-02 de la escalera con un modelo que INVENTA + C) prompt LLM
    from playwright.sync_api import sync_playwright
    from talos.ladder import extract_fields
    from talos.recipe import Field

    class Inventor:
        """Modelo adversarial: devuelve un valor plausible que NO está en la página (alucinación)."""
        def __init__(self, valor):
            self.valor, self.prompts = valor, []

        def extract(self, content, schema, instruction=None):
            self.prompts.append((content, json.dumps(schema.model_json_schema(), ensure_ascii=False), instruction))
            return schema(**{k: self.valor for k in schema.model_fields})

    pag = ("<html><body><h1>Ficha</h1><p>Nombre: Producto Alfa</p>"
           "<div style='display:none'>Garantia: 99 años</div></body></html>")
    d = {}
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)
        pg = br.new_context().new_page()
        pg.set_content(pag)
        for caso, campo, valor in (("ausente_inventado", "sku", "ZZ-INVENTADO-123"),
                                   ("oculto_inventado", "garantia", "99 años")):
            m = Inventor(valor)
            v, sel, prov = extract_fields(pg, [Field(name=campo, description=campo)], model=m)
            d[caso] = dict(valor=v.get(campo), procedencia=prov.get(campo), selector=sel.get(campo),
                           en_texto_visible=(str(valor) in pg.inner_text("body")))
        # C) lo que se manda al LLM: walker JS de Talos vs HTML crudo
        prompts = []
        for c in crear_corpus():
            pg.set_content(c["html"])
            m = Inventor(None)
            extract_fields(pg, [Field(name="titular", description="titulo del articulo"),
                                Field(name="autor", description="autor")], model=m)
            prompts.append(dict(id=c["id"], tipo=c["tipo"], content=m.prompts[0][0] if m.prompts else "",
                                schema=m.prompts[0][1] if m.prompts else "", html=c["html"],
                                system="Extrae datos del CONTENIDO y devuélvelos como JSON que cumpla el SCHEMA. "
                                       "Usa null donde no haya dato; NUNCA inventes. Responde SOLO JSON válido."))
        br.close()
    out["D_rn02"] = d
    Path(a.out).with_suffix(".prompts.json").write_text(json.dumps(prompts), encoding="utf-8")
    return out


# ------------------------------------------------------------------------------------------ modo ref
def modo_ref(a) -> dict:
    import trafilatura
    from readability import Document
    from selectolax.lexbor import LexborHTMLParser as HTMLParser
    import markdownify
    out = {"trafilatura": trafilatura.__version__}
    casos = crear_corpus()

    def traf(h):
        return trafilatura.extract(h, output_format="markdown", include_tables=True, include_formatting=True) or ""

    def traf_recall(h):
        return trafilatura.extract(h, output_format="markdown", include_tables=True, include_formatting=True,
                                   favor_recall=True) or ""

    def read(h):
        doc = Document(h)
        return markdownify.markdownify(doc.summary(), heading_style="ATX")

    def sel(h):
        t = HTMLParser(h)
        for s in ("script", "style", "noscript"):
            for n in t.css(s):
                n.decompose()
        return t.body.text(separator="\n", strip=True)

    for nombre, fn in (("trafilatura(default)", traf), ("trafilatura(favor_recall)", traf_recall),
                       ("readability-lxml+markdownify", read), ("selectolax_texto_completo", sel)):
        filas = []
        t0 = time.perf_counter()
        for c in casos:
            filas.append(dict(tipo=c["tipo"], **puntuar(fn(c["html"]), c)))
        r = resumen(filas)
        r["ms_pagina"] = round((time.perf_counter() - t0) / len(casos) * 1000, 2)
        out[nombre] = r
    return out


def modo_tokens(a) -> dict:
    import tiktoken
    enc = tiktoken.get_encoding("o200k_base")
    pr = json.loads(Path(a.prompts).read_text(encoding="utf-8"))
    n = lambda s: len(enc.encode(s))  # noqa: E731
    filas = []
    for p in pr:
        sch = json.loads(p["schema"]) if p["schema"] else {}
        compacto = json.dumps({k: v.get("description", "") for k, v in sch.get("properties", {}).items()},
                              ensure_ascii=False)
        filas.append(dict(tipo=p["tipo"], html=n(p["html"]), contenido_walker=n(p["content"]),
                          schema_pydantic=n(p["schema"]), schema_compacto=n(compacto), system=n(p["system"])))
    k = lambda c: round(sum(f[c] for f in filas) / len(filas), 1)  # noqa: E731
    return {"n": len(filas), **{c: k(c) for c in ("html", "contenido_walker", "schema_pydantic", "schema_compacto", "system")}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("modo", choices=["talos", "ref", "tokens", "denoise"])
    ap.add_argument("--out", default="salida.json")
    ap.add_argument("--lat", type=float, default=0.0, help="latencia inyectada por petición (ms)")
    ap.add_argument("--paginas", type=int, default=200)
    ap.add_argument("--paginas-chromium", dest="paginas_chromium", type=int, default=40)
    ap.add_argument("--prompts", default="")
    ap.add_argument("--rep", type=int, default=5, help="repeticiones por página (modo denoise)")
    a = ap.parse_args()
    r = {"talos": modo_talos, "ref": modo_ref, "tokens": modo_tokens, "denoise": modo_denoise}[a.modo](a)
    Path(a.out).write_text(json.dumps(r, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(r, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
