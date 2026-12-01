from __future__ import annotations

from dataclasses import dataclass

from playwright.sync_api import Page

# Escáner genérico: puntúa todas las <img> por "captcha-likeness" (nombre, tamaño,
# forma) y marca la ganadora + su input + su submit con data-talos, para que
# Playwright los ubique SIN conocer el sitio de antemano. Detecta también
# reCAPTCHA/hCaptcha/Turnstile por su iframe (no son texto -> se enrutan aparte).
_DETECTOR_JS = r"""
() => {
  const RX = /captcha|securimage|kaptcha|verif|c[oó]digo|seguridad|codigoimagen/i;
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };

  if (document.querySelector('iframe[src*="recaptcha"]'))             return {tipo:'recaptcha'};
  if (document.querySelector('iframe[src*="hcaptcha"]'))              return {tipo:'hcaptcha'};
  if (document.querySelector('iframe[src*="challenges.cloudflare"]')) return {tipo:'turnstile'};
  // El contenedor del widget existe antes de que su script cargue el iframe: sin iframe todavia NO es «no hay captcha».
  if (document.querySelector('.g-recaptcha'))                         return {tipo:'recaptcha'};
  if (document.querySelector('.h-captcha'))                           return {tipo:'hcaptcha'};
  if (document.querySelector('.cf-turnstile'))                        return {tipo:'turnstile'};

  let best = null, score = 0;
  for (const img of document.images) {
    if (!vis(img)) continue;
    const hay = [img.src, img.id, img.alt, img.className, img.name].join(' ');
    let s = 0;
    if (RX.test(hay)) s += 5;
    const w = img.width, h = img.height, ar = w / Math.max(h, 1);
    if (w >= 40 && w <= 360 && h >= 16 && h <= 120) s += 2;
    if (ar >= 1.8 && ar <= 9) s += 2;
    if (img.src.includes('?') || /\.(php|aspx|ashx|jsp|do)/i.test(img.src)) s += 1;
    if (s > score) { score = s; best = img; }
  }
  if (!best || score < 4) return {tipo:'ninguno'};
  best.setAttribute('data-talos', 'img');

  const form = best.closest('form') || document;
  const cx = best.getBoundingClientRect().left, cy = best.getBoundingClientRect().top;
  const pick = root => [...root.querySelectorAll('input')].filter(i =>
    vis(i) && i.type !== 'hidden' && !i.value && /text|tel|number|^$/i.test(i.type || 'text'));
  // Primero acotado al <form> del captcha; si ahí no hay candidato (p.ej. el input del código vive
  // fuera del form de la imagen (algunos formularios ponen la etiqueta aparte), buscar en todo el doc.
  let inputs = pick(form);
  if (!inputs.length && form !== document) inputs = pick(document);
  inputs.sort((a, b) => {
    const sc = i => { const r = i.getBoundingClientRect();
      let d = Math.hypot(r.left - cx, r.top - cy);
      if (RX.test([i.id, i.name, i.className, i.placeholder].join(' '))) d -= 500;
      if (parseInt(i.getAttribute('maxlength') || '99') <= 10) d -= 200;
      return d; };
    return sc(a) - sc(b);
  });
  if (inputs[0]) inputs[0].setAttribute('data-talos', 'input');

  const submit = form.querySelector('button[type=submit], input[type=submit], button');
  if (submit) submit.setAttribute('data-talos', 'submit');

  // «named»: algo en la imagen o en su campo SE LLAMA captcha (un logo cerca de un buscador puntúa por tamaño y forma,
  // pero ningún atributo suyo dice captcha). Solo informa; no cambia qué imagen gana ni lo que usan los solucionadores.
  const RN = /captcha|securimage|kaptcha|codigoimagen|c[oó]digo.{0,15}(seguridad|verificaci)|security.?code/i;
  const named = RN.test([best.src, best.id, best.alt, best.className, best.name].join(' ')) ||
    (!!inputs[0] && RN.test([inputs[0].id, inputs[0].name, inputs[0].className, inputs[0].placeholder,
                             inputs[0].getAttribute('aria-label')].join(' ')));

  return {tipo:'texto', tieneInput: !!inputs[0], tieneSubmit: !!submit, nombrado: named};
}
"""


@dataclass
class CaptchaInfo:
    kind: str                # 'texto' | 'recaptcha' | 'hcaptcha' | 'turnstile' | 'ninguno' | 'desconocido'
    has_input: bool = False
    has_submit: bool = False
    # El nombre o los atributos de la imagen o de su campo dicen «captcha». Por defecto True (dato desconocido);
    # ``detect`` lo calcula para 'texto'. Lo usa el agente para no declarar reto a un logo junto a un buscador.
    named: bool = True

    @property
    def present(self) -> bool:
        return self.kind != "ninguno"

    @property
    def is_text(self) -> bool:
        return self.kind == "texto"


def detect(page: Page) -> CaptchaInfo:
    """Detecta y marca el captcha en la página actual. Re-llamar tras cada recarga."""
    d = page.evaluate(_DETECTOR_JS)
    # RN-02: una lectura que no devolvió el dict esperado (None, tipo ausente o raro) NO es «no hay captcha»: es que no
    # se pudo leer la página. 'desconocido' cuenta como presente y no es de texto, así que el motor no lo da por resuelto.
    if not isinstance(d, dict) or not isinstance(d.get("tipo"), str) or not d["tipo"]:
        return CaptchaInfo(kind="desconocido")
    return CaptchaInfo(
        kind=d["tipo"],
        has_input=bool(d.get("tieneInput")),
        has_submit=bool(d.get("tieneSubmit")),
        named=bool(d.get("nombrado", True)),
    )
