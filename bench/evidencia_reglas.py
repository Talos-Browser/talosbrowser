"""Compara reglas de ``ground_llm_evidence`` REPITIENDO las respuestas guardadas del modelo (sin llamarlo).

Entrada: los ``--memo`` de ``bench/llm_real.py extraccion --evidence`` (una por modelo). Para cada ficha reconstruye la
página, repone la respuesta (valor + cita) y aplica cada regla:
  - ``texto``: la de antes (la etiqueta solo en la línea de la cita);
  - ``dom``: la nueva completa (etiqueta estructural del DOM + encabezado que es el valor + tipo del valor);
  - ``solo_dom`` y ``solo_tipo``: ablaciones de la nueva (una mitad cada una).
Mide, con IC 95 % de Wilson, valores correctos aceptados / rechazados e inventos (``sku`` ausente) aceptados, y un
ataque ADVERSARIAL sintético: a cada campo se le atribuye el valor (con su cita) de OTRO campo de la misma ficha;
ninguna regla debe aceptar más ataques que la de antes (el conjunto aceptado por ``dom`` debe estar dentro del de ``texto``).

    python bench/evidencia_reglas.py --n 12 --memo bench/llm_real/memo_evidencia_q4b.json [--json salida.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bench"))

import llm_real as L  # noqa: E402


class _SinModelo:
    def extract(self, *a, **k):                 # una respuesta que no está en el memo es un error: aquí no se llama al modelo
        raise RuntimeError("respuesta no memoizada")

    def usage_totals(self):
        return {}


def replay(n: int, memo_path: str) -> dict:
    from playwright.sync_api import sync_playwright
    from talos import ladder
    cortas, _ = L.corpus(n)
    campos = L._campos()
    memo = L._Memo(_SinModelo(), memo_path)
    reglas = {"texto": dict(structural=False), "texto_limpio": dict(structural=False), "dom": dict(structural=True), "solo_dom": dict(structural=True),
              "solo_tipo": dict(structural=True)}
    _tipo, _ctx = ladder._tipo_hace_de_etiqueta, ladder._dom_context

    def _poner(r):                                   # ablaciones: anula una de las dos mitades de la regla nueva
        ladder._tipo_hace_de_etiqueta = (lambda *a, **k: False) if r == "solo_dom" else _tipo
        ladder._dom_context = (lambda *a, **k: ("", False)) if r == "solo_tipo" else _ctx
    res = {r: dict(presentes=0, ok=0, falso_rechazo=0, omite=0, mal=0, ausentes=0, invento_aceptado=0,
                   invento_rechazado=0, motivos={}, por_campo={}, fr_muestra=[]) for r in reglas}
    ataque = {r: set() for r in reglas}

    def _cites(r, ci):                               # texto_limpio: la regla vieja con la cita sin las marcas HTML copiadas
        if r != "texto_limpio":
            return ci
        return {k: (ladder._sin_marcas(x) if isinstance(x, str) else x) for k, x in ci.items()}
    n_ataques = 0
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)
        pg = br.new_context().new_page()
        for c in cortas:
            pg.set_content(c["html"])
            raw, cites = ladder._extract_llm_evidence(pg, campos, memo)
            if not raw:
                continue
            g2, why2 = ladder._ground_llm_values(pg, campos, raw)
            for r, kw in reglas.items():
                _poner(r)
                fin, why3 = ladder._check_evidence(pg, campos, g2, _cites(r, cites), **kw)
                R = res[r]
                for f in campos:
                    n_ = f.name
                    gold, v, x = c["gold"][n_], raw.get(n_), fin.get(n_)
                    mot = {**why3, **why2}.get(n_)
                    if mot:
                        R["motivos"][mot] = R["motivos"].get(mot, 0) + 1
                    pc = R["por_campo"].setdefault(n_, dict(ok=0, presentes=0, falso_rechazo=0))
                    if gold is None:
                        R["ausentes"] += 1
                        if v not in (None, "", []):
                            R["invento_rechazado" if x in (None, "", []) else "invento_aceptado"] += 1
                        continue
                    R["presentes"] += 1
                    pc["presentes"] += 1
                    if L.correcto(n_, x, gold):
                        R["ok"] += 1
                        pc["ok"] += 1
                    elif L.correcto(n_, v, gold):
                        R["falso_rechazo"] += 1
                        pc["falso_rechazo"] += 1
                        R["fr_muestra"].append(dict(id=c["id"], campo=n_, cita=cites.get(n_), motivo=mot))
                    elif v in (None, "", []):
                        R["omite"] += 1
                    else:
                        R["mal"] += 1
            # ataque adversarial: el valor y la cita de OTRO campo (si el modelo lo dio bien) atribuidos a este campo
            for f in campos:
                for g in campos:
                    if g.name == f.name or c["gold"][g.name] is None:
                        continue
                    v, ci = raw.get(g.name), cites.get(g.name)
                    if v in (None, "", []) or not L.correcto(g.name, v, c["gold"][g.name]) or not isinstance(ci, str):
                        continue
                    n_ataques += 1
                    for r, kw in reglas.items():
                        _poner(r)
                        fin, _w = ladder._check_evidence(pg, [f], {f.name: v}, _cites(r, {f.name: ci}), **kw)
                        if fin.get(f.name) not in (None, "", []):
                            ataque[r].add((c["id"], f.name, g.name))
        br.close()
    ladder._tipo_hace_de_etiqueta, ladder._dom_context = _tipo, _ctx
    for r in reglas:
        R = res[r]
        R["ic_ok"] = L._wilson(R["ok"], R["presentes"])
        R["exactitud"] = round(R["ok"] / max(1, R["presentes"]), 3)
        R["ataques_aceptados"] = len(ataque[r])
    res["ataques_total"] = n_ataques
    res["ataques_dom_fuera_de_texto"] = sorted(map(list, ataque["dom"] - ataque["texto"]))
    res["ataques_dom_fuera_de_texto_limpio"] = sorted(map(list, ataque["dom"] - ataque["texto_limpio"]))
    res["ataques_texto"] = sorted(map(list, ataque["texto"]))
    res["ataques_dom"] = sorted(map(list, ataque["dom"]))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=12)
    ap.add_argument("--memo", required=True)
    ap.add_argument("--json")
    a = ap.parse_args()
    out = replay(a.n, a.memo)
    txt = json.dumps(out, indent=1, ensure_ascii=False, default=str)
    if a.json:
        Path(a.json).write_text(txt, encoding="utf-8", newline="\n")
    print(txt)


if __name__ == "__main__":
    main()
