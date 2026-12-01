"""Humanización conductual (sigilo): trayectorias de ratón, cadencia de tecleo y scroll por tirones.

Todo PURO y DETERMINISTA por ``seed`` — sin navegador ni red. Se prueba: extremos exactos del path, longitudes,
positividad de tiempos, determinismo (misma seed ⇒ igual; seeds distintas ⇒ distinto) y que el scroll suma el
total exacto.
"""
from statistics import mean

import pytest

from talos import human as H


# ============================================================================================================
# mouse_path
# ============================================================================================================
# ---- extremos EXACTOS (la propiedad central del path) ------------------------------------------------------
def test_mouse_path_empieza_y_termina_exacto_enteros():
    path = H.mouse_path(10, 20, 300, 400, seed=1)
    assert (path[0][0], path[0][1]) == (10, 20)          # arranca justo en el origen
    assert (path[-1][0], path[-1][1]) == (300, 400)      # y aterriza justo en el destino


def test_mouse_path_empieza_y_termina_exacto_floats():
    path = H.mouse_path(10.5, 20.25, 300.75, 400.125, seed=7)
    assert (path[0][0], path[0][1]) == (10.5, 20.25)
    assert (path[-1][0], path[-1][1]) == (300.75, 400.125)


def test_mouse_path_origen_igual_destino_sigue_siendo_exacto():
    # inicio == fin: sin dirección (la curva colapsa al punto), pero los extremos deben seguir cayendo exactos
    path = H.mouse_path(500, 500, 500, 500, seed=3)
    assert (path[0][0], path[0][1]) == (500, 500)
    assert (path[-1][0], path[-1][1]) == (500, 500)
    assert all(dt > 0 for _, _, dt in path)


# ---- longitudes -------------------------------------------------------------------------------------------
def test_mouse_path_respeta_steps_explicito():
    for n in (2, 5, 20, 50):
        assert len(H.mouse_path(0, 0, 800, 600, seed=0, steps=n)) == n


def test_mouse_path_steps_minimo_dos():
    # aunque se pida menos de 2, hacen falta al menos origen y destino
    assert len(H.mouse_path(0, 0, 100, 100, seed=0, steps=1)) == 2
    assert len(H.mouse_path(0, 0, 100, 100, seed=0, steps=0)) == 2


def test_mouse_path_auto_entre_min_y_max():
    corto = H.mouse_path(0, 0, 1, 1, seed=0)             # distancia mínima
    largo = H.mouse_path(0, 0, 5000, 5000, seed=0)       # distancia enorme → topada por _MAX_POINTS
    assert len(corto) >= H._MIN_POINTS
    assert H._MIN_POINTS <= len(largo) <= H._MAX_POINTS


# ---- positividad de tiempos -------------------------------------------------------------------------------
def test_mouse_path_dt_siempre_positivo():
    path = H.mouse_path(0, 0, 640, 480, seed=42)
    assert all(dt > 0 for _, _, dt in path)


# ---- determinismo ------------------------------------------------------------------------------------------
def test_mouse_path_misma_seed_misma_salida():
    a = H.mouse_path(0, 0, 400, 300, seed=99)
    b = H.mouse_path(0, 0, 400, 300, seed=99)
    assert a == b                                        # reproducible bit a bit


def test_mouse_path_seeds_distintas_salidas_distintas():
    a = H.mouse_path(0, 0, 400, 300, seed=1)
    b = H.mouse_path(0, 0, 400, 300, seed=2)
    assert a != b                                        # el jitter/curva cambian con la seed


# ---- mecanismo del perfil de velocidad (ease + Bézier) -----------------------------------------------------
def test_smoothstep_extremos_y_centro():
    assert H._smoothstep(0.0) == 0.0
    assert H._smoothstep(1.0) == 1.0
    assert H._smoothstep(0.5) == pytest.approx(0.5)
    # monótona creciente (arranca y frena suave, pero nunca retrocede)
    xs = [i / 20 for i in range(21)]
    ys = [H._smoothstep(x) for x in xs]
    assert all(b >= a for a, b in zip(ys, ys[1:]))


def test_bezier_extremos_caen_en_los_puntos_de_control():
    p0, p1, p2, p3 = (0.0, 0.0), (10.0, 90.0), (90.0, 10.0), (100.0, 100.0)
    assert H._bezier(p0, p1, p2, p3, 0.0) == p0
    assert H._bezier(p0, p1, p2, p3, 1.0) == p3


def test_mouse_path_acelera_desacelera():
    # perfil de velocidad: los tramos del MEDIO cubren más distancia que los de los EXTREMOS (eased t).
    # Se mide sobre un path largo y sin steps forzados; el jitter (~1px) es despreciable frente a los saltos.
    path = H.mouse_path(0, 0, 2000, 0, seed=5)
    n = len(path)
    saltos = [abs(path[i + 1][0] - path[i][0]) for i in range(n - 1)]
    medio = saltos[n // 2]
    borde = max(saltos[0], saltos[-1])
    assert medio > borde                                 # más veloz en el centro que en los extremos


# ============================================================================================================
# type_delays
# ============================================================================================================
# ---- longitud ---------------------------------------------------------------------------------------------
def test_type_delays_uno_por_caracter():
    txt = "Hola, mundo. Esto es una prueba!"
    assert len(H.type_delays(txt, seed=0)) == len(txt)


def test_type_delays_vacio_da_lista_vacia():
    assert H.type_delays("", seed=0) == []


# ---- positividad ------------------------------------------------------------------------------------------
def test_type_delays_todos_positivos():
    delays = H.type_delays("El veloz murciélago hindú comía feliz.", seed=11)
    assert delays and all(d > 0 for d in delays)


# ---- determinismo -----------------------------------------------------------------------------------------
def test_type_delays_misma_seed_misma_salida():
    assert H.type_delays("reproducible", seed=8) == H.type_delays("reproducible", seed=8)


def test_type_delays_seeds_distintas_salidas_distintas():
    assert H.type_delays("hello world", seed=1) != H.type_delays("hello world", seed=2)


# ---- variación conductual: puntuación y cadencia ----------------------------------------------------------
def test_type_delays_puntuacion_alarga_en_promedio():
    # mismo largo (8), pero un texto con puntos/espacios debe tardar MÁS en promedio que puro texto corrido.
    puntuado = "a. b. c."          # 8 caracteres, con pausas
    corrido = "aaaaaaaa"           # 8 caracteres, sin pausas
    prom_punt = mean(sum(H.type_delays(puntuado, seed=s)) for s in range(60))
    prom_corr = mean(sum(H.type_delays(corrido, seed=s)) for s in range(60))
    assert prom_punt > prom_corr


def test_type_delays_wpm_mas_alto_teclea_mas_rapido():
    # a más wpm, menos ms por tecla en promedio (la cadencia base baja).
    texto = "the quick brown fox"
    rapido = mean(sum(H.type_delays(texto, wpm=400, seed=s)) for s in range(40))
    lento = mean(sum(H.type_delays(texto, wpm=100, seed=s)) for s in range(40))
    assert rapido < lento


# ============================================================================================================
# scroll_steps
# ============================================================================================================
# ---- la suma es EXACTA (la propiedad central del scroll) --------------------------------------------------
@pytest.mark.parametrize("total", [30, 100, 777, 1200, 5000, -100, -777, -3000])
def test_scroll_steps_suma_el_total_exacto(total):
    steps = H.scroll_steps(total, seed=4)
    assert sum(dy for dy, _ in steps) == total


def test_scroll_steps_cero_da_lista_vacia():
    assert H.scroll_steps(0, seed=0) == []


# ---- positividad de tiempos y coherencia de signo ---------------------------------------------------------
def test_scroll_steps_dt_positivo_y_signo_coherente():
    for total in (900, -900):
        steps = H.scroll_steps(total, seed=2)
        assert all(dt > 0 for _, dt in steps)                    # todos los tiempos > 0
        assert all((dy > 0) == (total > 0) for dy, _ in steps)   # todos los dy con el signo del total


def test_scroll_steps_varios_tirones_no_de_golpe():
    # un total grande no se emite en un único salto: hay varios tirones (patrón humano)
    assert len(H.scroll_steps(1500, seed=1)) >= 2


# ---- determinismo -----------------------------------------------------------------------------------------
def test_scroll_steps_misma_seed_misma_salida():
    assert H.scroll_steps(1234, seed=6) == H.scroll_steps(1234, seed=6)


def test_scroll_steps_seeds_distintas_salidas_distintas():
    assert H.scroll_steps(1234, seed=1) != H.scroll_steps(1234, seed=2)
