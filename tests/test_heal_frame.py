"""``Config.heal_frame`` sin navegador: puntuación de la huella del iframe, estado aprendido en la receta y en el almacén."""
from __future__ import annotations

from talos import framefp, learned
from talos.config import Config
from talos.recipe import Field, Recipe, Step

FP = {"path": ["body", "html"], "title": "Resultados", "src": "/pagos/resultado", "head": "Consulta", "pos": 0.5}


def _c(**kw):
    base = {"path": ["body", "html"], "name": "", "title": "Resultados", "src": "/pagos/resultado", "head": "Consulta",
            "pos": 0.5}
    base.update(kw)
    return base


def test_la_ganadora_clara_se_elige_y_el_id_no_cuenta():
    cands = [_c(title="Publicidad", src="/ads/banner", pos=0.0), _c(pos=1.0)]
    i, sc, mg = framefp.pick_by_fingerprint(FP, cands)
    assert i == 1 and sc >= 0.62 and mg >= 0.06


def test_gemelos_solo_distinguibles_por_posicion_se_abstiene():
    assert framefp.pick_by_fingerprint(FP, [_c(pos=0.0), _c(pos=1.0)]) is None


def test_por_debajo_del_umbral_se_abstiene():
    assert framefp.pick_by_fingerprint(FP, [_c(title="Otra cosa", src="/x/y", head="Zzz")]) is None
    assert framefp.pick_by_fingerprint(FP, []) is None


def test_huella_sin_rasgos_propios_no_basta():
    assert framefp.pick_by_fingerprint({"path": ["body"], "pos": 0.0}, [_c(), _c(title="otro")]) is None


def test_huella_con_textos_en_hash_se_compara_sin_el_texto_legible():
    from talos import structfp
    fp = {"path": ["body", "html"], "src": "/pagos/resultado", "pos": 0.5,
          "titleh": sorted({structfp._wh(w) for w in structfp._words("Resultados")}), "nohead": True}
    assert "Resultados" not in str(fp)
    i, _sc, _mg = framefp.pick_by_fingerprint(fp, [_c(title="Publicidad", src="/ads/banner", pos=0.0), _c()])
    assert i == 1


def test_origen():
    assert framefp._same_origin("http://127.0.0.1:8001/", "http://127.0.0.1:8001/marco")
    assert not framefp._same_origin("http://127.0.0.1:8001/", "http://127.0.0.1:8002/marco")
    assert not framefp._same_origin("http://127.0.0.1:8001/", "https://127.0.0.1:8001/marco")
    assert framefp._same_origin("http://127.0.0.1:8001/", "about:srcdoc")          # hereda el origen del padre
    assert not framefp._same_origin("about:blank", "http://127.0.0.1:8001/marco")


def test_fusion_de_huellas_no_reescribe_la_de_un_nivel_recien_curado():
    res = framefp.FrameRes(levels=[framefp.Level("#a", "declared", fp={"name": "nuevo"}),
                                   framefp.Level("#b2", "healed", fp={"name": "adivinado"}, via="single", old="#b")])
    out = framefp.merged_fps([{"name": "viejo-a"}, {"name": "viejo-b"}], res, 2)
    assert out == [{"name": "nuevo"}, {"name": "viejo-b"}]
    assert framefp.merged_fps(None, framefp.FrameRes(levels=[framefp.Level("#b2", "healed", fp={"x": 1})]), 1) is None
    assert res.spec(["#a", "#b"]) == ["#a", "#b2"]
    assert framefp.FrameRes(levels=[framefp.Level("#z", "cached")]).spec("#a") == "#z"


def test_el_flag_esta_encendido_por_defecto_y_se_apaga():
    assert Config().heal_frame is True                     # encendido por defecto desde 2026-10-23
    assert Config(heal_frame=False).heal_frame is False


def test_estado_aprendido_roundtrip_y_el_hash_no_cambia():
    r = Recipe("c", start_url="http://127.0.0.1/").fill("Doc", "1", selector="#doc", frame="#marco")
    r.fields.append(Field("estado", selector=".e", frame="#marco"))
    h0 = r.structural_hash()
    assert r.cache_step_frame_state(0, "#nuevo", [FP]) and r.cache_field_frame_state("estado", "#nuevo", [FP])
    assert not r.cache_step_frame_state(0, "#nuevo", [FP])                      # sin cambio no cuenta
    s = r.steps[0]
    assert (s.frame, s.frame_healed, s.frame_origin) == ("#marco", "#nuevo", "healed")
    assert r.structural_hash() == h0
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[0].frame_healed == "#nuevo" and r2.steps[0].frame_fp == [FP] and r2.fields[0].frame_healed == "#nuevo"
    assert r2.structural_hash() == h0
    assert r.cache_step_frame_state(0, None, [FP]) and r.steps[0].frame_origin is None and r.steps[0].frame_healed is None
    assert not r.cache_step_frame_state(7, "#x", None)                          # índice fuera de rango


def test_sin_estado_aprendido_el_json_es_el_de_siempre():
    r = Recipe("c").fill("Doc", "1", selector="#doc", frame="#marco")
    r.fields.append(Field("estado", selector=".e", frame="#marco"))
    d = r.to_dict()
    assert "frame_healed" not in str(d) and "frame_fp" not in str(d)


def test_el_almacen_guarda_y_superpone_lo_curado():
    r = Recipe("c").fill("Doc", "1", selector="#doc", frame="#marco")
    r.fields.append(Field("estado", selector=".e", frame="#marco"))
    r.cache_step_frame_state(0, "#nuevo", [FP])
    r.cache_field_frame_state("estado", "#nuevo", [FP])
    st = learned.extract(r)
    assert st["steps"][0]["frame_healed"] == "#nuevo" and st["fields"][0]["frame_fp"] == [FP]
    limpia = Recipe("c").fill("Doc", "1", selector="#doc", frame="#marco")
    limpia.fields.append(Field("estado", selector=".e", frame="#marco"))
    assert learned.overlay(limpia, st)
    assert limpia.steps[0].frame_healed == "#nuevo" and limpia.steps[0].frame_origin == "healed"
    assert limpia.fields[0].frame_healed == "#nuevo" and limpia.steps[0].frame == "#marco"


def test_un_paso_sin_frame_no_se_toca():
    s = Step("click", target="X")
    assert s.frame_healed is None and s.frame_fp is None
