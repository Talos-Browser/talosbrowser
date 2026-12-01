"""Techo de seguridad, sin Chromium: trazas y diario sellados con ``seal_profile``, la clave de sellado en
memoria, el aviso de permisos de ``TALOS_SEAL_KEY_FILE`` y ``Config.hide_identity``.

La medición de la clave en la memoria del proceso y las trazas con Chromium real están en
``test_seguridad_cuentas_sellado_real.py`` (Linux). Ver ``docs/DISENO.md`` §5."""
from __future__ import annotations

import gc
import logging
import os
import stat
import sys
import threading
import types
from pathlib import Path

import pytest

from _fake_pw import FakeContext, browser_with
from test_cobertura_runner import CPage, _install_browser, _talos
from talos import identityalias as IA
from talos import metrics as M
from talos import seal
from talos import sealedprofile as SP
from talos.config import Config
from talos.journal import DONE, Journal
from talos.recipe import Recipe
from talos.runner import RecipeRunner
from talos.session_cookies import SessionFileError

CENTINELA = "CENTINELA_T23_token"


@pytest.fixture
def clave():
    return seal.generate_key()


@pytest.fixture
def posix(monkeypatch, tmp_path):
    """«Fuera de Windows» simulado y una carpeta temporal como RAM (como ``test_perfil_sellado.py``)."""
    monkeypatch.setattr(seal, "has_dpapi", lambda: False)
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.delenv(seal.ENV_KEY_FILE, raising=False)
    ram = tmp_path / "ram"
    ram.mkdir()
    return ram


class _Lista(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lineas: list = []

    def emit(self, record):
        self.lineas.append(record.getMessage())


@pytest.fixture
def logs():
    M.get_logger("talos")
    h = _Lista()
    lg = logging.getLogger("talos")
    nivel = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    try:
        yield h.lineas
    finally:
        lg.removeHandler(h)
        lg.setLevel(nivel)


# ---- fila 11: la clave de sellado en memoria --------------------------------------------------------------------------
def test_wipe_pone_a_cero_la_clave_derivada_y_la_deja_inservible():
    k = seal.SealKey(os.urandom(32))
    dk = k._dk
    assert isinstance(dk, bytearray) and len(dk) == 32 and any(dk)
    blob = seal.seal_aes(b"dato", k, purpose="p")
    k.wipe()
    assert dk == bytearray(32)
    with pytest.raises(seal.SealKeyError, match="borró de la memoria"):
        seal.seal_aes(b"dato", k, purpose="p")
    with pytest.raises(seal.SealKeyError):
        seal.open_aes(blob, k, purpose="p")


class _AesQueBorra:
    """Simula la carrera: otro hilo llama a ``wipe()`` justo cuando AES va a usar la clave (AESGCM lee el
    ``bytearray`` en cada llamada, así que cifraría con la clave a medio poner en cero)."""

    def __init__(self, k):
        self.k, self.aes = k, k._aes

    def encrypt(self, *a):
        self.k.wipe()
        return self.aes.encrypt(*a)

    def decrypt(self, *a):
        self.k.wipe()
        return self.aes.decrypt(*a)


def test_wipe_a_mitad_de_sellar_es_error_y_no_un_sellado_con_la_clave_en_cero():
    k = seal.SealKey(os.urandom(32))
    k._aes = _AesQueBorra(k)
    with pytest.raises(seal.SealKeyError, match="a mitad de uso"):
        seal.seal_aes(b"dato", k, purpose="p")
    k2 = seal.SealKey(os.urandom(32))
    blob = seal.seal_aes(b"dato", k2, purpose="p")
    k2._aes = _AesQueBorra(k2)
    with pytest.raises(seal.SealKeyError, match="a mitad de uso"):       # no «archivo alterado»
        seal.open_aes(blob, k2, purpose="p")


def test_al_liberarse_la_sealkey_su_clave_derivada_queda_en_cero():
    k = seal.SealKey(os.urandom(32))
    dk = k._dk
    del k
    gc.collect()
    assert dk == bytearray(32)


def test_la_misma_clave_sigue_abriendo_lo_sellado_tras_soltarla():
    material = os.urandom(32)
    blob = seal.seal_aes(b"dato", seal.SealKey(material), purpose="p")
    gc.collect()
    assert seal.open_aes(blob, seal.SealKey(material), purpose="p") == b"dato"


@pytest.mark.skipif(sys.implementation.name != "cpython", reason="borrar bytes solo se hace en CPython")
def test_borrar_bytes_propios_los_pone_a_cero():
    b = bytes(os.urandom(32))
    seal._borrar(b)
    assert b == bytes(32)
    ba = bytearray(b"secreto")
    seal._borrar(ba)
    assert ba == bytearray(7)


def test_base64_en_bytes_da_la_misma_clave_que_en_texto(clave):
    assert seal.coerce_key(clave.encode("ascii")) == seal.coerce_key(clave)
    assert seal.coerce_key(bytearray(b" " + clave.encode("ascii") + b"\n")) == seal.coerce_key(clave)
    urlsafe = clave.replace("+", "-").replace("/", "_").rstrip("=")
    assert seal.coerce_key(urlsafe.encode("ascii")) == seal.coerce_key(clave)
    for malo in (b"no-es-base64!!", "\u00f1".encode("utf-8"), b"QUJD"):
        with pytest.raises(seal.SealKeyError):
            seal.coerce_key(malo)


def test_coerce_key_no_toca_los_bytes_de_quien_llama():
    crudo = bytes(os.urandom(32))
    copia = bytes(bytearray(crudo))
    seal.coerce_key(crudo)
    assert crudo == copia


def test_forget_keys_suelta_la_cache_y_la_clave_se_borra(monkeypatch, clave, tmp_path):
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    archivo = tmp_path / "clave"
    archivo.write_text(clave + "\n", encoding="ascii")
    if os.name != "nt":
        os.chmod(archivo, 0o600)
    monkeypatch.setenv(seal.ENV_KEY_FILE, str(archivo))
    k1 = seal.resolve_key(None)
    assert seal.resolve_key(None) is k1                   # cacheada
    dk = k1._dk
    del k1
    assert seal.forget_keys() == 1
    gc.collect()
    assert dk == bytearray(32)                            # nadie la tenía: su clave derivada quedó en cero
    k2 = seal.resolve_key(None)                           # relee el archivo: la misma clave
    assert k2 == seal.coerce_key(clave) and seal.forget_keys() == 1


def test_stop_suelta_las_claves_solo_con_seal_profile(monkeypatch, tmp_path):
    llamadas: list = []
    monkeypatch.setattr(seal, "forget_keys", lambda: llamadas.append(1) or 0)
    browser_with(Config(storage_dir=tmp_path / "a")).stop()
    assert llamadas == []                                 # sin el flag, stop() como antes
    browser_with(Config(storage_dir=tmp_path / "b", seal_profile=True)).stop()
    assert llamadas == [1]


# ---- fila 12: permisos de TALOS_SEAL_KEY_FILE -------------------------------------------------------------------------
def _avisos(lineas) -> int:
    return sum("seal_key_file_permissions" in ln for ln in lineas)


@pytest.mark.skipif(os.name == "nt", reason="en Windows los bits de modo no dicen quién puede leer")
def test_aviso_si_el_archivo_de_la_clave_lo_leen_otros(monkeypatch, tmp_path, clave, logs):
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.setattr(seal, "_PERMISOS_AVISADOS", set())
    archivo = tmp_path / "clave"
    archivo.write_text(clave, encoding="ascii")
    os.chmod(archivo, 0o644)
    monkeypatch.setenv(seal.ENV_KEY_FILE, str(archivo))
    assert seal.resolve_key(None) == seal.coerce_key(clave)       # aviso, no error
    assert _avisos(logs) == 1 and "0o644" in logs[-1] and clave not in "".join(logs)
    seal.forget_keys()
    seal.resolve_key(None)
    assert _avisos(logs) == 1                                     # uno por proceso y archivo
    seal.forget_keys()


@pytest.mark.skipif(os.name == "nt", reason="en Windows los bits de modo no dicen quién puede leer")
@pytest.mark.parametrize("modo", [0o600, 0o400])
def test_sin_aviso_si_solo_lo_lee_su_dueno(monkeypatch, tmp_path, clave, logs, modo):
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.setattr(seal, "_PERMISOS_AVISADOS", set())
    archivo = tmp_path / "clave"
    archivo.write_text(clave, encoding="ascii")
    os.chmod(archivo, modo)
    monkeypatch.setenv(seal.ENV_KEY_FILE, str(archivo))
    assert seal.resolve_key(None) is not None
    seal.forget_keys()
    assert _avisos(logs) == 0


@pytest.mark.skipif(os.name == "nt", reason="en Windows los bits de modo no dicen quién puede leer")
def test_sin_aviso_bajo_run_secrets_y_aviso_si_es_de_otro_usuario(monkeypatch, tmp_path, logs):
    monkeypatch.setattr(seal, "_PERMISOS_AVISADOS", set())
    abierto = types.SimpleNamespace(st_mode=stat.S_IFREG | 0o444, st_uid=os.getuid())
    assert seal._avisar_permisos("/run/secrets/talos_seal_key", abierto) is False      # lo pone el orquestador
    assert seal._avisar_permisos("/var/run/secrets/talos_seal_key", abierto) is False
    ajeno = types.SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=os.getuid() + 4242)
    if os.getuid() + 4242 != 0:
        assert seal._avisar_permisos(str(tmp_path / "x"), ajeno) is True
    root = types.SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0)
    assert seal._avisar_permisos(str(tmp_path / "y"), root) is False                    # de root, 0600: bien
    assert _avisos(logs) == (1 if os.getuid() + 4242 != 0 else 0)


@pytest.mark.skipif(os.name != "nt", reason="solo en Windows")
def test_en_windows_no_hay_aviso_de_permisos(monkeypatch):
    monkeypatch.setattr(seal, "_PERMISOS_AVISADOS", set())
    st = types.SimpleNamespace(st_mode=stat.S_IFREG | 0o666, st_uid=0)
    assert seal._avisar_permisos("C:/claves/clave", st) is False


# ---- fila 9: el diario de checkpoint_path ------------------------------------------------------------------------------
def _diario() -> Journal:
    j = Journal("r", f"q-{CENTINELA}")
    j.record(0, "goto", DONE, url=f"https://p/x?token={CENTINELA}")
    j.record(1, "click", "failed", error=f"falló en https://p/x?token={CENTINELA}")
    return j


def test_diario_sellado_sin_el_token_en_claro_y_vuelve_con_la_clave(tmp_path, clave):
    p = tmp_path / "cp.json"
    j = _diario()
    j.sealed, j.seal_key = True, clave
    j.save(p)
    raw = p.read_bytes()
    assert seal.is_sealed(raw) and CENTINELA.encode() not in raw
    if os.name != "nt":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    j2 = Journal.load(p, seal_key=clave)
    assert j2.sealed is True and j2.records == j.records and j2.query == j.query
    with pytest.raises(SessionFileError, match="no hay clave"):
        Journal.load(p)
    with pytest.raises(SessionFileError, match="otra clave"):
        Journal.load(p, seal_key=seal.generate_key())


def test_diario_sellado_sin_clave_falla_y_no_escribe_en_claro(tmp_path, monkeypatch):
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.delenv(seal.ENV_KEY_FILE, raising=False)
    p = tmp_path / "cp.json"
    j = _diario()
    j.sealed = True
    with pytest.raises(seal.SealKeyError):
        j.save(p)
    assert not p.exists() and not any(tmp_path.iterdir())


def test_load_or_new_no_empieza_limpio_encima_de_un_diario_sellado(tmp_path, clave, monkeypatch):
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.delenv(seal.ENV_KEY_FILE, raising=False)
    p = tmp_path / "cp.json"
    j = _diario()
    j.recipe_hash = "h"
    j.sealed, j.seal_key = True, clave
    j.save(p)
    assert Journal.load_or_new(p, "r", j.query, "h", seal_key=clave).is_done(0)
    with pytest.raises(SessionFileError):
        Journal.load_or_new(p, "r", j.query, "h")                  # sin la clave: error, no un diario nuevo
    p.write_text("{no es json", encoding="utf-8")                  # en claro y corrupto: se empieza limpio, como antes
    assert Journal.load_or_new(p, "r", j.query, "h").records == []


def test_sin_sellar_el_diario_es_el_json_de_siempre(tmp_path):
    p = tmp_path / "cp.json"
    j = _diario()
    j.save(p)
    assert p.read_text(encoding="utf-8") == j.to_json() and CENTINELA in p.read_text(encoding="utf-8")
    assert Journal.load(p).sealed is False


def _receta() -> Recipe:
    r = Recipe("lec", start_url=f"https://p/x?token={CENTINELA}")
    r.goto(f"https://p/x?token={CENTINELA}")
    r.goto(f"https://p/y?token={CENTINELA}")
    r.click("Falta", selector="#falta")
    return r


def test_runner_con_seal_profile_sella_el_checkpoint_y_reanuda(monkeypatch, tmp_path, posix, clave):
    cp = tmp_path / "cp.json"
    _install_browser(monkeypatch, CPage({}))
    t = _talos(tmp_path / "s", seal_profile=True, seal_profile_dir=str(posix), seal_key=clave)
    res = RecipeRunner(t).run(_receta(), "q", checkpoint_path=cp)
    assert res.ok is False
    raw = cp.read_bytes()
    assert seal.is_sealed(raw) and CENTINELA.encode() not in raw
    _install_browser(monkeypatch, CPage({"#falta": [{"text": "ya está"}]}))
    res2 = RecipeRunner(_talos(tmp_path / "s", seal_profile=True, seal_profile_dir=str(posix), seal_key=clave)).run(
        _receta(), "q", checkpoint_path=cp, resume=True)
    assert res2.ok is True and res2.meta["resumed_from"] == 1
    assert seal.is_sealed(cp.read_bytes())


def test_runner_sin_la_clave_no_reanuda_desde_cero_un_checkpoint_sellado(monkeypatch, tmp_path, posix, clave):
    cp = tmp_path / "cp.json"
    _install_browser(monkeypatch, CPage({}))
    RecipeRunner(_talos(tmp_path / "s", seal_profile=True, seal_profile_dir=str(posix), seal_key=clave)).run(
        _receta(), "q", checkpoint_path=cp)
    antes = cp.read_bytes()
    with pytest.raises(SessionFileError):
        RecipeRunner(_talos(tmp_path / "s", seal_profile=True, seal_profile_dir=str(posix),
                            seal_key=seal.generate_key())).run(_receta(), "q", checkpoint_path=cp, resume=True)
    assert cp.read_bytes() == antes                                # lo sellado queda intacto


def test_runner_sin_seal_profile_el_checkpoint_sigue_en_claro(monkeypatch, tmp_path):
    cp = tmp_path / "cp.json"
    _install_browser(monkeypatch, CPage({}))
    RecipeRunner(_talos(tmp_path / "s")).run(_receta(), "q", checkpoint_path=cp)
    assert CENTINELA in cp.read_text(encoding="utf-8")


def test_en_windows_seal_profile_no_sella_el_checkpoint(monkeypatch, tmp_path, clave):
    monkeypatch.setattr(seal, "has_dpapi", lambda: True)          # «Windows»: seal_profile no cambia nada
    cp = tmp_path / "cp.json"
    _install_browser(monkeypatch, CPage({}))
    RecipeRunner(_talos(tmp_path / "s", seal_profile=True, seal_key=clave)).run(_receta(), "q", checkpoint_path=cp)
    assert not seal.is_sealed(cp.read_bytes())


# ---- fila 8: la traza de Config.trace ----------------------------------------------------------------------------------
class _Traza(FakeContext):
    """Contexto con ``tracing``: ``stop(path=...)`` escribe un zip falso con un centinela (lo que haría Playwright)."""
    escritos: list = []

    def __init__(self, **kw):
        super().__init__(**kw)
        self.tracing = types.SimpleNamespace(start=lambda **k: None, stop=self._stop)

    def _stop(self, path=None):
        Path(path).write_bytes(b"PK\x03\x04" + CENTINELA.encode() + os.urandom(3000))
        _Traza.escritos.append(Path(path))


def _sin_centinela(carpeta: Path) -> bool:
    return not any(CENTINELA.encode() in p.read_bytes() for p in carpeta.rglob("*") if p.is_file())


def test_traza_con_perfil_sellado_queda_sellada_y_se_abre_con_la_clave(tmp_path, posix, clave):
    _Traza.escritos = []
    ev = tmp_path / "ev"
    cfg = Config(storage_dir=tmp_path / "s", seal_profile=True, seal_profile_dir=str(posix), seal_key=clave,
                 trace=True, evidence_dir=ev)
    br = browser_with(cfg, factory=_Traza)
    with br.context("cuenta_a", trace_label="lectura"):
        kw = br._pw.chromium.launches[0][1]
        raiz = SP._raiz_por_perfil(posix, br.profile_dir("cuenta_a"))
        assert Path(kw["traces_dir"]) == raiz / "trazas"          # lo que Playwright graba durante la traza: en RAM
    assert br.last_trace == ev / "lectura_trace.zip.sealed"
    assert [p.parent for p in _Traza.escritos] == [raiz / "trazas"]   # el zip en claro se escribió en la RAM
    assert not raiz.exists()
    assert not (ev / "lectura_trace.zip").exists() and _sin_centinela(ev) and _sin_centinela(tmp_path / "s")
    abierta = SP.open_trace(br.last_trace, tmp_path / "abierta.zip", key=clave)
    assert abierta.read_bytes().startswith(b"PK\x03\x04" + CENTINELA.encode())
    with pytest.raises(SessionFileError):
        SP.open_trace(br.last_trace, tmp_path / "otra.zip", key=seal.generate_key())
    assert not (tmp_path / "otra.zip").exists()
    assert SP.open_trace(br.last_trace, key=clave) == ev / "lectura_trace.zip"   # por defecto, sin .sealed


def test_stop_trace_del_runner_sella_con_el_perfil_abierto(tmp_path, posix, clave):
    _Traza.escritos = []
    ev = tmp_path / "ev"
    ev.mkdir()
    cfg = Config(storage_dir=tmp_path / "s", seal_profile=True, seal_profile_dir=str(posix), seal_key=clave)
    br = browser_with(cfg, factory=_Traza)
    with br.context("cuenta_a") as ctx:
        dest = br.stop_trace(ctx, ev / "receta_trace.zip")
    assert dest == ev / "receta_trace.zip.sealed" and _sin_centinela(ev)
    assert CENTINELA.encode() in SP.open_trace(dest, tmp_path / "x.zip", key=clave).read_bytes()


def test_sin_seal_profile_la_traza_es_el_zip_de_siempre(tmp_path):
    _Traza.escritos = []
    ev = tmp_path / "ev"
    ev.mkdir()
    br = browser_with(Config(storage_dir=tmp_path / "s", trace=True, evidence_dir=ev), factory=_Traza)
    with br.context("cuenta_a", trace_label="lectura") as ctx:
        assert "traces_dir" not in br._pw.chromium.launches[0][1]
        assert br.stop_trace(ctx, ev / "otra_trace.zip") == ev / "otra_trace.zip"
    assert br.last_trace == ev / "lectura_trace.zip" and CENTINELA.encode() in br.last_trace.read_bytes()


def test_modelo_compartido_con_seal_profile_tambien_sella_la_traza(tmp_path, posix, clave):
    sellador = SP.TraceSealer(Config(seal_profile=True, seal_profile_dir=str(posix), seal_key=clave), "cuenta_a")
    _Traza.escritos = []
    ctx = _Traza()
    from talos.browser import _detener_traza
    ev = tmp_path / "ev"
    ev.mkdir()
    dest = _detener_traza(ctx, ev / "c_trace.zip", sellador)
    assert dest.name == "c_trace.zip.sealed" and _sin_centinela(ev)
    assert _Traza.escritos[0].parent == sellador.traces_dir() and not _Traza.escritos[0].exists()
    with pytest.raises(seal.SealKeyError):
        SP.TraceSealer(Config(seal_profile=True, seal_profile_dir=str(posix)))


def test_si_el_sellado_de_la_traza_falla_no_queda_nada_en_claro(tmp_path, posix, clave, monkeypatch):
    _Traza.escritos = []
    ev = tmp_path / "ev"
    cfg = Config(storage_dir=tmp_path / "s", seal_profile=True, seal_profile_dir=str(posix), seal_key=clave,
                 trace=True, evidence_dir=ev)
    monkeypatch.setattr(SP, "seal_file", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "sin espacio")))
    br = browser_with(cfg, factory=_Traza)
    with br.context("cuenta_a", trace_label="lectura"):
        pass
    assert br.last_trace is None                                    # el trace nunca rompe el cierre
    assert not _Traza.escritos[0].exists() and (not ev.exists() or _sin_centinela(ev))


# ---- fila 13: Config.hide_identity --------------------------------------------------------------------------------------
@pytest.fixture
def alias_limpio(monkeypatch):
    monkeypatch.setattr(M, "_ALIAS_IDENTIDAD", {})
    monkeypatch.setattr(IA, "_SALES", {})


def _cfg_oculta(tmp_path, **kw) -> Config:
    return Config(storage_dir=tmp_path / "s", hide_identity=True, **kw)


def test_hide_identity_carpeta_derivada_estable_y_distinta_por_cuenta(tmp_path, alias_limpio, clave):
    br = browser_with(_cfg_oculta(tmp_path, seal_key=clave))
    a, b = br.profile_dir("cuenta_a"), br.profile_dir("cuenta_b")
    assert a.name.startswith("h_") and len(a.name) == 34 and a.name != b.name
    assert "cuenta_a" not in a.name and a.parent == (tmp_path / "s").resolve()
    IA._SALES.clear()                                              # otro proceso: relee la sal del disco
    assert browser_with(_cfg_oculta(tmp_path, seal_key=clave)).profile_dir("cuenta_a") == a
    sal = (tmp_path / "s" / IA.SALT_NAME).read_bytes()
    assert seal.is_sealed(sal)                                     # con clave: la sal no se lee sin ella
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == sorted([a.name, b.name, IA.SALT_NAME])


def test_hide_identity_sin_clave_sal_en_claro_0600_y_la_misma_al_llegar_la_clave(tmp_path, alias_limpio, monkeypatch,
                                                                                 clave, logs):
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.delenv(seal.ENV_KEY_FILE, raising=False)
    a = browser_with(_cfg_oculta(tmp_path)).profile_dir("cuenta_a")
    p = tmp_path / "s" / IA.SALT_NAME
    assert len(p.read_bytes()) == 32 and sum("identity_names_salt_plaintext" in ln for ln in logs) == 1
    if os.name != "nt":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    IA._SALES.clear()
    assert browser_with(_cfg_oculta(tmp_path, seal_key=clave)).profile_dir("cuenta_a") == a   # mismos nombres
    assert seal.is_sealed(p.read_bytes())                          # y la sal ya va sellada
    IA._SALES.clear()
    with pytest.raises(SessionFileError):                          # sellada y sin clave: error, nunca otra sal
        browser_with(_cfg_oculta(tmp_path)).profile_dir("cuenta_a")


def test_hide_identity_los_logs_llevan_el_alias(tmp_path, alias_limpio, clave, logs):
    br = browser_with(_cfg_oculta(tmp_path, seal_key=clave))
    a = br.profile_dir("cuenta_a")
    M.log_kv(M.get_logger("talos.prueba"), logging.INFO, "evento", identity="cuenta_a", otro="x")
    assert logs[-1] == f"event=evento identity={a.name} otro=x"
    assert M.identity_label("cuenta_a") == a.name and M.identity_label("nunca_vista") == "nunca_vista"


def test_hide_identity_varios_hilos_a_la_vez_misma_sal(tmp_path, alias_limpio, clave):
    nombres: list = []
    barrera = threading.Barrier(6)

    def uno():
        barrera.wait()
        IA._SALES.pop(str((tmp_path / "s").resolve()), None)
        nombres.append(IA.alias(tmp_path / "s", "cuenta_a", clave))

    hilos = [threading.Thread(target=uno) for _ in range(6)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    assert len(set(nombres)) == 1 and len(nombres) == 6
    assert not [p for p in (tmp_path / "s").iterdir() if p.name != IA.SALT_NAME]   # ni temporales sueltos


def test_hide_identity_dos_creadores_a_la_vez_gana_uno(tmp_path, clave):
    """La carrera entre procesos: dos crean la sal a la vez; ``os.link`` deja publicar solo a uno y el otro usa
    la del ganador (sin el enlace atómico, el segundo pisaría la sal y la primera cuenta cambiaría de carpeta)."""
    base = tmp_path / "s"
    base.mkdir()
    p = base / IA.SALT_NAME
    assert IA._escribir(p, b"A" * 32, crear=True) is True
    assert IA._escribir(p, b"B" * 32, crear=True) is False
    assert p.read_bytes() == b"A" * 32 and sorted(x.name for x in base.iterdir()) == [IA.SALT_NAME]


def test_hide_identity_apagado_es_como_siempre(tmp_path, alias_limpio):
    br = browser_with(Config(storage_dir=tmp_path / "s"))
    assert br.profile_dir("cuenta_a").name == "cuenta_a"
    assert not (tmp_path / "s" / IA.SALT_NAME).exists() and M._ALIAS_IDENTIDAD == {}
    assert M.identity_label("cuenta_a") == "cuenta_a"


def test_hide_identity_los_workers_de_run_concurrent_siembran_su_carpeta(tmp_path, alias_limpio, clave):
    from talos.browser import profile_path_for
    from talos.concurrent import _seed_worker_profile
    cfg = _cfg_oculta(tmp_path, seal_key=clave)
    base = profile_path_for(cfg, "cuenta_a")
    base.mkdir(parents=True)
    (base / "Preferences").write_text("{}", encoding="utf-8")
    _seed_worker_profile(Path(cfg.storage_dir), "cuenta_a", "cuenta_a#w1", config=cfg)
    w1 = profile_path_for(cfg, "cuenta_a#w1")
    assert (w1 / "Preferences").is_file() and w1.name.startswith("h_")
    assert not any("cuenta_a" in p.name for p in (tmp_path / "s").iterdir())


def test_hide_identity_la_carpeta_de_la_cuenta_tambien_lleva_el_alias(tmp_path, alias_limpio, clave):
    br = browser_with(_cfg_oculta(tmp_path, seal_key=clave))
    acc = br.account("cuenta_a", check_url="http://127.0.0.1:9/panel", login_when="/login")
    try:
        acc.host._store.transact(lambda s: s)                       # escribe el almacén de la cuenta
        alias = br.profile_dir("cuenta_a").name
        assert acc.host.folder.name == alias and acc.host.folder.parent.name == ".talos_accounts"
        assert any(acc.host.folder.iterdir())
        assert not [p for p in (tmp_path / "s").rglob("*") if "cuenta_a" in p.name]   # sin el nombre en el volumen
    finally:
        acc.host.close()
    sin = browser_with(Config(storage_dir=tmp_path / "t")).account("cuenta_a", check_url="http://127.0.0.1:9/panel",
                                                                  login_when="/login")
    try:
        assert sin.host.folder.name == "cuenta_a"                  # sin el flag, como siempre
    finally:
        sin.host.close()


def test_hide_identity_con_perfil_sellado_atado_a_la_carpeta_derivada(tmp_path, posix, alias_limpio, clave):
    cfg = _cfg_oculta(tmp_path, seal_profile=True, seal_profile_dir=str(posix), seal_key=clave)
    br = browser_with(cfg)
    with br.context("cuenta_a"):
        pass
    prof = br.profile_dir("cuenta_a")
    assert (prof / SP.SEALED_NAME).is_file() and prof.name.startswith("h_")
    with br.context("cuenta_a"):                                  # reabre: el sellado va atado a la carpeta derivada
        pass
