"""CLI de TalosBrowser. Facilita autoría y pruebas de scrapers.

    talos inspect <url>                 vuelca forms/inputs/botones/captcha de una página
    talos draft <url> <nombre> [--out]  redacta el borrador de un Source
    talos sources                       lista las fuentes incluidas
    talos run <receta.json> [--handoff remote]   corre una receta (relevo humano opcional)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile
from pathlib import Path

from .browser import TalosBrowser
from .config import Config
from .draft import draft_source
from .errors import TalosError
from .inspect import inspect_page
from .profilelock import ProfileInUseError
from .session import export_profile, import_profile
from .session_cookies import SessionFileError


def _cmd_inspect(args: argparse.Namespace) -> None:
    with TalosBrowser(Config()) as browser:
        with browser.context("inspect") as ctx:
            page = ctx.new_page()
            page.goto(args.url)
            page.wait_for_load_state("networkidle")
            print(json.dumps(inspect_page(page), indent=2, ensure_ascii=False))


def _cmd_draft(args: argparse.Namespace) -> None:
    code = draft_source(args.url, args.name)
    if args.out:
        Path(args.out).write_text(code, encoding="utf-8")
        print(f"Borrador escrito en {args.out}")
    else:
        print(code)


def _cmd_sources(args: argparse.Namespace) -> None:
    from .sources import BUILTIN_SOURCES
    print("Fuentes incluidas:")
    for cls in BUILTIN_SOURCES:
        print(f"  - {cls.name}")
    print("(Agrega las tuyas en talos/sources/ o con `talos draft`.)")


def _storage_kw(args: argparse.Namespace) -> dict:
    """``--storage-dir`` -> kwargs de Config (vacío = el storage_dir por defecto)."""
    sd = getattr(args, "storage_dir", None)
    return {"storage_dir": Path(sd)} if sd else {}


def _cmd_login(args: argparse.Namespace) -> None:
    """Abre el perfil persistente en ventana VISIBLE para asociar una cuenta.

    Te logueas una vez (p. ej. Google); la sesión queda en el user-data-dir del
    perfil y sube la reputación del navegador para futuras consultas (menos captchas).
    """
    from .config import Config, Headless
    cfg = Config(headless=Headless.VISIBLE, **_storage_kw(args))
    with TalosBrowser(cfg) as browser:
        with browser.context(args.identity) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url)
            print(f"Perfil '{args.identity}' abierto en ventana VISIBLE.")
            print("Inicia sesión (p. ej. tu cuenta de Google). Se guardará en el perfil.")
            try:
                input("Cuando termines, presiona ENTER aquí para cerrar y guardar... ")
            except EOFError:
                page.wait_for_timeout(120000)


def _cmd_export_profile(args: argparse.Namespace) -> None:
    """Empaqueta el perfil (reputación + login) de una identidad en un .zip — para sembrarlo en otra máquina."""
    storage = Config(**_storage_kw(args)).storage_dir
    try:
        dest = export_profile(storage, args.identity, args.out,
                              include_session=bool(getattr(args, "include_session", False)))
    except FileNotFoundError:
        print(f"No existe el perfil '{args.identity}' en {storage}.", file=sys.stderr)
        raise SystemExit(1) from None
    except (SessionFileError, ProfileInUseError) as exc:   # clave de sellado ausente u otra, perfil sellado, en uso
        print(f"No se exportó el perfil '{args.identity}': {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(f"Perfil '{args.identity}' exportado a {dest}")


def _cmd_import_profile(args: argparse.Namespace) -> None:
    try:
        dest = import_profile(Config(**_storage_kw(args)).storage_dir, args.identity, args.zip,
                              overwrite=args.overwrite)
    except (SessionFileError, ProfileInUseError) as exc:   # mismo criterio que export-profile: mensaje y código 1
        print(f"No se importó el perfil '{args.identity}': {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(f"Perfil '{args.identity}' importado en {dest}")


def _cmd_migrate_dpapi(args: argparse.Namespace) -> None:
    """Re-ata a su carpeta el ``.talos_session`` en formato ``TSC1D`` (de antes del atado) de cada perfil."""
    from .session_cookies import migrate_v1
    storage = Config(**_storage_kw(args)).storage_dir
    informe = migrate_v1(storage, args.identity or None, hide_identity=bool(getattr(args, "hide_identity", False)))
    for ident, estado in informe.items():
        print(f"{ident}: {estado}")
    if not informe:
        print("No hay perfiles con sesión guardada.")
    if any(e.startswith("error") for e in informe.values()):
        raise SystemExit(1)


def _avisar_relevo(notice) -> None:
    """``Config.on_handoff`` de la CLI: imprime UNA vez en stderr cómo atender el relevo humano (la URL lleva el token)."""
    cuando = f"vence en {notice.timeout_s:.0f} s"
    if notice.url:
        print(f"RELEVO HUMANO ({notice.identity}): {notice.reason}. Abra {notice.url}  ({cuando})",
              file=sys.stderr, flush=True)
    else:
        print(f"RELEVO HUMANO ({notice.identity}): {notice.reason}. Resuélvalo en la ventana del navegador  ({cuando})",
              file=sys.stderr, flush=True)


def _cmd_run(args: argparse.Namespace) -> None:
    """Corre una receta JSON. Con ``--handoff`` un captcha sin resolver pausa la corrida y avisa para que una persona
    lo resuelva en el navegador de la cuenta (relevo humano); sin él, falla como siempre."""
    from .config import Headless
    from .recipe import Recipe
    from .talos import Talos
    params = dict(p.split("=", 1) for p in (args.param or []) if "=" in p)
    kw: dict = {}
    if args.handoff:
        kw.update(human_handoff=args.handoff, human_handoff_host=args.handoff_host,
                  human_handoff_port=args.handoff_port, human_handoff_timeout_s=args.handoff_timeout,
                  human_handoff_allowed_hosts=list(args.handoff_allow_host or []), on_handoff=_avisar_relevo)
    cfg = Config(headless=Headless.VISIBLE if args.handoff == "window" else Headless.NEW, **_storage_kw(args), **kw)
    extra = {"identity": args.identity} if args.identity else {}
    res = Talos(config=cfg).run_recipe(Recipe.load(args.recipe), args.query or "", params=params or None, **extra)
    fallo_guardar = None
    if args.save and res.ok and res.updated_recipe is not None:      # lo aprendido al archivo (como hacía la API)
        try:
            res.updated_recipe.save(args.recipe)
        except OSError as exc:        # carpeta montada :ro, disco lleno: el dato ya se obtuvo, no se pierde
            fallo_guardar = exc
    print(json.dumps({"ok": res.ok, "error": res.error, "data": res.data,
                      "handoffs": res.meta.get("handoffs", [])}, ensure_ascii=False, default=str, indent=2))
    if fallo_guardar is not None:
        print(f"No se guardó lo aprendido en {args.recipe}: {type(fallo_guardar).__name__}", file=sys.stderr)
        raise SystemExit(1)
    if not res.ok:
        raise SystemExit(1)


def _cmd_record(args: argparse.Namespace) -> None:
    """Modo GRABAR: abre el navegador, haces la consulta a mano (Alt+clic marca un dato) → emite la receta."""
    from .record import record
    r = record(args.url, args.name, **({"wait_fields": True} if getattr(args, "wait_fields", False) else {}))
    if getattr(args, "description", None):
        r.description = args.description
    if args.out:
        r.save(args.out)
        print(f"Receta grabada en {args.out}")
    else:
        print(r.to_json())


def _model_from_env(rol: str | None = None):
    """Construye el modelo LLM desde el entorno (para el modo EXPLORAR/reparar y DESCRIBIR).

    Vars: ``TALOS_MODEL`` (id), ``TALOS_BASE_URL`` (endpoint OpenAI-compatible),
    ``TALOS_API_KEY`` (o ``FIREWORKS_API_KEY``). Por defecto apunta a Fireworks/Qwen.
    ``TALOS_REASONING_EFFORT``: razonamiento del modelo; sin la variable va apagado (``"none"``), ``provider`` no
    manda el parámetro (decide el proveedor) y otro valor (``low``…) va tal cual.

    ``TALOS_PROVIDER`` = ``openai`` (defecto) | ``anthropic`` (``AnthropicModel``; también se elige solo si el modelo
    empieza por ``claude-`` y no hay ``TALOS_BASE_URL``). Con anthropic la clave sale de ``TALOS_API_KEY``,
    ``ANTHROPIC_API_KEY`` o del entorno del SDK, y ``none`` pasa a ``low`` (Opus 5.5 no deja apagar el razonamiento).

    Un modelo por tarea: ``rol`` (``"EXPLORE"``, ``"DESCRIBE"``) lee primero ``TALOS_<ROL>_MODEL`` / ``_BASE_URL`` /
    ``_API_KEY`` / ``_PROVIDER`` / ``_REASONING_EFFORT`` y cae en la variable sin prefijo. ``BASE_URL`` y ``API_KEY``
    sin prefijo solo se heredan si la tarea usa el mismo proveedor que la configuración general."""
    import os

    def var(nombre: str, rol_: str | None = rol) -> str:
        for k in ((nombre.replace("TALOS_", f"TALOS_{rol_}_", 1),) if rol_ else ()) + (nombre,):
            v = os.environ.get(k, "").strip()
            if v:
                return v
        return ""

    def proveedor(rol_: str | None) -> str:
        p = var("TALOS_PROVIDER", rol_).lower()
        if p:
            if p not in ("openai", "anthropic"):
                raise SystemExit(f"TALOS_PROVIDER inválido: {p!r} (openai | anthropic).")
            return p
        claude = var("TALOS_MODEL", rol_).startswith("claude-")
        # Si la tarea trae su propio modelo, solo cuenta su propia URL: la general es de otro modelo.
        propia = rol_ and os.environ.get(f"TALOS_{rol_}_MODEL", "").strip()
        url = os.environ.get(f"TALOS_{rol_}_BASE_URL", "").strip() if propia else var("TALOS_BASE_URL", rol_)
        return "anthropic" if claude and not url else "openai"

    def propio(nombre: str, prov_: str) -> str:
        """Variable de la tarea; la general solo si es del mismo proveedor (evita mandar el id o la URL de Qwen a
        Claude)."""
        if rol:
            v = os.environ.get(nombre.replace("TALOS_", f"TALOS_{rol}_", 1), "").strip()
            if v:
                return v
            if proveedor(None) != prov_:
                return ""
        return os.environ.get(nombre, "").strip()

    prov = proveedor(rol)
    model = propio("TALOS_MODEL", prov)
    base_url = propio("TALOS_BASE_URL", prov)
    api_key = propio("TALOS_API_KEY", prov)
    effort = var("TALOS_REASONING_EFFORT") or "none"
    if prov == "anthropic":
        from .models.anthropic_model import AnthropicModel
        api_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "").strip()
        kw = {"model": model} if model else {}
        return AnthropicModel(api_key=api_key or None, base_url=base_url or None,
                              effort=None if effort == "provider" else ("low" if effort == "none" else effort),
                              fallbacks=None if base_url else "default", **kw)
    from .models.openai_compat import OpenAICompatModel
    model = model or "accounts/fireworks/models/qwen3-235b-a22b"
    base_url = base_url or "https://api.fireworks.ai/inference/v1"
    api_key = api_key or os.environ.get("FIREWORKS_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("Falta la API key: exporta TALOS_API_KEY (o FIREWORKS_API_KEY).")
    return OpenAICompatModel(model, base_url, api_key=api_key,
                             extract_reasoning_effort=None if effort == "provider" else effort)


def _cmd_explore(args: argparse.Namespace) -> None:
    """Modo EXPLORAR: un agente navega hacia un objetivo y EMITE la receta (read-only por defecto)."""
    from .agent import explore
    params = dict(p.split("=", 1) for p in (args.param or []) if "=" in p)
    config = None
    if getattr(args, "corpus", None):                 # corpus de recetas (opt-in): lee few-shot y engorda si OK
        from .config import Headless
        config = Config(headless=Headless.NEW, corpus_dir=Path(args.corpus))
    extra = {}
    if getattr(args, "manual", None):                 # mapa del sitio (talos survey --out): opt-in
        from .survey import SiteManual
        extra = {"site_manual": SiteManual.load(args.manual), "manual_use": args.manual_use}
    if getattr(args, "observation", None):            # sin la opción, explore elige su defecto
        extra["observation"] = args.observation
    res = explore(args.objective, args.url, _model_from_env("EXPLORE"), params=params, config=config,
                  allow_mutation=args.allow_mutation, max_steps=args.max_steps, name=args.name, **extra)
    print(f"# explore: {'OK' if res.ok else 'PARCIAL'} — {res.note}; "
          f"campos={[f.name for f in res.recipe.fields]}")
    if args.out:
        res.recipe.save(args.out)
        print(f"Receta escrita en {args.out}")
    else:
        print(res.recipe.to_json())
    if not res.ok:                                    # no llegó: que scripts/CI lo vean (antes salía con 0)
        raise SystemExit(1)


def _cmd_describe(args: argparse.Namespace) -> None:
    """Propone ``description`` y ``param_docs`` de una receta (UNA llamada al LLM). Solo propone, salvo ``--write``."""
    from .library import describe_recipe
    from .recipe import Recipe
    rec = Recipe.load(args.recipe)
    d = describe_recipe(rec, _model_from_env("DESCRIBE"))
    print(json.dumps({"description": d.description, "param_docs": d.param_docs, "sin_documentar": d.sin_documentar,
                      "usage": d.usage}, ensure_ascii=False, indent=2))
    if d.sin_documentar:
        print(f"# no se pudo inferir: {', '.join(d.sin_documentar)} (queda vacío; escríbelo a mano)", file=sys.stderr)
    if args.write:
        if d.description and (args.overwrite or not rec.description):
            rec.description = d.description
        for k, v in d.param_docs.items():
            if args.overwrite or not rec.param_docs.get(k):
                rec.param_docs[k] = v
        rec.save(args.recipe)
        print(f"Guardado en {args.recipe}", file=sys.stderr)


def _force_utf8_stdio() -> None:
    """En consolas Windows (cp1252) imprimir ayuda con '→'/tildes lanza UnicodeEncodeError. Forzar UTF-8 en
    stdout/stderr (con reemplazo como red) hace el CLI robusto en cualquier terminal."""
    import sys
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")   # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 — stream sin reconfigure (ya UTF-8 o redirigido) → no pasa nada
            pass


# Las de ``agent.explore(observation=...)``; copiadas para no importar el agente al armar la CLI (una prueba las
# compara).
_OBSERVACIONES_EXPLORE = ("classic", "indexed", "indexed_ctx", "indexed_basic")

_VERIFY_EPILOG ="""\
códigos de salida:
  0  íntegra y AUTENTICADA por firma (con --pubkey), o íntegra con --allow-unsigned (revisión estructural pedida)
  1  FALLA: hash alterado, eslabón roto/reordenado, firma inválida, línea corrupta, o ancla externa que no coincide
  2  íntegra pero NO autenticada: no se dio --pubkey o faltan firmas; solo integridad estructural, que quien
     controla el archivo puede fabricar. Use --pubkey, o --allow-unsigned si solo quiere la revisión estructural.

detectar un TRUNCADO (quitar entradas del final o vaciar el archivo) exige un ancla externa: sin
--expected-count o --expected-head el resultado 0 NO prueba que la cola esté completa (se imprime un AVISO).

con --tsa-roots se verifican además los sellos RFC 3161: un token falso, alterado o de otra entrada es FALLA (1);
la salida dice hasta qué entrada llega la fecha verificable. Sin el extra [tsa] o con una raíz ilegible: 1.
"""


def _fuentes_tsa(valores):
    """``--tsa-roots``/``--tsa-intermediates`` → lo que acepta :func:`talos.tsa.load_certs`. ``certifi`` = el paquete
    de raíces de Mozilla (el de ``certifi``; trae las raíces de las TSA públicas como DigiCert)."""
    if not valores:
        return None
    out = []
    for v in valores:
        if v == "certifi":
            import certifi
            v = certifi.where()
        out.append(v)
    return out


def _cmd_verify_evidence(args: argparse.Namespace) -> None:
    """Verifica un registro de provenance (cadena de hashes + firmas). Un TERCERO solo necesita el JSONL y (para las
    firmas) la clave pública. Códigos de salida (también en ``--help``): ver ``_VERIFY_EPILOG``.

    Detectar que se QUITARON entradas del final (o se vació el archivo) exige un ancla externa
    (``--expected-count`` / ``--expected-head``): borrar la cola no rompe ningún eslabón de la cadena."""
    from .provenance import verify_file
    from .tsa import TimestampError
    expected_count = getattr(args, "expected_count", None)
    expected_head = getattr(args, "expected_head", None)
    allow_unsigned = getattr(args, "allow_unsigned", False)
    tsa_roots = _fuentes_tsa(getattr(args, "tsa_roots", None))
    tsa_inter = _fuentes_tsa(getattr(args, "tsa_intermediates", None))
    try:
        rep = verify_file(args.ledger, args.pubkey, expected_count=expected_count, expected_head=expected_head,
                          tsa_roots=tsa_roots, tsa_intermediates=tsa_inter,
                          tsa_skew_s=float(getattr(args, "tsa_skew", 1.0)))
    except TimestampError as exc:                    # sin el extra [tsa] o raíz ilegible: el sello pedido no se verificó
        print(f"Registro: {args.ledger}")
        print(f"  FALLA: no se pudo verificar el sello de tiempo pedido: {exc}")
        raise SystemExit(1) from None
    if not args.pubkey:
        # Sin clave no hay nada que comprobar en las firmas: eso NO es una falla de integridad sino falta de
        # autenticación (exit 2, o 0 con --allow-unsigned). Cualquier otro problema (hash, eslabón, ancla) sigue.
        rep.problems = [p for p in rep.problems if not p["reason"].startswith("entrada firmada pero no se dio")]
        rep.ok = not rep.problems
    print(f"Registro: {args.ledger}")
    estado = "OK" if rep.ok else "FALLA"
    autent = "sí" if rep.authenticated else ("estructural (NO autenticada)" if rep.ok else "no")
    print(f"  entradas: {rep.count} | firmadas: {rep.signed} | autenticada: {autent} | integridad: {estado}")
    for p in rep.problems:
        print(f"  [#{p['index']}] {p['reason']}")
    if tsa_roots is not None:
        if rep.timestamped_upto is not None:
            print(f"  sello de tiempo: las entradas 0..{rep.timestamped_upto} existían el {rep.timestamped_at} "
                  f"(RFC 3161); las posteriores no tienen fecha verificable")
        elif any(t.get("ok") for t in rep.timestamps):
            print("  sello de tiempo: hay un token válido, pero la parte sellada tiene fallas de integridad: no se "
                  "afirma ninguna fecha")
        else:
            print("  sello de tiempo: ningún token válido; ninguna entrada tiene fecha verificable")
    # ADVERTENCIA de tail-truncation: los enlaces del registro van hacia ATRÁS, así que borrar las ÚLTIMAS N
    # entradas (o vaciar el archivo) NO rompe ningún eslabón → una cola truncada verifica igual como íntegra. Sin
    # un ANCLA EXTERNA (--expected-count / --expected-head, de un checkpoint firmado aparte) el verificador NO
    # puede afirmar que la cola está completa. Se avisa explícitamente para que un tercero/juez no lea 'integridad
    # OK' como 'no se suprimió evidencia reciente'.
    if rep.ok and expected_count is None and expected_head is None:
        print("  AVISO: sin ancla externa (--expected-count / --expected-head) NO se puede detectar el "
              "truncado de la COLA ni el vaciado: borrar las últimas entradas no rompe ningún eslabón.")
    # FAIL-CLOSED ante ambigüedad de autenticación: si la cadena NO quedó autenticada por firma (sin --pubkey, o
    # firmas ausentes/inválidas) NO se puede afirmar 'evidencia auténtica' — solo integridad ESTRUCTURAL, que un
    # operador adversario puede fabricar de cero. Exit != 0 salvo --allow-unsigned explícito (revisión estructural).
    if rep.ok and not rep.authenticated and not allow_unsigned:
        print("  AVISO: integridad estructural verificada pero SIN autenticar por firma. Use --pubkey para "
              "autenticar, o --allow-unsigned si solo desea la revisión estructural.")
        raise SystemExit(2)
    raise SystemExit(0 if rep.ok else 1)


def _cmd_provenance_key(args: argparse.Namespace) -> None:
    """Genera un par Ed25519 para FIRMAR evidencia. Guarda la privada restringida al usuario (0600 en POSIX;
    en Windows, donde chmod es un no-op, se reescriben las ACLs con icacls); imprime la pública (b64)."""
    from ._permisos import _restringir_a_usuario
    from .provenance import generate_keypair
    out = Path(args.out)
    if out.exists():
        raise SystemExit(f"Ya existe {out}. No lo sobrescribo (perder la clave = no poder firmar más).")
    priv, pub = generate_keypair()
    # O_EXCL: no escribe a través de un enlace simbólico (aunque apunte a la nada) ni de un archivo aparecido tras la
    # comprobación; 0o600 desde que nace: en POSIX no hay un instante legible por otros antes del chmod.
    import os
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    except FileExistsError:
        raise SystemExit(f"Ya existe {out}. No lo sobrescribo (perder la clave = no poder firmar más).") from None
    with os.fdopen(fd, "wb") as f:
        f.write(priv)
    # En Windows chmod(0o600) solo alterna read-only y deja las ACLs heredadas: la privada quedaría legible por
    # otros usuarios del servidor (podrían firmar evidencia falsa 'autenticada'). Restringir de verdad, best-effort.
    _restringir_a_usuario(out)
    print(f"Clave privada -> {out}  (guárdala FUERA del repo, con respaldo)")
    print(f"Clave pública (b64, entrégala a quien verifique): {pub}")


def _cmd_mcp(args: argparse.Namespace) -> None:
    from .mcp import ejecutar
    code = ejecutar(args)
    if code:
        sys.exit(code)


def _cmd_survey(args: argparse.Namespace) -> None:
    """Mapea un sitio con el navegador y escribe el «manual» (estructura, sin datos) que ``explore`` puede consultar."""
    from .survey import survey
    params = dict(p.split("=", 1) for p in (args.param or []) if "=" in p)
    modelo = _model_from_env("DESCRIBE") if args.describe else None
    m = survey(args.url, max_pages=args.max_pages, max_depth=args.max_depth, params=params or None,
               submit_search=args.submit_search, model=modelo, identity=args.identity)
    print(f"# survey: {len(m.pages)} páginas, {len(m.endpoints)} endpoints"
          f"{', recorrido parcial' if m.truncated else ''}", file=sys.stderr)
    if not m.pages and m.skipped:                     # ni la de inicio se recorrió: no hay manual (antes salía con 0)
        motivos = "; ".join(f"{s.get('url')} ({s.get('motivo')})" for s in m.skipped[:3])
        print(f"# survey: no se recorrió ninguna página: {motivos}", file=sys.stderr)
        raise SystemExit(1)
    if args.out:
        m.save(args.out)
        print(f"Manual escrito en {args.out}", file=sys.stderr)
    else:
        print(m.to_prompt(max_chars=args.prompt_chars))


def _parser() -> argparse.ArgumentParser:
    """El parser del CLI, sin ejecutar nada (lo lee también ``docs/generar_configurables.py``)."""
    parser = argparse.ArgumentParser(prog="talos", description="TalosBrowser CLI")
    from . import __version__
    parser.add_argument("--version", action="version", version=f"talos {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inspect = sub.add_parser("inspect", help="Inspecciona una URL")
    p_inspect.add_argument("url")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_draft = sub.add_parser("draft", help="Redacta el borrador de un Source")
    p_draft.add_argument("url")
    p_draft.add_argument("name")
    p_draft.add_argument("--out", help="Archivo de salida (.py)")
    p_draft.set_defaults(func=_cmd_draft)

    p_run = sub.add_parser("run", help="Corre una receta JSON (con --handoff, una persona resuelve los desafíos)")
    p_run.add_argument("recipe", help="Receta .json")
    p_run.add_argument("--query", default="", help="Consulta ({query} en la receta)")
    p_run.add_argument("--param", action="append", help="Parámetro clave=valor (repetible)")
    p_run.add_argument("--identity", help="Perfil/cuenta (por defecto, el de la receta)")
    p_run.add_argument("--storage-dir", dest="storage_dir", help="Carpeta de perfiles (por defecto, la de Config)")
    p_run.add_argument("--handoff", choices=("remote", "window"),
                       help="Relevo humano: ante un captcha sin resolver, pausa y espera a una persona. «remote» "
                            "imprime en stderr la URL de una página que muestra el navegador de la cuenta (sin "
                            "ventana, sirve en Docker); «window» usa la ventana del navegador")
    p_run.add_argument("--handoff-host", dest="handoff_host", default="127.0.0.1",
                       help="Dónde escucha el modo remoto (en Docker, 0.0.0.0 y publique -p 127.0.0.1:P:P)")
    p_run.add_argument("--handoff-port", dest="handoff_port", type=int, default=0,
                       help="Puerto del modo remoto (0 = libre; fíjelo para publicarlo desde Docker)")
    p_run.add_argument("--handoff-allow-host", dest="handoff_allow_host", action="append",
                       help="host:puerto que también se acepta en Host (repetible), p. ej. el que publica Docker con "
                            "-p 127.0.0.1:9000:8765 → 127.0.0.1:9000; el primero va en la URL")
    p_run.add_argument("--handoff-timeout", dest="handoff_timeout", type=float, default=600.0,
                       help="Segundos que espera a la persona (vencido = la corrida falla)")
    p_run.add_argument("--save", action="store_true",
                       help="Al terminar con éxito, escribe lo aprendido (selectores, huella) en el archivo de la "
                            "receta; sin esto queda en el almacén de la identidad (Config.learned_state)")
    p_run.set_defaults(func=_cmd_run)

    p_sources = sub.add_parser("sources", help="Lista las fuentes incluidas")
    p_sources.set_defaults(func=_cmd_sources)

    p_login = sub.add_parser("login", help="Abrir un perfil en ventana visible para asociar una cuenta")
    p_login.add_argument("identity", help="Identidad/perfil (ej. 'mi_sitio', 'default')")
    p_login.add_argument("--url", default="https://accounts.google.com",
                         help="URL para loguearse (por defecto, login de Google)")
    p_login.add_argument("--storage-dir", dest="storage_dir", help="Carpeta de perfiles (por defecto, la de Config)")
    p_login.set_defaults(func=_cmd_login)

    p_exp = sub.add_parser("export-profile", help="Empaqueta el perfil de una identidad en un .zip (para prod)")
    p_exp.add_argument("identity")
    p_exp.add_argument("out", help="Archivo .zip de salida")
    p_exp.add_argument("--storage-dir", dest="storage_dir", help="Carpeta de perfiles (por defecto, la de Config)")
    p_exp.add_argument("--include-session", dest="include_session", action="store_true",
                       help="Incluir las cookies de sesión guardadas (material de suplantación: tratar como "
                            "contraseña; en Windows van cifradas con DPAPI del usuario)")
    p_exp.set_defaults(func=_cmd_export_profile)

    p_imp = sub.add_parser("import-profile", help="Restaura un perfil desde un .zip")
    p_imp.add_argument("identity")
    p_imp.add_argument("zip", help="Archivo .zip a restaurar")
    p_imp.add_argument("--overwrite", action="store_true", help="Reemplazar si el perfil ya existe")
    p_imp.add_argument("--storage-dir", dest="storage_dir", help="Carpeta de perfiles (por defecto, la de Config)")
    p_imp.set_defaults(func=_cmd_import_profile)

    p_mig = sub.add_parser("migrate-dpapi", help="Ata a su carpeta las sesiones guardadas en el formato DPAPI de antes "
                                                 "(TSC1D); úsalo solo si esas carpetas son tuyas")
    p_mig.add_argument("storage_dir", help="Carpeta de perfiles")
    p_mig.add_argument("--identity", action="append", help="Solo esta identidad (repetible); sin ella, todas")
    p_mig.add_argument("--hide-identity", dest="hide_identity", action="store_true",
                       help="Las carpetas usan el alias de Config.hide_identity (con --identity)")
    p_mig.set_defaults(func=_cmd_migrate_dpapi)

    p_rec = sub.add_parser("record", help="GRABAR una consulta a mano → emite una receta (Alt+clic = dato)")
    p_rec.add_argument("url")
    p_rec.add_argument("name")
    p_rec.add_argument("--out", help="Archivo .json de salida (si se omite, imprime la receta)")
    p_rec.add_argument("--wait-fields", action="store_true", dest="wait_fields",
                       help="La receta espera cada dato marcado (útil si la página lo pinta con retraso)")
    p_rec.add_argument("--description", help="Qué hace la receta, en lenguaje natural (la lee el enrutador / el MCP)")
    p_rec.set_defaults(func=_cmd_record)

    p_desc = sub.add_parser("describe", help="Propone la descripción y la documentación de parámetros de una "
                                             "receta con el LLM (por defecto solo imprime; --write la guarda)")
    p_desc.add_argument("recipe", help="Archivo .json de la receta")
    p_desc.add_argument("--write", action="store_true", help="Guardar la propuesta en la receta (sin pisar lo escrito "
                                                             "a mano salvo --overwrite)")
    p_desc.add_argument("--overwrite", action="store_true", help="Con --write, reemplazar también lo ya escrito")
    p_desc.set_defaults(func=_cmd_describe)

    p_sv = sub.add_parser("survey", help="MAPEAR un sitio (páginas, formularios, endpoints XHR) y dejar un manual "
                                         "para explore; guarda estructura, no datos")
    p_sv.add_argument("url")
    p_sv.add_argument("--max-pages", dest="max_pages", type=int, default=30)
    p_sv.add_argument("--max-depth", dest="max_depth", type=int, default=2)
    p_sv.add_argument("--identity", default="default", help="Perfil persistente con el que se recorre")
    p_sv.add_argument("--param", action="append", help="Valor de consulta clave=valor (repetible; solo con "
                                                         "--submit-search; no se guarda)")
    p_sv.add_argument("--submit-search", dest="submit_search", action="store_true",
                      help="Enviar los formularios de búsqueda no destructivos con --param")
    p_sv.add_argument("--describe", action="store_true", help="Pedir al modelo un resumen corto del sitio")
    p_sv.add_argument("--prompt-chars", dest="prompt_chars", type=int, default=4000,
                      help="Sin --out: imprime el texto compacto del manual, con este tope de caracteres")
    p_sv.add_argument("--out", help="Archivo .json del manual (si se omite, imprime el texto compacto)")
    p_sv.set_defaults(func=_cmd_survey)

    p_exp2 = sub.add_parser("explore", help="EXPLORAR con un agente hacia un objetivo → emite la receta")
    p_exp2.add_argument("url")
    p_exp2.add_argument("objective", help="Qué buscar, en humano (ej. 'antecedentes de la cédula {cedula}')")
    p_exp2.add_argument("--name", help="Nombre de la receta (por defecto, del objetivo)")
    p_exp2.add_argument("--param", action="append", help="Parámetro clave=valor (repetible)")
    p_exp2.add_argument("--allow-mutation", dest="allow_mutation", action="store_true",
                        help="Permitir acciones que MUTAN estado (por defecto NO: solo lectura)")
    p_exp2.add_argument("--max-steps", dest="max_steps", type=int, default=12)
    p_exp2.add_argument("--corpus", help="Carpeta del corpus de recetas (opt-in): da ejemplos al agente y se "
                                         "engorda con la receta si explore llega")
    p_exp2.add_argument("--manual", help="Mapa del sitio (.json de `talos survey --out`): el agente lo consulta "
                                         "antes de navegar (opt-in)")
    p_exp2.add_argument("--manual-use", dest="manual_use", choices=["prompt", "inicio", "ambos"], default="prompt",
                        help="Con --manual: en el prompt de decisión, para elegir la página de inicio, o ambos")
    p_exp2.add_argument("--observation", choices=_OBSERVACIONES_EXPLORE, default=None,
                        help="Qué ve el agente de cada página: 'indexed' numera los controles y los campos, con su "
                             "ubicación sacada del DOM; 'classic' es la observación de antes (si se omite, "
                             "Config.explore_observation: 'indexed')")
    p_exp2.add_argument("--out", help="Archivo .json de salida (si se omite, imprime la receta)")
    p_exp2.set_defaults(func=_cmd_explore)


    p_ver = sub.add_parser("verify-evidence", help="Verifica un registro de provenance (cadena + firmas)",
                           epilog=_VERIFY_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p_ver.add_argument("ledger", help="Archivo JSONL del registro de evidencia")
    p_ver.add_argument("--pubkey", help="Clave pública (b64) para verificar las firmas")
    p_ver.add_argument("--expected-count", type=int, default=None, dest="expected_count",
                       help="Nº de entradas esperado (ancla externa: detecta truncado de la cola / vaciado)")
    p_ver.add_argument("--expected-head", default=None, dest="expected_head",
                       help="entry_hash esperado de la ÚLTIMA entrada (ancla externa: detecta truncado de la cola)")
    p_ver.add_argument("--allow-unsigned", action="store_true", dest="allow_unsigned",
                       help="Aceptar solo integridad estructural (sin autenticar por firma) con exit 0; incluye "
                            "registros firmados cuando no se da --pubkey")
    p_ver.add_argument("--tsa-roots", action="append", default=None, dest="tsa_roots", metavar="PEM",
                       help="Raíz de confianza (PEM/DER) para verificar los sellos RFC 3161 (extra [tsa]); se "
                            "repite. 'certifi' usa las raíces de Mozilla. Sin esto no se miran los sellos")
    p_ver.add_argument("--tsa-intermediates", action="append", default=None, dest="tsa_intermediates", metavar="PEM",
                       help="Certificados intermedios de la TSA que el token no trae (se repite)")
    p_ver.add_argument("--tsa-skew", type=float, default=1.0, dest="tsa_skew",
                       help="Holgura de reloj en segundos al comparar fechas con el sello (defecto 1)")
    p_ver.set_defaults(func=_cmd_verify_evidence)

    p_pk = sub.add_parser("provenance-key", help="Genera un par Ed25519 para firmar evidencia")
    p_pk.add_argument("--out", default="talos_provenance_key.pem", help="Ruta de la clave privada")
    p_pk.set_defaults(func=_cmd_provenance_key)

    p_mcp = sub.add_parser("mcp", help="Servidor MCP por stdio (extra [mcp]): read, run_recipe, list_recipes")
    from .mcp import anadir_argumentos as _mcp_args
    _mcp_args(p_mcp)
    p_mcp.set_defaults(func=_cmd_mcp)

    return parser


def _texto_error(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return f"no existe el archivo o carpeta {exc.filename!r}" if exc.filename else str(exc)
    if isinstance(exc, PermissionError):
        return f"sin permiso para {exc.filename!r}" if exc.filename else str(exc)
    return str(exc) or type(exc).__name__


def _debug_activo() -> bool:
    """``TALOS_DEBUG`` solo cuenta con 1/true/yes/on (``0``, vacío u otro valor no lo activan)."""
    return os.environ.get("TALOS_DEBUG", "").strip().lower() in ("1", "true", "yes", "on")


def main(argv: list[str] | None = None) -> None:
    _force_utf8_stdio()
    args = _parser().parse_args(argv)
    try:
        args.func(args)
    except KeyboardInterrupt:
        print("talos: interrumpido (Ctrl+C)", file=sys.stderr)
        raise SystemExit(130) from None
    except (TalosError, OSError, zipfile.BadZipFile) as exc:        # receta mal escrita, archivo que no existe, red…: una línea, no un traceback
        if _debug_activo():
            raise
        print(f"talos: error: {_texto_error(exc)}\n(TALOS_DEBUG=1 muestra el traceback completo)", file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as exc:                    # el error de Playwright (URL mala, sitio caído) sin su «Call log» interno
        if _debug_activo() or type(exc).__module__.split(".")[0] not in ("playwright", "patchright"):
            raise
        from .reader import _error_navegacion
        from .secretos import sin_query                  # el mensaje de Playwright repite la URL con su query (posible token)
        print(f"talos: error: {sin_query(_error_navegacion(exc))}\n(TALOS_DEBUG=1 muestra el traceback completo)", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
