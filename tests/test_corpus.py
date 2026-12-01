"""Tests del CORPUS de recetas (índice del activo propio): firma de campos, recuperación por dominio y por
labels (orden por similitud), persistencia round-trip + reconstrucción del índice, y límite ``top``.

Sin red ni navegador: sólo dataclasses :class:`~talos.recipe.Recipe` y filesystem vía ``tmp_path``.
"""
from talos.corpus import (RecipeCorpus, recipe_signature, _tokens, _host_of, _domain_score, _jaccard)
from talos.recipe import Recipe


# --- helpers de construcción -----------------------------------------------------------------------
def _recipe(name, start_url, field_names=(), targets=(), descriptions=None):
    """Arma una receta mínima con campos (por nombre) y pasos (por target) para controlar la firma."""
    r = Recipe(name, start_url=start_url)
    descriptions = descriptions or {}
    for fn in field_names:
        r.add_field(fn, descriptions.get(fn, ""))
    for t in targets:
        r.click(t)                              # un CLICK aporta su target a la firma
    return r


# --- tokenización / firma --------------------------------------------------------------------------
def test_tokens_desacentua_minusculas_stopwords():
    # 'Número de radicado' → sin acentos, minúsculas, sin la stopword 'de', sin tokens de 1 char.
    assert _tokens("Número de radicado") == {"numero", "radicado"}
    assert _tokens("Nombre del titular") == {"nombre", "titular"}
    assert _tokens("") == set() and _tokens(None) == set()


def test_recipe_signature_incluye_campos_grupos_y_targets():
    from talos.recipe import Field
    r = Recipe("x", start_url="https://e.example")
    r.add_field("cedula", "Cédula del titular")
    r.add_group("procesos", "table tr",
                [Field("estado", "Estado del proceso"), Field("juzgado", "")])
    r.click("Consultar")                        # target de paso → entra a la firma
    sig = recipe_signature(r)
    # campos escalares + descripción + item_fields del grupo + nombre del grupo + target del paso
    assert {"cedula", "titular", "estado", "proceso", "juzgado", "procesos", "consultar"} <= sig
    # 'del'/'la' son stopwords → NO aparecen
    assert "del" not in sig and "la" not in sig


def test_host_of_normaliza():
    assert _host_of("https://WWW.Example.com:8443/path?q=1") == "example.com"
    assert _host_of("sub.example.com/otra") == "sub.example.com"
    assert _host_of("http://user:pass@portal.example") == "portal.example"
    assert _host_of("") == "" and _host_of(None) == ""


def test_domain_score_binario_y_jaccard():
    assert _domain_score("a.com", "a.com") == 1.0
    assert _domain_score("a.com", "b.com") == 0.0
    assert _domain_score("", "a.com") == 0.0
    assert _jaccard({"a", "b"}, {"a", "b"}) == 1.0
    assert _jaccard({"a", "b", "c"}, {"a"}) == 1 / 3
    assert _jaccard(set(), {"a"}) == 0.0


# --- add / indexado --------------------------------------------------------------------------------
def test_add_indexa_len_y_persiste_archivos(tmp_path):
    c = RecipeCorpus(tmp_path)
    c.add(_recipe("a", "https://a.example", ["nombre"]))
    c.add(_recipe("b", "https://b.example", ["estado"]))
    c.add(_recipe("c", "https://c.example", ["fecha"]))
    assert len(c) == 3
    assert (tmp_path / "index.json").exists()
    assert len(list(tmp_path.glob("*.recipe.json"))) == 3   # una receta JSON por entrada


def test_add_idempotente_mismo_portal_actualiza(tmp_path):
    c = RecipeCorpus(tmp_path)
    c.add(_recipe("portal", "https://p.example", ["nombre"]))
    c.add(_recipe("portal", "https://p.example", ["nombre", "estado", "vigencia"]))  # re-autoría del MISMO portal
    assert len(c) == 1                                       # actualiza, no duplica
    # la firma refleja la última versión (recupera por 'vigencia', que sólo está en la 2ª)
    got = c.retrieve(labels=["vigencia"])
    assert len(got) == 1 and got[0][0].name == "portal"


def test_add_rechaza_no_recipe(tmp_path):
    c = RecipeCorpus(tmp_path)
    try:
        c.add({"name": "no soy receta"})                    # type: ignore[arg-type]
        assert False, "debió lanzar TypeError"
    except TypeError:
        pass


def test_retrieve_estable_si_entries_se_rebindea_durante_el_sort(tmp_path):
    """Concurrencia: si ``add`` (u otro proceso) REBINDEA ``self._entries`` a un dict nuevo SIN un rid que quedó
    en ``scored``, releer ``self._entries[rid]`` en la clave del sort lanzaría KeyError y tumbaría retrieve.
    Con la referencia LOCAL, iteración y sort ven la MISMA foto y retrieve NO revienta."""
    c = RecipeCorpus(tmp_path)
    c.add(_recipe("a", "https://a.example", ["nombre"]))
    c.add(_recipe("b", "https://b.example", ["estado"]))

    # Un valor de entrada cuya primera lectura ``.get`` simula el rebinde agresivo de _entries a un dict vacío
    # (como si otra apertura reconstruyera el índice a mitad del retrieve).
    disparado = {"hecho": False}

    class _Entry(dict):
        def get(self, *a, **k):
            if not disparado["hecho"]:
                disparado["hecho"] = True
                c._entries = {}                             # rebind: el dict nuevo ya no tiene los rids viejos
            return super().get(*a, **k)

    c._entries = {rid: _Entry(entry) for rid, entry in c._entries.items()}
    res = c.retrieve()                                      # sin el fix: KeyError en la clave del sort
    assert disparado["hecho"] and len(res) == 2            # devolvió las 2 recetas pese al rebind concurrente


# --- retrieve por dominio --------------------------------------------------------------------------
def test_retrieve_por_dominio_mismo_host_primero(tmp_path):
    c = RecipeCorpus(tmp_path)
    c.add(_recipe("A", "https://www.example.com/a", ["nombre", "estado"]))   # mismo host (www)
    c.add(_recipe("B", "https://example.com/b", ["x", "y"]))                 # mismo host, sin solape de labels
    c.add(_recipe("C", "https://otra.example/c", ["nombre", "estado", "fecha"]))  # otro host, labels perfectos
    got = c.retrieve(domain="example.com", labels=["nombre", "estado", "fecha"], top=5)
    names = [r.name for r, _ in got]
    # A y B (mismo host) van PRIMERO pese a que C tiene el mejor solape de labels → el dominio manda (2:1).
    assert names == ["A", "B", "C"]
    scores = [s for _, s in got]
    assert scores == sorted(scores, reverse=True)           # ordenado por score DESC
    assert scores[0] > scores[1] > scores[2]


def test_retrieve_solo_dominio_excluye_otros_hosts(tmp_path):
    c = RecipeCorpus(tmp_path)
    c.add(_recipe("mismo1", "https://p.example/1", ["nombre"]))
    c.add(_recipe("mismo2", "https://p.example/2", ["estado"]))
    c.add(_recipe("otro", "https://q.example/1", ["nombre"]))
    got = c.retrieve(domain="https://p.example", top=5)
    names = {r.name for r, _ in got}
    assert names == {"mismo1", "mismo2"}                    # sólo mismo host; 'otro' (solape 0) se descarta


# --- retrieve por labels ---------------------------------------------------------------------------
def test_retrieve_por_labels_ordena_por_solapamiento(tmp_path):
    c = RecipeCorpus(tmp_path)
    c.add(_recipe("full", "https://a.example", ["nombre", "cedula", "estado"]))   # Jaccard 3/3 = 1.0
    c.add(_recipe("dos", "https://b.example", ["nombre", "cedula"]))              # Jaccard 2/3
    c.add(_recipe("uno", "https://c.example", ["nombre"]))                        # Jaccard 1/3
    c.add(_recipe("cero", "https://d.example", ["telefono", "direccion"]))        # Jaccard 0 → excluido
    got = c.retrieve(labels=["nombre", "cedula", "estado"], top=5)
    names = [r.name for r, _ in got]
    assert names == ["full", "dos", "uno"]                  # mayor solape primero; 'cero' no aparece
    scores = [s for _, s in got]
    assert scores[0] > scores[1] > scores[2] > 0.0


def test_retrieve_labels_str_suelto_se_acepta(tmp_path):
    c = RecipeCorpus(tmp_path)
    c.add(_recipe("r", "https://a.example", ["radicado"]))
    got = c.retrieve(labels="Número de radicado")           # str, no lista → se normaliza igual
    assert len(got) == 1 and got[0][0].name == "r"


def test_retrieve_por_target_de_paso(tmp_path):
    c = RecipeCorpus(tmp_path)
    c.add(_recipe("r", "https://a.example", field_names=[], targets=["Consultar antecedentes"]))
    got = c.retrieve(labels=["antecedentes"])               # el token viene de un target de Step, no de un Field
    assert len(got) == 1 and got[0][0].name == "r"


def test_retrieve_sin_criterio_lista_todo(tmp_path):
    c = RecipeCorpus(tmp_path)
    c.add(_recipe("a", "https://a.example", ["nombre"]))
    c.add(_recipe("b", "https://b.example", ["estado"]))
    got = c.retrieve()                                      # sin dominio ni labels → lista todo, score 0
    assert len(got) == 2 and all(s == 0.0 for _, s in got)


# --- top limita ------------------------------------------------------------------------------------
def test_top_limita(tmp_path):
    c = RecipeCorpus(tmp_path)
    for i in range(6):
        c.add(_recipe(f"r{i}", f"https://s{i}.example", ["nombre", "estado"]))   # todas solapan la consulta
    got = c.retrieve(labels=["nombre", "estado"], top=3)
    assert len(got) == 3                                    # 6 candidatas, top=3 recorta
    assert c.retrieve(labels=["nombre"], top=None) and len(c.retrieve(labels=["nombre"], top=None)) == 6


# --- persistencia ----------------------------------------------------------------------------------
def test_persistencia_roundtrip_reabrir(tmp_path):
    c1 = RecipeCorpus(tmp_path)
    original = _recipe("portal", "https://p.example", ["nombre", "estado"],
                       descriptions={"nombre": "Nombre del titular"})
    c1.add(original)
    c1.add(_recipe("otro", "https://q.example", ["fecha"]))

    c2 = RecipeCorpus(tmp_path)                             # REABRIR el mismo dir (nueva instancia)
    assert len(c2) == 2
    got = c2.retrieve(domain="https://p.example")
    assert len(got) == 1 and got[0][0].name == "portal"
    # la receta recuperada es idéntica byte-a-byte a la indexada (round-trip JSON completo)
    assert got[0][0].to_dict() == original.to_dict()


def test_reabrir_sin_indice_reconstruye(tmp_path):
    c1 = RecipeCorpus(tmp_path)
    c1.add(_recipe("a", "https://a.example", ["nombre"]))
    c1.add(_recipe("b", "https://b.example", ["estado"]))
    (tmp_path / "index.json").unlink()                     # se pierde el índice (sólo quedan los *.recipe.json)

    c2 = RecipeCorpus(tmp_path)                             # reabrir → RECONSTRUYE desde las recetas (self-heal)
    assert len(c2) == 2
    assert (tmp_path / "index.json").exists()              # y re-persiste el índice
    assert {r.name for r, _ in c2.retrieve()} == {"a", "b"}


def test_reabrir_indice_corrupto_fail_open(tmp_path):
    c1 = RecipeCorpus(tmp_path)
    c1.add(_recipe("a", "https://a.example", ["nombre"]))
    (tmp_path / "index.json").write_text("{ esto no es json", encoding="utf-8")

    c2 = RecipeCorpus(tmp_path)                             # índice corrupto → fail-open → reconstruye
    assert len(c2) == 1 and c2.retrieve(domain="a.example")[0][0].name == "a"


def test_dos_instancias_no_se_pisan_el_indice(tmp_path):
    # Hallazgo media: dos instancias sobre el mismo dir NO deben pisarse las entradas del índice. add() hace
    # read-modify-write sobre el índice de DISCO (no vuelca su _entries en memoria, que quedó rancio).
    c1 = RecipeCorpus(tmp_path)
    c2 = RecipeCorpus(tmp_path)                             # ambas cargan _entries={}
    c1.add(_recipe("A", "https://a.example", ["nombre"]))
    c2.add(_recipe("B", "https://b.example", ["estado"]))   # NO debe borrar la entrada de A del índice

    c3 = RecipeCorpus(tmp_path)                             # reabrir: deben estar AMBAS
    assert len(c3) == 2
    assert {r.name for r, _ in c3.retrieve()} == {"A", "B"}
    assert c3.retrieve(domain="a.example") and c3.retrieve(domain="a.example")[0][0].name == "A"


def test_load_reconcilia_indice_valido_pero_incompleto(tmp_path):
    # Hallazgo media (red de seguridad): un índice VÁLIDO pero desincronizado (le falta una receta cuyo
    # .recipe.json SÍ está en disco) debe dispararse la reconstrucción al reabrir (no quedar la receta invisible).
    c1 = RecipeCorpus(tmp_path)
    rid_a = c1.add(_recipe("A", "https://a.example", ["nombre"]))
    c1.add(_recipe("B", "https://b.example", ["estado"]))
    # Simular un índice que perdió la entrada de A (pero A.recipe.json sigue en disco), como lo dejaría un
    # read-modify-write sin merge de una versión vieja.
    import json as _json
    idx = _json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    idx["entries"].pop(rid_a)
    (tmp_path / "index.json").write_text(_json.dumps(idx), encoding="utf-8")

    c2 = RecipeCorpus(tmp_path)                             # índice válido-pero-incompleto → reconcilia
    assert len(c2) == 2
    assert {r.name for r, _ in c2.retrieve()} == {"A", "B"}


def test_recipe_id_es_inyectivo_con_saltos_de_linea(tmp_path):
    # Hallazgo baja: (name, start_url) con '\n' NO debe colisionar. 'a'|'b\nc' vs 'a\nb'|'c' daban el mismo id.
    from talos.corpus import _recipe_id
    A = _recipe("Consulta", "portal\ngov")
    B = _recipe("Consulta\nportal", "gov")
    assert _recipe_id(A) != _recipe_id(B)                  # ids distintos → recetas distintas, sin pisarse
    c = RecipeCorpus(tmp_path)
    c.add(A)
    c.add(B)
    assert len(c) == 2                                     # ambas coexisten (antes B pisaba a A)


def test_contains_y_ids(tmp_path):
    c = RecipeCorpus(tmp_path)
    r = _recipe("a", "https://a.example", ["nombre"])
    c.add(r)
    assert r in c                                          # por objeto (mismo nombre+url)
    assert _recipe("a", "https://a.example") in c          # por identidad (nombre+url), no por contenido
    assert _recipe("otra", "https://z.example") not in c
    assert len(c.ids()) == 1
