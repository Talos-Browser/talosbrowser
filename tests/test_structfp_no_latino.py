"""La puntuación de huellas con texto fuera del alfabeto latino."""
from talos import framefp, structfp


def test_etiquetas_no_latinas_distintas_no_son_iguales():
    # antes: _fold las dejaba ambas en "" y SequenceMatcher daba 1.0 -> el campo se curaba hacia la columna equivocada
    assert structfp._ratio("Цена", "Адрес") < 0.5
    assert structfp._ratio("价格", "地址") < 0.5
    assert structfp._ratio("Цена", "цена") == 1.0


def test_solo_signos_distintos_no_son_iguales():
    assert structfp._ratio("$$", "%%") == 0.0
    assert structfp._ratio("$$", "$$") == 1.0


def test_latino_no_cambia():
    assert structfp._fold("Número de Identificación!") == "numero de identificacion"
    assert structfp._ratio("Búsqueda", "Busqueda") == 1.0


def test_score_distingue_columnas_cirilicas():
    fp = {"tag": "td", "txt": "Цена", "cls": ["a"]}
    mala = structfp.score(fp, {"tag": "td", "txt": "Адрес", "cls": ["a"]})
    buena = structfp.score(fp, {"tag": "td", "txt": "Цена", "cls": ["a"]})
    assert buena - mala > 0.2


def test_palabras_no_latinas_dan_hashes():
    assert structfp._words("Цена товара") == ["цена", "товара"]


def test_iframe_con_titulo_no_latino_no_empata():
    fp = {"title": "Форма"}
    a = framefp.score_iframe(fp, {"title": "Форма"})[1]
    b = framefp.score_iframe(fp, {"title": "Другое"})[1]
    assert a - b > 0.5
