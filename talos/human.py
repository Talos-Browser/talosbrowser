"""Humanización conductual PURA: ritmos y trayectorias que parecen de persona, sin navegador (sigilo).

Los detectores de comportamiento no miran un evento suelto: miran la FORMA del movimiento y del tecleo. Un ratón
que salta en línea recta a velocidad constante, teclas que caen exactamente cada 30 ms, un scroll que aterriza el
píxel justo de un solo tirón — cada patrón "demasiado perfecto" es una señal tan delatora como un User-Agent falso.
El humano real acelera y frena, se desvía de la recta, tiembla un poco, hace pausas más largas tras un punto y
reparte el scroll en varios tirones que además frenan al final.

Este módulo CALCULA esos ritmos de forma **pura y determinista**: son funciones sin estado, sin navegador y sin
red, que dado un ``seed`` devuelven SIEMPRE la misma secuencia (reproducible en tests y depurable a mano). Quien
las APLICA —mover el ratón, teclear, hacer scroll— es el runner/locators; aquí solo se decide "cómo se movería
una persona". Separar el CÁLCULO de la APLICACIÓN es justo lo que permite probar la humanización sin abrir un
navegador ni tocar la red, con fakes triviales.

Tres primitivas, todas deterministas por ``seed``:

- :func:`mouse_path`  — trayectoria curva (Bézier cúbica) con jitter y perfil de velocidad acelera-desacelera.
                        Empieza EXACTO en el origen y termina EXACTO en el destino.
- :func:`type_delays` — un retardo por carácter, más lento tras espacio/puntuación, con variación natural.
- :func:`scroll_steps`— reparte un desplazamiento total en varios "tirones" de rueda que SUMAN el total EXACTO.

Determinismo (RN de este módulo): TODO el azar sale de ``random.Random(seed)`` — NUNCA del ``random`` global ni
del reloj —, de modo que misma ``seed`` ⇒ misma salida bit a bit, y ``seed`` distinta ⇒ (con probabilidad
abrumadora) salida distinta. Eso hace la conducta reproducible: la misma identidad puede "moverse igual" siempre.

--------------------------------------------------------------------------------------------------------------
Cómo lo cablearía el runner/locators (esto es SOLO documentación; NO se cablea aquí — ver la fase de integración).
La idea: detrás de un flag opt-in (p. ej. ``Config.humanize=False`` por defecto), sustituir los movimientos/tecleo
"secos" de Playwright por estas secuencias. Ejemplos de aplicación (pseudocódigo, NO ejecutado en este módulo)::

    from talos import human

    # -- mover el ratón como persona antes de clicar (reemplaza page.mouse.move(cx, cy, steps=...) directo) --
    box = loc.bounding_box()
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    for x, y, dt in human.mouse_path(cur_x, cur_y, cx, cy, seed=run_seed):
        page.mouse.move(x, y)            # cada waypoint es un move absoluto
        page.wait_for_timeout(dt)        # dt_ms es la pausa hasta el siguiente waypoint

    # -- teclear con cadencia humana (reemplaza press_sequentially(text, delay=_TYPE_DELAY_MS) de delay fijo) --
    for ch, dt in zip(text, human.type_delays(text, seed=run_seed)):
        loc.press_sequentially(ch)       # una tecla
        page.wait_for_timeout(dt)        # ...con su propio retardo (no un delay constante para todas)

    # -- scroll humano por tirones que aterrizan suave (reemplaza un page.mouse.wheel(0, total) de golpe) --
    for dy, dt in human.scroll_steps(total_px, seed=run_seed):
        page.mouse.wheel(0, dy)
        page.wait_for_timeout(dt)

Best-effort al integrar: si un ``bounding_box`` es ``None`` (elemento fuera de viewport en modo INVISIBLE) o
cualquier paso falla, el runner debe degradar al comportamiento clásico (move directo / delay fijo), NUNCA romper
el run. Este módulo no lanza por entradas normales; el fail-safe es responsabilidad de la capa que lo aplica.
--------------------------------------------------------------------------------------------------------------
"""
from __future__ import annotations

import math
import random
from typing import List, Optional, Tuple

# ---- perillas internas -------------------------------------------------------------------------------------
# Son constantes de un módulo NUEVO y aislado: no cambian el comportamiento de nadie más. La política fina
# (activar o no la humanización) vive en el caller vía un flag opt-in; aquí solo está el mecanismo.

# mouse_path
_MIN_POINTS = 6            # nº mínimo de waypoints de una trayectoria (aunque el trayecto sea muy corto)
_MAX_POINTS = 64           # techo: no generar rastros absurdamente largos en distancias enormes
_PX_PER_POINT = 12.0       # densidad de muestreo: ~1 waypoint por cada N px de distancia recta
_CURVE_MIN = 0.06          # desvío perpendicular MÍNIMO de los puntos de control (fracción de la distancia)
_CURVE_MAX = 0.22          # ...y MÁXIMO: una curva natural se aparta de la recta, no la sigue
_JITTER_PX = 1.2           # ruido gaussiano (px) en los waypoints INTERMEDIOS (los extremos van EXACTOS)
_STEP_MS_MIN = 6.0         # tiempo base por tramo del ratón (ms), antes de jitter
_STEP_MS_MAX = 15.0
_MIN_DT_MS = 0.5           # piso duro: ningún dt_ms puede ser 0 (garantía dt > 0)

# type_delays
_SENTENCE_PUNCT = frozenset(".?!…")          # punto, interrogación, exclamación, puntos suspensivos → pausa fuerte
_MINOR_PUNCT = frozenset(",;:—–-")       # coma, punto y coma, dos puntos, rayas → pausa media
_CHARS_PER_WORD = 5.0                              # convención de mecanografía: 1 "palabra" ≈ 5 caracteres

# scroll_steps
_NOTCH_MIN = 70            # tamaño mínimo de un "tirón" de rueda (px)
_NOTCH_MAX = 160           # ...y máximo
_SCROLL_MS_MIN = 12        # tiempo por tirón (ms)
_SCROLL_MS_MAX = 45
_DECEL_FRAC = 0.20         # último 20 % del recorrido → tirones más cortos (aterrizaje suave, no de golpe)
_LAND_MIN = 16            # tirón mínimo durante la frenada

__all__ = ["mouse_path", "type_delays", "scroll_steps"]


# ============================================================================================================
# mouse_path — trayectoria del ratón
# ============================================================================================================
def _smoothstep(u: float) -> float:
    """Ease in-out clásico ``3u² − 2u³``: arranca y frena suave.

    Mapea ``[0, 1] → [0, 1]`` con derivada 0 en ambos extremos y máxima en el centro. Al muestrear la Bézier en
    ``t = smoothstep(u)`` con ``u`` uniforme, los waypoints se AGOLPAN cerca del inicio y del final (poco avance
    espacial por paso = velocidad baja) y se SEPARAN en el medio (mucho avance = velocidad alta). Ese es,
    literalmente, el perfil ACELERA-DESACELERA que delata (por su ausencia) a un bot de velocidad constante.
    """
    return u * u * (3.0 - 2.0 * u)


def _bezier(p0: Tuple[float, float], p1: Tuple[float, float],
            p2: Tuple[float, float], p3: Tuple[float, float], t: float) -> Tuple[float, float]:
    """Punto de una Bézier cúbica en ``t ∈ [0, 1]``.

    Propiedad clave para la exactitud de los extremos: ``B(0) = p0`` y ``B(1) = p3`` EXACTOS (los coeficientes de
    los puntos de control se anulan en los extremos), por eso la trayectoria cae justa en origen y destino.
    """
    mt = 1.0 - t
    a = mt * mt * mt          # (1-t)³        → peso de p0
    b = 3.0 * mt * mt * t     # 3(1-t)²t      → peso de p1
    c = 3.0 * mt * t * t      # 3(1-t)t²      → peso de p2
    d = t * t * t             # t³            → peso de p3
    return (a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
            a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1])


def mouse_path(x0: float, y0: float, x1: float, y1: float, *,
               seed: int = 0, steps: Optional[int] = None) -> List[Tuple[float, float, float]]:
    """Trayectoria humana del ratón de ``(x0, y0)`` a ``(x1, y1)``.

    Devuelve una lista de waypoints ``(x, y, dt_ms)``: cada uno es una posición ABSOLUTA a la que mover el ratón
    y ``dt_ms`` es la pausa (ms, > 0) hasta el siguiente. La forma es una **Bézier cúbica** cuyos dos puntos de
    control se desvían perpendicularmente de la recta (arqueo o "S" según los signos aleatorios), con **jitter**
    gaussiano en los puntos intermedios y un **perfil de velocidad acelera-desacelera** (muestreo eased de ``t``).

    Garantías (probadas):
      * ``resultado[0]`` cae EXACTO en ``(x0, y0)`` y ``resultado[-1]`` EXACTO en ``(x1, y1)`` (sin jitter en los
        extremos: la Bézier vale ``p0``/``p3`` justos en ``t = 0`` y ``t = 1``).
      * ``dt_ms > 0`` para todo waypoint.
      * DETERMINISTA por ``seed``: misma ``seed`` (y mismos argumentos) ⇒ misma lista.

    Args:
        x0, y0: Punto de partida (px). Se conserva su valor exacto en el primer waypoint.
        x1, y1: Punto de destino (px). Se conserva su valor exacto en el último waypoint.
        seed: Semilla del PRNG local (``random.Random``). Fija toda la aleatoriedad.
        steps: Nº de waypoints de la lista. ``None`` = automático según la distancia (entre ``_MIN_POINTS`` y
            ``_MAX_POINTS``). Si se indica, se respeta (mínimo 2: origen y destino).

    Returns:
        Lista de ``(x, y, dt_ms)`` con ``len`` igual a ``steps`` (o al nº automático).
    """
    rng = random.Random(seed)
    p0 = (float(x0), float(y0))
    p3 = (float(x1), float(y1))
    dx = p3[0] - p0[0]
    dy = p3[1] - p0[1]
    dist = math.hypot(dx, dy)

    # --- número de waypoints ---
    if steps is not None:
        n = max(2, int(steps))                       # al menos origen y destino
    else:
        n = int(dist / _PX_PER_POINT) + rng.randint(2, 5)
        n = max(_MIN_POINTS, min(_MAX_POINTS, n))

    # --- vector perpendicular unitario (para desviar los puntos de control fuera de la recta) ---
    if dist > 1e-9:
        perp = (-dy / dist, dx / dist)
    else:
        perp = (0.0, 0.0)                            # origen == destino: no hay dirección; la curva colapsa al punto

    # --- puntos de control a ~1/3 y ~2/3, desviados perpendicularmente (signo aleatorio → arqueo o "S") ---
    def _ctrl(frac: float) -> Tuple[float, float]:
        base_x = p0[0] + dx * frac
        base_y = p0[1] + dy * frac
        off = rng.uniform(_CURVE_MIN, _CURVE_MAX) * dist * rng.choice((-1.0, 1.0))
        return (base_x + perp[0] * off, base_y + perp[1] * off)

    p1 = _ctrl(1.0 / 3.0)
    p2 = _ctrl(2.0 / 3.0)

    path: List[Tuple[float, float, float]] = []
    last = n - 1                                     # índice del último waypoint (n >= 2 ⇒ last >= 1)
    for i in range(n):
        u = i / last                                # u ∈ [0, 1] uniforme
        t = _smoothstep(u)                          # ...eased → perfil acelera-desacelera
        if i == 0:
            x, y = p0                               # EXACTO en el origen (sin jitter)
        elif i == last:
            x, y = p3                               # EXACTO en el destino (sin jitter)
        else:
            bx, by = _bezier(p0, p1, p2, p3, t)
            x = round(bx + rng.gauss(0.0, _JITTER_PX), 2)   # jitter SOLO en intermedios (temblor natural)
            y = round(by + rng.gauss(0.0, _JITTER_PX), 2)
        dt = round(max(_MIN_DT_MS, rng.uniform(_STEP_MS_MIN, _STEP_MS_MAX)), 2)  # dt_ms > 0 garantizado
        path.append((x, y, dt))
    return path


# ============================================================================================================
# type_delays — cadencia de tecleo
# ============================================================================================================
def type_delays(text: str, *, wpm: int = 200, seed: int = 0) -> List[int]:
    """Retardos por carácter (ms) que imitan a alguien tecleando ``text`` a ``wpm`` palabras/minuto.

    Un delay fijo por tecla (p. ej. 30 ms para todas) es un patrón de máquina. Una persona teclea con ritmo
    IRREGULAR y hace pausas más largas al empezar palabra o tras un signo de puntuación (donde el cerebro
    "respira"). Este cálculo parte de una cadencia base derivada de ``wpm`` y la modula:

      * el propio carácter: puntuación fuerte (``. ? !``) → pausa larga; menor (``, ; :``) → pausa media;
        espacio → respiro entre palabras;
      * el arranque tras una pausa: la PRIMERA tecla después de un espacio/puntuación cuesta algo más;
      * variación natural por pulsación (jitter multiplicativo), para que no haya dos teclas idénticas.

    Garantías (probadas):
      * ``len(resultado) == len(text)`` (un retardo por carácter, en orden).
      * cada retardo es un entero ``>= 1`` (siempre ``> 0``).
      * DETERMINISTA por ``seed``.

    Args:
        text: Texto a teclear. Cadena vacía ⇒ lista vacía.
        wpm: Palabras por minuto (cadencia media). Se acota a ``>= 1``. Base = ``60000 / (wpm * 5)`` ms/carácter.
        seed: Semilla del PRNG local.

    Returns:
        Lista de retardos en ms (enteros ``> 0``), uno por carácter de ``text``.
    """
    rng = random.Random(seed)
    wpm = max(1, int(wpm))
    base = 60000.0 / (wpm * _CHARS_PER_WORD)         # ms por carácter a la cadencia media pedida
    out: List[int] = []
    prev = ""
    for ch in text:
        factor = 1.0
        # 1) el propio carácter: los signos "pesan" más (uno se detiene a ponerlos / a leer lo escrito)
        if ch in _SENTENCE_PUNCT:
            factor *= rng.uniform(2.0, 3.5)          # fin de frase: pausa fuerte
        elif ch in _MINOR_PUNCT:
            factor *= rng.uniform(1.4, 2.2)          # coma / punto y coma: pausa media
        elif ch == " ":
            factor *= rng.uniform(1.2, 1.8)          # espacio: respiro entre palabras
        # 2) arranque tras una pausa: la primera tecla de la palabra/frase siguiente tarda un poco más
        if prev and (prev == " " or prev in _SENTENCE_PUNCT or prev in _MINOR_PUNCT):
            factor *= rng.uniform(1.1, 1.5)
        # 3) variación natural por pulsación (ninguna tecla cae en el tiempo exacto de otra)
        factor *= rng.uniform(0.7, 1.4)
        out.append(max(1, int(round(base * factor))))   # entero >= 1 (siempre > 0)
        prev = ch
    return out


# ============================================================================================================
# scroll_steps — desplazamiento de rueda por tirones
# ============================================================================================================
def scroll_steps(total_px: int, *, seed: int = 0) -> List[Tuple[int, int]]:
    """Reparte un scroll de ``total_px`` en varios "tirones" de rueda ``(dy, dt_ms)``.

    Nadie llega a un desplazamiento grande de un solo salto: se hacen varios tirones de rueda, más cortos al
    final para "aterrizar" en el sitio sin pasarse. Este cálculo trocea el total en tirones de tamaño variable
    (con **frenada**: los últimos son más pequeños) cuya suma es EXACTAMENTE ``total_px``.

    Garantías (probadas):
      * ``sum(dy for dy, _ in resultado) == total_px`` EXACTO (positivo = hacia abajo, negativo = hacia arriba).
      * todos los ``dy`` tienen el mismo signo que ``total_px``; cada ``dt_ms`` es entero ``>= 1`` (``> 0``).
      * ``total_px == 0`` ⇒ lista vacía (no hay nada que desplazar; la suma sigue siendo 0).
      * DETERMINISTA por ``seed``.

    Args:
        total_px: Desplazamiento total en px (se trata como entero). Signo = dirección.
        seed: Semilla del PRNG local.

    Returns:
        Lista de ``(dy, dt_ms)`` cuya suma de ``dy`` es ``total_px``.
    """
    rng = random.Random(seed)
    total = int(total_px)
    if total == 0:
        return []                                    # nada que desplazar
    sign = 1 if total > 0 else -1
    remaining = abs(total)                           # trabajamos en positivo y aplicamos el signo al emitir
    full = remaining                                 # recorrido total (para saber cuándo empezar a frenar)
    steps: List[Tuple[int, int]] = []
    while remaining > 0:
        notch = rng.randint(_NOTCH_MIN, _NOTCH_MAX)
        # frenada: en el último tramo, tirones más cortos (aterrizaje suave en lugar de un golpe final)
        if remaining < full * _DECEL_FRAC:
            notch = max(_LAND_MIN, notch // 2)
        chunk = min(notch, remaining)                # nunca pasarse ⇒ la suma queda EXACTA
        dt = rng.randint(_SCROLL_MS_MIN, _SCROLL_MS_MAX)
        steps.append((sign * chunk, dt))
        remaining -= chunk                           # chunk >= 1 siempre ⇒ el bucle termina
    return steps
