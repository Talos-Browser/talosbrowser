"""Harness de EVAL del techo de captcha (percepción, OFFLINE). Ver ``harness.py`` y ``test_eval_ceiling.py``.

DISCLAIMER (repetido en cada reporte): mide PERCEPCIÓN (clasificar la grilla), NO reputación
(cookies/historial/IP/timing). Un lift de percepción NO se traduce linealmente a tasa-de-pase. El
efecto real sobre captchas solo lo confirma un run controlado por el operador con la IP institucional
— fuera de este harness. N de fixtures reales es diminuto → direccional; el peso defensible vive en
COCO-synth (verdad programática) acotado por la fixture real.
"""
