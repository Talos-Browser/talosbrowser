"""Regresiones de los hallazgos CONFIRMADOS corregidos (bugs/seguridad). Sin red ni navegador."""
import json
import threading
import time
from datetime import datetime

import pytest


# ============================ provenance ============================================================
from talos import provenance as P


def test_provenance_load_tolera_linea_corrupta(tmp_path):
    # #131: una única línea truncada por un crash NO debe volver inabrible TODO el registro.
    led = P.EvidenceLedger(tmp_path / "p.jsonl")
    led.append(sha256="a" * 64, captured_at="t0")
    with (tmp_path / "p.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"seq": 1, "trunc')                    # línea final torn (sin cerrar)
    led2 = P.EvidenceLedger(tmp_path / "p.jsonl")         # NO lanza
    assert len(led2) == 1                                 # la buena se conserva, la corrupta se salta


def test_provenance_verify_no_revienta_con_entrada_no_dict(tmp_path):
    # #207: una línea JSON válida pero NO objeto (42) → problema reportado, NO AttributeError sin capturar.
    p = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(p)
    led.append(sha256="a" * 64, captured_at="t0")
    with p.open("a", encoding="utf-8") as fh:
        fh.write("42\n")
    rep = P.verify_file(p)                                # no lanza
    assert not rep.ok and any("no es un objeto" in x["reason"] for x in rep.problems)


def test_provenance_expected_count_detecta_truncado_de_cola(tmp_path):
    # #230: borrar las últimas N entradas no rompe ningún eslabón → se ancla con expected_count.
    p = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(p)
    for i in range(4):
        led.append(sha256=chr(97 + i) * 64, captured_at=f"t{i}")
    lines = p.read_text(encoding="utf-8").splitlines()
    p.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")   # truncar la cola a 2
    assert P.verify_file(p).ok                            # sin ancla: la cadena de 2 verifica ok (limitación conocida)
    assert not P.verify_file(p, expected_count=4).ok      # con ancla: se detecta el truncado


def test_provenance_downgrade_no_autentica(tmp_path):
    # #221: quitar firmas + bajar alg a sha256 y recomputar hashes NO debe reportarse como autenticado.
    priv, pub = P.generate_keypair()
    p = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(p, private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")
    assert P.verify_file(p, pub).authenticated            # firmado + pública → autenticado

    # atacante SIN clave: elimina firma, baja alg y recomputa el entry_hash (sha256 puro)
    entry = json.loads(p.read_text(encoding="utf-8").splitlines()[0])
    entry["signature"] = ""
    entry["alg"] = P.ALG_UNSIGNED
    content = {k: entry.get(k) for k in P._CONTENT_KEYS}
    entry["entry_hash"] = P._entry_hash(content)
    p.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    rep = P.verify_file(p)                                # sin --pubkey
    assert rep.ok and not rep.authenticated               # íntegro estructuralmente pero NO autenticado
    assert not P.verify_file(p, require_signed=True).ok    # fail-closed cuando se exige firma


def test_provenance_append_concurrente_mantiene_la_cadena(tmp_path):
    # #166: N EvidenceLedger sobre el MISMO archivo (workers) NO deben duplicar seq/prev.
    p = tmp_path / "p.jsonl"
    leds = [P.EvidenceLedger(p) for _ in range(4)]
    barrier = threading.Barrier(4)

    def _seal(led, n):
        barrier.wait()
        for k in range(5):
            led.append(sha256=f"{n}{k}".ljust(64, "0"), captured_at=f"t{n}{k}")

    ths = [threading.Thread(target=_seal, args=(leds[i], i)) for i in range(4)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    rep = P.verify_file(p)
    assert rep.ok and rep.count == 20                     # cadena íntegra pese a 4 escritores concurrentes


def test_provenance_append_meta_no_json_nativo(tmp_path):
    # #167: un meta con datetime se firma Y se persiste (default=str), no revienta el write.
    led = P.EvidenceLedger(tmp_path / "p.jsonl")
    entry = led.append(sha256="a" * 64, captured_at="t0", meta={"when": datetime(2026, 8, 18)})
    assert entry is not None and len(led) == 1


# ============================ transport / fastpath ==================================================
from talos.fastpath import confirm_echo
from talos.transport import learn_transport, parameterize_url


def test_confirm_echo_token_completo():
    assert confirm_echo("1000", "1000")
    assert not confirm_echo("1000", "100")               # substring NO confirma (otra persona)
    assert confirm_echo("1.234.567", "1234567")          # separadores de miles


def test_parameterize_url_no_toca_el_host():
    # #74: el valor '1' de 'ws1' (netloc) NO debe sustituirse → el host no muta en replay.
    out = parameterize_url("https://ws1.contraloria.example/api?sede=1&doc=800",
                           {"1": "sede", "800": "doc"})
    assert out == "https://ws1.contraloria.example/api?sede={sede}&doc={doc}"


def test_parameterize_url_no_corrompe_token_mas_largo():
    # #73: '123456' dentro de '812345678' NO debe sustituirse.
    out = parameterize_url("https://p.example/api?doc=123456&sid=812345678", {"123456": "cedula"})
    assert out == "https://p.example/api?doc={cedula}&sid=812345678"


def test_learn_transport_abstiene_sin_placeholder():
    # #128: si el valor va percent-encoded en la URL y NO casa, NO se aprende un atajo estático.
    calls = [{"method": "GET", "url": "https://portal.example/api/buscar?nombre=JUAN%20PEREZ",
              "content_type": "application/json", "status": 200,
              "body": json.dumps({"estado": "VIGENTE", "nombre": "JUAN PEREZ"})}]
    t = learn_transport(calls, {"estado": "VIGENTE"}, {"nombre": "JUAN PEREZ"}, query="JUAN PEREZ")
    assert t is not None and "{nombre}" in t.url          # ahora SÍ casa la forma codificada → placeholder insertado

    # Si el valor NO aparece de ninguna forma en la URL, se abstiene (no atajo estático pineado).
    calls2 = [{"method": "GET", "url": "https://portal.example/api/actual",
               "content_type": "application/json", "status": 200,
               "body": json.dumps({"estado": "VIGENTE"})}]
    assert learn_transport(calls2, {"estado": "VIGENTE"}, {"nombre": "JUAN PEREZ"}, query="JUAN PEREZ") is None


# ============================ recipe (RN-02) ========================================================
from talos.recipe import render_template, unresolved_placeholders


def test_render_template_none_no_fabrica_el_literal_none():
    # #54: un valor presente-pero-None se deja como placeholder, NO como la cadena 'None'.
    assert render_template("{fecha}", {"fecha": None}) == "{fecha}"
    assert "fecha" in unresolved_placeholders("{fecha}", {"fecha": None})


def test_placeholder_admite_punto_y_guion():
    # #48: '{n.doc}' debe casar en render Y en la detección (antes: literal crudo escrito al form).
    assert render_template("{n.doc}", {"n.doc": "123"}) == "123"
    assert unresolved_placeholders("{n.doc}", {}) == ["n.doc"]


# ============================ throttle ==============================================================
from talos.throttle import RateLimiter, _domain


def test_domain_normaliza_puerto_www_y_userinfo():
    # #41: el mismo host físico cae en el MISMO cubo.
    assert _domain("https://x.example/a") == _domain("https://x.example:443/b")
    assert _domain("https://www.x.example/c") == _domain("https://x.example/d")
    assert _domain("https://user@x.example/e") == "x.example"


def test_reset_por_url_con_per_domain_false():
    # #119: reset(url) con per_domain=False debe limpiar el cubo global "".
    rl = RateLimiter(400, 1500, per_domain=False)
    rl.wait("https://a.com")
    rl.reset("https://a.com")
    assert rl._next_allowed == {}                         # el cubo global quedó limpio


# ============================ dlq (PII) =============================================================
from talos.dlq import Quarantine, scrub_free_text


def test_scrub_free_text_enmascara_cedula_ecoada():
    # #63: el reason que ECOA la cédula debe quedar enmascarado.
    out = scrub_free_text("No existe persona con cedula 1234567", "1234567")
    assert "1234567" not in out


def test_quarantine_redacta_el_reason(tmp_path):
    q = Quarantine(tmp_path, redact_pii=True)
    q.record("r", "1234567", "gate: No existe persona con cedula 1234567", "quarantined")
    item = q.items()[0]
    assert "1234567" not in item["reason"] and "1234567" not in item["query"]


# ============================ corpus ================================================================
from talos.corpus import _valid_entry


def test_valid_entry_rechaza_entradas_mutiladas():
    # #158: {} y {'id':x} deben rechazarse (forzar self-heal), no pasar el gate de sincronía.
    assert not _valid_entry({})
    assert not _valid_entry({"id": "x"})
    assert _valid_entry({"id": "x", "host": "", "signature": []})     # estructura mínima (host vacío es legítimo)
    assert _valid_entry({"id": "x", "host": "a.example", "signature": ["estado"]})


# ============================ breaker ===============================================================
from talos.breaker import is_systemic_failure
from talos.runner import RunResult


def test_lectura_vacia_no_es_sistemica():
    # #50 (breaker): una LECTURA vacía (write_recipe=False) sin señal de bloqueo NO abre el breaker.
    r = RunResult("r", "1", ok=False, meta={"write_recipe": False},
                  error="campos obligatorios sin resolver")
    assert is_systemic_failure(r) is False
    # pero un bloqueo real en una lectura SÍ cuenta
    rb = RunResult("r", "1", ok=False, meta={"write_recipe": False}, error="blocked por el portal")
    assert is_systemic_failure(rb) is True


# ============================ agent (replace_step) ==================================================
def test_replace_step_preserva_submit_expect_skipwhen_frame():
    # #612 (alta): reparar el selector de un paso submit NO debe perder submit/expect/skip_when/frame.
    from talos.agent import RepairProposal, _apply_repair
    from talos.recipe import Recipe

    r = (Recipe("w", start_url="https://e.com")
         .click("Enviar", selector="#viejo", submit=True, skip_when="visible:#radicado",
                expect={"kind": "visible", "sel": "#radicado"}, frame="#formFrame"))
    prop = RepairProposal(diagnosis="selector muerto", fix_kind="replace_step",
                          action="click", target="Enviar", selector="#nuevo")
    fixed = _apply_repair(r, 0, prop)
    st = fixed.steps[0]
    assert st.selector == "#nuevo"
    assert st.submit is True and st.skip_when == "visible:#radicado"
    assert st.expect == {"kind": "visible", "sel": "#radicado"} and st.frame == "#formFrame"


# ============================ sitemap ==============================================================
def test_gunzip_capped_rechaza_bomba():
    import gzip
    from talos.sitemap import _gunzip_capped
    data = gzip.compress(b"\x00" * (2 * 1024 * 1024))     # 2MB de ceros comprimidos
    assert _gunzip_capped(data, 8 * 1024 * 1024) is not None    # bajo el tope → ok
    assert _gunzip_capped(data, 1024) is None                   # tope 1KB < 2MB salida → rechazado


# ============ Procedencia, transporte aprendido, vigilante de perfiles y confirmación de eco ============

# ---- provenance: `authenticated` debe implicar integridad de cadena -------------------------------
def test_provenance_reordenada_no_autentica(tmp_path):
    # (alta-de-confusión) reordenar/empalmar entradas legítimamente FIRMADAS rompe prev/seq (ok=False) pero deja
    # las firmas Ed25519 válidas (cubren el contenido, no la posición). `authenticated` NO debe quedar True.
    priv, pub = P.generate_keypair()
    p = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(p, private_pem=priv)
    for i in range(3):
        led.append(sha256=chr(97 + i) * 64, captured_at=f"t{i}")
    rep = P.verify_file(p, pub)
    assert rep.ok and rep.authenticated                   # cadena intacta → auténtica

    lines = p.read_text(encoding="utf-8").splitlines()
    lines[1], lines[2] = lines[2], lines[1]               # intercambiar e1 y e2 (contenido/firma intactos)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rep2 = P.verify_file(p, pub)
    assert not rep2.ok                                    # enlaces prev/seq rotos
    assert rep2.signed                                    # las firmas siguen presentes y válidas
    assert not rep2.authenticated                         # y NO se reporta 'auténtica' (antes: True)


# ---- transport: llaves LITERALES de un cuerpo JSON no cuentan como parametrización (RN-02) ---------
def test_learn_transport_post_json_llaves_literales_no_cuentan():
    # (alta) POST/JSON cuyo valor NO aparece verbatim (reformateado) → ningún placeholder REAL se inserta; las
    # llaves del propio JSON no deben contar como parametrización → abstenerse (no atajo estático pineado).
    body = '{"tipoDoc":"CC","numero":"1234567"}'

    def _post(numero_param):
        return [{"method": "POST", "url": "https://portal.example/api/consulta", "req_body": body,
                 "req_content_type": "application/json", "content_type": "application/json", "status": 200,
                 "body": json.dumps({"estado": "VIGENTE"})}]

    # la consulta llegó con separadores ('1.234.567') → no casa el cuerpo → SIN placeholder real → None
    assert learn_transport(_post("1.234.567"), {"estado": "VIGENTE"},
                           {"numero": "1.234.567"}, query="1.234.567") is None
    # si el valor SÍ aparece verbatim, se parametriza el cuerpo y SÍ se aprende
    t2 = learn_transport(_post("1234567"), {"estado": "VIGENTE"}, {"numero": "1234567"}, query="1234567")
    assert t2 is not None and "{numero}" in (t2.body or "")


def test_replay_transport_contenedor_no_es_exito():
    # (media) si un json-path aprendido resuelve ahora a un CONTENEDOR (la API envolvió el escalar), tratarlo como
    # NO hallado (paridad con learn, que solo aprende escalares) → ok=False y re-aprender, no entregar el dict.
    from talos.recipe import Field, Recipe, Transport
    from talos.transport import replay_transport

    class _Resp:
        def __init__(self, text):
            self.text = text
            self.status_code = 200
            self.headers = {"content-type": "application/json"}

    recipe = Recipe(name="c", fields=[Field(name="estado", optional=False)],
                    transport=Transport(url="https://p/api?q={query}", kind="json", map={"estado": ["estado"]}))
    res = replay_transport(recipe, query="1",
                           requester=lambda *a, **k: _Resp('{"estado": {"codigo":"V","texto":"VIGENTE"}}'))
    assert res is not None and res.ok is False
    assert res.data.get("estado") is None                 # contenedor → no hallado (no se entrega como éxito)


# ---- watchdog: emparejar el --user-data-dir EXACTO (no substring) ---------------------------------
def test_watchdog_user_data_dir_arg_y_match_exacto():
    import os

    from talos.runner import _user_data_dir_arg
    assert _user_data_dir_arg(["chrome", "--user-data-dir=/s/acme#w1", "--headless"]) == "/s/acme#w1"
    assert _user_data_dir_arg(["chrome", "--user-data-dir", "/s/acme"]) == "/s/acme"
    assert _user_data_dir_arg(["chrome", "--headless"]) is None

    # el worker 0 (marcador '/s/acme') NO debe casar el navegador del hermano '/s/acme#w1' (antes: substring sí).
    marker = os.path.normcase(os.path.normpath("/s/acme"))
    udd = _user_data_dir_arg(["chrome", "--user-data-dir=/s/acme#w1"])
    assert os.path.normcase(os.path.normpath(udd)) != marker
    # pero el propio navegador del worker 0 SÍ casa exacto
    assert os.path.normcase(os.path.normpath(_user_data_dir_arg(["chrome", "--user-data-dir=/s/acme"]))) == marker


# ---- recipe: un literal con llaves+espacio NO es un placeholder -----------------------------------
def test_placeholder_con_espacio_no_es_placeholder():
    # (regresión #48) 'Talla {S M}' NO debe detectarse como placeholder sin resolver (rompería el paso); '.'/'-' sí.
    assert unresolved_placeholders("Talla {S M}", {}) == []
    assert render_template("Talla {S M}", {}) == "Talla {S M}"     # se escribe literal
    assert unresolved_placeholders("{n.doc}", {}) == ["n.doc"]     # '.' sigue soportado


# ---- confirm_echo: tokenización SIMÉTRICA (nombres con espacios, ids mixtos) -----------------------
def test_confirm_echo_simetrico_no_falso_negativo():
    # (media) antes el query se colapsaba a UNA cadena y el eco se tokenizaba → un eco válido con espacios nunca
    # confirmaba (falso negativo que rechazaba el registro CORRECTO).
    assert confirm_echo("MARIA GOMEZ RUIZ", "MARIA GOMEZ")         # todos los tokens del query están en el eco
    assert confirm_echo("AB-123", "AB-123")                       # id letra+dígito con separador
    assert not confirm_echo("MARIA LOPEZ", "MARIA GOMEZ")         # 'gomez' no aparece → no confirma
    assert not confirm_echo("MARIA GOMEZ", "MARIA GOMEZ RUIZ")    # falta 'ruiz' en el eco → no confirma
    assert not confirm_echo("1000", "100")                       # token-completo numérico se mantiene


# ---- concurrent: el temporal del clon NUNCA escapa storage_dir ------------------------------------
def test_seed_worker_profile_tmp_dentro_de_storage(tmp_path, monkeypatch):
    from pathlib import Path

    import talos.concurrent as C
    from talos.browser import _safe_identity

    storage = tmp_path / "storage"
    storage.mkdir()
    base = "../evil"                                      # recipe.identity adversaria (DATO no confiable)
    (storage / _safe_identity(base)).mkdir()             # perfil base bajo su nombre SANEADO
    worker_identity = base + "#w1"                        # '../evil#w1'

    seen = {}

    def fake_copytree(s, d, **kw):
        seen["dst"] = Path(str(d).removeprefix("\\\\?\\"))  # sin el prefijo de ruta larga de Windows
        Path(d).mkdir(parents=True)                       # simular la copia (sin tocar disco real fuera)

    monkeypatch.setattr(C.shutil, "copytree", fake_copytree)
    C._seed_worker_profile(storage, base, worker_identity)
    # el destino del copytree (el temporal) DEBE estar DENTRO de storage (antes: tmp_path/'evil#w1.tmp-*', fuera).
    assert storage.resolve() in seen["dst"].resolve().parents
    assert (storage / _safe_identity(worker_identity)).is_dir()   # el clon publicado vive dentro de storage


# ---- runner: submit marca '_submit_dispatched' ANTES del click (at-most-once) ---------------------
def test_submit_marca_dispatched_antes_del_click():
    # (alta) si el click del SUBMIT LANZA tras despachar el POST, debe quedar '_submit_dispatched' (→ AMBIGUO),
    # nunca 'no enviado' (→ doble envío). El flag se fija ANTES del primitivo de click.
    from _fakes import FakeTalos

    from talos.recipe import Recipe, Step
    from talos.runner import _StepError, RecipeRunner

    class _ClickRaises:
        def count(self):
            return 1

        @property
        def first(self):
            return self

        def is_visible(self):
            return True

        def evaluate(self, js, *a):
            return "" if "selectedOptions" in js else {"tag": "BUTTON"}   # element_signature

        def click(self):
            raise RuntimeError("frame detached: el POST del submit YA se despachó")

    class _Root:
        def __init__(self):
            self._loc = _ClickRaises()

        def locator(self, sel):
            return self._loc

    run = RecipeRunner(FakeTalos())
    step = Step(action="click", target="Enviar", selector="#e")
    meta = {"_submitting": True, "selector_sources": {}}
    with pytest.raises(_StepError):
        run._act(_Root(), Recipe("w"), 1, step, {}, meta)
    assert meta.get("_submit_dispatched") is True         # marcado ANTES del click → el fallo se clasifica AMBIGUO


# ============ Procedencia (bloqueos y líneas corruptas), transporte aprendido y parametrización ============

# ---- provenance: verify_file TOLERA una línea corrupta (no aborta toda la verificación) ------------
def test_provenance_verify_file_tolera_linea_corrupta_y_verifica_el_resto(tmp_path):
    # (media) un corte a mitad de append deja una línea torn AISLADA; verify_file debía saltarla y seguir sellando
    # las entradas válidas —firmadas— antes/después, en vez de abortar TODA la verificación al primer error.
    priv, pub = P.generate_keypair()
    p = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(p, private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")
    # inyectar una línea torn EN MEDIO (aislada, como la dejaría el need_sep del append)
    with p.open("a", encoding="utf-8") as fh:
        fh.write('{"seq": 99, "trunc\n')
    led2 = P.EvidenceLedger(p, private_pem=priv)           # re-carga saltando la corrupta
    led2.append(sha256="b" * 64, captured_at="t1")         # sella una entrada VÁLIDA después de la basura

    rep = P.verify_file(p, pub)
    assert not rep.ok                                      # la línea corrupta hace ok=False…
    assert not rep.authenticated                           # …y authenticated cae a False (invariante authenticated⇒ok)
    assert rep.count == 2                                  # PERO se verificaron las 2 entradas íntegras (no se abortó)
    assert any("corrupta" in x["reason"] for x in rep.problems)
    # y las 2 entradas válidas NO reportan problemas de cadena/firma propios
    assert not any(x.get("index") in (0, 1) and "corrupta" not in x["reason"] for x in rep.problems)


def test_provenance_lock_misma_ruta_distintos_strings(tmp_path):
    # (baja) dos EvidenceLedger que apuntan al MISMO archivo por strings distintos deben COMPARTIR el lock (misma
    # normalización resolve()), o los append se duplican bajo concurrencia.
    import os
    d = tmp_path / "sub"
    d.mkdir()
    a = P.EvidenceLedger(d / "l.jsonl")
    b = P.EvidenceLedger(d / ".." / "sub" / "l.jsonl")     # mismo archivo, string distinto ('..')
    assert a._lock is b._lock                              # un solo lock → serialización preservada


def test_provenance_lock_registry_se_evicta(tmp_path):
    # (baja, resource-leak) el registro global de locks NO debe crecer sin cota: al morir todos los EvidenceLedger de
    # una ruta, su entrada se evicta (WeakValueDictionary).
    import gc
    import os
    key = os.path.normcase(str((tmp_path / "efimero.jsonl").resolve()))   # misma normalización que _lock_for
    led = P.EvidenceLedger(tmp_path / "efimero.jsonl")
    assert key in dict(P._FILE_LOCKS)                      # presente mientras el ledger vive
    del led
    gc.collect()
    assert key not in dict(P._FILE_LOCKS)                  # evictado cuando ya nadie lo referencia


# ---- transport: get_path NO desciende dentro de un escalar --------------------------------------------
def test_get_path_no_desciende_en_escalar():
    from talos.transport import get_path
    # path aprendido ['estado', 0] aplicado a una respuesta donde 'estado' ya es escalar → None (no 'V')
    assert get_path({"estado": "VIGENTE"}, ["estado", 0]) is None
    assert get_path({"estado": ["VIGENTE"]}, ["estado", 0]) == "VIGENTE"   # forma original: lista → ok
    assert get_path({"n": 123}, ["n", 0]) is None          # indexar un int → None (antes: TypeError capturado)
    assert get_path({"a": {"b": "x"}}, ["a", "b"]) == "x"  # el caso normal sigue funcionando


def test_replay_transport_desenvuelve_lista_re_aprende():
    # (media) la API desenvolvió una lista de 1 elemento (['VIGENTE'] → 'VIGENTE'); el path ['estado', 0] NO debe
    # entregar 'V' (primer char) como éxito → ok=False, re-aprender.
    from talos.recipe import Field, Recipe, Transport
    from talos.transport import replay_transport

    class _Resp:
        def __init__(self, text):
            self.text, self.status_code, self.headers = text, 200, {"content-type": "application/json"}

    recipe = Recipe(name="c", fields=[Field(name="estado", optional=False)],
                    transport=Transport(url="https://p/api?q={query}", kind="json", map={"estado": ["estado", 0]}))
    res = replay_transport(recipe, query="1", requester=lambda *a, **k: _Resp('{"estado": "VIGENTE"}'))
    assert res is not None and res.ok is False
    assert res.data.get("estado") is None


# ---- transport: parameterize NO corrompe un token que CONTIENE el valor como subcadena ---------------
def test_parameterize_json_no_corrompe_subcadena():
    from talos.transport import parameterize
    body = '{"doc":"123","clientId":"88123"}'
    out = parameterize(body, {"123": "doc"}, "application/json")
    parsed = json.loads(out)
    assert parsed["doc"] == "{doc}"                        # la hoja EXACTA se parametriza…
    assert parsed["clientId"] == "88123"                   # …pero '88123' NO se toca (no es igual a '123')


def test_parameterize_form_valor_completo():
    from talos.transport import parameterize
    out = parameterize("doc=123&clientId=88123", {"123": "doc"}, "application/x-www-form-urlencoded")
    assert out == "doc={doc}&clientId=88123"              # solo el valor de campo COMPLETO


def test_learn_transport_post_json_no_corrompe_constante():
    # integración: un POST/JSON con una constante que contiene el valor como sufijo no se corrompe al aprender.
    calls = [{"method": "POST", "url": "https://p/api/consulta",
              "req_body": '{"doc":"123","clientId":"88123"}', "req_content_type": "application/json",
              "content_type": "application/json", "status": 200,
              "body": json.dumps({"estado": "VIGENTE", "eco": "123"})}]
    t = learn_transport(calls, {"estado": "VIGENTE", "eco": "123"}, {"doc": "123"}, query="123")
    assert t is not None
    parsed = json.loads(t.body)
    assert parsed["doc"] == "{doc}" and parsed["clientId"] == "88123"   # constante intacta


# ---- transport: render_url RE-CODIFICA los valores en la posición de la URL --------------------------
def test_render_url_recodifica_valores():
    from talos.transport import render_url
    # espacio → %20 (query), no crudo; el host y la clave no se tocan
    assert render_url("https://x/api?nombre={query}", {"query": "JUAN PEREZ"}) == \
        "https://x/api?nombre=JUAN+PEREZ"
    # un '&' en el valor se codifica (no se interpreta como otro parámetro)
    assert render_url("https://x/api?q={query}", {"query": "A&B"}) == "https://x/api?q=A%26B"
    # segmento de path se codifica con quote (no quote_plus)
    assert render_url("https://x/api/{query}/ver", {"query": "a b"}) == "https://x/api/a%20b/ver"


def test_replay_transport_query_con_espacio_no_rompe_url():
    from talos.recipe import Field, Recipe, Transport
    from talos.transport import replay_transport
    visto = {}

    class _Resp:
        def __init__(self, text):
            self.text, self.status_code, self.headers = text, 200, {"content-type": "application/json"}

    def fake(method, url, *, lang, timeout, headers=None, body=None, content_type=None):
        visto["url"] = url
        return _Resp('{"estado": "VIGENTE"}')

    recipe = Recipe(name="c", fields=[Field(name="estado", optional=False)],
                    transport=Transport(url="https://p/api?nombre={query}", kind="json", map={"estado": ["estado"]}))
    res = replay_transport(recipe, query="JUAN PEREZ", requester=fake)
    assert res.ok and visto["url"] == "https://p/api?nombre=JUAN+PEREZ"   # espacio re-codificado


# ---- runner: un fallo TRANSITORIO del transporte NO descarta el atajo aprendido ----------------------
def test_try_transport_transitorio_conserva_el_atajo(monkeypatch):
    # (media) timeout/503 (transitorio) NO debe poner recipe.transport = None (perdería el atajo, quizá para siempre).
    from talos import transport as TT
    from talos import RecipeRunner, Talos
    from talos.fastpath import FastResult
    from talos.recipe import Field, Recipe, Transport

    runner = RecipeRunner(Talos())
    recipe = Recipe(name="c", fields=[Field(name="estado", optional=False)],
                    transport=Transport(url="https://p/api?q={query}", kind="json", map={"estado": ["estado"]}))
    monkeypatch.setattr(TT, "replay_transport",
                        lambda *a, **k: FastResult(ok=False, error="status=503", transient=True))
    assert runner._try_transport(recipe, "1", {}) is None
    assert recipe.transport is not None                    # CONSERVADO (transitorio) → se reintenta luego

    # pero un fallo PERMANENTE (transient=False) sí lo descarta (self-heal)
    monkeypatch.setattr(TT, "replay_transport",
                        lambda *a, **k: FastResult(ok=False, error="json invalido", transient=False))
    assert runner._try_transport(recipe, "1", {}) is None
    assert recipe.transport is None


def test_confirm_echo_no_mezcla_registros():
    # (media, RN-02) un eco que mezcla fragmentos de DOS registros NO debe confirmar un query multi-token.
    from talos.fastpath import confirm_echo
    assert not confirm_echo("JUAN GOMEZ y MARIA PEREZ", "JUAN PEREZ")   # 'juan'/'perez' de personas distintas
    assert not confirm_echo("Resultados: ANA PEREZ, JUAN GOMEZ", "JUAN PEREZ")
    assert confirm_echo("JUAN PEREZ RESTREPO", "JUAN PEREZ")            # sublista contigua sí confirma
    assert confirm_echo("1000", "1000")                                # un token: sin cambio


# ============ Recodificación de cuerpos y URLs, escritura atómica y concurrente del corpus ============

# ---- transport: el CUERPO POST se renderiza con conciencia de content_type (no crudo) -------------
def test_render_body_form_urlencoded_recodifica():
    from talos.transport import render_body
    # espacio → '+', '&'/'='/tildes percent-encoded, SOLO en la parte de valor de cada par
    assert render_body("nombre={query}&tipo=CC", {"query": "JUAN PEREZ"}, "application/x-www-form-urlencoded") == \
        "nombre=JUAN+PEREZ&tipo=CC"
    assert render_body("razon={query}", {"query": "A & B S.A.S."}, "application/x-www-form-urlencoded") == \
        "razon=A+%26+B+S.A.S."
    # tildes → UTF-8 percent-encoded (no bytes crudos)
    assert render_body("n={query}", {"query": "JOSÉ"}, "application/x-www-form-urlencoded") == "n=JOS%C3%89"


def test_render_body_json_escapa_y_reserializa():
    from talos.transport import render_body
    out = render_body('{"nombre":"{query}","tipo":"CC"}', {"query": 'JUAN "EL" PEREZ'}, "application/json")
    # el valor con comillas se escapa → JSON válido y con el dato correcto
    assert json.loads(out) == {"nombre": 'JUAN "EL" PEREZ', "tipo": "CC"}
    out2 = render_body('{"n":"{query}"}', {"query": "JOSÉ"}, "application/json")
    assert json.loads(out2) == {"n": "JOSÉ"}


def test_render_body_tipo_desconocido_sin_igual_es_crudo():
    from talos.transport import render_body
    # sin content_type ni '=' ni forma JSON → render crudo (no hay forma segura de re-codificar)
    assert render_body("{query}", {"query": "hola mundo"}, None) == "hola mundo"


def test_replay_transport_post_form_recodifica_cuerpo():
    from talos.recipe import Field, Recipe, Transport
    from talos.transport import replay_transport
    visto = {}

    class _Resp:
        def __init__(self, text):
            self.text, self.status_code, self.headers = text, 200, {"content-type": "application/json"}

    def fake(method, url, *, lang, timeout, headers=None, body=None, content_type=None):
        visto["body"] = body
        return _Resp('{"estado": "VIGENTE", "eco": "A & B"}')

    recipe = Recipe(name="c", confirm_field="eco",
                    fields=[Field(name="estado", optional=False), Field(name="eco", optional=False)],
                    transport=Transport(method="POST", url="https://p/api", kind="json",
                                        content_type="application/x-www-form-urlencoded",
                                        body="razon={query}&t=CC", map={"estado": ["estado"], "eco": ["eco"]}))
    res = replay_transport(recipe, query="A & B", requester=fake)
    assert visto["body"] == "razon=A+%26+B&t=CC"           # '&' del valor codificado (no parte la query)
    assert res.ok                                          # confirm_field 'eco' == 'A & B' → confirma


# ---- fastpath: _target_url usa render posicional (encoding), con passthrough del contrato de crawl -
def test_fastpath_target_url_recodifica_query():
    from talos.fastpath import _target_url
    from talos.recipe import Recipe
    r = Recipe("r", start_url="https://portal.example/consulta?razonSocial={query}", params=["query"])
    r.goto("https://portal.example/consulta?razonSocial={query}")
    # un '&' en la razón social se codifica → NO parte la query → no devuelve el registro de OTRA empresa (RN-02)
    assert _target_url(r, {"query": "ABC & CIA S.A.S"}) == \
        "https://portal.example/consulta?razonSocial=ABC+%26+CIA+S.A.S"


def test_fastpath_target_url_crawl_passthrough_no_recodifica():
    from talos.fastpath import _target_url, _is_url_passthrough
    from talos.recipe import Recipe
    # contrato de crawl: la URL de la receta ES '{query}' y el valor YA es una URL http(s) completa → NO recodificar
    r = Recipe("crawl", params=["query"])
    r.goto("{query}")
    full = "https://sitio.example/pagina?a=1&b=2"
    assert _is_url_passthrough("{query}", {"query": full}) is True
    assert _target_url(r, {"query": full}) == full        # crudo: el esquema/host intactos
    # pero un {query} que NO es URL (una búsqueda) sí se recodifica
    assert _is_url_passthrough("{query}", {"query": "hola mundo"}) is False


# ---- corpus: escritura atómica con tmp ÚNICO (dos add() concurrentes no se pisan el index) --------
def test_corpus_atomic_write_tmp_unico():
    import inspect
    from talos.corpus import _atomic_write_text
    src = inspect.getsource(_atomic_write_text)
    assert ".tmp-" in src and "getpid" in src and "uuid" in src   # tmp único por escritura (no fijo '.tmp')


def test_corpus_add_concurrente_conserva_ambas(tmp_path):
    # (baja) dos add() sobre el MISMO corpus_dir no deben perder una entrada ni corromper el index.json.
    from talos.corpus import RecipeCorpus
    from talos.recipe import Recipe
    corpus = RecipeCorpus(tmp_path / "corpus")
    recetas = [Recipe(f"portal-{k}", start_url=f"https://p{k}.example") for k in range(12)]
    errs = []

    def _add(rec):
        try:
            corpus.add(rec)
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    hilos = [threading.Thread(target=_add, args=(rec,)) for rec in recetas]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    assert not errs
    # al reabrir, el índice se reconcilia desde los .recipe.json (fuente de verdad): TODAS presentes
    reabierto = RecipeCorpus(tmp_path / "corpus")
    assert len(reabierto) == 12


# ============ Transporte aprendido (éxito, eco, tipos numéricos), identidad del worker y atajo HTTP de solo lectura ============

# ---- transport: un escalar de texto VACÍO no cuenta como éxito (RN-02) ----------------------------
def test_replay_transport_campo_vacio_no_es_exito():
    # (media) la API responde estado="" (sin dato); el obligatorio NO debe pasar con '' → ok=False y caer al
    # navegador. Solo el transporte JSON conservaba "" (el HTML lo colapsa a None); paridad con _node_value.
    from talos.recipe import Field, Recipe, Transport
    from talos.transport import replay_transport

    class _Resp:
        def __init__(self, text):
            self.text, self.status_code, self.headers = text, 200, {"content-type": "application/json"}

    recipe = Recipe(name="c", fields=[Field(name="estado", optional=False)],
                    transport=Transport(url="https://p/api?q={query}", kind="json", map={"estado": ["estado"]}))
    res = replay_transport(recipe, query="1", requester=lambda *a, **k: _Resp('{"estado": "   "}'))
    assert res is not None and res.ok is False
    assert res.data.get("estado") is None                    # '' / solo-espacios → no hallado, no 'vacío como éxito'


# ---- transport: learn desambigua un valor que aparece en un nodo ECO y en el real -----------------
def test_learn_transport_desambigua_eco_vs_resultado():
    # (baja) el valor 'VIGENTE' aparece en 'echo' (antes en el DFS) y en 'res.estado' (el real). find_path fijaba
    # el campo a 'echo'; si el eco queda obsoleto en otra consulta, replay entregaría un dato ajeno con ok=True.
    # La desambiguación agrupa los campos bajo su contenedor común (res.*), no el nodo resumen.
    doc = '{"echo":"VIGENTE","res":{"cedula":"123","estado":"VIGENTE"}}'
    calls = [{"method": "GET", "url": "https://p/api?doc=123", "content_type": "application/json",
              "status": 200, "body": doc}]
    t = learn_transport(calls, {"estado": "VIGENTE", "cedula": "123"}, {"cedula": "123"}, query="123")
    assert t is not None
    assert t.map["estado"] == ["res", "estado"]              # NO ['echo'] (el nodo eco/resumen)
    assert t.map["cedula"] == ["res", "cedula"]


# ---- transport: un leaf JSON NUMÉRICO conserva su tipo en replay (no thrash 400) ------------------
def test_parameterize_json_preserva_tipo_numerico():
    from talos.transport import parameterize, render_body
    tmpl = parameterize('{"doc":123,"tipo":1}', {"123": "doc"}, "application/json")
    out = render_body(tmpl, {"doc": "800100"}, "application/json")
    parsed = json.loads(out)
    assert parsed["doc"] == 800100 and isinstance(parsed["doc"], int)   # NÚMERO por consulta (no la cadena "800100")
    assert parsed["tipo"] == 1                                          # la constante numérica NO se toca


def test_learn_replay_post_json_numerico_envia_numero():
    # integración: aprender de un POST/JSON con doc NUMÉRICO y reejecutar envía el doc como NÚMERO (distinto por
    # consulta), en vez de una cadena que una API estricta rechazaría (400 → bucle re-aprender/descartar).
    from talos.recipe import Field, Recipe
    from talos.transport import replay_transport
    calls = [{"method": "POST", "url": "https://p/api/consulta", "req_body": '{"doc":1234567}',
              "req_content_type": "application/json", "content_type": "application/json", "status": 200,
              "body": json.dumps({"estado": "VIGENTE"})}]
    t = learn_transport(calls, {"estado": "VIGENTE"}, {"doc": "1234567"}, query="1234567")
    assert t is not None and "{doc}" in (t.body or "")

    visto = {}

    class _Resp:
        def __init__(self, text):
            self.text, self.status_code, self.headers = text, 200, {"content-type": "application/json"}

    def fake(method, url, *, lang, timeout, headers=None, body=None, content_type=None):
        visto["body"] = body
        return _Resp(json.dumps({"estado": "VIGENTE"}))

    recipe = Recipe(name="c", fields=[Field(name="estado", optional=False)], transport=t)
    res = replay_transport(recipe, query="800100", params={"doc": "800100"}, requester=fake)
    parsed = json.loads(visto["body"])
    assert parsed["doc"] == 800100 and isinstance(parsed["doc"], int)   # número, no "800100"
    assert res.ok


def test_coerce_number_conservador_no_pierde_ceros():
    # (fail-safe) un valor que NO round-trips exacto ('007', '12.50') se deja como TEXTO, nunca se corrompe a 7/12.5.
    from talos.transport import _coerce_number
    assert _coerce_number("123") == 123
    assert _coerce_number("12.5") == 12.5
    assert _coerce_number("007") == "007"                    # ceros a la izquierda → NO se numeriza
    assert _coerce_number("12.50") == "12.50"                # no round-trips → texto
    assert _coerce_number("NaN") == "NaN" and _coerce_number("1e3") == "1e3"


# ---- runner: expect kind='url' en un paso ENMARCADO se evalúa contra la Page real -----------------
def test_verify_step_url_expect_en_frame_usa_page_real():
    # (media, regresión) la ruta PRINCIPAL de verificación (_act → _verify_step) no reenviaba la Page real a
    # _eval_expect: un expect url en un paso con frame se evaluaba contra el FrameLocator (sin .url) → '' → fallaba
    # siempre. Con page= el chequeo corre contra la Page; los demás kinds siguen resolviéndose dentro del frame.
    from _fakes import FakePage, FakeTalos

    from talos.recipe import Step
    from talos.runner import _StepError, RecipeRunner

    class _FrameLocatorSinUrl:            # un FrameLocator NO tiene .url
        def locator(self, sel):
            raise AssertionError("kind='url' no debe tocar el frame")

    page = FakePage(url="https://portal.example/confirmado")
    run = RecipeRunner(FakeTalos())
    step = Step(action="click", target="Enviar", selector="#e", frame="#f",
                expect={"kind": "url", "eq": "/confirmado"})
    root = _FrameLocatorSinUrl()
    # con la Page real reenviada → el expect url SÍ se cumple (no lanza)
    run._verify_step(root, step, 1, {}, "#e", {"selector_sources": {}}, page=page)
    # sin la Page (fallback al root FrameLocator sin .url) → falla: demuestra por qué el reenvío importa
    with pytest.raises(_StepError):
        run._verify_step(root, step, 1, {}, "#e", {"selector_sources": {}})


# ---- concurrent: el aislamiento por-worker IMPONE su identity sobre un identity global del caller --
def test_worker_identity_override_gana_sobre_run_kwargs(tmp_path):
    # (media, concurrencia) si el caller pasa identity=... en run_kwargs (compartido entre hilos), NO debe anular el
    # perfil por-worker: cada hilo DEBE recibir su propia identidad aislada, o los N Chromium comparten user-data-dir.
    from talos.recipe import Recipe

    class _Cfg:
        def __init__(self, storage_dir):
            self.storage_dir = storage_dir

    class _TalosPerfil:
        def __init__(self, cfg, sink, lock):
            self.config, self._sink, self._lock = cfg, sink, lock

        def run_recipe(self, recipe, query="", **kw):
            with self._lock:
                self._sink[threading.get_ident()] = kw.get("identity")
            time.sleep(0.02)                                 # sostener para forzar solape real de workers
            return RunResult(getattr(recipe, "name", "r"), query, ok=True)

    base_dir = tmp_path / "cuenta1"
    base_dir.mkdir()
    (base_dir / "Cookies").write_text("s", encoding="utf-8")
    sink, lock = {}, threading.Lock()
    cfg = _Cfg(tmp_path)
    recipe = Recipe("lote")
    recipe.identity = "cuenta1"

    from talos.concurrent import ParallelBatch
    out = ParallelBatch(lambda: _TalosPerfil(cfg, sink, lock), max_workers=3).run(
        recipe, [f"q{i}" for i in range(12)], identity="cuenta1")   # identity GLOBAL en run_kwargs

    assert all(r.ok for r in out)
    vals = list(sink.values())
    # pese al identity='cuenta1' global, cada hilo usa un perfil DISTINTO (base para w0, clones #w<n> para el resto)
    assert len(set(vals)) == len(vals), f"perfiles compartidos pese al override: {sink}"
    assert vals.count("cuenta1") <= 1                         # a lo sumo el worker 0 usa la base
    assert all(v == "cuenta1" or str(v).startswith("cuenta1#w") for v in vals)


# ---- fastpath: _target_url resuelve el HOST/ORIGEN plantillado (regresión render_url dejaba el netloc crudo) --
def test_target_url_resuelve_host_plantillado():
    # (baja/regresión) un placeholder en el HOST debe resolverse igual que el navegador (render_template), no quedar
    # como '{region}' literal (fallo DNS) — render_url solo re-codificaba path/query y dejaba el netloc intacto.
    from talos.fastpath import _target_url
    from talos.recipe import Recipe
    r = Recipe("r", params=["region", "query"])
    r.goto("https://{region}.tramites.example/consulta?doc={query}")
    assert _target_url(r, {"region": "antioquia", "query": "1 234 567"}) == \
        "https://antioquia.tramites.example/consulta?doc=1+234+567"   # host resuelto; el valor de query recodificado


def test_target_url_resuelve_origen_plantillado():
    # (baja/regresión) un placeholder que expande a un ORIGEN completo ('{base}'='https://h') no debe percent-
    # codificarse ('https%3A%2F%2F...' → esquema inválido → fast-path inútil): se sustituye CRUDO como el navegador.
    from talos.fastpath import _target_url
    from talos.recipe import Recipe
    r = Recipe("r", params=["base", "doc"])
    r.goto("{base}/consulta?doc={doc}")
    assert _target_url(r, {"base": "https://portal.example", "doc": "123"}) == \
        "https://portal.example/consulta?doc=123"
    # un valor de dato con barras SIN origen ('a/b') ya NO se empalma como varios segmentos: se percent-codifica a
    # %2F (RN-02: MISMA URL que render_url; antes divergían y contra un router estricto una vía daba 404). Para
    # estructura de ruta real, el autor la pone en la PLANTILLA ('.../{a}/{b}/...'), no en un valor de dato.
    r2 = Recipe("r2", params=["seg", "doc"])
    r2.goto("https://h/x/{seg}/y?doc={doc}")
    assert _target_url(r2, {"seg": "a/b", "doc": "123"}) == "https://h/x/a%2Fb/y?doc=123"


def test_target_url_valor_con_ampersand_sigue_recodificado():
    # (RN-02, no-regresión) un VALOR de dato con '&' —aunque traiga '/'— NO se empalma crudo: se percent-codifica,
    # para no partir la query y devolver el registro de OTRA entidad. El '/' no lo convierte en estructural.
    from talos.fastpath import _target_url
    from talos.recipe import Recipe
    r = Recipe("r", params=["query"])
    r.goto("https://portal.example/c?rs={query}")
    assert _target_url(r, {"query": "A/B & C"}) == "https://portal.example/c?rs=A%2FB+%26+C"


# ---- runner: el atajo HTTP (transporte/fast-path) es SOLO de LECTURA (at-most-once, no doble envío) ----------
def test_atajo_http_solo_lectura(monkeypatch, tmp_path):
    from talos import runner as R
    from talos import RecipeRunner, Talos
    from talos.runner import RunResult
    from talos.recipe import Field, Recipe

    class _Boom(Exception):
        pass

    class _FakeBrowser:            # revienta al entrar → prueba que la ejecución llegó a la vía navegador
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            raise _Boom()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(R, "TalosBrowser", _FakeBrowser)
    called = {"n": 0}

    def _fake_transport(self, recipe, query, params):
        called["n"] += 1
        return RunResult(recipe.name, query, ok=True, data={"ok": "x"}, meta={"transport": True})

    monkeypatch.setattr(RecipeRunner, "_try_transport", _fake_transport)
    monkeypatch.setattr(RecipeRunner, "_try_fast_path", lambda self, *a, **k: None)
    rr = RecipeRunner(Talos())

    # LECTURA (sin submit) + prefer_http → SÍ toma el atajo directo (no toca el navegador)
    read = Recipe(name="r", start_url="https://p/x", fields=[Field(name="ok", optional=False)]).goto("https://p/x")
    res = rr._run_impl(read, "1", prefer_http=True)
    assert called["n"] == 1 and res.ok and res.meta.get("transport") is True

    # ESCRITURA (tiene submit) + prefer_http → NO toma el atajo: cae al navegador (el fake revienta) y JAMÁS llama
    # _try_transport (si lo hiciera, replay reejecutaría el POST = doble radicación irreversible sin ledger).
    called["n"] = 0
    write = (Recipe(name="w", start_url="https://p/x", fields=[Field(name="ok", optional=False)])
             .goto("https://p/x").fill("c", "{query}").click("Enviar", selector="#e", submit=True))
    with pytest.raises(_Boom):
        rr._run_impl(write, "1", prefer_http=True, submit_ledger=str(tmp_path / "led"))
    assert called["n"] == 0        # el atajo NUNCA se intentó en una receta de ESCRITURA


def test_replay_transport_rechaza_receta_de_escritura():
    # (defensa en profundidad) aunque una receta ANTIGUA traiga un transport plantado, si tiene un paso submit,
    # replay_transport se niega (None) SIN hacer la petición → un POST plantado nunca se re-radica.
    from talos.transport import replay_transport
    from talos.recipe import Field, Recipe, Transport

    recipe = Recipe(name="w", fields=[Field(name="estado", optional=False)],
                    transport=Transport(method="POST", url="https://p/api", kind="json",
                                        map={"estado": ["estado"]}))
    recipe.click("Enviar", selector="#e", submit=True)          # convierte la receta en ESCRITURA
    called = {"req": False}

    def fake(*a, **k):
        called["req"] = True
        raise AssertionError("no debe pedirse")

    assert replay_transport(recipe, query="1", requester=fake) is None
    assert called["req"] is False                              # ni siquiera se intentó la petición


# ============ Salida cerrada con proxy requerido, vigilante, robots acotado y URL de render ============

# ---- pool: la alerta/heartbeat respeta el fail-closed de egreso (require_proxy) — no fuga la IP (B1) --
def test_alert_egress_fail_closed_require_proxy(monkeypatch):
    # (baja, security-egress) _egress DEBE pasar por resolve_egress(require_proxy=...): bajo require_proxy sin proxy
    # NO se egresa (ni make_requester se invoca) → el webhook/heartbeat NUNCA sale por la IP cruda. Antes construía el
    # requester sin resolve_egress y caía a httpx.post/get DIRECTOS (sin proxy) → fuga B1 para las alertas.
    from talos import http as H
    from talos.pool import RecipeBatchRunner

    class _Cfg:
        def __init__(self, proxy, require_proxy):
            self.proxy, self.require_proxy = proxy, require_proxy

    class _Talos:
        def __init__(self, cfg):
            self.config = cfg

    seen = {"proxy": [], "reqs": []}

    def _fake_make_requester(*, proxy=None):
        seen["proxy"].append(proxy)

        def _req(method, url, **kw):
            seen["reqs"].append((method, url))

            class _R:
                status_code, headers, text = 200, {}, ""
            return _R()
        return ("fake", _req)

    monkeypatch.setattr(H, "make_requester", _fake_make_requester)

    # require_proxy=True SIN proxy → _egress None (fail-closed): nada sale, make_requester NI se llama
    closed = RecipeBatchRunner(_Talos(_Cfg(proxy=None, require_proxy=True)))
    assert closed._egress() is None
    closed._post("https://hook/x", {"a": 1})
    closed._get("https://hb/ping")
    assert seen["reqs"] == [] and seen["proxy"] == []          # ni por proxy ni por IP directa (resolve_egress cortó)

    # require_proxy=True CON proxy → egresa POR el proxy (se propaga a make_requester)
    seen["proxy"].clear(); seen["reqs"].clear()
    ok = RecipeBatchRunner(_Talos(_Cfg(proxy="http://p:8080", require_proxy=True)))
    ok._post("https://hook/x", {"a": 1})
    assert seen["proxy"] == ["http://p:8080"] and seen["reqs"] == [("POST", "https://hook/x")]

    # require_proxy=False SIN proxy → retrocompatible: egreso directo permitido (proxy=None), sin romper nada
    seen["proxy"].clear(); seen["reqs"].clear()
    default = RecipeBatchRunner(_Talos(_Cfg(proxy=None, require_proxy=False)))
    default._get("https://hb/ping")
    assert seen["proxy"] == [None] and seen["reqs"] == [("GET", "https://hb/ping")]


# ---- runner: el watchdog se CANCELA aunque el LAUNCH del navegador reviente (timer no fugado) ------
def test_watchdog_cancelado_si_falla_el_launch(monkeypatch):
    # (alta, concurrency-resource-lifecycle) si TalosBrowser/browser.context revientan ANTES del try interno, el
    # finally interno (dentro del `with browser.context`) NO corre → el timer quedaba armado y al vencer mataba el
    # Chromium SANO del ítem siguiente de la misma identidad. El try/finally EXTERNO garantiza el cancel.
    from talos import RecipeRunner, Talos
    from talos import runner as R
    from talos.recipe import Field, Recipe

    events = []
    Real = R._Watchdog

    class _SpyWatchdog(Real):
        def start(self):
            events.append("start")
            super().start()

        def cancel(self):
            events.append("cancel")
            super().cancel()

    class _Boom(Exception):
        pass

    class _FakeBrowser:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            raise _Boom()                          # el arranque de Chromium revienta (p.ej. SingletonLock huérfano)

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(R, "_Watchdog", _SpyWatchdog)
    monkeypatch.setattr(R, "TalosBrowser", _FakeBrowser)

    rr = RecipeRunner(Talos())
    read = Recipe(name="r", start_url="https://p/x", fields=[Field(name="ok", optional=False)]).goto("https://p/x")
    with pytest.raises(_Boom):
        rr._run_impl(read, "1", item_budget_s=60)              # presupuesto > 0 → se arma el watchdog
    assert events == ["start", "cancel"]                       # armado Y cancelado pese al fallo del launch


# ---- robots: el fetch de robots.txt CAPA el cuerpo (host no confiable) — sin OOM ------------------
def test_robots_fetch_capado_no_oom_y_respeta_polaridad(monkeypatch):
    # (baja, dos-untrusted-input) un host hostil podía stremear un cuerpo enorme; resp.read() sin tope → OOM. Ahora se
    # lee a lo sumo el tope+1 y, si excede, robots ILEGIBLE (respeta strict/fail-open). Paridad con el fetch de sitemap.
    from talos.robots import _DENY_ALL, _MAX_ROBOTS_BYTES, RobotsChecker

    class _HugeResp:
        def __init__(self):
            self.reads = []

        def read(self, n=-1):
            self.reads.append(n)                   # devuelve EXACTAMENTE lo pedido (simula stream sin fin, acotado por n)
            return b"a" * (n if n and n > 0 else 4 * 1024 * 1024)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    huge = _HugeResp()
    rc = RobotsChecker("Bot")                                  # fail-open (default)
    monkeypatch.setattr(rc, "_open", lambda req: huge)
    assert rc.can_fetch("https://hostil.example/x") is True     # gigante → ilegible → fail-open (permite), sin OOM
    assert rc._cache["hostil.example"] is None
    assert huge.reads == [_MAX_ROBOTS_BYTES + 1]               # LEYÓ ACOTADO: una sola lectura del tope+1

    rc2 = RobotsChecker("Bot", strict=True)                    # strict → fail-closed
    monkeypatch.setattr(rc2, "_open", lambda req: _HugeResp())
    assert rc2.can_fetch("https://hostil.example/x") is False
    assert rc2._cache["hostil.example"] is _DENY_ALL

    class _SmallResp:                                          # un robots NORMAL (bajo el tope) sigue parseando bien
        def read(self, n=-1):
            return b"User-agent: *\nDisallow: /priv\n"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    rc3 = RobotsChecker("Bot")
    monkeypatch.setattr(rc3, "_open", lambda req: _SmallResp())
    assert rc3.can_fetch("https://ok.example/publico") is True
    assert rc3.can_fetch("https://ok.example/priv/x") is False  # sin regresión: las reglas siguen aplicándose


# ---- fastpath: un VALOR de dato con '/' en posición de RUTA rinde IGUAL por navegador que por transporte --
def test_render_goto_url_igual_a_render_url_para_valor_con_barras():
    # (baja, correctness/RN-02) un radicado '2024/12/000123' en un segmento de ruta: render_goto_url (navegador) NO
    # debe empalmarlo crudo como TRES segmentos mientras render_url (transporte) lo codifica a UNO. Ambas puntas de
    # LECTURA deben rendir EXACTAMENTE la misma URL, o contra un router estricto una casa la ruta y la otra da 404.
    from talos.fastpath import render_goto_url
    from talos.transport import render_url
    tmpl = "https://portal.example/consulta/{query}"
    vals = {"query": "2024/12/000123"}
    got = render_goto_url(tmpl, vals)
    assert got == render_url(tmpl, vals)                       # no divergen
    assert got == "https://portal.example/consulta/2024%2F12%2F000123"   # UN segmento codificado (RN-02)


def test_render_goto_url_origen_por_valor_sigue_crudo():
    # (no-regresión) un valor que aporta ORIGEN (esquema/host) SÍ se empalma crudo (como el navegador/render_template):
    # solo la barra de un valor que NO es origen deja de ser estructural.
    from talos.fastpath import _provides_origin, render_goto_url
    assert _provides_origin("https://portal.example") and _provides_origin("//cdn.host") and _provides_origin("http://h")
    assert not _provides_origin("2024/12/000123") and not _provides_origin("a/b")
    assert render_goto_url("{base}/consulta?doc={doc}",
                           {"base": "https://portal.example", "doc": "123"}) == \
        "https://portal.example/consulta?doc=123"


# ============ Verificación de procedencia truncada, carreras de seguimiento y reversión de notificaciones ============

# ---- provenance: --expected-head detecta el truncado de COLA y el CLI AVISA sin ancla -------------
def test_provenance_expected_head_detecta_truncado_de_cola(tmp_path):
    # (baja, trust-gap-tail-truncation) borrar las ÚLTIMAS N entradas NO rompe ningún eslabón (enlaces hacia atrás);
    # el ancla expected_head (entry_hash de la última entrada esperada, de un checkpoint firmado aparte) lo detecta.
    p = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(p)
    for i in range(4):
        led.append(sha256=chr(97 + i) * 64, captured_at=f"t{i}")
    head_real = led.entries()[-1]["entry_hash"]
    lines = p.read_text(encoding="utf-8").splitlines()
    p.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")    # truncar la cola a 2 entradas
    assert P.verify_file(p).ok                                     # sin ancla: la cadena de 2 verifica ok (limitación)
    rep = P.verify_file(p, expected_head=head_real)
    assert not rep.ok                                              # con ancla de cabeza: se detecta el truncado
    assert any("head inesperado" in x["reason"] for x in rep.problems)


def test_cli_verify_evidence_avisa_sin_ancla_y_soporta_expected_head(tmp_path, capsys):
    # (baja) el CLI expone --expected-head Y advierte explícitamente cuando NO se pasa NINGUNA ancla externa
    # (sin ella no se puede detectar el truncado de cola / vaciado).
    from talos.cli import main
    p = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(p)
    for i in range(3):
        led.append(sha256=chr(97 + i) * 64, captured_at=f"t{i}")

    # sin ancla → imprime el AVISO de tail-truncation (--allow-unsigned: solo revisión estructural, exit 0)
    with pytest.raises(SystemExit):
        main(["verify-evidence", str(p), "--allow-unsigned"])
    out = capsys.readouterr().out
    assert "sin ancla externa" in out.lower()

    # --expected-head EQUIVOCADO → FALLA (exit 1): el flag existe y llega a verify_file
    with pytest.raises(SystemExit) as bad:
        main(["verify-evidence", str(p), "--allow-unsigned", "--expected-head", "deadbeef"])
    assert bad.value.code == 1
    assert any("head inesperado" in ln for ln in capsys.readouterr().out.splitlines())


# ---- changes: el ciclo get→diff→put se serializa por clave (TOCTOU de corridas solapadas) ---------
def test_track_toctou_corridas_solapadas_no_duplican_changed(tmp_path):
    # (baja, concurrency-toctou) dos corridas SOLAPADAS del MISMO registro (misma key) NO deben avanzar la base
    # dos veces y emitir 'changed' DUPLICADO: get→diff→put se serializa bajo el lock por-clave del SnapshotStore.
    from talos.changes import SnapshotStore, track
    from talos.runner import RunResult

    s = SnapshotStore(tmp_path / "snap")
    track(RunResult("r", "1", ok=True, data={"estado": "vigente"}), s)   # base D1

    barrier = threading.Barrier(8)
    results = []
    lock = threading.Lock()

    def _run():
        barrier.wait()                                    # alinear los 8 en el instante de máximo riesgo TOCTOU
        cs = track(RunResult("r", "1", ok=True, data={"estado": "liquidado"}), s)   # todos ven el MISMO D2
        with lock:
            results.append(cs.status)

    ths = [threading.Thread(target=_run) for _ in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()

    assert results.count("changed") == 1                  # UNA sola transición detectada (no una por hilo)
    assert results.count("same") == 7                     # el resto ve la base ya avanzada → 'same'


def test_snapshotstore_key_lock_no_ensucia_keys(tmp_path):
    # (no-regresión) el archivo de lock '<hash>.json.lock' NO debe aparecer en keys() (glob '*.json').
    from talos.changes import SnapshotStore, track
    from talos.runner import RunResult
    s = SnapshotStore(tmp_path / "snap")
    track(RunResult("r", "1", ok=True, data={"estado": "x"}), s)
    assert s.keys() == ["r|1"]                             # solo la clave real, no el .lock


# ---- runner: durabilidad SIMÉTRICA — si NINGÚN sink entrega el cambio, la base se REVIERTE ---------
def test_emit_change_notify_unico_sink_falla_revierte_base(tmp_path):
    # (media, correctness) change_log=None y notify como ÚNICO sink: si notify falla, la base NO debe quedar
    # avanzada (si no, la próxima corrida ve 'same' y el cambio se pierde PARA SIEMPRE). Se revierte para re-detectar.
    from talos.changes import SnapshotStore, track
    from talos.runner import RecipeRunner, RunResult

    s = SnapshotStore(tmp_path / "snap")
    track(RunResult("r", "1", ok=True, data={"estado": "vigente"}), s)
    base_antes = s.get("r|1")["data"]

    def _notify_falla(oc, r):
        raise RuntimeError("blip de red")

    RecipeRunner._emit_change(RunResult("r", "1", ok=True, data={"estado": "liquidado"}),
                              s, (), None, _notify_falla)   # change_log=None, notify falla
    assert s.get("r|1")["data"] == base_antes               # base REVERTIDA → el cambio se re-detectará

    seen = []
    RecipeRunner._emit_change(RunResult("r", "1", ok=True, data={"estado": "liquidado"}), s, (), None,
                              lambda oc, r: seen.append(oc))
    assert seen == ["changed"]                              # la próxima corrida RE-detecta el cambio (no perdido)


def test_emit_change_log_unico_sink_falla_revierte_base(tmp_path):
    # (media, no-regresión de rondas previas) change_log como ÚNICO sink que falla → revertir la base también.
    from talos.changes import SnapshotStore, track
    from talos.runner import RecipeRunner, RunResult

    s = SnapshotStore(tmp_path / "snap")
    track(RunResult("r", "1", ok=True, data={"estado": "vigente"}), s)
    base_antes = s.get("r|1")["data"]

    class _LogFalla:
        def record(self, cs):
            raise RuntimeError("disco lleno")

    RecipeRunner._emit_change(RunResult("r", "1", ok=True, data={"estado": "liquidado"}),
                              s, (), _LogFalla(), None)       # notify=None, log falla
    assert s.get("r|1")["data"] == base_antes                # base REVERTIDA


def test_emit_change_log_durable_falla_revierte_aunque_notify_entregue(tmp_path):
    # (media, durability-regression) el sink DURABLE (change_log) y notify NO son intercambiables: si el log durable
    # FALLA pero notify entrega, la base DEBE revertirse igual. Antes ('≥1 sink entregó ⇒ no revertir') el ChangeLog
    # auditable —el "item de mayor valor" de F4— NUNCA contenía la transición y jamás se re-detectaba: un auditor no
    # la vería. La posible doble-notificación de la próxima corrida es preferible a perder el registro auditable.
    from talos.changes import SnapshotStore, track
    from talos.runner import RecipeRunner, RunResult

    s = SnapshotStore(tmp_path / "snap")
    track(RunResult("r", "1", ok=True, data={"estado": "vigente"}), s)
    base_antes = s.get("r|1")["data"]

    class _LogFalla:
        def record(self, cs):
            raise RuntimeError("disco lleno")

    seen = []
    RecipeRunner._emit_change(RunResult("r", "1", ok=True, data={"estado": "liquidado"}),
                              s, (), _LogFalla(), lambda oc, r: seen.append(oc))
    assert seen == ["changed"]                               # notify SÍ entregó (la alerta efímera salió)
    assert s.get("r|1")["data"] == base_antes                # …pero la base se REVIRTIÓ: el log durable falló

    # la próxima corrida RE-detecta el cambio → ahora el log durable SÍ lo capta (no se perdió el registro auditable)
    class _LogOk:
        def __init__(self):
            self.vistos = []

        def record(self, cs):
            self.vistos.append(cs.status)

    logok = _LogOk()
    RecipeRunner._emit_change(RunResult("r", "1", ok=True, data={"estado": "liquidado"}),
                              s, (), logok, None)
    assert logok.vistos == ["changed"]                       # re-detectado y registrado de forma durable
    assert s.get("r|1")["data"] == {"estado": "liquidado"}   # ahora sí la base avanza (durable confirmó)


def test_emit_change_log_durable_ok_notify_falla_no_revierte(tmp_path):
    # (media, contrapartida) si el sink DURABLE confirma (el registro auditable quedó a disco) y solo falla notify
    # (alerta efímera), la base NO se revierte: el ChangeLog ya tiene la transición; revertir duplicaría el registro
    # auditable y re-alertaría sin necesidad. La durabilidad se ancla en el log durable, no en la alerta.
    from talos.changes import SnapshotStore, track
    from talos.runner import RecipeRunner, RunResult

    s = SnapshotStore(tmp_path / "snap")
    track(RunResult("r", "1", ok=True, data={"estado": "vigente"}), s)

    class _LogOk:
        def __init__(self):
            self.vistos = []

        def record(self, cs):
            self.vistos.append(cs.status)

    def _notify_falla(oc, r):
        raise RuntimeError("blip de red")

    logok = _LogOk()
    RecipeRunner._emit_change(RunResult("r", "1", ok=True, data={"estado": "liquidado"}),
                              s, (), logok, _notify_falla)
    assert logok.vistos == ["changed"]                       # el log durable SÍ registró
    assert s.get("r|1")["data"] == {"estado": "liquidado"}   # base AVANZADA (no revertida: el durable confirmó)


# ============ Verificación de procedencia sin cascada, pools HTTP por hilo, bloqueos por mayúsculas y restricción de permisos ============

# ---- provenance: verify_file FILTRA líneas JSON-válidas-pero-no-entrada antes de verify_chain ------
def test_provenance_verify_file_linea_no_entrada_no_cascadea_sobre_las_firmadas(tmp_path):
    # (media, correctness-regression) una sola línea JSON-válida SIN entry_hash (backup de otra herramienta, o write
    # desgarrado que quedó JSON-válido) NO debe alimentarse a verify_chain como entrada intermedia: si lo hiciera,
    # correría el índice y dispararía en CASCADA 'prev roto'/'seq fuera de orden' sobre TODAS las entradas firmadas
    # SIGUIENTES → un juez concluiría 'MANIPULADA' sobre evidencia íntegra y firmada. verify_file la FILTRA (igual que
    # _load) y la reporta como corrupta: ok=False (hay basura) pero SIN cascada de veredicto falso.
    priv, pub = P.generate_keypair()
    p = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(p, private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")            # entrada 0 firmada
    # Herramienta externa añade una línea JSON-válida SIN entry_hash ENTRE las dos entradas firmadas…
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"note": "backup done"}) + "\n")
    led2 = P.EvidenceLedger(p, private_pem=priv)             # _load la salta → sella la 1 contigua a la 0
    led2.append(sha256="b" * 64, captured_at="t1")           # entrada 1 firmada (prev = entry_hash de la 0)

    rep = P.verify_file(p, pub)
    assert not rep.ok                                        # hay una línea extraña → ok=False (fail-closed correcto)
    assert rep.count == 2                                    # se verificaron las 2 entradas firmadas (índice NO corrido)
    assert any("entry_hash" in x["reason"] or "entrada de cadena" in x["reason"] for x in rep.problems)
    # CLAVE: NINGUNA de las 2 entradas firmadas reporta 'prev roto'/'seq fuera de orden'/'entry_hash no coincide':
    # el cascade de 'manipulada' falso desapareció (antes: la 1, genuina, se marcaba manipulada).
    assert not any(("prev roto" in x["reason"] or "fuera de orden" in x["reason"]
                    or "entry_hash no coincide" in x["reason"]) for x in rep.problems)


def test_provenance_verify_file_linea_no_dict_no_cascadea(tmp_path):
    # (media, misma clase) una línea JSON no-dict (42, [], "x") tampoco debe correr el índice y cascadear sobre las
    # entradas legítimas siguientes: se filtra a corruptas ("no es un objeto") sin romper la cadena real.
    priv, pub = P.generate_keypair()
    p = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(p, private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")
    with p.open("a", encoding="utf-8") as fh:
        fh.write("42\n")                                     # línea JSON válida pero NO objeto
    led2 = P.EvidenceLedger(p, private_pem=priv)
    led2.append(sha256="b" * 64, captured_at="t1")

    rep = P.verify_file(p, pub)
    assert not rep.ok and rep.count == 2
    assert any("no es un objeto" in x["reason"] for x in rep.problems)
    assert not any(("prev roto" in x["reason"] or "fuera de orden" in x["reason"]) for x in rep.problems)


# ---- concurrent: ParallelBatch CIERRA los pools HTTP thread-local de cada worker (no filtra sockets) ---
def test_parallelbatch_cierra_pools_http_por_hilo(monkeypatch):
    # (baja, resource-leak) close_pool() estaba definido pero NADIE lo invocaba: los clientes HTTP thread-local de los
    # workers se filtraban (sockets en CLOSE_WAIT) hasta el GC. ParallelBatch debe cerrarlos DETERMINISTAMENTE, en el
    # propio hilo worker, antes de que el executor lo destruya.
    import talos.http as H
    import talos.concurrent as C

    cerrados = {"ids": []}
    lock = threading.Lock()
    orig_close = H.close_pool

    def _spy_close():
        with lock:
            cerrados["ids"].append(threading.get_ident())
        orig_close()

    monkeypatch.setattr(H, "close_pool", _spy_close)

    class _Talos:
        def run_recipe(self, recipe, query="", **kw):
            # simular que el worker abrió un cliente HTTP en SU hilo (thread-local): fuerza que haya pool que cerrar
            H._pool.__dict__.setdefault("curl", {})[""] = type("S", (), {"close": lambda self: None})()
            return RunResult(getattr(recipe, "name", "r"), query, ok=True)

    from talos.recipe import Recipe
    out = C.ParallelBatch(lambda: _Talos(), max_workers=3).run(Recipe("lote"), [f"q{i}" for i in range(9)])
    assert all(r.ok for r in out)
    # close_pool se llamó UNA vez por CADA hilo worker distinto que trabajó (uno-por-hilo vía la barrera)
    assert len(cerrados["ids"]) == len(set(cerrados["ids"]))   # nunca dos cierres en el mismo hilo
    assert len(set(cerrados["ids"])) >= 1


def test_drain_http_pools_no_cuelga_sin_hilos():
    # (robustez) el drenaje es best-effort: con un executor ya agotado / sin hilos no debe colgar ni lanzar.
    import talos.concurrent as C
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as ex:
        C._drain_http_pools(ex, 2)                            # sin trabajo previo → no-op determinista, sin colgar


# ====================================================================================================
# PASADA FINAL — regresiones de los últimos hallazgos confirmados
# ====================================================================================================

# ---- provenance: _lock_for colapsa el CASING en Windows (FS case-insensitive) ----------------------
@pytest.mark.skipif(__import__("os").name != "nt", reason="casing-insensitive solo aplica a Windows/NTFS")
def test_provenance_lock_mismo_archivo_distinto_casing_comparte_lock(tmp_path):
    # (media) dos EvidenceLedger del MISMO archivo con casing distinto (creados ANTES de que exista: resolve()
    # preserva el casing dado en rutas inexistentes) obtenían locks DISTINTOS → appends entrelazados, cadena rota.
    a = P.EvidenceLedger(tmp_path / "ledger.jsonl")
    b = P.EvidenceLedger(tmp_path / "LEDGER.JSONL")
    assert a._lock is b._lock                              # normcase: un solo lock → serialización preservada


@pytest.mark.skipif(__import__("os").name != "nt", reason="casing-insensitive solo aplica a Windows/NTFS")
def test_provenance_append_concurrente_distinto_casing_mantiene_cadena(tmp_path):
    # (media) el escenario REPRODUCIDO del hallazgo: appends concurrentes vía dos casings del mismo archivo.
    la = P.EvidenceLedger(tmp_path / "c.jsonl")
    lb = P.EvidenceLedger(tmp_path / "C.JSONL")
    barrier = threading.Barrier(2)

    def _seal(led, tag):
        barrier.wait()
        for k in range(25):
            led.append(sha256=f"{tag}{k}".ljust(64, "0"), captured_at=f"t{tag}{k}")

    ths = [threading.Thread(target=_seal, args=(la, "a")), threading.Thread(target=_seal, args=(lb, "b"))]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    rep = P.verify_file(tmp_path / "c.jsonl")
    assert rep.ok and rep.count == 50                      # ni entradas perdidas ni 'prev' roto


# ---- provenance: verify_file NO materializa una línea gigante aunque el archivo CREZCA tras el stat ----
def test_provenance_verify_file_tope_aunque_el_archivo_crezca_tras_stat(tmp_path, monkeypatch):
    # (baja, DoS/TOCTOU) la 'segunda barrera' debe cortar por bytes LEÍDOS (por bloques), no confiar en el
    # st_size medido una sola vez: un archivo que crece tras el stat con UNA línea gigante sin '\n' agotaba la
    # RAM del verificador. Se simula el crecimiento con un stat que MIENTE (pequeño) sobre un archivo grande.
    import types
    monkeypatch.setattr(P, "_MAX_VERIFY_BYTES", 4096)
    real = tmp_path / "crece.jsonl"
    real.write_bytes(b'{"x":"' + b"A" * (4 * 4096) + b'"}')      # una sola línea, 4x el tope, sin salto final

    class _CreceTrasStat:
        """Path-like cuyo stat reporta el tamaño VIEJO (pre-crecimiento); open lee el archivo real (grande)."""

        def exists(self):
            return True

        def stat(self):
            return types.SimpleNamespace(st_size=10)             # pasa la primera barrera (tamaño 'viejo')

        def open(self, *a, **k):
            return real.open(*a, **k)

    monkeypatch.setattr(P, "Path", lambda x: x)                  # verify_file usa el objeto tal cual
    rep = P.verify_file(_CreceTrasStat())
    assert not rep.ok
    assert any("excede el tope" in pr["reason"] for pr in rep.problems)


def test_provenance_verify_file_ultima_linea_sin_salto_se_procesa(tmp_path):
    # (regresión del rewrite por bloques) la última línea SIN salto final (EOF sin '\n') debe procesarse igual.
    priv, pub = P.generate_keypair()
    p = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(p, private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")
    led.append(sha256="b" * 64, captured_at="t1")
    p.write_bytes(p.read_bytes().rstrip(b"\n"))            # quitar el salto final
    rep = P.verify_file(p, pub)
    assert rep.ok and rep.count == 2 and rep.authenticated


# ---- cli: restricción REAL del archivo de clave al usuario (Windows: icacls, no chmod) ------
def test_restringir_a_usuario_no_lanza_y_conserva_acceso_del_dueno(tmp_path):
    # (baja) en Windows chmod(0600) es un no-op (solo read-only; ACLs heredadas intactas). El helper restringe
    # de verdad (icacls) y NUNCA lanza; el dueño conserva lectura/escritura.
    import warnings

    from talos import _permisos as L
    f = tmp_path / "clave.pem"
    f.write_bytes(b"---PEM---")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        L._restringir_a_usuario(f)                         # no lanza
        L._restringir_a_usuario(tmp_path / "no_existe")    # inexistente → best-effort, tampoco lanza
    assert f.read_bytes() == b"---PEM---"                  # el dueño sigue pudiendo leer
    f.write_bytes(b"---PEM2---")                           # y escribir


@pytest.mark.skipif(__import__("os").name != "nt", reason="ACLs NTFS solo en Windows")
def test_restringir_a_usuario_quita_herencia_en_windows(tmp_path):
    # En Windows el archivo debe quedar SIN herencia y concedido solo al usuario actual.
    import os
    import subprocess

    from talos import _permisos as L
    f = tmp_path / "clave.pem"
    f.write_bytes(b"secreto")
    L._restringir_a_usuario(f)
    out = subprocess.run(["icacls", str(f)], capture_output=True, text=True).stdout
    usuario = (os.environ.get("USERNAME") or "").lower()
    assert usuario and usuario in out.lower()              # el usuario actual está concedido
    assert "(I)" not in out                                # sin herencia: ninguna entrada heredada


# ---- fastpath: separadores de miles SOLO en agrupaciones reales (no fusionar números distintos) -----
def test_confirm_echo_no_fusiona_numeros_distintos():
    # (baja) '1234567 2024' colapsaba a '12345672024': el query CORRECTO '1234567' dejaba de confirmar (falso
    # negativo) y un query '12345672024' confirmaba un token que el campo nunca contuvo (eco espurio, roza RN-02).
    assert confirm_echo("1234567 2024", "1234567")         # números distintos: el query correcto SÍ confirma
    assert confirm_echo("CC 1234567 exp 2024", "1234567")
    assert not confirm_echo("1234567 2024", "12345672024")  # no fabricar un token cruzando el límite
    assert not confirm_echo("100 200", "100")              # token-completo se mantiene
    # las agrupaciones de miles REALES siguen colapsando (grupos de exactamente 3):
    assert confirm_echo("1 234 567", "1234567")
    assert confirm_echo("1.234.567", "1234567")
    assert confirm_echo("12,345", "12345")
    assert confirm_echo("1.234.567", "1.234.567")          # simetría query/eco
    assert not confirm_echo("111234567", "1234567")        # embebido sigue sin confirmar (otra persona)
    assert not confirm_echo("1 2345", "12345")             # grupo de 4 no es agrupación de miles


# ---- concurrent: identity FALSY no desactiva el aislamiento por-worker ------------------------------
def test_worker_identity_falsy_sigue_aislando(tmp_path):
    # (media) con recipe.identity None/"" (p.ej. '"identity": null' en el JSON) TODOS los workers recibían
    # override None → N Chromium sobre el MISMO user-data-dir ('default'), la data-race que el módulo previene.
    from talos.concurrent import ParallelBatch
    from talos.recipe import Recipe

    class _Cfg:
        storage_dir = tmp_path

    class _T:
        config = _Cfg()

    for ident in (None, ""):
        r = Recipe("r")
        r.identity = ident
        assert ParallelBatch._worker_identity(_T(), r, 0) is None          # worker 0: perfil base, sin override
        w1 = ParallelBatch._worker_identity(_T(), r, 1)
        w2 = ParallelBatch._worker_identity(_T(), r, 2)
        assert w1 and w2 and w1 != w2                                      # 1..N SIEMPRE aislados y distintos
        assert w1.endswith("#w1") and w2.endswith("#w2")
    # con identity None la semilla es la carpeta real del perfil base ('default')
    r = Recipe("r")
    r.identity = None
    assert ParallelBatch._worker_identity(_T(), r, 1) == "default#w1"


def test_worker_identity_falsy_siembra_desde_el_perfil_base_real(tmp_path):
    # El clon del worker debe sembrarse desde la carpeta que usará el worker 0 (la de _safe_identity(base)).
    from talos.browser import _safe_identity
    from talos.concurrent import ParallelBatch
    from talos.recipe import Recipe

    class _Cfg:
        storage_dir = tmp_path

    class _T:
        config = _Cfg()

    base_dir = tmp_path / _safe_identity(None)             # 'default': el perfil que usaría el worker 0
    base_dir.mkdir()
    (base_dir / "Cookies").write_text("sesion", encoding="utf-8")
    r = Recipe("r")
    r.identity = None
    w1 = ParallelBatch._worker_identity(_T(), r, 1)
    assert (tmp_path / w1 / "Cookies").exists()            # clon caliente sembrado desde el base REAL
