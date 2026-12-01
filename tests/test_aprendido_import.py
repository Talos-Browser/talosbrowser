"""Lo aprendido por una corrida no entra en el perfil que un ``import_profile(overwrite=True)`` puso en su lugar.

Lo aprendido se guarda al terminar la corrida, con el navegador ya cerrado y sin el candado del perfil. Si en ese hueco
un import cambiaba la carpeta del perfil (otra cuenta, otra copia), lo aprendido de la de antes (selectores, huellas con
el texto de la página, como «Juan Pérez ▾») entraba en la importada. Ahora la corrida anota la carpeta al empezar
(``(st_dev, st_ino)``) y el guardado, con el candado hermano tomado, no escribe si ya es otra."""
from __future__ import annotations

import os

import pytest

from talos import learned
from talos.session import import_profile
from tests.test_import_recuperacion_corte import NUEVO, VIEJO, _perfil, _sin_entorno, talos_log  # noqa: F401  (fixtures)
from tests.test_learned import _aprendida, _receta
from tests.test_revision_import_recuperacion import HASH, _cfg, _hueco, _terminar, _valor, _zip


@pytest.fixture(autouse=True)
def _avisos_frescos(monkeypatch):
    monkeypatch.setattr(learned, "_AVISADOS", set())


def _res():
    return type("R", (), {"ok": True, "updated_recipe": _aprendida()})()


def _guardado(storage):
    return storage / "a" / learned.DIR_NAME / f"{HASH}.json"


def _guardados(storage) -> list:
    d = storage / "a" / learned.DIR_NAME
    return sorted(x.name for x in d.glob("*.json")) if d.is_dir() else []


def _sin_inodo(storage) -> bool:
    return os.stat(storage / "a").st_ino == 0


def test_tras_un_import_lo_aprendido_de_antes_no_entra_en_el_importado(tmp_path, talos_log):  # noqa: F811
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    if _sin_inodo(storage):
        pytest.skip("el sistema de archivos no da inodo de carpeta")
    antes = learned._id_perfil(_cfg(storage), "a")
    import_profile(storage, "a", _zip(tmp_path, NUEVO), overwrite=True)
    assert _valor(storage / "a") == NUEVO
    assert learned.save(_cfg(storage), "a", HASH, {"steps": []}, profile_id=antes) is False
    assert not (storage / "a" / learned.DIR_NAME).exists()          # antes: entraba en el perfil importado
    assert "learned_state_not_saved" in talos_log.getvalue() and "profile_replaced" in talos_log.getvalue()
    ahora = learned._id_perfil(_cfg(storage), "a")
    assert learned.save(_cfg(storage), "a", HASH, {"steps": []}, profile_id=ahora) is True
    assert _guardado(storage).is_file()


def test_la_corrida_que_empezo_antes_del_import_no_guarda_en_el_importado(tmp_path, talos_log):  # noqa: F811
    """Por ``begin``/``guardar``, como el runner: la corrida empieza en el perfil de antes, un import lo cambia antes del
    guardado, y lo aprendido (con el texto de la página de la cuenta de antes) no entra."""
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    if _sin_inodo(storage):
        pytest.skip("el sistema de archivos no da inodo de carpeta")
    _, ses = learned.begin(_cfg(storage), _receta(), "a")
    import_profile(storage, "a", _zip(tmp_path, NUEVO), overwrite=True)
    assert ses.guardar(_res()) is False
    assert _guardados(storage) == []
    assert "profile_replaced" in talos_log.getvalue()
    r, ses2 = learned.begin(_cfg(storage), _receta(), "a")          # la corrida siguiente, ya en el importado
    assert r.steps[1].fingerprint is None                           # no ve nada de la de antes
    assert ses2.guardar(_res()) is True and _guardados(storage) == [f"{ses2.hash}.json"]


def test_sin_import_lo_aprendido_se_guarda_como_siempre(tmp_path):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    _, ses = learned.begin(_cfg(storage), _receta(), "a")
    assert ses.guardar(_res()) is True
    assert learned.begin(_cfg(storage), _receta(), "a")[0].steps[1].fingerprint == {"tag": "input",
                                                                                    "txt": "Juan Pérez ▾"}


def test_el_perfil_que_no_existia_al_empezar_se_crea_y_guarda(tmp_path):
    """La primera corrida de una identidad: la carpeta no existe al empezar y el guardado la crea como siempre. Un import
    en el hueco de esa primera corrida se ve ahora (``tests/test_aprendido_primera.py``)."""
    storage = tmp_path / "d"
    _, ses = learned.begin(_cfg(storage), _receta(), "a")
    assert ses.profile_id == learned._SIN_CARPETA
    assert ses.guardar(_res()) is True and _guardados(storage) == [f"{ses.hash}.json"]


def test_el_worker_compara_la_carpeta_de_su_base(tmp_path):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    if _sin_inodo(storage):
        pytest.skip("el sistema de archivos no da inodo de carpeta")
    _, ses = learned.begin(_cfg(storage), _receta(), "a#w1")
    assert ses.profile_id == learned._id_perfil(_cfg(storage), "a")
    import_profile(storage, "a", _zip(tmp_path, NUEVO), overwrite=True)
    assert ses.guardar(_res()) is False and _guardados(storage) == []


def test_con_la_carpeta_en_el_hueco_del_import_espera_y_no_guarda_en_la_nueva(tmp_path):
    """El guardado llega entre los dos renombres del import: espera al candado hermano y, al tomarlo, la carpeta ya es
    la importada; no escribe en ella (antes la terminaba y escribía en la nueva)."""
    import time

    from tests.test_revision_import_recuperacion import _en_hilo
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    if _sin_inodo(storage):
        pytest.skip("el sistema de archivos no da inodo de carpeta")
    antes = learned._id_perfil(_cfg(storage), "a")
    os.replace(storage / "a", tmp_path / "apartada")                # sigue viva: su inodo no se reutiliza
    hermano = _hueco(storage, "a")
    h, caja = _en_hilo(lambda: learned.save(_cfg(storage), "a", HASH, {"steps": []}, profile_id=antes))
    try:
        time.sleep(0.4)
        assert not (storage / "a").exists() and "r" not in caja       # espera al hermano
    finally:
        _terminar(storage, "a", hermano)
    h.join(30)
    assert caja.get("r") is False, caja.get("exc")
    assert _valor(storage / "a") == NUEVO and not (storage / "a" / learned.DIR_NAME).exists()


def test_guardar_toma_el_hermano_y_un_import_a_la_vez_espera(tmp_path, monkeypatch):
    """Mientras escribe, el guardado tiene tomado el candado hermano: un import no cambia la carpeta a mitad de la
    escritura (si no, el archivo podía quedar en la carpeta apartada o en la nueva)."""
    import threading

    from tests.test_revision_import_recuperacion import _en_hilo
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    zipp = _zip(tmp_path, NUEVO)
    dentro, seguir = threading.Event(), threading.Event()
    real = learned.os.replace

    def replace(a, b):
        if str(b).endswith(f"{HASH}.json"):
            dentro.set()
            assert seguir.wait(30)
        return real(a, b)
    monkeypatch.setattr(learned.os, "replace", replace)
    antes = learned._id_perfil(_cfg(storage), "a")
    hs, cs = _en_hilo(lambda: learned.save(_cfg(storage), "a", HASH, {"steps": []}, profile_id=antes))
    assert dentro.wait(30)
    hi, ci = _en_hilo(lambda: import_profile(storage, "a", zipp, overwrite=True))
    hi.join(0.5)
    assert hi.is_alive() and _valor(storage / "a") == VIEJO           # el import espera al guardado
    seguir.set()
    hs.join(30)
    hi.join(30)
    assert cs.get("r") is True, cs.get("exc")
    assert "exc" not in ci, ci.get("exc")
    assert _valor(storage / "a") == NUEVO and not _guardado(storage).exists()   # lo de antes se fue con la vieja


def test_dos_imports_que_devuelven_el_inodo_de_antes_tampoco_entran(tmp_path, monkeypatch):
    """POSIX reutiliza el inodo de la carpeta borrada: tras dos imports la ruta podía tener el inodo del principio. La
    ficha de cada cambio (``.talos.gen``) lo distingue."""
    from tests.test_export_cambio import _stat_con_mismo_inodo
    monkeypatch.setattr(os, "stat", _stat_con_mismo_inodo(os.stat))
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    antes = learned._id_perfil(_cfg(storage), "a")
    zipp = _zip(tmp_path, NUEVO)
    import_profile(storage, "a", zipp, overwrite=True)
    import_profile(storage, "a", zipp, overwrite=True)
    assert learned._id_perfil(_cfg(storage), "a")[:2] == antes[:2]
    assert learned.save(_cfg(storage), "a", HASH, {"steps": []}, profile_id=antes) is False
    assert not _guardado(storage).exists()
