"""Sellado de tiempo RFC 3161 del registro de evidencia (opt-in, extra [tsa]) contra una TSA LOCAL (127.0.0.1,
``openssl ts -reply``, PKI propia de prueba). Cubre: token válido, sellado automático cada N, imprint de otra
entrada, token manipulado, nonce distinto, certificado no confiable, TSA caída (no tumba la corrida y queda
registrado), reloj local adelantado, carrera de dos selladores y que sin ``tsa_roots`` nada cambia."""
import base64
import hashlib
import json
import logging
import threading
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("rfc3161_client")
from _tsa_local import PKI, LocalTSA, openssl_path, puerto_cerrado  # noqa: E402

from talos import provenance as P  # noqa: E402
from talos.config import Config  # noqa: E402
from talos.tsa import request_token  # noqa: E402

if not openssl_path():
    pytest.skip("sin openssl para la TSA local", allow_module_level=True)


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    return PKI(tmp_path_factory.mktemp("pki"))


@pytest.fixture(scope="module")
def tsa(pki):
    with LocalTSA(pki) as t:
        yield t


@pytest.fixture(autouse=True)
def _sin_alterar(tsa):
    tsa.alterar = None
    yield
    tsa.alterar = None


def _sha(i) -> str:
    return hashlib.sha256(f"pieza-{i}".encode()).hexdigest()


def _ahora() -> str:
    return datetime.now(timezone.utc).isoformat()


def _llenar(led, n, desde=0):
    for i in range(desde, desde + n):
        led.append(sha256=_sha(i), url=f"https://ejemplo.invalid/{i}", captured_at=_ahora())


def _lineas(path: Path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _sello_manual(led, canonical_para_token: bytes, url: str, stamped: str, seq: int, **cambios):
    """Agrega una entrada de sello ESTRUCTURALMENTE válida (la cadena la acepta) con un token pedido sobre
    ``canonical_para_token`` — para los casos de token ajeno/manipulado."""
    tok = request_token(canonical_para_token, url)
    info = {"stamped": stamped, "stamped_seq": seq, "hash_alg": "sha256", "tsr": tok["tsr"], "nonce": tok["nonce"]}
    info.update(cambios)
    der = base64.b64decode(info["tsr"])
    return led._append(sha256=hashlib.sha256(der).hexdigest(), url=url, captured_at=tok["gen_time"],
                       meta={"tsa": info})


# ---- token válido ------------------------------------------------------------------------------------------
def test_token_valido_ancla_la_cadena_hasta_la_cabeza(tmp_path, pki, tsa):
    priv, pub = P.generate_keypair()
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, private_pem=priv, tsa_url=tsa.url)
    _llenar(led, 4)
    sello = led.timestamp()
    assert sello is not None and "tsr" in sello["meta"]["tsa"] and "error" not in sello["meta"]["tsa"]
    assert sello["meta"]["tsa"]["stamped_seq"] == 3 and sello["prev"] == sello["meta"]["tsa"]["stamped"]
    _llenar(led, 2, desde=4)                                  # cola posterior: sin sello

    rep = P.verify_file(path, pub, tsa_roots=[pki.root_pem])
    assert rep.ok and rep.authenticated, rep.problems         # el sello va firmado y encadenado como las demás
    assert rep.timestamped_upto == 3 and rep.count == 7
    assert rep.timestamped_at == sello["captured_at"]
    assert rep.timestamps == [{"index": 4, "stamped_seq": 3, "ok": True, "reason": "", "gen_time": rep.timestamped_at,
                               "tsa": tsa.url, "tsa_name": rep.timestamps[0]["tsa_name"]}]
    # El imprint ES el entry_hash de la entrada sellada (un tercero lo comprueba con openssl ts -verify -digest).
    from rfc3161_client import decode_timestamp_response
    tsr = decode_timestamp_response(base64.b64decode(sello["meta"]["tsa"]["tsr"]))
    assert tsr.tst_info.message_imprint.message.hex() == led.entries()[3]["entry_hash"]
    assert str(tsr.tst_info.nonce) == sello["meta"]["tsa"]["nonce"]


def test_tsa_con_set_de_certificados_desordenado(tmp_path_factory, tmp_path):
    """Interoperabilidad (hallada con la TSA de DigiCert, 2026-10-20): una respuesta con el SET OF certificates
    fuera del orden DER. rfc3161-client la rechaza tal cual; Talos la verifica reordenando SOLO ese conjunto (fuera
    de la firma) y guarda los bytes ORIGINALES de la TSA."""
    from rfc3161_client import decode_timestamp_response

    from talos.tsa import sort_certificate_set
    pki2 = PKI(tmp_path_factory.mktemp("pki_desordenada"), set_ordenado=False)
    with LocalTSA(pki2) as t2:
        path = tmp_path / "l.jsonl"
        led = P.EvidenceLedger(path, tsa_url=t2.url)
        _llenar(led, 2)
        sello = led.timestamp()
    assert "tsr" in sello["meta"]["tsa"], sello["meta"]["tsa"].get("error")
    original = base64.b64decode(sello["meta"]["tsa"]["tsr"])
    with pytest.raises(ValueError, match="InvalidSetOrdering"):
        decode_timestamp_response(original)                   # se guardó lo que mandó la TSA, sin tocar
    ordenada = sort_certificate_set(original)
    assert ordenada is not None and len(ordenada) == len(original) and ordenada != original
    assert sorted(ordenada) == sorted(original)               # mismos bytes, otro orden
    assert sort_certificate_set(ordenada) is None             # ya en orden: nada que hacer
    rep = P.verify_file(path, tsa_roots=pki2.root_pem)
    assert rep.ok and rep.timestamped_upto == 1, rep.problems
    assert not P.verify_file(path, tsa_roots=pki2.ajena_pem).ok     # reordenar no regala confianza


def test_sort_certificate_set_no_toca_lo_que_no_reconoce():
    from talos.tsa import sort_certificate_set
    for basura in (b"", bytes([0x30]), bytes([0x30, 0x80, 0, 0]), bytes([0x30, 3, 2, 1, 0]), b"no soy DER" * 10):
        assert sort_certificate_set(basura) is None


def test_un_tercero_verifica_el_token_con_openssl(tmp_path, pki, tsa):
    """Interoperabilidad: el mismo token, extraído del registro, verifica con ``openssl ts -verify -digest``."""
    import subprocess
    led = P.EvidenceLedger(tmp_path / "l.jsonl", tsa_url=tsa.url)
    _llenar(led, 2)
    sello = led.timestamp()
    tsr = tmp_path / "s.tsr"
    tsr.write_bytes(base64.b64decode(sello["meta"]["tsa"]["tsr"]))
    ca = tmp_path / "ca.pem"
    ca.write_bytes(pki.root_pem + pki.inter_pem)
    r = subprocess.run([openssl_path(), "ts", "-verify", "-digest", sello["meta"]["tsa"]["stamped"], "-in", str(tsr),
                        "-CAfile", str(ca)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and "Verification: OK" in r.stdout, r.stdout + r.stderr


def test_sin_tsa_roots_no_se_mira_el_sello_y_nada_cambia(tmp_path, tsa):
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, tsa_url=tsa.url)
    _llenar(led, 2)
    led.timestamp()
    rep = P.verify_file(path)
    assert rep.ok and rep.count == 3
    assert rep.timestamps == [] and rep.timestamped_upto is None and rep.timestamped_at is None


def test_sin_tsa_el_registro_es_identico_a_antes(tmp_path):
    """Opt-in: sin tsa_url el append no pide nada ni agrega entradas; mismos bytes que un registro de siempre."""
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    la, lb = P.EvidenceLedger(a), P.EvidenceLedger(b, tsa_every=1)     # tsa_every sin URL: inerte
    for led in (la, lb):
        for i in range(3):
            led.append(sha256=_sha(i), url="u", captured_at="2026-01-01T00:00:00+00:00")
    assert a.read_bytes() == b.read_bytes() and len(_lineas(a)) == 3


# ---- automático cada N ------------------------------------------------------------------------------------
def test_sella_cada_n_entradas(tmp_path, pki, tsa):
    path = tmp_path / "l.jsonl"
    antes = tsa.peticiones
    led = P.EvidenceLedger(path, tsa_url=tsa.url, tsa_every=3)
    _llenar(led, 7)
    tipos = ["S" if P.is_timestamp_entry(e) else "e" for e in _lineas(path)]
    assert tipos == ["e", "e", "e", "S", "e", "e", "e", "S", "e"]
    assert tsa.peticiones - antes == 2
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert rep.ok and rep.timestamped_upto == 6 and [t["stamped_seq"] for t in rep.timestamps] == [2, 6]


def test_dos_selladores_a_la_vez_no_sellan_dos_veces_la_misma_cola(tmp_path, pki, tsa):
    """Carrera: N hilos con su propio EvidenceLedger del mismo archivo y tsa_every=5. Sin el candado de sellado por
    archivo, dos hilos que cruzan el umbral a la vez piden dos tokens sobre la misma cabeza."""
    path = tmp_path / "l.jsonl"
    hilos, por_hilo = 4, 15
    barrera = threading.Barrier(hilos)
    errores = []

    def trabajo(k):
        led = P.EvidenceLedger(path, tsa_url=tsa.url, tsa_every=5)
        barrera.wait()
        try:
            for i in range(por_hilo):
                led.append(sha256=_sha(f"{k}-{i}"), url="u", captured_at=_ahora())
        except Exception as e:  # noqa: BLE001
            errores.append(e)

    ts = [threading.Thread(target=trabajo, args=(k,)) for k in range(hilos)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    assert not errores
    lineas = _lineas(path)
    sellos = [e for e in lineas if P.is_timestamp_entry(e)]
    assert len(lineas) - len(sellos) == hilos * por_hilo
    sellados = [s["meta"]["tsa"]["stamped"] for s in sellos]
    assert len(sellados) == len(set(sellados)) and len(sellos) >= 1     # ninguna cabeza sellada dos veces
    assert all("tsr" in s["meta"]["tsa"] for s in sellos)
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert rep.ok, rep.problems


def test_el_sello_no_rompe_el_cache_de_otro_objeto(tmp_path, pki, tsa):
    path = tmp_path / "l.jsonl"
    a = P.EvidenceLedger(path)
    b = P.EvidenceLedger(path, tsa_url=tsa.url)
    _llenar(a, 2)
    b.timestamp()                                              # b escribe el sello por detrás de a
    _llenar(a, 2, desde=2)                                     # a ve la cola nueva y enlaza bien
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert rep.ok and rep.count == 5 and rep.timestamped_upto == 1


# ---- manipulación ------------------------------------------------------------------------------------------
def test_imprint_alterado_token_de_otra_entrada(tmp_path, pki, tsa):
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path)
    _llenar(led, 3)
    cab = led.entries()[-1]
    _sello_manual(led, b"otro contenido", tsa.url, cab["entry_hash"], cab["seq"])
    assert P.verify_file(path).ok                              # la cadena en sí está intacta
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert not rep.ok and rep.timestamped_upto is None
    assert any("imprint distinto" in p["reason"] for p in rep.problems), rep.problems


def test_imprint_alterado_entrada_reescrita_tras_sellar(tmp_path, pki, tsa):
    """Quien reescribe (y re-encadena) entradas ya selladas no puede rehacer el token: el sello no casa."""
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, tsa_url=tsa.url)
    _llenar(led, 3)
    led.timestamp()
    lineas = _lineas(path)
    nueva = P.EvidenceLedger(tmp_path / "re.jsonl")           # el operador rehace la cadena con otra fecha
    for e in lineas[:3]:
        nueva.append(sha256=e["sha256"], url=e["url"], captured_at="2020-01-01T00:00:00+00:00", meta=e["meta"])
    nueva._append(sha256=lineas[3]["sha256"], url=lineas[3]["url"], captured_at=lineas[3]["captured_at"],
                  meta=lineas[3]["meta"])
    assert P.verify_file(tmp_path / "re.jsonl").ok             # sin la TSA, la cadena reescrita «verifica»
    rep = P.verify_file(tmp_path / "re.jsonl", tsa_roots=pki.root_pem)
    assert not rep.ok and rep.timestamped_upto is None
    assert any("no está en la cadena" in p["reason"] for p in rep.problems), rep.problems


def test_token_manipulado_falla_la_firma(tmp_path, pki, tsa):
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path)
    _llenar(led, 2)
    cab = led.entries()[-1]
    canonical = P._canonical({k: cab.get(k) for k in P._CONTENT_KEYS})
    tok = request_token(canonical, tsa.url)
    der = bytearray(base64.b64decode(tok["tsr"]))
    # un byte del genTime (dentro del TSTInfo firmado): '2' → '1' en el año
    i = der.find(b"20", len(der) // 3)
    der[i + 1] ^= 0x01
    tsr = base64.b64encode(bytes(der)).decode()
    led._append(sha256=hashlib.sha256(bytes(der)).hexdigest(), url=tsa.url, captured_at=tok["gen_time"],
                meta={"tsa": {"stamped": cab["entry_hash"], "stamped_seq": cab["seq"], "hash_alg": "sha256",
                              "tsr": tsr, "nonce": tok["nonce"]}})
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert not rep.ok and rep.timestamped_upto is None, rep.timestamps
    assert any(p["reason"].startswith("sello de tiempo inválido") for p in rep.problems)


def test_nonce_registrado_distinto_del_token(tmp_path, pki, tsa):
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path)
    _llenar(led, 2)
    cab = led.entries()[-1]
    canonical = P._canonical({k: cab.get(k) for k in P._CONTENT_KEYS})
    _sello_manual(led, canonical, tsa.url, cab["entry_hash"], cab["seq"], nonce="12345")
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert not rep.ok and any("nonce" in p["reason"] for p in rep.problems), rep.problems


def test_certificado_no_confiable(tmp_path, pki, tsa):
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, tsa_url=tsa.url)
    _llenar(led, 2)
    led.timestamp()
    rep = P.verify_file(path, tsa_roots=[pki.ajena_pem])      # otra raíz: la TSA local no le debe nada
    assert not rep.ok and rep.timestamped_upto is None
    assert any("no confiable" in p["reason"] for p in rep.problems), rep.problems
    # Ni el certificado de la propia TSA como «raíz» basta: hace falta la cadena hasta una raíz dada.
    rep2 = P.verify_file(path, tsa_roots=[pki.tsa_pem])
    assert not rep2.ok
    # Con la raíz correcta, en archivo PEM o como objeto x509, verifica.
    (tmp_path / "root.pem").write_bytes(pki.root_pem)
    assert P.verify_file(path, tsa_roots=tmp_path / "root.pem").ok
    assert P.verify_file(path, tsa_roots=[pki.root]).ok


def test_reloj_local_adelantado_se_detecta(tmp_path, pki, tsa):
    """La entrada dice capturarse mañana, pero un token de hoy prueba que ya existía: fecha imposible."""
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, tsa_url=tsa.url)
    led.append(sha256=_sha(0), url="u", captured_at=_ahora())
    manana = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    led.append(sha256=_sha(1), url="u", captured_at=manana)
    led.timestamp()
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert not rep.ok
    malos = [p for p in rep.problems if "posterior al sello" in p["reason"]]
    assert [p["index"] for p in malos] == [1]
    assert rep.timestamped_upto == 1                          # el token en sí es válido: sí ancla la cadena


def test_la_cota_de_fecha_es_el_token_mas_temprano_que_cubre_la_entrada(tmp_path, pki, tsa):
    """Entrada 0 con captured_at ~2,5 s en el futuro. El token X (sobre la entrada 2, pedido YA) la cubre por los
    enlaces prev y la contradice; un token Y posterior sobre la propia entrada 0 no la contradice. Mirar solo el
    token «suyo» (Y) la dejaría pasar: la cota es el genTime más temprano de los que la cubren."""
    import time
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, tsa_url=tsa.url)
    led.append(sha256=_sha(0), url="u", captured_at=(datetime.now(timezone.utc) + timedelta(seconds=2.5)).isoformat())
    _llenar(led, 2, desde=1)
    led.timestamp()                                            # X: stamped_seq 2, genTime ≈ ahora
    time.sleep(1.6)
    e0 = led.entries()[0]
    _sello_manual(led, P._canonical({k: e0.get(k) for k in P._CONTENT_KEYS}), tsa.url, e0["entry_hash"], 0)   # Y
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert all(t["ok"] for t in rep.timestamps) and len(rep.timestamps) == 2
    assert [p["index"] for p in rep.problems] == [0], rep.problems
    assert "entrada 3" in rep.problems[0]["reason"]            # la cota la puso X (el sello en el índice 3)


def test_sello_tardio_de_una_entrada_vieja_no_es_problema(tmp_path, pki, tsa):
    """Un token posterior con stamped_seq menor (p. ej. sellos pedidos en paralelo) no es manipulación."""
    import time
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, tsa_url=tsa.url)
    _llenar(led, 3)
    led.timestamp()                                            # sobre la entrada 2
    time.sleep(1.1)
    e1 = led.entries()[1]
    _sello_manual(led, P._canonical({k: e1.get(k) for k in P._CONTENT_KEYS}), tsa.url, e1["entry_hash"], 1)
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert rep.ok, rep.problems
    assert rep.timestamped_upto == 2 and rep.timestamped_at == rep.timestamps[0]["gen_time"]


# ---- TSA caída / respuesta inválida ------------------------------------------------------------------------
def test_tsa_caida_no_tumba_la_corrida_y_queda_registrado(tmp_path, pki, caplog):
    path = tmp_path / "l.jsonl"
    url = puerto_cerrado()
    led = P.EvidenceLedger(path, tsa_url=url, tsa_every=2, tsa_timeout=3)
    with caplog.at_level(logging.WARNING, logger="talos.provenance"):
        _llenar(led, 3)                                       # no lanza
    lineas = _lineas(path)
    assert [P.is_timestamp_entry(e) for e in lineas] == [False, False, True, False]
    intento = lineas[2]["meta"]["tsa"]
    assert "error" in intento and "tsr" not in intento and intento["stamped_seq"] == 1
    assert any("sellado de tiempo RFC 3161 fallido" in r.getMessage() for r in caplog.records)
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert rep.ok and rep.timestamped_upto is None             # un intento fallido no es manipulación…
    assert rep.timestamps[0]["attempt_failed"] is True         # …pero se informa


def test_tsa_caida_en_la_ruta_de_talos(tmp_path):
    """seal_evidence (la ruta de las corridas) con la TSA caída: la evidencia se sella igual."""
    cfg = Config(provenance_ledger=tmp_path / "l.jsonl", provenance_tsa_url=puerto_cerrado(), provenance_tsa_every=1)
    t = types.SimpleNamespace(config=cfg)
    ev = types.SimpleNamespace(sha256=_sha(0), url="https://ejemplo.invalid/", captured_at=_ahora())
    assert P.seal_evidence(t, ev, meta={"q": 1}) is True
    lineas = _lineas(tmp_path / "l.jsonl")
    assert len(lineas) == 2 and lineas[0]["sha256"] == _sha(0) and "error" in lineas[1]["meta"]["tsa"]
    with pytest.raises(P.ProvenanceError):
        P.seal_timestamp(types.SimpleNamespace(config=Config(provenance_ledger=tmp_path / "x.jsonl")))


def test_respuesta_basura_de_la_tsa_queda_como_intento(tmp_path, tsa):
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, tsa_url=tsa.url)
    _llenar(led, 1)
    tsa.alterar = lambda b: b"no soy DER"
    sello = led.timestamp()
    assert "ilegible" in sello["meta"]["tsa"]["error"] and "tsr" not in sello["meta"]["tsa"]


def test_a_la_tsa_solo_le_llega_el_hash(tmp_path, tsa):
    """Privacidad: el canónico lleva URL y meta (p. ej. el documento consultado); a la TSA solo le llega su
    SHA-256 (messageImprint), nunca el contenido."""
    led = P.EvidenceLedger(tmp_path / "l.jsonl", tsa_url=tsa.url)
    led.append(sha256=_sha(0), url="https://ejemplo.invalid/consulta?doc=SINTETICO-777", captured_at=_ahora(),
               meta={"query": "SINTETICO-777"})
    led.timestamp()
    q = tsa.ultima_consulta
    assert b"SINTETICO" not in q and b"ejemplo.invalid" not in q
    assert bytes.fromhex(led.entries()[0]["entry_hash"]) in q


def test_egreso_exigido_sin_proxy_no_sale_a_la_tsa(tmp_path, tsa):
    """La petición a la TSA pasa por el egreso de Talos: con require_proxy y sin proxy, fail-closed (no IP
    directa); queda el intento en la cadena y la TSA no recibe nada."""
    antes = tsa.peticiones
    led = P.EvidenceLedger(tmp_path / "l.jsonl", tsa_url=tsa.url, tsa_require_proxy=True)
    _llenar(led, 1)
    s = led.timestamp()
    assert "EgressError" in s["meta"]["tsa"]["error"] and tsa.peticiones == antes


def test_error_registrado_sin_credenciales_del_proxy():
    from talos.tsa import safe_error
    s = safe_error(RuntimeError("Failed to connect to http://usuario:clave@proxy.invalid:3128 x"))
    assert "clave" not in s and "***@proxy.invalid" in s


def test_seal_timestamp_a_pedido_por_config(tmp_path, pki, tsa):
    cfg = Config(provenance_ledger=tmp_path / "l.jsonl", provenance_tsa_url=tsa.url)
    t = types.SimpleNamespace(config=cfg)
    assert P.seal_timestamp(t) is None                        # cadena vacía: nada que sellar
    P.seal_evidence(t, types.SimpleNamespace(sha256=_sha(0), url="u", captured_at=_ahora()))
    assert len(_lineas(tmp_path / "l.jsonl")) == 1             # every=0: no sella solo
    s = P.seal_timestamp(t)
    assert "tsr" in s["meta"]["tsa"]
    assert P.verify_file(tmp_path / "l.jsonl", tsa_roots=pki.root_pem).timestamped_upto == 0


# ---- talos verify-evidence --tsa-roots ---------------------------------------------------------------------
def _verificar_cli(capsys, *argv) -> "tuple[int, str]":
    from talos import cli
    with pytest.raises(SystemExit) as fin:
        cli.main(["verify-evidence", *map(str, argv)])
    return fin.value.code, capsys.readouterr().out


def test_cli_verifica_el_sello_y_dice_hasta_donde_llega(tmp_path, pki, tsa, capsys):
    priv, pub = P.generate_keypair()
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, private_pem=priv, tsa_url=tsa.url)
    _llenar(led, 4)
    led.timestamp()
    _llenar(led, 1, desde=4)
    raiz = tmp_path / "raiz.pem"
    raiz.write_bytes(pki.root_pem)
    codigo, out = _verificar_cli(capsys, path, "--pubkey", pub, "--tsa-roots", raiz)
    assert codigo == 0, out
    assert "las entradas 0..3 existían el" in out

    ajena = tmp_path / "ajena.pem"
    ajena.write_bytes(pki.ajena_pem)
    codigo, out = _verificar_cli(capsys, path, "--pubkey", pub, "--tsa-roots", ajena)
    assert codigo == 1 and "ningún token válido" in out          # otra raíz: el sello no vale, es FALLA

    codigo, out = _verificar_cli(capsys, path, "--pubkey", pub)
    assert codigo == 0 and "sello de tiempo" not in out          # sin --tsa-roots no se miran los sellos


def test_cli_raiz_ilegible_es_falla(tmp_path, tsa, capsys):
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, tsa_url=tsa.url)
    _llenar(led, 1)
    led.timestamp()
    codigo, out = _verificar_cli(capsys, path, "--allow-unsigned", "--tsa-roots", tmp_path / "no-existe.pem")
    assert codigo == 1 and "no se pudo verificar el sello" in out


def test_contenido_alterado_en_la_parte_sellada_no_afirma_fecha(tmp_path, pki, tsa, capsys):
    """El token sigue siendo válido (cubre el entry_hash guardado), pero el contenido de una entrada sellada ya no es
    el que se selló: no se puede decir que lo que hoy se lee existía en esa fecha."""
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, tsa_url=tsa.url)
    _llenar(led, 3)
    led.timestamp()
    lineas = path.read_text(encoding="utf-8").splitlines()
    e = json.loads(lineas[1])
    e["url"] = "https://ejemplo.invalid/alterada"
    lineas[1] = json.dumps(e)
    path.write_text("\n".join(lineas) + "\n", encoding="utf-8")
    rep = P.verify_file(path, tsa_roots=pki.root_pem)
    assert not rep.ok and [t["ok"] for t in rep.timestamps] == [True]
    assert rep.timestamped_upto is None and rep.timestamped_at is None
    raiz = tmp_path / "raiz.pem"
    raiz.write_bytes(pki.root_pem)
    codigo, out = _verificar_cli(capsys, path, "--allow-unsigned", "--tsa-roots", raiz)
    assert codigo == 1 and "no se afirma ninguna fecha" in out and "existían" not in out


def test_paquete_de_raices_con_un_certificado_ilegible_carga_los_demas(pki):
    from talos.tsa import TimestampError, load_certs
    roto = b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
    certs = load_certs(roto + pki.root_pem + pki.ajena_pem)
    assert len(certs) == 2                                      # el roto se omite, no invalida el paquete
    with pytest.raises(TimestampError):
        load_certs(roto + roto)                                 # ninguno legible: error, no confianza vacía


@pytest.mark.parametrize("cliente", ["httpx", "curl_cffi"])
def test_respuesta_gigante_de_la_tsa_se_corta_al_leerla(tmp_path, tsa, monkeypatch, cliente):
    """f4: el cuerpo se lee en streaming y se corta al pasar el tope (antes llegaba entero a la RAM y después se
    miraba el tamaño)."""
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    from talos import tsa as T
    led = P.EvidenceLedger(tmp_path / "l.jsonl", tsa_url=tsa.url)
    _llenar(led, 1)
    tsa.alterar = lambda b: b"\x30" * (T._MAX_TSR_BYTES + 70_000)
    error = led.timestamp()["meta"]["tsa"]["error"]
    assert f"demasiado grande (más de {T._MAX_TSR_BYTES} bytes)" in error
