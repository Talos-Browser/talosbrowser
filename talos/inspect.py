"""Inspector de página: vuelca la estructura (forms, inputs, botones, captcha) en
datos. Es la materia prima para escribir o autogenerar una fuente."""
from __future__ import annotations

from typing import Any

from playwright.sync_api import Page

from .captcha.detector import detect

_INSPECT_JS = r"""
() => {
  const txt = el => (el.textContent || '').replace(/\s+/g,' ').trim().slice(0, 60);
  const forms = [...document.forms].map(f => ({
    id: f.id, name: f.name, action: f.action, method: f.method,
    inputs: [...f.querySelectorAll('input,select,textarea')].map(i => ({
      tag: i.tagName.toLowerCase(), type: (i.type || ''), id: i.id, name: i.name,
      placeholder: i.placeholder || '',
      label: (i.labels && i.labels[0]) ? txt(i.labels[0]) : '',
      maxlength: i.getAttribute('maxlength') || ''
    })),
    buttons: [...f.querySelectorAll('button,input[type=submit]')].map(b => ({
      type: (b.type || ''), text: txt(b) || b.value || ''
    }))
  }));
  const buttons = [...document.querySelectorAll('button,input[type=submit],a')]
    .map(b => txt(b) || b.value || '').filter(t => t).slice(0, 40);
  return { title: document.title, url: location.href, forms, buttons };
}
"""


def inspect_page(page: Page) -> dict[str, Any]:
    """Devuelve un dict con title/url/forms/inputs/buttons/captcha de la página actual."""
    data = page.evaluate(_INSPECT_JS)
    cap = detect(page)
    data["captcha"] = {"kind": cap.kind, "present": cap.present, "is_text": cap.is_text}
    return data
