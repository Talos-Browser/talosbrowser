"""EvidenceLedger con caché de la cola: append sin releer el archivo entero, sin perder la garantía de la cadena.

Cada append valida lo cacheado contra el archivo (mismo id, tamaño ≥ lo parseado, últimos 4 KiB intactos) y solo
parsea la cola nueva. Estas pruebas fijan que el resultado es SIEMPRE el mismo que una relectura completa: con N hilos
y M objetos, con escritores externos (otro proceso, bytes sueltos, cola desgarrada) y con truncados o reemplazos.
"""
import json
import os
import random
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from talos import provenance as P

RAIZ = Path(__file__).resolve().parents[1]


def _sha(i) -> str:
    return f"{i}".rjust(64, "0")


def _cadena(path: Path, n: int, tag: str, priv=None) -> P.EvidenceLedger:
    led = P.EvidenceLedger(path, private_pem=priv)
    for i in range(n):
        led.append(sha256=_sha(i), captured_at=f"2026-10-20T00:00:{i:02d}Z", url=f"http://127.0.0.1/{tag}")
    return led


def _sin_huecos_ni_duplicados(path: Path, total: int, pub=None):
    rep = P.verify_file(path, pub)
    assert rep.ok, rep.problems[:3]
    assert rep.count == total
    ents = P.EvidenceLedger(path).entries()
    assert [e["seq"] for e in ents] == list(range(total))
    assert len({e["entry_hash"] for e in ents}) == total
    return rep


# ---- concurrencia: N hilos × M objetos sobre el mismo archivo ----------------------------------------------
@pytest.mark.parametrize("hilos,objetos", [(8, 4), (6, 6), (4, 1)])
def test_n_hilos_m_objetos_cadena_sin_huecos_ni_duplicados(tmp_path, hilos, objetos):
    priv, pub = P.generate_keypair()
    p = tmp_path / "c.jsonl"
    leds = [P.EvidenceLedger(p, private_pem=priv) for _ in range(objetos)]   # varios hilos comparten objeto
    por_hilo = 15
    barrera = threading.Barrier(hilos)
    devueltas, errores = [], []

    def _sellar(i):
        try:
            barrera.wait()
            for k in range(por_hilo):
                devueltas.append(leds[i % objetos].append(sha256=_sha(i * 100 + k), captured_at=f"t{i}-{k}"))
        except Exception as e:  # noqa: BLE001 — se reporta abajo
            errores.append(e)

    ths = [threading.Thread(target=_sellar, args=(i,)) for i in range(hilos)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert not errores
    total = hilos * por_hilo
    rep = _sin_huecos_ni_duplicados(p, total, pub)
    assert rep.authenticated
    assert sorted(e["seq"] for e in devueltas) == list(range(total))   # cada append devolvió un eslabón distinto


def test_objeto_rancio_lee_la_cola_de_otro_objeto(tmp_path):
    # Dos objetos alternando: cada uno debe ver lo que agregó el otro (cola nueva), no su vista vieja.
    p = tmp_path / "a.jsonl"
    a, b = P.EvidenceLedger(p), P.EvidenceLedger(p)
    for i in range(10):
        e = (a if i % 3 else b).append(sha256=_sha(i), captured_at=f"t{i}")
        assert e["seq"] == i
    _sin_huecos_ni_duplicados(p, 10)
    a.append(sha256=_sha(99), captured_at="t99")
    assert len(a) == 11 and a.entries() == P.EvidenceLedger(p).entries()


# ---- escritores externos entre dos appends -----------------------------------------------------------------
def test_escritor_de_otro_proceso_entre_dos_appends(tmp_path):
    p = tmp_path / "x.jsonl"
    led = _cadena(p, 2, "padre")
    codigo = (
        "import sys, talos, talos.provenance as P\n"
        "assert talos.__file__.startswith(sys.argv[2]), talos.__file__\n"
        "led = P.EvidenceLedger(sys.argv[1])\n"
        "for i in range(3):\n"
        "    led.append(sha256=str(i).rjust(64, 'f'), captured_at='hijo')\n"
    )
    env = dict(os.environ, PYTHONPATH=str(RAIZ))
    r = subprocess.run([sys.executable, "-c", codigo, str(p), str(RAIZ)], env=env, capture_output=True,
                       text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    e = led.append(sha256=_sha(7), captured_at="padre-otra-vez")
    ref = P.EvidenceLedger(p).entries()
    assert e["seq"] == 5 and e["prev"] == ref[4]["entry_hash"]          # enlaza con lo que escribió el hijo
    _sin_huecos_ni_duplicados(p, 6)


def test_bytes_externos_entre_appends_basura_y_dict_ajeno(tmp_path):
    p = tmp_path / "b.jsonl"
    led = _cadena(p, 3, "b")
    with open(p, "a", encoding="utf-8") as fh:                           # otra herramienta, en modo texto
        fh.write("no es json\n" + json.dumps({"foo": 1}) + "\n")
    e = led.append(sha256=_sha(3), captured_at="t3")
    assert e["seq"] == 3 and len(led) == 4
    assert led.entries() == P.EvidenceLedger(p).entries()
    rep = P.verify_file(p)
    assert not rep.ok and rep.count == 4                                 # basura reportada, sin cascada
    assert all("se omite y se sigue" in x["reason"] for x in rep.problems)


# ---- cola desgarrada ---------------------------------------------------------------------------------------
def test_cola_desgarrada_entre_appends_del_mismo_objeto(tmp_path):
    p = tmp_path / "t.jsonl"
    led = _cadena(p, 2, "t")
    e1 = led.entries()[-1]
    with open(p, "ab") as fh:
        fh.write(b'{"seq": 2, "url": "https://p/jos\xc3')                # corte a mitad, sin '\n'
    e = led.append(sha256=_sha(2), captured_at="t2")
    assert e["seq"] == 2 and e["prev"] == e1["entry_hash"]
    lineas = p.read_bytes().split(b"\n")
    assert lineas[2].startswith(b'{"seq": 2, "url": "https://p/jos\xc3') and lineas[3].startswith(b'{"seq": 2,')
    rep = P.verify_file(p)
    assert rep.count == 3 and len(rep.problems) == 1 and "corrupta" in rep.problems[0]["reason"]
    e = led.append(sha256=_sha(3), captured_at="t3")                     # y sigue append-able por la vía rápida
    assert e["seq"] == 3


def test_entrada_completa_sin_salto_final_queda_provisional_y_se_confirma(tmp_path):
    # Una línea JSON válida sin '\n' (otro escritor que cortó justo antes del salto) cuenta como entrada, igual que
    # en una relectura completa; el siguiente append la cierra con su separador y la cadena sigue íntegra.
    p = tmp_path / "s.jsonl"
    a = _cadena(p, 2, "s")
    b = P.EvidenceLedger(p)
    b.append(sha256=_sha(2), captured_at="t2")
    datos = p.read_bytes()
    with open(p, "r+b") as fh:                                           # quitar el salto final en el sitio
        fh.truncate(len(datos.rstrip(b"\r\n")))
    e = a.append(sha256=_sha(3), captured_at="t3")
    assert e["seq"] == 3 and e["prev"] == b.entries()[-2]["entry_hash"]   # entries() lee el disco: ya incluye a ``e``
    _sin_huecos_ni_duplicados(p, 4)
    with open(p, "ab") as fh:                                            # ahora por la vía incremental
        fh.write(datos.split(b"\n")[2].rstrip(b"\r").replace(b'"seq": 2', b'"seq": 9'))   # dict sin salto
    e = a.append(sha256=_sha(4), captured_at="t4")
    assert a.entries() == P.EvidenceLedger(p).entries()
    assert e["seq"] == 5 and e["prev"] == a.entries()[4]["entry_hash"]


def test_limite_reescritura_en_el_medio_no_se_relee_pero_verify_la_detecta(tmp_path):
    # Límite documentado del caché: lo anterior a los últimos 4 KiB parseados se da por inmutable (append-only).
    # Una manipulación en el medio que no cambia el tamaño no se relee, pero sigue siendo evidente para verify_file.
    p = tmp_path / "m.jsonl"
    led = _cadena(p, 40, "m")
    datos = p.read_bytes()
    assert len(datos) > 3 * P._TAIL_SIG_BYTES
    i = datos.index(b'"sha256": "') + 20
    with open(p, "r+b") as fh:
        fh.seek(i)
        fh.write(b"f")                                                   # altera la entrada 0 en el sitio
    e = led.append(sha256=_sha(40), captured_at="t40")
    assert e["seq"] == 40
    rep = P.verify_file(p)
    assert not rep.ok and any("entry_hash no coincide" in x["reason"] for x in rep.problems)


# ---- truncado y reemplazo ----------------------------------------------------------------------------------
def test_truncado_en_el_sitio_recarga(tmp_path):
    p = tmp_path / "tr.jsonl"
    led = _cadena(p, 5, "tr")
    lineas = p.read_bytes().split(b"\n")
    with open(p, "r+b") as fh:
        fh.truncate(len(b"\n".join(lineas[:2])) + 1)                     # queda con 2 entradas
    e = led.append(sha256=_sha(5), captured_at="t5")
    assert e["seq"] == 2 and e["prev"] == json.loads(lineas[1])["entry_hash"]
    _sin_huecos_ni_duplicados(p, 3)


def test_reescrito_mas_largo_en_el_sitio_recarga(tmp_path):
    p = tmp_path / "re.jsonl"
    led = _cadena(p, 3, "re")
    otra = _cadena(tmp_path / "otra.jsonl", 6, "otra-cadena")
    fid = os.stat(p).st_ino
    p.write_bytes((tmp_path / "otra.jsonl").read_bytes())               # trunca y reescribe: mismo id, más largo
    assert os.stat(p).st_ino == fid
    e = led.append(sha256=_sha(6), captured_at="t6")
    assert e["seq"] == 6 and e["prev"] == otra.head
    _sin_huecos_ni_duplicados(p, 7)


def test_reemplazo_del_mismo_tamano_por_rename_recarga(tmp_path):
    p = tmp_path / "rp.jsonl"
    led = _cadena(p, 4, "aaaa")
    otra = _cadena(tmp_path / "nueva.jsonl", 4, "bbbb")
    assert (tmp_path / "nueva.jsonl").stat().st_size == p.stat().st_size
    os.replace(tmp_path / "nueva.jsonl", p)                              # otro archivo (id distinto), mismo tamaño
    e = led.append(sha256=_sha(4), captured_at="t4")
    assert e["prev"] == otra.head and e["seq"] == 4
    _sin_huecos_ni_duplicados(p, 5)


def test_reescritura_mismo_tamano_y_mismo_mtime_se_detecta_por_contenido(tmp_path):
    # Granularidad de mtime: una reescritura del mismo tamaño dentro del mismo tic es indistinguible por stat
    # (mismo id, tamaño y mtime_ns: se restaura a propósito). El caché la detecta por los últimos bytes.
    p = tmp_path / "mt.jsonl"
    led = _cadena(p, 4, "aaaa")
    otra = _cadena(tmp_path / "b.jsonl", 4, "bbbb")
    nuevo = (tmp_path / "b.jsonl").read_bytes()
    st0 = os.stat(p)
    assert len(nuevo) == st0.st_size
    with open(p, "r+b") as fh:                                           # en el sitio: sin truncar, mismo id
        fh.write(nuevo)
    os.utime(p, ns=(st0.st_atime_ns, st0.st_mtime_ns))
    st1 = os.stat(p)
    assert (st1.st_ino, st1.st_size, st1.st_mtime_ns) == (st0.st_ino, st0.st_size, st0.st_mtime_ns)
    e = led.append(sha256=_sha(4), captured_at="t4")
    assert e["prev"] == otra.head
    _sin_huecos_ni_duplicados(p, 5)


def test_archivo_borrado_reinicia_la_cadena(tmp_path):
    p = tmp_path / "del.jsonl"
    led = _cadena(p, 3, "d")
    p.unlink()
    e = led.append(sha256=_sha(0), captured_at="t0")
    assert e["seq"] == 0 and e["prev"] == P.GENESIS and len(led) == 1
    _sin_huecos_ni_duplicados(p, 1)


# ---- formato, aperturas y relectura -------------------------------------------------------------------------
def test_formato_identico_al_modo_texto(tmp_path):
    # Los bytes son los de antes: JSON sin ordenar claves, ensure_ascii=False y fin de línea del sistema.
    p = tmp_path / "f.jsonl"
    led = P.EvidenceLedger(p)
    e0 = led.append(sha256=_sha(0), url="https://p/josé", captured_at="t0", meta={"ñ": 1})
    e1 = led.append(sha256=_sha(1), captured_at="t1")
    esperado = "".join(json.dumps(e, ensure_ascii=False, default=str) + os.linesep for e in (e0, e1))
    assert p.read_bytes() == esperado.encode("utf-8")


def test_una_sola_apertura_y_sin_releer_lo_viejo(tmp_path, monkeypatch):
    p = tmp_path / "o.jsonl"
    led = _cadena(p, 200, "o")
    assert p.stat().st_size > 10 * P._TAIL_SIG_BYTES
    aperturas, parseado = [], []
    real_open, real_parse = open, P.EvidenceLedger._parse

    def _open(*a, **k):
        aperturas.append(a[0])
        return real_open(*a, **k)

    def _parse(data):
        parseado.append(len(data))
        return real_parse(data)

    monkeypatch.setattr(P, "open", _open, raising=False)
    monkeypatch.setattr(P.EvidenceLedger, "_parse", staticmethod(_parse))
    e = led.append(sha256=_sha(200), captured_at="t200")
    assert e["seq"] == 200
    assert len(aperturas) == 1                                           # antes: 3 aperturas + exists/stat
    assert sum(parseado) == 0                                            # nada nuevo que parsear: no relee


def test_corte_a_mitad_del_write_invalida_el_cache(tmp_path, monkeypatch):
    # Un write que deja la línea a medias (disco lleno, corte) y lanza: el caché ya no es fiable. El próximo append
    # relee desde cero, aísla el fragmento con su separador y la cadena sigue contigua.
    p = tmp_path / "w.jsonl"
    led = _cadena(p, 3, "w")
    real_open = open

    class _Corta:
        def __init__(self, fh):
            self.fh = fh

        def __getattr__(self, k):
            return getattr(self.fh, k)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self.fh.__exit__(*a)

        def write(self, b):
            self.fh.write(b[: len(b) // 2])
            self.fh.flush()
            raise OSError("disco lleno (simulado)")

    monkeypatch.setattr(P, "open", lambda *a, **k: _Corta(real_open(*a, **k)), raising=False)
    with pytest.raises(OSError):
        led.append(sha256=_sha(3), captured_at="t3")
    monkeypatch.undo()
    assert led._fid is None
    e = led.append(sha256=_sha(4), captured_at="t4")
    assert e["seq"] == 3 and led.entries() == P.EvidenceLedger(p).entries()
    rep = P.verify_file(p)
    assert rep.count == 4 and len(rep.problems) == 1 and "corrupta" in rep.problems[0]["reason"]


def test_escritura_ajena_durante_el_append_invalida_el_cache(tmp_path, monkeypatch):
    # Otro proceso que escribe ENTRE la lectura y el write (concurrencia entre procesos: no soportada) no debe dejar
    # el caché desalineado: el tamaño final no cuadra, se descarta y el próximo append relee desde cero.
    p = tmp_path / "z.jsonl"
    led = _cadena(p, 2, "z")
    real_build = P.EvidenceLedger._build

    def _build(self, *a):
        with open(p, "ab") as fh:
            fh.write(json.dumps({"entry_hash": "a" * 64}).encode() + b"\n")
        return real_build(self, *a)

    monkeypatch.setattr(P.EvidenceLedger, "_build", _build)
    led.append(sha256=_sha(2), captured_at="t2")
    monkeypatch.undo()
    assert led._fid is None
    e = led.append(sha256=_sha(3), captured_at="t3")
    ref = P.EvidenceLedger(p).entries()
    assert led.entries() == ref and (e["seq"], e["prev"]) == (len(ref) - 1, ref[-2]["entry_hash"])


def test_firma_fallida_no_crea_el_archivo(tmp_path):
    p = tmp_path / "nf.jsonl"
    led = P.EvidenceLedger(p, private_pem=b"no es una clave")
    with pytest.raises(ValueError):                                      # PEM inválido (cryptography)
        led.append(sha256=_sha(0), captured_at="t0")
    assert not p.exists()


def test_separadores_unicode_en_meta_no_rompen_la_cadena(tmp_path):
    # Antes ``splitlines()`` cortaba la línea en U+2028/U+2029/U+0085 (json.dumps los deja crudos): la entrada se
    # perdía al releer y el siguiente append duplicaba seq/prev. Ahora se parte solo en b'\n', como verify_file.
    p = tmp_path / "u.jsonl"
    led = P.EvidenceLedger(p)
    led.append(sha256=_sha(0), captured_at="t0", meta={"texto": "a b c\x85d"})
    led.append(sha256=_sha(1), captured_at="t1", url="http://127.0.0.1/ ")
    nuevo = P.EvidenceLedger(p)                                           # relectura completa
    assert len(nuevo) == 2
    nuevo.append(sha256=_sha(2), captured_at="t2")
    _sin_huecos_ni_duplicados(p, 3)


def test_cr_suelto_sigue_separando_como_antes(tmp_path):
    # Tolerancia de siempre (``read_text`` con saltos universales): un '\r' suelto entre dos entradas las separa,
    # tanto en la relectura completa como por la vía incremental del caché.
    p = tmp_path / "cr.jsonl"
    a = _cadena(p, 1, "cr")
    b = P.EvidenceLedger(tmp_path / "otra.jsonl")
    e_b = b.append(sha256=_sha(9), captured_at="t9")
    with open(p, "ab") as fh:
        fh.write(json.dumps(e_b).encode() + b"\r" + json.dumps({"entry_hash": "f" * 64}).encode() + b"\n")
    e = a.append(sha256=_sha(1), captured_at="t1")
    assert e["seq"] == 3 and e["prev"] == "f" * 64
    assert a.entries() == P.EvidenceLedger(p).entries()


# ---- diferencial: el caché siempre coincide con una relectura completa ---------------------------------------
def test_diferencial_contra_relectura_completa(tmp_path):
    rnd = random.Random(20261020)
    p = tmp_path / "dif.jsonl"
    a, b = P.EvidenceLedger(p), P.EvidenceLedger(p)
    sellos = 0
    for paso in range(400):
        op = rnd.random()
        datos = p.read_bytes() if p.exists() else b""
        if op < 0.45 or not datos:
            led = a if rnd.random() < 0.6 else b
            ref = P.EvidenceLedger(p)                                    # relectura completa = la verdad
            antes = ref.entries()                                        # entries() lee del disco: tomarlo antes
            e = led.append(sha256=_sha(paso), captured_at=f"t{paso}", meta={"p": paso})
            assert (e["seq"], e["prev"]) == (len(ref), ref.head), paso
            assert led.entries() == antes + [e], paso
            sellos += 1
        elif op < 0.55:                                                  # línea válida de otro escritor
            ajeno = {"seq": 0, "entry_hash": f"{paso}".rjust(64, "e")}
            with open(p, "ab") as fh:
                fh.write(json.dumps(ajeno).encode() + (b"\n" if rnd.random() < 0.7 else b""))
        elif op < 0.65:                                                  # cola desgarrada
            with open(p, "ab") as fh:
                fh.write(b'{"seq": 1, "entry_ha' + bytes([0xc3]) * rnd.randint(0, 1))
        elif op < 0.72:                                                  # truncado a un byte cualquiera
            with open(p, "r+b") as fh:
                fh.truncate(rnd.randint(0, len(datos)))
        elif op < 0.80:                                                  # truncado a un fin de línea
            cortes = [i + 1 for i, c in enumerate(datos) if c == 0x0A]
            with open(p, "r+b") as fh:
                fh.truncate(rnd.choice(cortes) if cortes else 0)
        elif op < 0.86:                                                  # reemplazo por otro archivo
            tmp = tmp_path / "rep.tmp"
            lineas = datos.split(b"\n")
            rnd.shuffle(lineas)
            tmp.write_bytes(b"\n".join(lineas))
            os.replace(tmp, p)
        elif op < 0.92:                                                  # reescritura en el sitio, mismo tamaño
            if len(datos) > 10:
                i = rnd.randrange(max(0, len(datos) - 600), len(datos))
                with open(p, "r+b") as fh:
                    fh.seek(i)
                    fh.write(b"X")
        elif op < 0.96:
            p.unlink()
        else:                                                            # basura con salto
            with open(p, "ab") as fh:
                fh.write(b"basura\r\n")
    assert sellos > 100


def test_linea_con_anidacion_patologica_se_salta_como_corrupta(tmp_path):
    # Una línea JSON con anidación muy profunda hace que json.loads lance RecursionError: debe tratarse como línea
    # corrupta (se salta y se sigue), no tumbar la relectura del registro ni la verificación del tercero.
    p = tmp_path / "ev.jsonl"
    _cadena(p, 2, "a")
    with open(p, "ab") as fh:
        fh.write(b"[" * 200_000 + b"]" * 200_000 + b"\n")
    led = P.EvidenceLedger(p)                    # relectura completa: no lanza
    assert len(led) == 2
    led.append(sha256=_sha(9), captured_at="2026-10-20T00:01:00Z", url="http://127.0.0.1/a")
    assert len(P.EvidenceLedger(p)) == 3
    rep = P.verify_file(p)
    assert rep.count == 3 and not rep.ok         # la línea basura se reporta, las 3 entradas verifican
    assert any("corrupta" in pr["reason"] for pr in rep.problems)
