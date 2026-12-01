"""Lo aprendido tampoco entra en lo importado cuando la carpeta del perfil no existía al empezar la corrida (la
primera de la identidad), cuando estaba vacía, ni en un sistema de archivos sin inodo de carpeta.

Antes la corrida anotaba la carpeta al empezar (inodo y ficha) y el guardado no escribía si ya era otra. Sin carpeta
al empezar no había con qué comparar; un import a una identidad nueva la llenaba en su sitio (mismo inodo y sin ficha);
y sin inodo ni ficha no se comparaba. Ahora todo import deja su ficha (``.talos.gen``) antes de escribir nada, con el
candado hermano tomado, y sin carpeta al empezar el guardado no entra en una que la lleve."""
from __future__ import annotations

import os
import stat
import threading

import pytest

from talos import learned
from talos import session as SES
from talos.profilelock import GEN_NAME, ProfileInUseError, swap_sibling
from talos.session import export_profile, import_profile
from tests.test_aprendido_import import _guardados, _res
from tests.test_import_recuperacion_corte import NUEVO, VIEJO, _perfil, _sin_entorno, talos_log  # noqa: F401  (fixtures)
from tests.test_learned import _receta
from tests.test_revision_import_recuperacion import _cfg, _cortado, _valor, _zip


@pytest.fixture(autouse=True)
def _avisos_frescos(monkeypatch):
    monkeypatch.setattr(learned, "_AVISADOS", set())


def _empezar(storage, identidad="a"):
    _, ses = learned.begin(_cfg(storage), _receta(), identidad)
    return ses


# ---- 1. la primera corrida de la identidad -------------------------------------------------------------------------
def test_primera_corrida_y_un_import_que_la_reemplaza_no_guarda(tmp_path, talos_log):  # noqa: F811
    """La carpeta no existe al empezar; la crea el navegador de la corrida y, ya sin su candado, un import con
    ``overwrite`` pone ahí otra cuenta. Antes lo aprendido (con texto de la página de la de antes) entraba."""
    storage = tmp_path / "d"
    zipp = _zip(tmp_path, NUEVO)
    ses = _empezar(storage)
    assert ses.profile_id == learned._SIN_CARPETA
    _perfil(storage, "a", VIEJO)                                    # lo que deja el navegador de la corrida
    import_profile(storage, "a", zipp, overwrite=True)
    assert ses.guardar(_res()) is False and _guardados(storage) == []
    assert "profile_replaced" in talos_log.getvalue()


def test_primera_corrida_sin_navegador_y_un_import_a_la_identidad_nueva_no_guarda(tmp_path):
    """Una corrida que no abre el perfil (solo HTTP) no crea la carpeta, y un import sin ``overwrite`` la crea y la llena
    en su sitio: ahora con ficha."""
    storage = tmp_path / "d"
    zipp = _zip(tmp_path, NUEVO)
    ses = _empezar(storage)
    import_profile(storage, "a", zipp)
    assert (storage / "a" / GEN_NAME).is_file() and _valor(storage / "a") == NUEVO
    assert ses.guardar(_res()) is False and _guardados(storage) == []


def test_carpeta_vacia_al_empezar_y_un_import_que_la_llena_no_guarda(tmp_path):
    """La carpeta existe vacía y el import la llena en su sitio: mismo inodo, y antes sin ficha."""
    storage = tmp_path / "d"
    (storage / "a").mkdir(parents=True)
    zipp = _zip(tmp_path, NUEVO)
    ses = _empezar(storage)
    assert ses.profile_id not in (None, learned._SIN_CARPETA)
    import_profile(storage, "a", zipp)
    assert ses.guardar(_res()) is False and _guardados(storage) == []


def test_primera_corrida_sin_import_crea_y_guarda(tmp_path):
    """Sin import, la primera corrida guarda como siempre, también en la carpeta que creó su navegador (sin ficha)."""
    storage = tmp_path / "d"
    ses = _empezar(storage)
    _perfil(storage, "a", VIEJO)
    assert ses.guardar(_res()) is True and _guardados(storage) == [f"{ses.hash}.json"]


def test_un_import_cortado_se_termina_al_empezar_y_la_corrida_guarda_en_el(tmp_path):
    """Un import cortado entre sus dos renombres deja la carpeta fuera. La corrida lo termina al empezar, como al abrir,
    y su carpeta es la importada: lo aprendido entra. Si contara como «sin carpeta», la ficha del import lo rechazaría."""
    storage = tmp_path / "d"
    _cortado(storage, "a")
    (swap_sibling(storage / "a", "imp", "0123abcd") / GEN_NAME).write_bytes(b"f" * 32)   # como la de un import real
    ses = _empezar(storage)
    assert ses.profile_id not in (None, learned._SIN_CARPETA) and _valor(storage / "a") == NUEVO
    assert ses.guardar(_res()) is True and _guardados(storage) == [f"{ses.hash}.json"]


# ---- 2. sin inodo de carpeta ---------------------------------------------------------------------------------------
@pytest.fixture
def sin_inodo(monkeypatch):
    """Toda carpeta con ``st_ino`` 0, como FAT o algunos montajes de red."""
    real = os.stat

    class _St:
        def __init__(self, st):
            self._st = st

        def __getattr__(self, nombre):
            return 0 if nombre == "st_ino" else getattr(self._st, nombre)

    def stat_(p, *a, **k):
        st = real(p, *a, **k)
        return _St(st) if stat.S_ISDIR(st.st_mode) else st
    monkeypatch.setattr(os, "stat", stat_)


def test_sin_inodo_y_nunca_importada_tambien_se_compara(tmp_path, sin_inodo):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    zipp = _zip(tmp_path, NUEVO)
    ses = _empezar(storage)
    assert ses.profile_id[1:] == (0, b"")                            # antes, None: no se comparaba
    import_profile(storage, "a", zipp, overwrite=True)
    assert ses.guardar(_res()) is False and _guardados(storage) == []


def test_sin_inodo_y_sin_import_guarda(tmp_path, sin_inodo):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    ses = _empezar(storage)
    assert ses.guardar(_res()) is True and _guardados(storage) == [f"{ses.hash}.json"]


def test_sin_inodo_el_export_durante_un_import_tampoco_mezcla(tmp_path, sin_inodo, monkeypatch):
    from tests.test_export_cambio import _import_a_mitad, _valores
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    zipp = _zip(tmp_path, NUEVO)
    n = _import_a_mitad(monkeypatch, storage, zipp)
    out = export_profile(storage, "a", tmp_path / "out.zip")
    monkeypatch.undo()
    assert n["imports"] == 1 and _valores(out) == {NUEVO}


def test_una_ficha_que_no_se_puede_leer_no_da_la_carpeta_por_buena(tmp_path):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    (storage / "a" / GEN_NAME).mkdir()                 # abrirla da un OSError que no es FileNotFoundError
    ses = _empezar(storage)
    assert ses.profile_id[2] is None
    assert ses.guardar(_res()) is False and _guardados(storage) == []


# ---- 3. el guardado y el import a una identidad nueva a la vez -----------------------------------------------------
def _guardar_antes_de_la_ficha(monkeypatch, ses) -> dict:
    """El guardado justo después de que el import tome el candado del perfil (y cree la carpeta), antes de su ficha."""
    real = SES._fichar_vacia
    caja: dict = {}

    def fichar(*a, **k):
        caja["r"] = ses.guardar(_res())
        return real(*a, **k)
    monkeypatch.setattr(SES, "_fichar_vacia", fichar)
    return caja


def test_lo_aprendido_que_entra_antes_de_la_ficha_hace_fallar_el_import(tmp_path, monkeypatch):
    """La carpeta está vacía y sin ficha: el guardado escribe, y el import, al mirar con el hermano, la ve llena y no
    importa nada. No quedan mezclados."""
    storage = tmp_path / "d"
    zipp = _zip(tmp_path, NUEVO)
    caja = _guardar_antes_de_la_ficha(monkeypatch, _empezar(storage))
    with pytest.raises(ProfileInUseError, match="lo llenó"):
        import_profile(storage, "a", zipp)
    assert caja["r"] is True and _valor(storage / "a") is None and not (storage / "a" / GEN_NAME).exists()


def test_con_un_zip_sellado_tampoco_se_mezcla(tmp_path, monkeypatch):
    """Antes el import sellado a una identidad nueva solo rechazaba datos en claro: lo aprendido (``.talos_learned``),
    o el ``.talos_profile`` y la ``.talos_session`` de otro import, se quedaban junto a lo suyo."""
    from talos import seal
    from talos.sealedprofile import SEALED_NAME
    from tests.test_perfil_sellado_bordes import _base_sellada
    monkeypatch.setattr(seal, "has_dpapi", lambda: False)
    clave = seal.generate_key()
    ram = tmp_path / "ram"
    ram.mkdir()
    _base_sellada(tmp_path, ram, clave)
    zipp = export_profile(tmp_path / "storage", "cuenta_a", tmp_path / "s.zip")
    dest = import_profile(tmp_path / "otro", "cuenta_a", zipp, seal_key=clave)    # sin carrera: importa y deja ficha
    assert (dest / GEN_NAME).is_file() and (dest / SEALED_NAME).is_file()
    storage = tmp_path / "d"
    caja = _guardar_antes_de_la_ficha(monkeypatch, _empezar(storage, "cuenta_a"))
    with pytest.raises(ProfileInUseError, match="lo llenó"):
        import_profile(storage, "cuenta_a", zipp, seal_key=clave)
    assert caja["r"] is True and not (storage / "cuenta_a" / SEALED_NAME).exists()


def test_dos_imports_sellados_a_la_identidad_nueva_no_se_mezclan(tmp_path, monkeypatch):
    """El import de B mira que la identidad esté vacía y, antes de su candado, otro import pone la cuenta A entera. Antes,
    B (sellado) solo rechazaba datos en claro: ponía su ``.talos_profile`` y dejaba la ``.talos_session`` de A."""
    from talos import seal
    from talos import session_cookies as SC
    from talos.profilelock import ProfileLock
    from talos.sealedprofile import SEALED_NAME
    from tests.test_perfil_sellado_bordes import _base_sellada, _leer
    monkeypatch.setattr(seal, "has_dpapi", lambda: False)
    clave = seal.generate_key()
    ram = tmp_path / "ram"
    ram.mkdir()
    zips = {}
    for cuenta in ("A", "B"):
        prof = _base_sellada(tmp_path / cuenta, ram, clave, nombre="x", valor=cuenta.encode())
        if cuenta == "A":
            SC.write_records(prof, [{"cookie": {"name": "sid", "value": "de-A", "domain": "a.test", "path": "/",
                                                "expires": -1}, "seen_at": 1.0}], key=clave)
        zips[cuenta] = export_profile(tmp_path / cuenta / "storage", "x", tmp_path / f"{cuenta}.zip",
                                      include_session=True)
    storage = tmp_path / "d"
    real = ProfileLock.acquire
    hecho: list = []

    def acquire(self, *a, **k):
        if not hecho and self.path.parent == storage / "x":
            hecho.append(1)
            import_profile(storage, "x", zips["A"], seal_key=clave)   # A entero, entre la comprobación de B y su candado
        return real(self, *a, **k)
    monkeypatch.setattr(ProfileLock, "acquire", acquire)
    with pytest.raises(ProfileInUseError, match="lo llenó"):
        import_profile(storage, "x", zips["B"], seal_key=clave)
    assert hecho and _leer(storage / "x", ram, clave).endswith(b"_A")              # queda A, entero y solo
    assert SC.read_records(storage / "x", key=clave)[0]["cookie"]["value"] == "de-A"
    assert (storage / "x" / SEALED_NAME).is_file()


def test_en_carrera_pasa_uno_solo(tmp_path):
    """Una corrida que empezó sin carpeta guarda mientras un import llena la identidad nueva, 40 vueltas: pasa uno solo
    (lo aprendido o el import), nunca los dos. Antes pasaban los dos siempre que el guardado llegaba después."""
    zipp = _zip(tmp_path, NUEVO)
    for i in range(40):
        storage = tmp_path / f"d{i}"
        ses = _empezar(storage)
        juntos = threading.Barrier(2)
        caja: dict = {}

        def importar():
            juntos.wait(10)
            try:
                import_profile(storage, "a", zipp)
                caja["imp"] = True
            except (ProfileInUseError, FileExistsError):
                caja["imp"] = False
        h = threading.Thread(target=importar)
        h.start()
        juntos.wait(10)
        guardo = ses.guardar(_res())
        h.join(30)
        assert guardo != caja["imp"], (i, guardo, caja)
        assert guardo == bool(_guardados(storage))
        assert _valor(storage / "a") == (NUEVO if caja["imp"] else None)
