"""Sesión / identidad — portabilidad de perfiles y renovación de sesión (Fase 2).

Dos necesidades:

  1. **Portar un perfil CALIENTE** (con reputación acumulada y cuentas logueadas) a otro entorno. La
     reputación y el login viven en el ``user-data-dir`` de la identidad (``<storage_dir>/<identity>/``); un
     despliegue nuevo (o un container sin volumen persistente) arranca FRÍO y el captcha castiga. Con
     :func:`export_profile` / :func:`import_profile` se empaqueta ese directorio en un ``.zip`` y se restaura
     en otra máquina o contenedor — así el login de Google (warm-base) se siembra una vez y viaja.

  2. **Detectar/renovar una sesión muerta**: :func:`is_logged_in` comprueba un selector-testigo; el runner lo
     usa (con ``Recipe.logged_in_when`` + ``login_steps``) para re-loguearse ANTES de consultar si la sesión
     caducó (login-on-demand).

Al exportar se EXCLUYEN los archivos volátiles/lock del perfil de Chromium (``SingletonLock`` y la ``Cache``):
no son sesión y rompen el import si el navegador está vivo. También el candado de Talos (``.talos.lock``), su cola
(``.talos.cola``; tampoco se extraen de un zip) y, salvo
``include_session=True``, las cookies de sesión guardadas (``.talos_session``, material de suplantación).

Perfil sellado (``Config.seal_profile``, :mod:`talos.sealedprofile`): se exporta SOLO el sellado tal cual
(``.talos_profile``, más ``.talos_session`` con ``include_session``) y un manifiesto con la carpeta a la que va atado;
nunca un claro, aunque quede alguno en la carpeta. Al importar en otra carpeta se re-sella para ella (hace falta la
clave: ``seal_key=``, ``TALOS_SEAL_KEY`` o ``TALOS_SEAL_KEY_FILE``); con otra clave falla sin escribir nada.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .profilelock import COLA_DIR, GEN_NAME, LOCK_NAME, SWAP_MARK
from .session_cookies import SESSION_FILE
from .shared_state import STATE_FILE

if TYPE_CHECKING:
    from playwright.sync_api import Page

_SELLADO = ".talos_profile"                # talos.sealedprofile.SEALED_NAME (import perezoso del módulo)
_APRENDIDO = ".talos_learned"             # talos.learned.DIR_NAME: estado aprendido por receta (viaja con el perfil)
_MANIFIESTO = ".talos_export.json"         # de qué carpeta es el sellado exportado (para re-sellarlo al importar)

_PREFIJO_LARGO = "\\\\?\\"                 # \\?\  (prefijo de ruta larga de Win32)

# Fragmentos de ruta/nombre que NO se exportan (volátiles del perfil de Chromium + candado de Talos).
_SKIP_NAMES = ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile", "LOCK", LOCK_NAME,
               SWAP_MARK, GEN_NAME)                              # marca y ficha de un cambio de carpeta (profilelock)
_SKIP_DIRS = ("Cache", "Code Cache", "GPUCache", "ShaderCache", "GrShaderCache", "DawnCache",
              "GPUPersistentCache", "DawnGraphiteCache", "DawnWebGPUCache", "component_crx_cache",
              "extensions_crx_cache", "TalosResourceCache",      # caché inyectada por identidad
              COLA_DIR)                                          # turnos de la espera justa (profilelock.FairQueue)
# Del zip no se extraen el candado ni la cola del perfil (export_profile no los exporta): un ``.talos.lock/`` carpeta
# dejaba el perfil sin candado posible, y un turno plantado con la hora en el futuro, la espera justa sin turno.
_NO_EXTRAER = (LOCK_NAME, COLA_DIR, GEN_NAME)


def _largo(p: "str | Path") -> Path:
    """Ruta apta para > 260 caracteres en Windows: absoluta, normalizada y con el prefijo ``\\\\?\\`` (o
    ``\\\\?\\UNC\\`` para rutas de red). En otros SO devuelve la ruta tal cual. El prefijo desactiva la
    normalización de Win32, así que se normaliza ANTES (``abspath`` colapsa los '..')."""
    if os.name != "nt":
        return Path(p)
    s = os.path.abspath(str(p))
    if s.startswith(_PREFIJO_LARGO):
        return Path(s)
    if s.startswith("\\\\"):
        return Path(_PREFIJO_LARGO + "UNC\\" + s[2:])
    return Path(_PREFIJO_LARGO + s)


def _skip(p: Path, root: Path, *, include_session: bool = False) -> bool:
    rel_parts = p.relative_to(root).parts
    if any(seg in _SKIP_DIRS for seg in rel_parts):
        return True
    if p.name.startswith(SESSION_FILE):
        # La foto de cookies de sesión solo viaja si se pide; sus temporales huérfanos (``.talos_session.*.tmp``)
        # nunca. En Windows va cifrada con DPAPI: solo la abre el mismo usuario en el mismo equipo.
        return not (include_session and p.name == SESSION_FILE and len(rel_parts) == 1)
    return any(s in p.name for s in _SKIP_NAMES)


def _carpeta(storage_dir: "str | Path", identity: str, hide_identity: bool, seal_key: Any) -> Path:
    """``<storage_dir>/<carpeta>``: la MISMA carpeta que abre el navegador para ``identity``
    (:func:`talos.browser.profile_path_for`). La identidad es dato: una con separadores, ``..`` u otros caracteres va
    al nombre saneado (nunca fuera de ``storage_dir``) y, con ``hide_identity``, al alias de :mod:`talos.identityalias`."""
    from types import SimpleNamespace

    from .browser import profile_path_for
    cfg = SimpleNamespace(storage_dir=storage_dir, hide_identity=bool(hide_identity), seal_key=seal_key)
    return Path(storage_dir) / profile_path_for(cfg, identity).name


def _zip_0600(dest: Path):
    """Abre ``dest`` para escribir el zip con permiso 0600 (lleva cookies y el estado del perfil): con
    ``zipfile.ZipFile(ruta)`` salía con el modo del umask (0644), legible por cualquier usuario del equipo. También si
    ya existía (``fchmod``)."""
    fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    f = os.fdopen(fd, "wb")
    if os.name != "nt":
        os.fchmod(f.fileno(), 0o600)
    return f


_EXPORT_INTENTOS = 3


def _empaquetar(src: Path, dest: Path, include_session: bool) -> "int | None":
    """Escribe el zip de ``src`` en ``dest``. Devuelve cuántos archivos llevó, o ``None`` si es un perfil sellado."""
    if (src / _SELLADO).is_file():
        # Perfil sellado: viaja el sellado del último cierre tal cual (se publica con os.replace, así que se lee
        # entero aunque el perfil esté abierto) y nunca el claro. El manifiesto dice a qué carpeta va atado.
        with _zip_0600(dest) as fz, zipfile.ZipFile(fz, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(src / _SELLADO, _SELLADO)
            if include_session and (src / SESSION_FILE).is_file():
                z.write(src / SESSION_FILE, SESSION_FILE)
            for q in sorted((src / _APRENDIDO).glob("*.json")):      # lo aprendido por receta (talos.learned)
                z.write(q, f"{_APRENDIDO}/{q.name}")
            z.writestr(_MANIFIESTO, json.dumps({"format": 1, "sealed_context": src.name}))
        return None
    n = 0
    con_sesion = False
    with _zip_0600(dest) as fz, zipfile.ZipFile(fz, "w", zipfile.ZIP_DEFLATED) as z:
        for p in src.rglob("*"):
            rel = p.relative_to(src).as_posix()
            if p.is_file() and rel != _MANIFIESTO and not _skip(p, src, include_session=include_session):
                z.write(p, rel)
                n += 1
                con_sesion = con_sesion or rel in (SESSION_FILE, STATE_FILE)
        if con_sesion:      # sesión y estado van atados a esta carpeta: import_profile los re-sella
            z.writestr(_MANIFIESTO, json.dumps({"format": 1, "context": src.name}))
    return n


def export_profile(storage_dir: "str | Path", identity: str, dest_zip: "str | Path", *,
                   include_session: bool = False, hide_identity: bool = False, seal_key: Any = None) -> Path:
    """Empaqueta el perfil persistente de ``identity`` en ``dest_zip`` (sin locks/caché volátil). Devuelve la
    ruta del zip. Lánzalo con el navegador CERRADO (o desde otra máquina) para un perfil consistente.

    ``include_session=True`` incluye además las cookies de sesión guardadas (``Config.persist_session_cookies``):
    es material de suplantación, trátalo como una contraseña. En Windows va cifrado con DPAPI del usuario, así que
    en otro equipo u otro usuario no se puede abrir (Talos lo ignora y se vuelve a iniciar sesión). Va atado a la
    carpeta del perfil: el zip lleva entonces un manifiesto con el nombre de esa carpeta (nada más), para que
    :func:`import_profile` lo re-selle si se importa con otro nombre.

    La carpeta es la que usa el navegador: con ``Config.hide_identity`` pase ``hide_identity=True`` (y ``seal_key`` si
    la sal de los nombres va sellada). El zip queda con permiso 0600 en POSIX.

    No toma candados: un ``import_profile(overwrite=True)`` puede cambiar la carpeta a mitad del recorrido, y el zip
    llevaba entonces archivos de las dos (de dos cuentas). Se compara la carpeta (inodo y ficha del cambio:
    :func:`talos.profilelock._id_carpeta`) antes y después y, si cambió, se empaqueta de nuevo, hasta
    ``_EXPORT_INTENTOS`` veces; si sigue cambiando,
    :class:`~talos.profilelock.ProfileInUseError` y no queda zip. Un error a mitad tampoco deja un zip a medias."""
    from .metrics import identity_label
    from .profilelock import ProfileInUseError, _id_carpeta, recover_swap
    carpeta = _carpeta(storage_dir, identity, hide_identity, seal_key)
    src = _largo(carpeta)
    dest = Path(dest_zip)
    escrito = False
    try:
        for _ in range(_EXPORT_INTENTOS):
            recover_swap(carpeta, identity)     # un import(overwrite=True) cortado entre los dos renombres: se termina
            antes = _id_carpeta(src)            # (o uno en marcha: se espera a que termine)
            if not src.is_dir():
                raise FileNotFoundError(f"no existe el perfil '{identity_label(identity)}' en {storage_dir}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            escrito = True
            try:
                n = _empaquetar(src, dest, include_session)
            except OSError:
                if antes is None or _id_carpeta(src) == antes:
                    raise
                continue                        # un archivo que ya no está: la carpeta cambió a mitad
            if antes is None or _id_carpeta(src) == antes:
                break
        else:
            raise ProfileInUseError(identity, reason="un import cambió la carpeta del perfil mientras se exportaba")
        if n == 0:
            raise ValueError(f"el perfil '{identity_label(identity)}' no tiene archivos exportables")
    except BaseException:
        if escrito:
            try:
                os.unlink(dest)
            except OSError:
                pass
        raise
    return dest


def import_profile(storage_dir: "str | Path", identity: str, src_zip: "str | Path",
                   *, overwrite: bool = False, seal_key: Any = None, hide_identity: bool = False) -> Path:
    """Restaura un perfil exportado en ``<storage_dir>/<identity>/``. Con ``overwrite=False`` (default) falla
    si ya existe (para no pisar un perfil vivo por error). Devuelve la ruta del perfil.

    Un zip de perfil sellado (trae ``.talos_profile``) se importa con el candado del perfil tomado (abierto →
    :class:`~talos.profilelock.ProfileInUseError`): si el destino es otra carpeta, se re-sella para ella con la clave
    (``seal_key``, si no ``TALOS_SEAL_KEY``/``TALOS_SEAL_KEY_FILE``; sin ninguna, :class:`~talos.seal.SealKeyError`);
    con otra clave, :class:`~talos.sealedprofile.SealedProfileError` y no se escribe nada. Lo mismo con
    ``.talos_session`` si viaja. Un zip que mezcla el sellado con datos en claro, o un destino con un perfil en claro,
    se rechazan (no se mezclan).

    Un perfil no sellado con ``.talos_session`` importado con otro nombre: la sesión se re-sella para la carpeta de
    destino (con DPAPI, en el mismo usuario y equipo; con AES, con la clave). Si no se puede abrir (otro usuario o
    equipo, sin clave u otra clave) se escribe como viene, sin abrir, y se avisa en el log
    (``profile_import_session_not_resealed``). Un zip sin manifiesto (de antes) se importa como antes.

    Lo mismo con ``.talos_state`` (``browser_model="shared"``): se re-sella para el destino
    (:func:`talos.shared_state.reseal_blob`; aviso ``profile_import_state_not_resealed``). En un zip sellado, la
    ``.talos_session`` con DPAPI también se re-sella para el destino.

    ``overwrite=True`` REEMPLAZA el perfil (desde 0.2.0; antes mezclaba y dejaba la sesión, el estado y las bases de
    Chromium que el zip no traía, a veces de otra cuenta): primero se valida el zip (y la clave, si es sellado) sin
    tocar el destino; se arma el perfil nuevo en una carpeta hermana (``.<carpeta>.imp-<n>``) y se cambia de sitio con
    la vieja, que se borra al final. Con el candado del perfil tomado (en uso → ``ProfileInUseError``, sin tocar
    nada); un error a mitad deja la vieja entera. Los dos renombres van con el candado hermano (``.<carpeta>.cambio``,
    desde i4): quien abre la identidad en ese hueco espera y abre el perfil nuevo. Un corte del proceso a mitad lo
    termina (o lo deshace, si no llegó al primer renombre) la siguiente apertura, también este import antes de mirar
    si el perfil existe (:func:`talos.profilelock.recover_swap`). Sin ``overwrite`` no cambia nada.

    La carpeta es la que abrirá el navegador para ``identity`` (con ``Config.hide_identity``, ``hide_identity=True``):
    una identidad con separadores o ``..`` nunca escribe fuera de ``storage_dir``."""
    from .metrics import identity_label
    from .profilelock import recover_swap
    dest = _carpeta(storage_dir, identity, hide_identity, seal_key)
    raiz = _largo(dest)                                      # con prefijo \\?\ en Windows: soporta rutas > 260
    recover_swap(dest, identity)       # antes de mirar si existe: un cambio cortado a mitad deja la carpeta fuera
    if raiz.exists() and any(raiz.iterdir()) and not overwrite:
        raise FileExistsError(f"el perfil '{identity_label(identity)}' ya existe (usa overwrite=True para "
                              "reemplazarlo)")
    base = os.path.abspath(str(dest))
    with zipfile.ZipFile(src_zip) as z:
        # Anti zip-slip: se validan TODAS las entradas ANTES de escribir ninguna. Se compara contra la ruta
        # normalizada SIN prefijo (el prefijo \\?\ desactiva la normalización: un '..' ya no se colapsaría).
        plan = []
        for info in z.infolist():
            # Rutas de OTRO SO: en POSIX un '\' o 'C:' no son separador/unidad, pero el mismo zip restaurado en
            # Windows saldría del perfil; se rechazan en todos los SO para que la validación sea la misma.
            if "\\" in info.filename or re.match(r"^[A-Za-z]:", info.filename):
                raise ValueError(f"entrada de zip sospechosa (traversal): {info.filename}")
            objetivo = os.path.abspath(os.path.join(base, info.filename))
            try:
                dentro = os.path.commonpath([base, objetivo]) == base and objetivo != base
            except ValueError:                               # otra unidad (C: vs D:)
                dentro = False
            if not dentro:
                raise ValueError(f"entrada de zip sospechosa (traversal): {info.filename}")
            plan.append((info, objetivo))
        sellado = any(info.filename == _SELLADO for info, _ in plan)
        if overwrite and raiz.is_dir() and any(raiz.iterdir()):
            # El perfil importado REEMPLAZA al que estaba (no se mezclan: lo que el zip no trae no sobrevive, ni la
            # sesión, ni el estado, ni las bases de Chromium de otra cuenta).
            def llenar(trabajo: Path) -> None:
                if sellado:
                    _importar_sellado(z, plan, dest, raiz, identity, seal_key, trabajo=_largo(trabajo))
                else:
                    resellados = _resellados_para_destino(z, {i.filename for i, _ in plan}, dest, identity, seal_key)
                    _extraer(z, plan, os.path.abspath(str(trabajo)), resellados)
            _reemplazar_carpeta(dest, raiz, identity, llenar)
            return dest
        if sellado:
            _importar_sellado(z, plan, dest, raiz, identity, seal_key)
            return dest
        resellados = _resellados_para_destino(z, {info.filename for info, _ in plan}, dest, identity, seal_key)
        # Con el candado y mirando otra vez: entre la comprobación de arriba y aquí, otro import u otro proceso que abre
        # el navegador con esta identidad nueva escribía en la misma carpeta y quedaban dos cuentas mezcladas. La
        # carpeta se crea con el candado hermano tomado (no en el hueco de un cambio: ver profilelock).
        from .profilelock import ProfileLock
        lock = ProfileLock(dest, identity, swap_guard=True,
                           prepare=lambda: raiz.mkdir(parents=True, exist_ok=True)).acquire(0)
        try:
            _fichar_vacia(dest, raiz, identity)
            _extraer(z, plan, base, resellados)
        finally:
            lock.release()
    return dest


def _extraer(z: zipfile.ZipFile, plan: list, base: str, resellados: dict) -> None:
    """Escribe las entradas del zip (ya validadas contra ``base``) con permiso 0600; ``resellados`` (nombre → bytes)
    sustituye a las que se re-sellaron para el destino."""
    for info, _ in plan:
        primero = info.filename.split("/", 1)[0].rstrip(". ").casefold()
        if primero in _NO_EXTRAER or primero.startswith(SWAP_MARK):    # Windows: '.TALOS.LOCK.' es él
            continue
        destino = _largo(os.path.join(base, info.filename))
        if info.is_dir():
            destino.mkdir(parents=True, exist_ok=True)
            continue
        if info.filename == _MANIFIESTO:                 # dato del zip, no del perfil
            continue
        destino.parent.mkdir(parents=True, exist_ok=True)
        # 0600 como los escribe Talos y Chromium (cookies, .talos_session en claro sin clave): con open() salían
        # 0644 (umask) y otro usuario del equipo los leía; fchmod también si ya existía (overwrite=True).
        with z.open(info) as fin, os.fdopen(os.open(str(destino), os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                                                    | getattr(os, "O_BINARY", 0), 0o600), "wb") as fout:
            if os.name != "nt":
                os.fchmod(fout.fileno(), 0o600)
            if info.filename in resellados:
                fout.write(resellados[info.filename])
            else:
                shutil.copyfileobj(fin, fout)


def _fsync_arbol(d: Path) -> None:
    """POSIX: lleva al disco los archivos y carpetas de ``d`` antes de ponerla en el sitio del perfil (tras un corte de
    luz, el renombre podía llegar al disco y el contenido no: archivos vacíos en el perfil nuevo). En Windows, nada."""
    if os.name == "nt":
        return
    from .profilelock import fsync_dir
    for base, _carpetas, archivos in os.walk(str(d)):
        for n in archivos:
            try:
                fd = os.open(os.path.join(base, n), os.O_RDONLY)
            except OSError:
                continue
            try:
                os.fsync(fd)
            except OSError:
                pass
            finally:
                os.close(fd)
        fsync_dir(base)


def _descartar(dest: Path, trabajo: Path, marca: str, *, borrar: bool = True) -> "Path | None":
    """Borra la carpeta nueva que no se usó. Primero pasa a ``.<carpeta>.descarte-<marca>`` (un renombre: atómico) y
    luego se borra; así un borrado a medias nunca se confunde con una carpeta nueva entera (ver profilelock). Con
    ``borrar=False`` la devuelve apartada y sin borrar: quien llama la borra tras soltar los candados (r11: un perfil
    grande tardaba en borrarse con el hermano tomado, y quien abría la identidad esperaba). Si no se pudo apartar, se
    borra ya, en su sitio."""
    from .profilelock import swap_sibling
    descarte = _largo(swap_sibling(dest, "descarte", marca))
    try:
        os.replace(str(_largo(trabajo)), str(descarte))
    except OSError:
        shutil.rmtree(_largo(trabajo), ignore_errors=True)
        return None
    if not borrar:
        return descarte
    shutil.rmtree(descarte, ignore_errors=True)
    return None


def _fichar_vacia(dest: Path, raiz: Path, identity: str, *, sellado: bool = False) -> None:
    """El import a una identidad nueva (carpeta vacía o sin crear), ya con el candado del perfil: con el candado hermano
    tomado mira que la carpeta siga vacía y le deja su ficha (``.talos.gen``) antes de escribir nada.

    Lo aprendido de una corrida que empezó sin la carpeta, o con ella vacía, mira la ficha con el hermano tomado
    (``learned._abrir_almacen``): o lo escribió antes, y aquí se ve, o lo mira después y ve la ficha (r10: antes entraba
    en lo importado). Si la carpeta ya no está vacía, otro la llenó entre la comprobación del import y su candado:
    :class:`~talos.profilelock.ProfileInUseError`; con datos en claro y un zip sellado,
    :class:`~talos.sealedprofile.SealedProfileError`, como antes. Hasta r10 el sellado solo miraba los datos en claro, y
    el ``.talos_profile`` o la ``.talos_session`` de otro import se quedaban mezclados con los suyos."""
    import secrets

    from .profilelock import ProfileInUseError, _tomar_cambio
    cambio = _tomar_cambio(dest, identity, ocupado_es_none=True)
    if cambio is None:
        raise ProfileInUseError(identity, reason="otro proceso está cambiando la carpeta del perfil")
    try:
        otros = [p.name for p in raiz.iterdir() if p.name not in _NO_EXTRAER]
        if sellado and any(not n.startswith(".talos") for n in otros):
            from .metrics import identity_label
            from .sealedprofile import SealedProfileError
            raise SealedProfileError(f"el perfil {identity_label(identity)!r} de destino tiene datos en claro: no se mezclan con un "
                                     "perfil sellado (muévalos o bórrelos y vuelva a importar)")
        if otros:
            raise ProfileInUseError(identity, reason="otro proceso lo llenó mientras se importaba")
        with open(raiz / GEN_NAME, "wb") as f:              # (raiz ya va con el prefijo de rutas largas)
            f.write(secrets.token_hex(16).encode("ascii"))
    finally:
        cambio.release()


def _reemplazar_carpeta(dest: Path, raiz: Path, identity: str, llenar) -> None:
    """Cambia la carpeta del perfil por una nueva que ``llenar(trabajo)`` arma al lado (``.<carpeta>.imp-<n>``): con el
    candado del perfil tomado (en uso → :class:`~talos.profilelock.ProfileInUseError`, sin tocar nada), la vieja se
    aparta (``.<carpeta>.viejo-<n>``), la nueva ocupa su sitio y al final se borra la vieja. Los dos renombres se hacen
    con el candado hermano (``.<carpeta>.cambio``) tomado: nadie abre la identidad en el hueco, quien la abre entonces
    espera y abre la nueva. Un error en cualquier punto deja la vieja entera (si falla el segundo cambio, se devuelve).

    Un corte del proceso a mitad se recupera en la siguiente apertura (:func:`talos.profilelock.recover_swap`): antes
    del primer renombre queda la vieja en su sitio (y la nueva a medias, que se borra); entre los dos, la nueva entera
    en ``.imp-<n>`` y la vieja en ``.viejo-<n>`` (se termina el cambio); después, la vieja (se borra). La nueva lleva
    dentro ``.talos.imp-<n>`` hasta que la vieja se borra: dice que la carpeta salió de este cambio. En POSIX se hace
    ``fsync`` de la nueva y del directorio tras cada renombre (corte de luz)."""
    import secrets

    from .profilelock import ProfileInUseError, ProfileLock, _poner_marca, _tomar_cambio, fsync_dir, swap_sibling
    lock = ProfileLock(dest, identity, swap_guard=True).acquire(0)
    marca = secrets.token_hex(4)
    trabajo = swap_sibling(dest, "imp", marca)
    viejo = swap_sibling(dest, "viejo", marca)
    apartada = False
    cambio = None
    por_borrar = None
    try:
        _largo(trabajo).mkdir(mode=0o700)    # 14 caracteres más que el perfil: sin \\?\ fallaba cerca de los 248
        llenar(trabajo)
        with open(_largo(trabajo) / GEN_NAME, "wb") as f:     # ficha nueva: la carpeta es otra (profilelock._id_carpeta)
            f.write(secrets.token_hex(16).encode("ascii"))
        _poner_marca(_largo(trabajo), marca)
        _fsync_arbol(_largo(trabajo))
        cambio = _tomar_cambio(dest, identity)   # ProfileInUseError si otro no lo suelta en el plazo
        if os.name == "nt":              # Windows no renombra una carpeta con un archivo abierto dentro (el candado)
            lock.release()               # (con el hermano tomado: nadie lo toma hasta que termine el cambio)
        else:
            # POSIX: el candado es un flock sobre el INODO de .talos.lock. La carpeta nueva lleva ese mismo inodo
            # (enlace duro): quien abrió la ruta antes del cambio y la bloquea después excluye a quien la abra luego.
            # Con un inodo nuevo los dos se creían dueños (dos Chromium en un perfil). Sin enlaces duros (FAT), como antes.
            try:
                os.link(lock.path, trabajo / LOCK_NAME)
            except OSError:
                pass
        try:
            _renombrar(str(raiz), str(_largo(viejo)))
        except PermissionError:
            raise ProfileInUseError(identity, reason="un proceso tiene archivos del perfil abiertos") from None
        apartada = True
        fsync_dir(dest.parent)
        _renombrar(str(_largo(trabajo)), str(raiz))
        apartada = False
        fsync_dir(dest.parent)
    except BaseException:
        # Manda el disco, no la bandera: una señal (Ctrl+C, o SIGTERM con Config.graceful_signals) se lanza al volver de
        # os.replace, antes de anotar ``apartada``. Tras el primero, la vieja quedaba fuera y la nueva iba a _descartar
        # (si su renombre fallaba, se borraba a medias en .imp-<n> y la siguiente apertura ponía esa nueva incompleta y
        # borraba la vieja); tras el segundo, la «vuelta atrás» fallaba y la señal se cambiaba por ProfileInUseError.
        if os.path.lexists(raiz):
            if not os.path.lexists(_largo(trabajo)):
                apartada = False          # el segundo renombre se hizo: la nueva ya está en su sitio
        elif os.path.lexists(_largo(viejo)):
            apartada = True               # el primero se hizo y el segundo no
        if apartada:                      # el segundo cambio falló: la vieja vuelve a su sitio
            try:
                _renombrar(str(_largo(viejo)), str(raiz))
                fsync_dir(dest.parent)
            except OSError:
                if not os.path.lexists(raiz):
                    # Ni la nueva ni la vieja en su sitio y nadie más lo ocupó: las dos quedan enteras y la próxima
                    # apertura termina el cambio (recover_swap), con el perfil importado.
                    raise ProfileInUseError(identity, reason="el cambio de carpeta quedó a medias (no se pudo poner el "
                                                             "perfil nuevo ni devolver el anterior); la próxima "
                                                             "apertura lo termina") from None
                # Otro proceso que no pasa por el candado hermano (p. ej. un Talos de antes de i4) creó el perfil en el
                # hueco: la vieja no puede volver y queda entera en .viejo-<n>; la nueva se descarta (está en el zip).
                por_borrar = _descartar(dest, trabajo, marca, borrar=False)
                raise ProfileInUseError(identity, reason="otro proceso lo abrió durante el cambio; el perfil anterior "
                                                         f"quedó en .<carpeta>.viejo-{marca}") from None
        por_borrar = _descartar(dest, trabajo, marca, borrar=False)
        raise
    finally:
        try:
            lock.release()               # POSIX: el de dentro antes que el hermano (quien espera lo toma ya)
        finally:                         # una señal dentro del release no deja el hermano tomado (la identidad quedaba
            if cambio is not None:       # cerrada para todos los procesos mientras viviera este)
                cambio.release()
            if por_borrar is not None:   # ya sin candados: quien abre no espera a que se borre una copia entera
                shutil.rmtree(por_borrar, ignore_errors=True)
    # Fuera de los candados (quien abra ya puede usar el perfil nuevo): se borra la vieja y luego la marca. Un corte aquí
    # deja la vieja con la marca en la nueva, y la próxima apertura la borra.
    from .profilelock import _borrar_sobrantes
    _borrar_sobrantes(dest, [("viejo", marca)])


# Windows: un antivirus o el indexador abren los archivos recién escritos y, mientras tanto, la carpeta no se renombra
# (PermissionError). En POSIX no pasa: un intento.
_RENOMBRE_ESPERA_S = 2.0 if os.name == "nt" else 0.0


def _renombrar(a: str, b: str) -> None:
    """``os.replace`` de una carpeta del cambio de ``import_profile``. Reintenta un ``PermissionError`` hasta
    ``_RENOMBRE_ESPERA_S`` (sondeo de 10 a 200 ms) si el destino no existe; si existe, falla en el acto (otro lo
    creó: reintentar no sirve)."""
    fin = time.monotonic() + _RENOMBRE_ESPERA_S
    pausa = 0.01
    while True:
        try:
            os.replace(a, b)
            return
        except PermissionError:
            if time.monotonic() >= fin or os.path.lexists(b):
                raise
        time.sleep(min(pausa, max(0.0, fin - time.monotonic())))
        pausa = min(pausa * 2, 0.2)


def _origen_del_manifiesto(z: zipfile.ZipFile, campo: str) -> str:
    """La carpeta de origen que anota el manifiesto del zip en ``campo``. ``ValueError`` si es ilegible."""
    try:
        origen = json.loads(z.read(_MANIFIESTO).decode("utf-8"))[campo]
        if not isinstance(origen, str) or not origen or "\0" in origen:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ValueError(f"manifiesto {_MANIFIESTO} ilegible en el zip") from None
    return origen


def _resellados_para_destino(z: zipfile.ZipFile, nombres: set, dest: Path, identity: str, seal_key: Any) -> dict:
    """Perfil no sellado con ``.talos_session`` o ``.talos_state``: van atados a la carpeta de origen (la del
    manifiesto) y con otro nombre no abrirían. Se re-sellan para ``dest``: la sesión con
    :func:`talos.session_cookies.reseal_blob` y el estado de ``browser_model="shared"`` con
    :func:`talos.shared_state.reseal_blob` (DPAPI con el mismo usuario y equipo; AES con la clave). Devuelve
    ``{nombre: bytes}`` solo de los que se re-sellaron; el resto se escribe como viene: zip sin manifiesto (de antes),
    mismo nombre, en claro, o no se pudo abrir (otro usuario o equipo, sin clave u otra clave): entonces se avisa en
    el log, con la causa y sin contenido."""
    pendientes = [n for n in (SESSION_FILE, STATE_FILE) if n in nombres]
    if not pendientes or _MANIFIESTO not in nombres:
        return {}
    import logging

    from .metrics import get_logger, identity_label, log_kv
    from .session_cookies import SessionFileError, reseal_blob
    from .shared_state import reseal_blob as reseal_estado
    out: dict = {}
    for n in pendientes:
        try:
            origen = _origen_del_manifiesto(z, "context")
            if origen == dest.name:
                continue
            raw = z.read(n)
            if n == SESSION_FILE:
                nuevo = reseal_blob(raw, source=origen, target=dest.name, key=seal_key)
            else:
                nuevo = reseal_estado(raw, source=origen, target=dest.name, key=seal_key, guard=dest / STATE_FILE)
            if nuevo is not None:
                out[n] = nuevo
        except (ValueError, SessionFileError) as exc:      # los mensajes de SessionFileError no llevan contenido
            log_kv(get_logger("talos.session"), logging.WARNING,
                   "profile_import_session_not_resealed" if n == SESSION_FILE else "profile_import_state_not_resealed",
                   identity=identity_label(identity), reason=str(exc))
    return out


def _importar_sellado(z: zipfile.ZipFile, plan: list, dest: Path, raiz: Path, identity: str, seal_key: Any,
                      trabajo: "Path | None" = None) -> None:
    """Importa un zip de perfil sellado (ver :func:`import_profile`). La clave se comprueba antes de crear nada; lo
    que se escribe pasa por un temporal y ``os.replace``: un corte a mitad deja el sellado anterior (o ninguno) y,
    como mucho, un temporal cifrado que la siguiente apertura borra. Con ``trabajo`` (``overwrite=True`` sobre un perfil
    que existe, ver :func:`_reemplazar_carpeta`) se escribe en esa carpeta nueva y nadie toca ``dest``: quien llama ya
    tiene el candado y el destino se reemplaza entero, así que no se mira lo que tenía."""
    from . import seal as S
    from .profilelock import ProfileLock
    from .sealedprofile import _TMP, SealedProfileError, _fsync_carpeta, _Lector, _quitar, _resellar
    from .session_cookies import _PROPOSITO as _P_SESION
    from .session_cookies import SessionFileError
    from .session_cookies import reseal_blob as reseal_sesion
    nombres = {info.filename for info, _ in plan if not info.is_dir()}
    aprendido = sorted(n for n in nombres if re.fullmatch(re.escape(_APRENDIDO) + r"/[0-9a-f]{64}\.json", n))
    ajenos = sorted(nombres - {_SELLADO, SESSION_FILE, _MANIFIESTO} - set(aprendido))
    if ajenos:
        raise SealedProfileError(f"el zip trae el perfil sellado junto a {len(ajenos)} archivo(s) en claro: no se "
                                 "mezclan (exporte de nuevo con export_profile)")
    origen = dest.name
    if _MANIFIESTO in nombres:
        try:
            origen = _origen_del_manifiesto(z, "sealed_context")
        except ValueError as exc:
            raise SealedProfileError(str(exc)) from None
    destino = dest.name                        # el sellado va atado a la carpeta del perfil (SealedProfile.context)
    k = S.resolve_key(seal_key)
    if k is None and origen != destino:
        raise S.SealKeyError(f"el perfil sellado es de la carpeta {origen!r}: para importarlo en {destino!r} hay que "
                             "re-sellarlo con su clave (seal_key=, TALOS_SEAL_KEY o TALOS_SEAL_KEY_FILE)")
    if k is not None:                          # otra clave u otra identidad: error aquí, antes de crear la carpeta
        with z.open(_SELLADO) as fi:
            _Lector(fi, k, origen)._trozo()
    sesion = z.read(SESSION_FILE) if SESSION_FILE in nombres else None
    if sesion is not None and origen != destino:
        try:
            if S.is_sealed(sesion):
                sesion = S.seal_aes(S.open_aes(sesion, k, purpose=_P_SESION, context=origen), k,
                                    purpose=_P_SESION, context=destino)
            else:                              # DPAPI (TSC2D/TSC1D) atado a la carpeta de origen: se re-sella aquí
                sesion = reseal_sesion(sesion, source=origen, target=destino, key=seal_key) or sesion
        except SessionFileError as exc:
            if S.is_sealed(sesion):
                raise SealedProfileError(f"{SESSION_FILE} del zip: {exc}") from None
            import logging

            from .metrics import get_logger, identity_label, log_kv
            log_kv(get_logger("talos.session"), logging.WARNING, "profile_import_session_not_resealed",
                   identity=identity_label(identity), reason=str(exc))
    lock = None
    if trabajo is None:                         # nadie lo tiene abierto mientras se reemplaza el sellado
        lock = ProfileLock(dest, identity, swap_guard=True,
                           prepare=lambda: raiz.mkdir(parents=True, exist_ok=True)).acquire(0)
    else:
        raiz = trabajo
    try:
        if lock is not None:
            _fichar_vacia(dest, raiz, identity, sellado=True)
        tmp = raiz / _TMP
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
            with z.open(_SELLADO) as fi, os.fdopen(fd, "wb") as fo:
                if k is not None:               # también con la misma carpeta (id nuevo): cada trozo se autentica
                    _resellar(fi, fo, k, origen, destino)
                else:
                    shutil.copyfileobj(fi, fo, 1 << 20)
                fo.flush()
                os.fsync(fo.fileno())
        except BaseException:
            _quitar(tmp)
            raise
        os.replace(str(tmp), str(raiz / _SELLADO))
        from .webstorage import write_atomic
        if sesion is not None:
            write_atomic(raiz / SESSION_FILE, sesion)
        for n in aprendido:
            write_atomic(raiz / n, z.read(n))
        _fsync_carpeta(raiz)
    finally:
        if lock is not None:
            lock.release()


def is_logged_in(page: "Page", selector: str, *, timeout_ms: int = 3000) -> bool:
    """¿Está la sesión activa? True si el selector-testigo (algo que SOLO aparece logueado — avatar, menú de
    usuario, botón de salir) es visible. False si no aparece (probable sesión caída → re-login)."""
    if not selector:
        return True
    try:
        page.wait_for_selector(selector, timeout=timeout_ms, state="visible")
        return True
    except Exception:  # noqa: BLE001
        return False
