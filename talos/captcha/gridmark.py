"""Set-of-Mark (SoM) para reCAPTCHA v2 de imágenes — utilidades PURAS (sin red, sin navegador).

Idea: en vez de clasificar cada casilla por separado (per-tile, que pierde el contexto de una
imagen segmentada y gasta N llamadas en serie), se toma UNA screenshot de toda la cuadrícula, se
dibuja en cada celda un NÚMERO (una "marca") y se le pide al modelo de visión, en una sola llamada,
qué números cumplen el reto. Recupera el contexto entre celdas (crítico en la segmentación 4x4) y
baja de N llamadas a 1-2 (ataca el "reto caducado" por token expirado).

Todo aquí es determinista y unit-testeable OFFLINE: geometría de celdas, dibujo de las marcas,
apilado de la miniatura de ejemplo y parseo de la respuesta del modelo. NADA toca Playwright ni la
red — el navegador (screenshots, clicks) y el modelo (la llamada HTTP) viven en ``recaptcha.py`` y
``models/openai_compat.py`` respectivamente.
"""
from __future__ import annotations

import io
import json
import math
import re

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover — PIL es dependencia del extra de visión
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    ImageFont = None  # type: ignore


# --------------------------------------------------------------------------- #
# Geometría de la cuadrícula
# --------------------------------------------------------------------------- #
def grid_shape(n: int) -> tuple[int, int]:
    """Deduce (filas, columnas) a partir del número de celdas, asumiendo cuadrícula CUADRADA.

    reCAPTCHA v2 usa 3x3 (9) y 4x4 (16). Si ``n`` no es un cuadrado perfecto (p.ej. un raro 2x4=8),
    NO se adivina el reparto row-major: se lanza ``ValueError`` para que el caller lea la clase de
    tabla del DOM o caiga al camino per-tile (un desalineo número→celda haría clicks equivocados).
    """
    if not isinstance(n, int) or n <= 0:
        raise ValueError(f"n de celdas inválido: {n!r}")
    r = int(round(math.sqrt(n)))
    if r * r != n:
        raise ValueError(f"cuadrícula no cuadrada (n={n}); usar clase de tabla o fallback per-tile")
    return r, r


def cell_boxes(w: int, h: int, rows: int, cols: int) -> list[tuple[int, int, int, int]]:
    """Divide un rectángulo ``w×h`` en ``rows×cols`` celdas y devuelve sus cajas (x0,y0,x1,y1).

    Orden ROW-MAJOR (izquierda→derecha, arriba→abajo), idéntico al orden del DOM de
    ``tiles.nth(i)`` en reCAPTCHA: el índice ``i = fila*cols + col``. Función PURA (testeable):
    reparte por división flotante y redondea, de modo que la última fila/columna llega EXACTO a
    ``w``/``h`` (sin huecos ni solapes por acumulación de enteros).
    """
    if w <= 0 or h <= 0 or rows <= 0 or cols <= 0:
        raise ValueError(f"dimensiones inválidas: w={w} h={h} rows={rows} cols={cols}")
    boxes: list[tuple[int, int, int, int]] = []
    for r in range(rows):
        for c in range(cols):
            x0 = round(c * w / cols)
            y0 = round(r * h / rows)
            x1 = round((c + 1) * w / cols)
            y1 = round((r + 1) * h / rows)
            boxes.append((x0, y0, x1, y1))
    return boxes


# --------------------------------------------------------------------------- #
# Geometría caja→celda (Tier-1 detector): intersección sobre el ÁREA DE LA CELDA
# --------------------------------------------------------------------------- #
def ioa(box, cell) -> float:
    """Intersección sobre el ÁREA DE LA CELDA (Intersection-over-cell-Area), NO IoU.

    Para el mapeo caja-de-objeto → celda se usa IoA (no IoU) a propósito: reCAPTCHA marca una
    celda si contiene *cualquier parte* del objeto, y un objeto grande (un bus) cubre PARCIALMENTE
    muchas celdas — su IoU con cada celda sería minúsculo, pero la fracción de la CELDA cubierta es
    alta. Denominador = área de la celda ⇒ "qué fracción de esta celda toca el objeto".

    ``box`` = (x0,y0,x1,y1, ...extra ignorado) — tolera las cajas del detector (x0,y0,x1,y1,score,cls).
    ``cell`` = (x0,y0,x1,y1). Función PURA; devuelve 0.0 si la celda es degenerada. Nunca lanza.
    """
    bx0, by0, bx1, by1 = box[0], box[1], box[2], box[3]
    cx0, cy0, cx1, cy1 = cell[0], cell[1], cell[2], cell[3]
    ix0, iy0 = max(bx0, cx0), max(by0, cy0)
    ix1, iy1 = min(bx1, cx1), min(by1, cy1)
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    area_celda = max(0.0, cx1 - cx0) * max(0.0, cy1 - cy0)
    if area_celda <= 0.0:
        return 0.0
    return inter / area_celda


def cells_for_boxes(boxes, w: int, h: int, rows: int, cols: int, ioa_thr: float) -> set[int]:
    """Celdas (índices 1..N, ROW-MAJOR) cubiertas por alguna caja con ``ioa >= ioa_thr``.

    Reusa ``cell_boxes`` (mismo orden que el DOM ``tiles.nth(i)`` y que ``parse_cells``), así el set
    devuelto se clica igual que el de la ruta Set-of-Mark (``idx-1``). Una celda cuenta si CUALQUIER
    caja la cubre por encima del umbral (unión sobre cajas). Función PURA; nunca lanza.
    """
    celdas = cell_boxes(w, h, rows, cols)
    marcadas: set[int] = set()
    for box in boxes:
        for i, cell in enumerate(celdas, start=1):
            if i in marcadas:
                continue
            if ioa(box, cell) >= ioa_thr:
                marcadas.add(i)
    return marcadas


# --------------------------------------------------------------------------- #
# Dibujo de las marcas (Set-of-Mark)
# --------------------------------------------------------------------------- #
def _load_font(px: int):
    """Fuente escalable para el número del badge. Intenta una TTF del sistema; si no, el default
    escalable de Pillow (>=10). Nunca lanza: como último recurso, el default de mapa de bits."""
    if ImageFont is None:  # pragma: no cover
        return None
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except Exception:  # noqa: BLE001
            continue
    try:
        return ImageFont.load_default(size=px)  # Pillow >=10: default escalable
    except Exception:  # noqa: BLE001 — Pillow viejo: default de bitmap (tamaño fijo)
        try:
            return ImageFont.load_default()
        except Exception:  # noqa: BLE001
            return None


def mark_grid(png: bytes, rows: int, cols: int) -> bytes:
    """Dibuja en cada celda, en la esquina superior-izquierda, un BADGE con su número (1..N).

    El badge es un rectángulo semiopaco de alto contraste (negro ~70% + número blanco en negrita)
    que ocupa ~14% del lado de la celda: suficiente para leerse, pequeño para NO ocluir el objeto
    (mitiga la pérdida de recall). Devuelve PNG en bytes. Función determinista (mismo input → mismo
    output salvo la fuente disponible). El orden de numeración es ROW-MAJOR (igual que ``cell_boxes``).
    """
    if Image is None:  # pragma: no cover
        raise RuntimeError("Falta Pillow: pip install 'talosbrowser[vision] @ git+https://github.com/talos-browser/talosbrowser'")
    base = Image.open(io.BytesIO(png)).convert("RGBA")
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    boxes = cell_boxes(w, h, rows, cols)
    cell_w = w / cols
    cell_h = h / rows
    badge = max(16, int(0.14 * min(cell_w, cell_h)))
    font = _load_font(max(11, int(badge * 0.72)))
    for i, (x0, y0, _x1, _y1) in enumerate(boxes, start=1):
        bx0, by0 = x0 + 2, y0 + 2
        bx1, by1 = bx0 + badge, by0 + badge
        # Caja semiopaca negra (alpha 180/255 ≈ 70%) para contraste sobre cualquier fondo.
        draw.rectangle([bx0, by0, bx1, by1], fill=(0, 0, 0, 180))
        draw.rectangle([bx0, by0, bx1, by1], outline=(255, 255, 255, 220), width=1)
        text = str(i)
        # Centrar el número dentro del badge.
        tx, ty = bx0 + badge * 0.5, by0 + badge * 0.5
        try:
            draw.text((tx, ty), text, fill=(255, 255, 255, 255), font=font, anchor="mm")
        except (TypeError, ValueError):  # fuente de bitmap sin soporte de anchor
            draw.text((bx0 + 3, by0 + 1), text, fill=(255, 255, 255, 255), font=font)
    out = Image.alpha_composite(base, overlay).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


def compose_with_reference(grid_png: bytes, ref_png: bytes) -> bytes:
    """Apila la miniatura de EJEMPLO (retos dinámicos 3x3) ENCIMA de la grilla marcada.

    Así el modelo ve, en UNA imagen, el objeto-objetivo de ejemplo + la cuadrícula numerada. La
    referencia se escala proporcionalmente al ancho de la grilla (con un tope de altura para no
    dominar la composición) y se centra sobre fondo blanco. Función pura.
    """
    if Image is None:  # pragma: no cover
        raise RuntimeError("Falta Pillow: pip install 'talosbrowser[vision] @ git+https://github.com/talos-browser/talosbrowser'")
    grid = Image.open(io.BytesIO(grid_png)).convert("RGB")
    ref = Image.open(io.BytesIO(ref_png)).convert("RGB")
    W = grid.width
    # Escalar la referencia a lo sumo al ancho de la grilla y a lo sumo a ~40% de su alto.
    max_ref_h = max(48, int(grid.height * 0.40))
    scale = min(W / ref.width, max_ref_h / ref.height, 1.0) if ref.width and ref.height else 1.0
    ref_w = max(1, int(ref.width * scale))
    ref_h = max(1, int(ref.height * scale))
    if (ref_w, ref_h) != ref.size:
        ref = ref.resize((ref_w, ref_h))
    pad = 6
    canvas = Image.new("RGB", (W, ref_h + pad + grid.height), (255, 255, 255))
    canvas.paste(ref, ((W - ref_w) // 2, 0))
    canvas.paste(grid, (0, ref_h + pad))
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# Parseo de la respuesta del modelo
# --------------------------------------------------------------------------- #
_CELL_KEYS = ("celdas", "cells", "celda", "cell", "numeros", "números", "boxes", "tiles")


def _coerce_ints(values, n: int) -> set[int]:
    out: set[int] = set()
    for v in values:
        try:
            iv = int(str(v).strip())
        except (TypeError, ValueError):
            continue
        if 1 <= iv <= n:
            out.add(iv)
    return out


def parse_cells(text: str, n: int) -> set[int]:
    """Extrae el conjunto de celdas (1..N) de la respuesta del modelo. TOLERANTE y PURO.

    Acepta, en orden de preferencia:
      * JSON objeto ``{"celdas":[1,4,7]}`` (o claves equivalentes), con o sin fences ```json```.
      * JSON array suelto ``[1,4,7]``.
      * Enteros sueltos en texto libre ``"1, 4 y 7"``.
    Recorta a 1..N, descarta fuera de rango / no-enteros y deduplica. Devuelve ``set[int]``
    (vacío si nada aplica). Nunca lanza.
    """
    if not text or n <= 0:
        return set()
    s = str(text).strip()
    # Quitar fences ```json ... ``` (o ``` ... ```).
    if "```" in s:
        s = re.sub(r"```[a-zA-Z]*", "", s).replace("```", "").strip()

    # 1) Intento JSON directo (objeto o array).
    for candidate in (s, _first_json_object(s), _first_json_array(s)):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            for key in _CELL_KEYS:
                if key in data and isinstance(data[key], (list, tuple)):
                    return _coerce_ints(data[key], n)
            # dict sin clave conocida: primer valor que sea lista.
            for val in data.values():
                if isinstance(val, (list, tuple)):
                    return _coerce_ints(val, n)
        elif isinstance(data, (list, tuple)):
            return _coerce_ints(data, n)

    # 2) Último recurso: todos los enteros del texto.
    return _coerce_ints(re.findall(r"-?\d+", s), n)


def _first_json_object(s: str) -> str | None:
    i = s.find("{")
    j = s.rfind("}")
    if i != -1 and j != -1 and j > i:
        return s[i:j + 1]
    return None


def _first_json_array(s: str) -> str | None:
    i = s.find("[")
    j = s.rfind("]")
    if i != -1 and j != -1 and j > i:
        return s[i:j + 1]
    return None
