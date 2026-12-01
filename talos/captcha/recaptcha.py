"""Intento DIY de reCAPTCHA v2 (checkbox + grilla de imágenes) con un modelo de visión.

Honestidad (léase antes de esperar milagros): Google diseña estos retos para resistir ML y detecta
automatización por comportamiento/reputación. Esto ataca SOLO la parte de PERCEPCIÓN (clasificar la
grilla). La parte de REPUTACIÓN (que el reto no aparezca, o no se repita en bucle) es del
navegador/sesión/IP, no de aquí. Por eso se mide la tasa, no se promete el 100%.

Pipeline SET-OF-MARK (SoM), jun-2026 — reemplaza el clasificador per-tile:
  * Se toma UNA screenshot de toda la cuadrícula y se numeran las celdas (``gridmark.mark_grid``);
    el modelo responde en 1-2 llamadas qué números cumplen (``model.classify_grid`` +
    ``gridmark.parse_cells``). Esto RECUPERA el contexto entre celdas —decisivo en la segmentación
    4x4, donde clasificar una rueda aislada como "bicicleta" es imposible— y baja de N llamadas en
    serie a 1-2, lo que reduce las RONDAS (``max_rounds``) y por eso el tiempo total (el driver real
    es ACERTAR EN LA RONDA 1, no la latencia por-llamada).
  * ESTÁTICO ("selecciona todas con X" / segmentación): 1 pasada, voto multi-muestra (k) para subir
    el exact-match; hay TTL de sobra. Aun así el techo es bajo: exact-match de 16 celdas es 0.85^16
    ≈ 7 %; se pasa de ~0 % (per-tile imposible) a un dígito bajo/medio. Los fallos caen a REVISIÓN
    HUMANA (nunca NO_CUMPLE, RN-02).
  * DINÁMICO ("haz clic hasta que no quede ninguna"): bucle de pasadas, 1 llamada/pasada con la
    miniatura de ejemplo apilada; compuerta iterativa (más tolerante que el exact-match).
  * Fallback: si la cuadrícula no es cuadrada, o el modelo no sabe ``classify_grid``, o falla la
    screenshot de grilla, se degrada al camino per-tile histórico (``_matches``), ahora en paralelo.

GARANTÍA RN-02: cualquier fallo/excepción devuelve ``{"ok": False, ...}`` — NUNCA lanza hacia el seam
ni convierte un reto no resuelto en un CUMPLE. Aguas arriba, ok=False → REVISIÓN_HUMANA/PENDIENTE.
"""
from __future__ import annotations


import contextvars
import logging
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from playwright.sync_api import Page

from . import gridmark


class RecaptchaV2Solver:
    """Resuelve reCAPTCHA v2 checkbox: clic en la casilla y, si cae el reto de imágenes, clasifica la
    grilla (Set-of-Mark) y verifica, por rondas. Contrato público estable: ``solve(page) -> dict`` con
    ``ok``/``reason``/``rounds`` (lo lee el seam ``verificacion_talos``)."""

    def __init__(self, model: Any, max_rounds: int = 5, tile_wait_ms: int = 400,
                 *, token_budget_s: float = 90.0, vote_k: int = 3, vote_temp: float = 0.35,
                 use_som: bool = True, max_passes: int = 8,
                 # 'none', NO 'low': con reasoning='low' qwen3p7-plus razona en voz alta y agota
                 # max_tokens ANTES de emitir el JSON de celdas → parse_cells cae a "todos los enteros"
                 # y devuelve casi toda la grilla (medido: precision 0.21 vs 0.67 con 'none'). El verify
                 # de reCAPTCHA con 14/16 casillas marcadas es lo más "bot" posible. 'none' es limpio y
                 # ~2-3x más rápido, dentro del presupuesto de TTL.
                 static_reasoning: str | None = "none", dynamic_reasoning: str | None = "none",
                 # --- Tier-1 detector self-hosted (YOLOX/ONNX) sobre la GRILLA COMPLETA ---
                 # Aditivo: si detector=None o la clase del reto NO es COCO, se cae a Qwen Set-of-Mark
                 # (comportamiento histórico intacto). Rompe el muro del 4x4 de SEGMENTACIÓN.
                 detector: Any = None, use_detector: bool = True,
                 # Umbrales = MEJOR conjetura desde N=2 fixtures; el sweep de COCO-synth (harness) los
                 # FIJA y esta firma es su única fuente (Decisión de integración #2). IoA por tipo de
                 # grilla: 4x4 SEGMENTACIÓN (bajo, objeto grande cubre parcial) vs 3x3 CLASIFICACIÓN.
                 det_score_thr: float = 0.30, det_ioa_seg: float = 0.06, det_ioa_cls: float = 0.25):
        self.model = model
        self.max_rounds = max_rounds
        self.tile_wait_ms = tile_wait_ms
        # Presupuesto de tiempo por reto: el token del reto vive ~120s; dejamos margen (~30s) para el
        # verify + red. Si se agota, se verifica con lo acumulado o se pide un reto fresco.
        self.token_budget_s = token_budget_s
        self.vote_k = max(1, vote_k)          # muestras para self-consistency en estático
        self.vote_temp = vote_temp            # temperatura del voto (diversidad); 0 = determinista
        self.use_som = use_som                # Set-of-Mark ON (OFF → per-tile histórico)
        self.max_passes = max_passes          # tope de pasadas en dinámico
        self.static_reasoning = static_reasoning     # razonar un poco en estático (hay TTL)
        self.dynamic_reasoning = dynamic_reasoning   # 'none' en dinámico (no gastar TTL por pasada)
        self.detector = detector              # ObjectDetector | None (None → sin Tier-1, cae a Qwen)
        # Kill-switch operativo: TALOS_USE_DETECTOR=0 apaga el detector sin tocar código (si el sweep
        # midiera una regresión en el subconjunto cubierto, se desactiva en caliente — RN-02 intacto).
        env_ud = os.environ.get("TALOS_USE_DETECTOR", "").strip().lower()
        self.use_detector = use_detector and env_ud not in ("0", "false", "no", "off")
        self.det_score_thr = det_score_thr
        self.det_ioa_seg = det_ioa_seg
        self.det_ioa_cls = det_ioa_cls

    # ------------------------------------------------------------------ #
    # Utilidades
    # ------------------------------------------------------------------ #
    def token(self, page: Page) -> str:
        el = page.query_selector(
            "#g-recaptcha-response, textarea[name='g-recaptcha-response']")
        if not el:
            return ""
        try:
            return el.evaluate("e => e.value") or ""
        except Exception:
            return ""

    def _som_disponible(self) -> bool:
        """SoM solo si está activado Y el modelo sabe clasificar una grilla entera."""
        return bool(self.use_som and hasattr(self.model, "classify_grid"))

    def _human_move(self, page: Page, locator) -> None:
        """Mueve el ratón hacia el centro del elemento en varios pasos (rastro humano) antes de clicar.
        Best-effort: si no hay bounding_box (elemento fuera del viewport en modo INVISIBLE) se omite."""
        try:
            box = locator.bounding_box()
            if not box:
                return
            cx = box["x"] + box["width"] / 2.0
            cy = box["y"] + box["height"] / 2.0
            page.mouse.move(cx, cy, steps=random.randint(8, 18))
            page.wait_for_timeout(random.randint(60, 160))
        except Exception:
            pass

    def _click_tile(self, page: Page, tiles, i: int) -> bool:
        """Clic 'humano' en la celda i (mueve el ratón antes). No lanza."""
        try:
            tile = tiles.nth(i)
            self._human_move(page, tile)
            tile.click(timeout=4000)
            return True
        except Exception:
            return False

    def _grid_screenshot(self, bframe) -> bytes | None:
        """UNA screenshot de la cuadrícula NxN completa (element-screenshot del locator dentro del
        iframe cross-origin, igual que ``tiles.nth(i).screenshot()`` que ya se usa). Selector robusto
        (clase de tabla reCAPTCHA), con reintento por si el re-render la pilla a medias."""
        selectors = (".rc-imageselect-table-44", ".rc-imageselect-table-33",
                     ".rc-imageselect-target", ".rc-imageselect-table", "table")
        for selector in selectors:
            try:
                loc = bframe.locator(selector)
                if loc.count() == 0:
                    continue
                for intento in range(2):     # reintento único si sale a medias / falla
                    try:
                        png = loc.first.screenshot(timeout=5000)
                        if png:
                            return png
                    except Exception:
                        if intento == 0:
                            continue
            except Exception:
                continue
        return None

    def _reference_screenshot(self, bframe) -> bytes | None:
        """Miniatura de EJEMPLO del reto dinámico (vive en el desc-wrapper, no en las instrucciones de
        texto). Best-effort: None si no está."""
        for selector in (".rc-imageselect-desc-wrapper", ".rc-imageselect-desc-no-canonical",
                         ".rc-imageselect-desc"):
            try:
                loc = bframe.locator(selector)
                if loc.count() > 0:
                    png = loc.first.screenshot(timeout=3000)
                    if png:
                        return png
            except Exception:
                continue
        return None

    @staticmethod
    def _target(instr: str) -> str:
        """El texto-objetivo que se pasa al modelo. Se pasa la instrucción COMPLETA (sin extracción
        frágil de la 'palabra'): el prompt de ``classify_grid`` la embebe de forma segura."""
        return " ".join((instr or "").split())

    def _budgeted_vote_k(self, t0: float) -> int:
        """Baja el nº de muestras del voto si queda poco presupuesto (no reventar el TTL)."""
        restante = self.token_budget_s - (time.monotonic() - t0)
        if restante < 20:
            return 1
        if restante < 40:
            return min(self.vote_k, 2)
        return self.vote_k

    # ------------------------------------------------------------------ #
    # Clasificación (SoM con voto) — devuelve set de celdas 1..N
    # ------------------------------------------------------------------ #
    def _classify(self, image: bytes, word: str, rows: int, cols: int, dynamic: bool,
                  *, k: int, temperature: float, reasoning: str | None) -> set[int]:
        """Una o varias llamadas a ``model.classify_grid`` + parseo puro. Con k>1, voto por mayoría
        (self-consistency). Nunca lanza: ante error de todas las muestras devuelve ``set()``."""
        n = rows * cols
        if k <= 1:
            try:
                text = self.model.classify_grid(image, word, rows, cols, dynamic,
                                                 temperature=temperature, reasoning_effort=reasoning)
            except Exception as _exc:
                logging.getLogger("talos.captcha.recaptcha").debug("el modelo falló al clasificar la grilla (%s)", type(_exc).__name__)
                return set()
            return gridmark.parse_cells(text, n)
        counts: dict[int, int] = {}
        muestras = 0
        for _ in range(k):
            try:
                text = self.model.classify_grid(image, word, rows, cols, dynamic,
                                                 temperature=temperature, reasoning_effort=reasoning)
            except Exception as _exc:
                logging.getLogger("talos.captcha.recaptcha").debug("el modelo falló en una muestra de la votación (%s)", type(_exc).__name__)
                continue
            muestras += 1
            for c in gridmark.parse_cells(text, n):
                counts[c] = counts.get(c, 0) + 1
        if muestras == 0:
            return set()
        umbral = (muestras // 2) + 1     # mayoría sobre las muestras que sí respondieron
        return {c for c, v in counts.items() if v >= umbral}

    # ------------------------------------------------------------------ #
    # solve() — contrato público (NO cambiar la firma ni los reasons)
    # ------------------------------------------------------------------ #
    def solve(self, page: Page) -> dict:
        """Envoltura RN-02: cualquier excepción → ``{"ok": False, ...}`` (jamás propaga al seam)."""
        try:
            return self._solve_impl(page)
        except Exception as exc:  # noqa: BLE001 — el reto NUNCA debe tumbar la consulta
            return {"ok": False, "reason": f"error:{str(exc)[:120]}", "rounds": 0}

    def _solve_impl(self, page: Page) -> dict:
        t0 = time.monotonic()
        anchor = page.frame_locator('iframe[src*="api2/anchor"]')
        try:
            anchor_box = anchor.locator("#recaptcha-anchor")
            self._human_move(page, anchor_box)
            anchor_box.click(timeout=8000)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"no_checkbox:{exc}", "rounds": 0}
        bframe = page.frame_locator('iframe[src*="api2/bframe"]')
        # Paciencia: tras el clic puede llegar token (pasó por reputación) o aparecer el reto.
        for _ in range(6):
            page.wait_for_timeout(1000)
            if self.token(page):
                return {"ok": True, "reason": "checkbox_passed", "rounds": 0}
            try:
                if bframe.locator(".rc-imageselect-instructions").count() > 0:
                    break
            except Exception:
                pass

        for rnd in range(1, self.max_rounds + 1):
            try:
                instr = bframe.locator(".rc-imageselect-instructions").inner_text(timeout=6000)
            except Exception:
                if self.token(page):
                    return {"ok": True, "reason": "solved", "rounds": rnd - 1}
                return {"ok": False, "reason": "sin_instruccion", "rounds": rnd - 1}
            instr = " ".join(instr.split())
            low = instr.lower()
            dynamic = ("no quede" in low or "none left" in low or "once there are none" in low)

            if bframe.locator(".rc-imageselect-tile").count() == 0:
                return {"ok": False, "reason": "sin_tiles", "rounds": rnd}

            picked = (self._solve_dynamic(page, bframe, instr, t0=t0) if dynamic
                      else self._solve_static(page, bframe, instr, t0=t0))
            if picked == 0:
                # El modelo no marcó nada: pedir OTRO reto (a veces más fácil) y reiniciar el reloj.
                try:
                    bframe.locator("#recaptcha-reload-button").click(timeout=4000)
                    page.wait_for_timeout(1500)
                    t0 = time.monotonic()
                except Exception:
                    pass
                continue

            try:
                bframe.locator("#recaptcha-verify-button").click(timeout=6000)
            except Exception:
                pass
            page.wait_for_timeout(2800)

            if self.token(page):
                return {"ok": True, "reason": "solved", "rounds": rnd, "dynamic": dynamic}

        return {"ok": False, "reason": "agotadas_rondas", "rounds": self.max_rounds}

    # ------------------------------------------------------------------ #
    # Tier-1 DETECTOR (self-hosted, 0 tokens) — celdas por caja→celda (IoA)
    # ------------------------------------------------------------------ #
    def _detect_cells(self, grid_png: bytes, instr: str, rows: int, cols: int) -> set[int] | None:
        """Detector YOLOX sobre la grilla COMPLETA → celdas de la clase-objetivo. RN-02 blindado.

        Devuelve ``None`` (⇒ el caller usa Qwen Set-of-Mark) cuando: el detector está apagado/ausente,
        la instrucción NO mapea a una clase COCO (``classmap`` → None), no hay cajas por encima del
        umbral, o cualquier excepción. Solo devuelve un ``set`` NO vacío si el detector disparó con
        confianza — nunca inventa celdas. IoA por tipo de grilla (4x4 segmentación vs 3x3 clasific.).
        """
        if not (self.use_detector and self.detector is not None):
            return None
        try:
            from . import classmap
            ids = classmap.classes_for_instruction(instr)
            if not ids:
                return None
            res = self.detector.detect(grid_png, ids)
            boxes = [b for b in res.boxes if b[4] >= self.det_score_thr and b[5] in ids]
            if not boxes:
                return None
            thr = self.det_ioa_cls if (rows == 3 and cols == 3) else self.det_ioa_seg
            cells = gridmark.cells_for_boxes(boxes, res.width, res.height, rows, cols, thr)
            return cells or None
        except Exception:  # noqa: BLE001 — cualquier fallo del detector → Qwen (fallback intacto)
            return None

    # ------------------------------------------------------------------ #
    # ESTÁTICO — 3x3/4x4 "selecciona todas con X" (Tier-1 detector → Qwen SoM)
    # ------------------------------------------------------------------ #
    def _solve_static(self, page: Page, bframe, instr: str, *, t0: float) -> int:
        tiles = bframe.locator(".rc-imageselect-tile")
        n = tiles.count()
        if not self._som_disponible():
            return self._solve_static_pertile(page, bframe, instr)
        try:
            rows, cols = gridmark.grid_shape(n)
        except ValueError:
            return self._solve_static_pertile(page, bframe, instr)   # no cuadrada → per-tile
        grid_png = self._grid_screenshot(bframe)
        if grid_png is None:
            return self._solve_static_pertile(page, bframe, instr)
        # TIER-1: detector self-hosted (cajas → celdas por IoA). Rompe el 4x4 de SEGMENTACIÓN y no
        # gasta tokens cuando la clase está cubierta por COCO. None ⇒ cae a Qwen Set-of-Mark (intacto).
        cells = self._detect_cells(grid_png, instr, rows, cols)
        if cells is None:
            try:
                marked = gridmark.mark_grid(grid_png, rows, cols)
            except Exception:
                return self._solve_static_pertile(page, bframe, instr)
            k = self._budgeted_vote_k(t0)
            cells = self._classify(marked, self._target(instr), rows, cols, False,
                                   k=k, temperature=self.vote_temp, reasoning=self.static_reasoning)
        picked = 0
        for idx in sorted(cells):
            i = idx - 1
            if 0 <= i < n and self._click_tile(page, tiles, i):
                picked += 1
                page.wait_for_timeout(self.tile_wait_ms)
        return picked

    # ------------------------------------------------------------------ #
    # DINÁMICO — 3x3 "hasta que no quede ninguna" (bucle SoM 1-call/pasada)
    # ------------------------------------------------------------------ #
    def _solve_dynamic(self, page: Page, bframe, instr: str, *, t0: float) -> int:
        if not self._som_disponible():
            return self._solve_dynamic_pertile(page, bframe, instr)
        total = 0
        word = self._target(instr)
        for _ in range(self.max_passes):
            if (time.monotonic() - t0) > self.token_budget_s:
                break
            tiles = bframe.locator(".rc-imageselect-tile")
            n = tiles.count()
            try:
                rows, cols = gridmark.grid_shape(n)
            except ValueError:
                clicked = self._solve_dynamic_pass_pertile(page, bframe, instr)
                total += clicked
                if clicked == 0:
                    break
                page.wait_for_timeout(1200)
                continue
            grid_png = self._grid_screenshot(bframe)
            if grid_png is None:
                break
            try:
                marked = gridmark.mark_grid(grid_png, rows, cols)
            except Exception:
                break
            ref_png = self._reference_screenshot(bframe)
            composed = marked
            if ref_png is not None:
                try:
                    composed = gridmark.compose_with_reference(marked, ref_png)
                except Exception:
                    composed = marked
            cells = self._classify(composed, word, rows, cols, True,
                                   k=1, temperature=self.vote_temp, reasoning=self.dynamic_reasoning)
            if not cells:
                break
            clicked = 0
            for idx in sorted(cells):
                i = idx - 1
                if 0 <= i < n and self._click_tile(page, tiles, i):
                    total += 1
                    clicked += 1
                    page.wait_for_timeout(900)  # dejar recargar esa casilla
            if clicked == 0:
                break
            page.wait_for_timeout(1200)         # que terminen de cargar las nuevas
        return total

    # ------------------------------------------------------------------ #
    # FALLBACK per-tile (histórico) — usado si SoM no aplica. Ahora en paralelo.
    # ------------------------------------------------------------------ #
    def _solve_static_pertile(self, page: Page, bframe, instr: str) -> int:
        """4x4/3x3 clásico: clasifica cada celda por separado. Recolecta los bytes en el hilo de la
        página (NO tocar la Page desde hilos) y clasifica en paralelo (ataca el 'reto caducado')."""
        tiles = bframe.locator(".rc-imageselect-tile")
        imgs: list[tuple[int, bytes]] = []
        for i in range(tiles.count()):
            try:
                imgs.append((i, tiles.nth(i).screenshot(timeout=4000)))
            except Exception:
                continue
        positivos = self._matches_parallel(imgs, instr)
        picked = 0
        for i in sorted(positivos):
            if self._click_tile(page, tiles, i):
                picked += 1
                page.wait_for_timeout(self.tile_wait_ms)
        return picked

    def _solve_dynamic_pertile(self, page: Page, bframe, instr: str) -> int:
        total = 0
        for _ in range(self.max_passes):
            clicked = self._solve_dynamic_pass_pertile(page, bframe, instr)
            if clicked == 0:
                break
            total += clicked
            page.wait_for_timeout(1200)
        return total

    def _solve_dynamic_pass_pertile(self, page: Page, bframe, instr: str) -> int:
        tiles = bframe.locator(".rc-imageselect-tile")
        imgs: list[tuple[int, bytes]] = []
        for i in range(tiles.count()):
            try:
                imgs.append((i, tiles.nth(i).screenshot(timeout=4000)))
            except Exception:
                continue
        positivos = self._matches_parallel(imgs, instr)
        clicked = 0
        for i in sorted(positivos):
            if self._click_tile(page, tiles, i):
                clicked += 1
                page.wait_for_timeout(900)
        return clicked

    def _matches_parallel(self, imgs: list[tuple[int, bytes]], instruction: str) -> set[int]:
        """Clasifica en paralelo (HTTP puro; el cliente OpenAI es thread-safe). Concurrencia acotada.
        Ante error del pool, cae a serie. Devuelve el set de índices positivos."""
        positivos: set[int] = set()
        if not imgs:
            return positivos

        def _work(item: tuple[int, bytes]) -> tuple[int, bool]:
            i, img = item
            return i, self._matches(img, instruction)

        try:
            # Cada tarea corre en una COPIA del contexto de quien la lanza (una por tarea: un Context no se entra en
            # dos hilos a la vez): sus tokens cuentan en la corrida en curso aunque otras usen el mismo modelo.
            ctxs = [contextvars.copy_context() for _ in imgs]
            with ThreadPoolExecutor(max_workers=6) as ex:
                for i, ok in ex.map(lambda c, it: c.run(_work, it), ctxs, imgs):
                    if ok:
                        positivos.add(i)
        except Exception:  # noqa: BLE001 — degradar a serie
            for i, img in imgs:
                if self._matches(img, instruction):
                    positivos.add(i)
        return positivos

    def _matches(self, image: bytes, instruction: str) -> bool:
        """Clasificador per-tile histórico (una imagen → 'si'/'no'). Conservado como red de seguridad
        del camino de fallback. Usa ``ask_image`` (NO tocarlo: de él dependen los captchas de texto)."""
        prompt = (f'Instrucción de un reCAPTCHA: "{instruction}". '
                  f"Mirando SOLO esta imagen, ¿la cumple? Responde únicamente 'si' o 'no'.")
        try:
            ans = self.model.ask_image(image, prompt).strip().lower()
        except Exception as _exc:
            logging.getLogger("talos.captcha.recaptcha").debug("el modelo falló al juzgar una celda (%s)", type(_exc).__name__)
            return False
        # Palabra completa: «similar», «siempre» o «sin» empiezan por «si» y no son un «sí» (RN-02: ante la duda, no).
        return re.match(r"(si|sí|yes)\b", ans) is not None
