"""``talos.learned`` sin navegador: extracción/superposición, hash, sellado, fallos de escritura y export/import."""
import os
import stat
import zipfile

import pytest

from talos import learned
from talos.config import Config
from talos.recipe import Recipe, Transport

HASH = "ab" * 32


def _receta():
    return (Recipe("r", start_url="http://127.0.0.1:1/").goto("http://127.0.0.1:1/").fill("Documento", "{query}")
            .click("Consultar").add_field("salida", selector="#out"))


def _aprendida():
    r = _receta()
    r.steps[1].selector, r.steps[1].selector_origin = "#ced", "fingerprint"
    r.steps[1].fingerprint = {"tag": "input", "txt": "Juan Pérez ▾"}
    r.steps[2].frame, r.steps[2].frame_origin = "iframe#f", "discovered"
    r.fields[0].selector = "#out2"
    r.pagination = {"next_selector": ".sig"}
    r.transport = Transport(method="GET", url="http://127.0.0.1:1/x")
    r.revision = 3
    return r


def test_extraer_y_superponer_reproduce_lo_aprendido():
    ap = _aprendida()
    st = learned.extract(ap)
    limpia = _receta()
    assert learned.overlay(limpia, st)
    assert learned.extract(limpia) == st
    assert limpia.steps[1].fingerprint["tag"] == "input" and limpia.steps[2].frame == "iframe#f"
    assert limpia.transport.url.endswith("/x") and limpia.revision == 3
    assert limpia.structural_hash() == _receta().structural_hash()          # nada estructural cambia


def test_superponer_con_otra_forma_no_toca_nada():
    st = learned.extract(_aprendida())
    otra = _receta().click("Otro")
    antes = otra.to_json()
    assert not learned.overlay(otra, st) and otra.to_json() == antes
    assert not learned.overlay(_receta(), {"steps": "x"})


def test_apagado_no_hace_nada(tmp_path):
    cfg = Config(storage_dir=tmp_path, learned_state=None)
    r = _receta()
    r2, ses = learned.begin(cfg, r, None)
    assert r2 is r and ses is None and learned.store_dir(cfg, "x") is None
    with pytest.raises(ValueError, match="learned_state"):
        Config(learned_state="otro")
    assert Config().learned_state == "identity"


def test_guardar_solo_si_cambio_y_otra_identidad_no_lo_ve(tmp_path):
    cfg = Config(storage_dir=tmp_path)
    r, ses = learned.begin(cfg, _receta(), "a")
    res = type("R", (), {"ok": True, "updated_recipe": _aprendida()})()
    assert ses.guardar(res) is True
    d = tmp_path / "a" / learned.DIR_NAME
    assert [p.name for p in d.iterdir()] == [ses.hash + ".json"]
    # segunda corrida: parte de lo guardado y no hay cambio → no escribe
    r2, ses2 = learned.begin(cfg, _receta(), "a")
    assert r2.steps[1].fingerprint and ses2.guardar(res) is False
    # otra identidad: nada
    r3, ses3 = learned.begin(cfg, _receta(), "b")
    assert r3.steps[1].fingerprint is None and learned.load(cfg, "b", ses3.hash) is None
    # una corrida fallida no guarda
    mala = type("R", (), {"ok": False, "updated_recipe": _aprendida()})()
    assert learned.begin(cfg, _receta(), "c")[1].guardar(mala) is False


def test_con_cdp_identity_no_crea_carpeta_de_identidad_y_shared_si_guarda(tmp_path):
    res = type("R", (), {"ok": True, "updated_recipe": _aprendida()})()
    cfg = Config(storage_dir=tmp_path, cdp_url="http://127.0.0.1:9222")
    assert learned.store_dir(cfg, "a") is None
    r, ses = learned.begin(cfg, _receta(), "a")
    assert ses is None or ses.guardar(res) is False
    assert not any(tmp_path.iterdir())                       # el perfil del navegador ajeno no es de Talos
    cfg = Config(storage_dir=tmp_path, cdp_url="http://127.0.0.1:9222", learned_state="shared")
    r, ses = learned.begin(cfg, _receta(), "a")
    assert ses.guardar(res) is True and [p.name for p in tmp_path.iterdir()] == [learned.DIR_NAME]


def test_el_clon_de_un_worker_usa_el_almacen_de_su_base(tmp_path):
    cfg = Config(storage_dir=tmp_path)
    assert learned.store_dir(cfg, "cuenta_a#w1") == learned.store_dir(cfg, "cuenta_a")
    assert learned.store_dir(cfg, "cuenta_a#w12") == learned.store_dir(cfg, "cuenta_a")
    assert learned.store_dir(cfg, "cuenta_a#wx") != learned.store_dir(cfg, "cuenta_a")      # solo el sufijo del clon
    res = type("R", (), {"ok": True, "updated_recipe": _aprendida()})()
    assert learned.begin(cfg, _receta(), "cuenta_a#w1")[1].guardar(res) is True
    r, _ = learned.begin(cfg, _receta(), "cuenta_a")                 # la base ve lo que aprendió el worker
    assert r.steps[1].fingerprint and not (tmp_path / "cuenta_a#w1").exists()


def test_si_el_autor_cambia_un_selector_a_mano_gana_el_archivo(tmp_path):
    """El hash no ve los selectores: sin guardar lo que traía el archivo, un selector corregido a mano quedaba
    pisado por el aprendido sobre el viejo (y por su huella, la de otro elemento)."""
    cfg = Config(storage_dir=tmp_path)
    _, ses = learned.begin(cfg, _receta(), "a")
    assert ses.guardar(type("R", (), {"ok": True, "updated_recipe": _aprendida()})())
    editada = _receta()
    editada.steps[1].selector = "#documento-nuevo"
    editada.fields[0].selector = "#salida-nueva"
    r, ses2 = learned.begin(cfg, editada, "a")
    assert r.steps[1].selector == "#documento-nuevo" and r.steps[1].fingerprint is None
    assert r.fields[0].selector == "#salida-nueva"
    assert r.steps[2].frame == "iframe#f" and r.transport.url.endswith("/x")      # lo no editado sí se superpone
    # una corrida buena con el selector nuevo guarda el archivo de hoy: la siguiente ya superpone lo aprendido
    nueva = r.copy()
    nueva.steps[1].fingerprint = {"tag": "input", "txt": "otro"}
    assert ses2.guardar(type("R", (), {"ok": True, "updated_recipe": nueva})())
    r3, ses3 = learned.begin(cfg, editada, "a")
    assert r3.steps[1].selector == "#documento-nuevo" and r3.steps[1].fingerprint["txt"] == "otro"
    assert ses3.guardar(type("R", (), {"ok": True, "updated_recipe": r3.copy()})()) is False   # sin cambios


def test_archivo_editado_sin_nada_aprendido_nuevo_igual_guarda_la_base(tmp_path):
    cfg = Config(storage_dir=tmp_path)
    _, ses = learned.begin(cfg, _receta(), "a")
    assert ses.guardar(type("R", (), {"ok": True, "updated_recipe": _aprendida()})())
    editada = _receta()
    editada.steps[1].selector = "#otro"
    r, ses2 = learned.begin(cfg, editada, "a")
    assert ses2.guardar(type("R", (), {"ok": True, "updated_recipe": r.copy()})()) is True
    assert learned.begin(cfg, editada, "a")[0].steps[1].selector == "#otro"


def test_estado_sin_base_del_archivo_se_superpone_entero(tmp_path):
    cfg = Config(storage_dir=tmp_path)
    _, ses = learned.begin(cfg, _receta(), "a")
    assert learned.save(cfg, "a", ses.hash, learned.extract(_aprendida()))        # sin file_state
    editada = _receta()
    editada.steps[1].selector = "#otro"
    assert learned.begin(cfg, editada, "a")[0].steps[1].selector == "#ced"


def test_otro_hash_se_ignora(tmp_path):
    cfg = Config(storage_dir=tmp_path)
    _, ses = learned.begin(cfg, _receta(), "a")
    assert learned.save(cfg, "a", ses.hash, learned.extract(_aprendida()))
    otra = _receta().click("Extra")
    r, _ = learned.begin(cfg, otra, "a")
    assert all(s.fingerprint is None for s in r.steps)


def test_captcha_inyectado_no_descuadra_los_indices(tmp_path):
    cfg = Config(storage_dir=tmp_path)
    base = _receta()
    base.requires_captcha = True
    r, ses = learned.begin(cfg, base, "a")
    assert len(r.steps) == len(base.steps) + 1 and ses.n_steps == len(r.steps)


def test_fallo_de_escritura_avisa_una_vez_y_no_lanza(tmp_path, monkeypatch):
    cfg = Config(storage_dir=tmp_path)
    learned._AVISADOS.clear()
    avisos = []
    monkeypatch.setattr(learned, "log_kv", lambda lg, nivel, evento, **kv: avisos.append(evento))
    monkeypatch.setattr(learned.tempfile, "mkstemp", lambda **k: (_ for _ in ()).throw(OSError("solo lectura")))
    assert learned.save(cfg, "a", HASH, {"x": 1}) is False
    assert learned.save(cfg, "a", HASH, {"x": 1}) is False
    assert avisos == ["learned_state_not_saved"]


def test_carpeta_de_solo_lectura_la_corrida_sigue(tmp_path):
    if os.name == "nt":
        pytest.skip("los permisos de carpeta de Windows no se comportan como POSIX")
    cfg = Config(storage_dir=tmp_path)
    (tmp_path / "a").mkdir()
    os.chmod(tmp_path / "a", stat.S_IREAD | stat.S_IEXEC)
    try:
        learned._AVISADOS.clear()
        assert learned.save(cfg, "a", HASH, {"x": 1}) is False
    finally:
        os.chmod(tmp_path / "a", stat.S_IRWXU)


def test_sellado_con_clave(tmp_path, monkeypatch):
    import base64
    monkeypatch.setattr("talos.seal.has_dpapi", lambda: False)      # el camino de Linux (AES con clave)
    clave = base64.b64encode(b"k" * 32).decode()
    cfg = Config(storage_dir=tmp_path, seal_profile=True, seal_key=clave)
    assert learned.save(cfg, "a", HASH, {"steps": [], "texto": "Juan Pérez"})
    crudo = (tmp_path / "a" / learned.DIR_NAME / f"{HASH}.json").read_bytes()
    assert b"Juan" not in crudo and b"texto" not in crudo
    assert learned.load(cfg, "a", HASH)["texto"] == "Juan Pérez"
    # sin la clave no se abre, y escribir en claro no pisa el sellado
    sin = Config(storage_dir=tmp_path)
    learned._AVISADOS.clear()
    assert learned.load(sin, "a", HASH) is None
    assert learned.save(sin, "a", HASH, {"steps": []}) is False
    assert learned.load(cfg, "a", HASH)["texto"] == "Juan Pérez"
    # otra clave: tampoco se pisa
    otra = Config(storage_dir=tmp_path, seal_profile=True, seal_key=base64.b64encode(b"z" * 32).decode())
    assert learned.save(otra, "a", HASH, {"steps": []}) is False


def test_export_e_import_de_perfil_incluyen_lo_aprendido(tmp_path):
    from talos.session import export_profile, import_profile
    cfg = Config(storage_dir=tmp_path / "p")
    (tmp_path / "p" / "a").mkdir(parents=True)
    (tmp_path / "p" / "a" / "Cookies").write_bytes(b"x")
    assert learned.save(cfg, "a", HASH, {"steps": [], "login_steps": [], "fields": []})
    z = export_profile(tmp_path / "p", "a", tmp_path / "a.zip")
    assert f"{learned.DIR_NAME}/{HASH}.json" in zipfile.ZipFile(z).namelist()
    import_profile(tmp_path / "q", "b", z)
    assert learned.load(Config(storage_dir=tmp_path / "q"), "b", HASH) is not None


def test_export_e_import_de_perfil_sellado_llevan_lo_aprendido(tmp_path):
    """El sellado se trata como caja negra (``.talos_profile``); lo aprendido viaja aparte, no atado a la carpeta."""
    from talos.session import export_profile, import_profile
    cfg = Config(storage_dir=tmp_path / "p")
    (tmp_path / "p" / "a").mkdir(parents=True)
    (tmp_path / "p" / "a" / ".talos_profile").write_bytes(b"blob-sellado")
    assert learned.save(cfg, "a", HASH, {"steps": [], "login_steps": [], "fields": []})
    z = export_profile(tmp_path / "p", "a", tmp_path / "a.zip")
    assert f"{learned.DIR_NAME}/{HASH}.json" in zipfile.ZipFile(z).namelist()
    import_profile(tmp_path / "q", "a", z)
    assert learned.load(Config(storage_dir=tmp_path / "q"), "a", HASH) is not None
