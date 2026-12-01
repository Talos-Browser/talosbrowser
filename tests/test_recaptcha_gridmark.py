"""Tests PUROS del Set-of-Mark de reCAPTCHA (``talos.captcha.gridmark``). CERO red, CERO navegador.

Cubren las funciones deterministas del pipeline SoM:
  * ``grid_shape``  — deduce filas/columnas de una cuadrícula cuadrada; no-cuadrada → ValueError.
  * ``cell_boxes``  — geometría row-major exacta (cobertura sin huecos ni solapes).
  * ``mark_grid``   — dibuja N badges y devuelve un PNG del mismo tamaño (corre PIL de verdad).
  * ``compose_with_reference`` — apila la miniatura de ejemplo encima de la grilla.
  * ``parse_cells`` — parseo tolerante (JSON objeto/array, enteros sueltos, fences, fuera de rango).
"""
from __future__ import annotations

import importlib.util
import io

import pytest

from talos.captcha import gridmark


# --------------------------------------------------------------------------- #
# grid_shape
# --------------------------------------------------------------------------- #
class TestGridShape:
    @pytest.mark.parametrize("n, esperado", [(9, (3, 3)), (16, (4, 4)), (4, (2, 2)), (25, (5, 5))])
    def test_cuadrada(self, n: int, esperado: tuple[int, int]) -> None:
        assert gridmark.grid_shape(n) == esperado

    @pytest.mark.parametrize("n", [8, 12, 2, 0, -4, 15])
    def test_no_cuadrada_lanza(self, n: int) -> None:
        with pytest.raises(ValueError):
            gridmark.grid_shape(n)


# --------------------------------------------------------------------------- #
# cell_boxes
# --------------------------------------------------------------------------- #
class TestCellBoxes:
    def test_3x3_divisible(self) -> None:
        boxes = gridmark.cell_boxes(300, 300, 3, 3)
        assert len(boxes) == 9
        assert boxes[0] == (0, 0, 100, 100)        # primera celda
        assert boxes[2] == (200, 0, 300, 100)      # fin de la primera fila (row-major)
        assert boxes[8] == (200, 200, 300, 300)    # última celda llega EXACTO al borde

    def test_4x4_divisible(self) -> None:
        boxes = gridmark.cell_boxes(400, 400, 4, 4)
        assert len(boxes) == 16
        assert boxes[0] == (0, 0, 100, 100)
        assert boxes[15] == (300, 300, 400, 400)

    def test_row_major_orden(self) -> None:
        # i = fila*cols + col ; la 2ª fila empieza en el índice cols.
        boxes = gridmark.cell_boxes(300, 300, 3, 3)
        assert boxes[3][0] == 0 and boxes[3][1] == 100      # celda (fila=1,col=0)

    def test_no_divisible_cubre_hasta_el_borde(self) -> None:
        # 301 no divide entre 3: la última celda debe llegar a 301 (sin hueco por redondeo).
        boxes = gridmark.cell_boxes(301, 301, 3, 3)
        assert boxes[-1][2] == 301 and boxes[-1][3] == 301

    @pytest.mark.parametrize("args", [(0, 100, 3, 3), (100, 0, 3, 3), (100, 100, 0, 3), (100, 100, 3, 0)])
    def test_dimensiones_invalidas(self, args) -> None:
        with pytest.raises(ValueError):
            gridmark.cell_boxes(*args)


# --------------------------------------------------------------------------- #
# mark_grid + compose_with_reference  (corren PIL real)
# --------------------------------------------------------------------------- #
def _solid_png(w: int, h: int, color=(120, 160, 200)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.skipif(importlib.util.find_spec("PIL") is None, reason="PIL (extra [captcha])")
class TestMarkGrid:
    def test_conserva_tamano_y_es_png_valido(self) -> None:
        from PIL import Image
        src = _solid_png(300, 300)
        out = gridmark.mark_grid(src, 3, 3)
        assert isinstance(out, bytes) and len(out) > 0
        img = Image.open(io.BytesIO(out))
        assert img.size == (300, 300)
        assert img.mode == "RGB"

    def test_dibuja_badges_en_cada_celda(self) -> None:
        # Un badge (negro sobre fondo claro) debe oscurecer la esquina sup-izq de CADA celda.
        from PIL import Image
        src = _solid_png(400, 400, color=(220, 220, 220))
        out = gridmark.mark_grid(src, 4, 4)
        img = Image.open(io.BytesIO(out)).convert("RGB")
        boxes = gridmark.cell_boxes(400, 400, 4, 4)
        oscurecidas = 0
        for (x0, y0, _x1, _y1) in boxes:
            px = img.getpixel((x0 + 5, y0 + 5))   # dentro del badge
            if sum(px) < 300:                      # bastante más oscuro que el fondo 660
                oscurecidas += 1
        assert oscurecidas == 16                    # un badge por celda

    def test_difiere_del_original(self) -> None:
        src = _solid_png(300, 300)
        out = gridmark.mark_grid(src, 3, 3)
        assert out != src


@pytest.mark.skipif(importlib.util.find_spec("PIL") is None, reason="PIL (extra [captcha])")
class TestComposeWithReference:
    def test_apila_referencia_encima(self) -> None:
        from PIL import Image
        grid = _solid_png(300, 300)
        ref = _solid_png(90, 60, color=(240, 120, 40))
        out = gridmark.compose_with_reference(grid, ref)
        img = Image.open(io.BytesIO(out)).convert("RGB")
        assert img.width == 300                     # mismo ancho que la grilla
        assert img.height > 300                     # más alto: la referencia va arriba


# --------------------------------------------------------------------------- #
# parse_cells
# --------------------------------------------------------------------------- #
class TestParseCells:
    def test_json_objeto_celdas(self) -> None:
        assert gridmark.parse_cells('{"celdas":[1,4,7]}', 9) == {1, 4, 7}

    def test_json_objeto_con_fences(self) -> None:
        txt = '```json\n{"celdas": [2, 5, 8]}\n```'
        assert gridmark.parse_cells(txt, 9) == {2, 5, 8}

    def test_json_array_suelto(self) -> None:
        assert gridmark.parse_cells('[3, 6, 9]', 9) == {3, 6, 9}

    def test_enteros_en_texto_libre(self) -> None:
        assert gridmark.parse_cells('Las celdas 1, 4 y 7 tienen coches.', 9) == {1, 4, 7}

    def test_clave_alternativa_cells(self) -> None:
        assert gridmark.parse_cells('{"cells":[1,2]}', 16) == {1, 2}

    def test_fuera_de_rango_descartado(self) -> None:
        assert gridmark.parse_cells('{"celdas":[0, 1, 9, 17, -3]}', 16) == {1, 9}

    def test_strings_enteros_en_lista(self) -> None:
        assert gridmark.parse_cells('{"celdas":["1","4","x","7"]}', 9) == {1, 4, 7}

    def test_dedup(self) -> None:
        assert gridmark.parse_cells('[1,1,4,4,7]', 9) == {1, 4, 7}

    def test_vacio_explicito(self) -> None:
        assert gridmark.parse_cells('{"celdas":[]}', 9) == set()

    @pytest.mark.parametrize("txt", ["", "   ", "no encuentro nada", None])
    def test_sin_datos_devuelve_vacio(self, txt) -> None:
        assert gridmark.parse_cells(txt, 9) == set()

    def test_n_no_positivo_devuelve_vacio(self) -> None:
        assert gridmark.parse_cells('[1,2,3]', 0) == set()

    def test_dict_sin_clave_conocida_primera_lista(self) -> None:
        # Si el modelo devuelve otra clave, se toma la primera lista de valores.
        assert gridmark.parse_cells('{"resultado":[2, 3]}', 9) == {2, 3}
