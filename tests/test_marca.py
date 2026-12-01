"""La marca de cuenta en el navegador (``browser_mark``) cuando dos cuentas la ponen a la vez.

Antes: leer, poner la suya si no había ninguna, releer y fallar si había otra; las marcas nunca se quitaban.
Era seguro (nunca pasaban dos), pero si las dos leían «vacío» a la vez, cada una veía la de la otra, fallaban las dos y
el contexto quedaba de nadie. Ahora cada instancia pone la suya con un sufijo propio (por objeto de contexto), la que
pasó no la quita nunca, y en la carrera la de mayor ficha quita la suya y falla mientras la de menor espera un momento
y pasa (``SessionHost._marca_navegador``).

Los dobles intercalan las operaciones del navegador de forma determinista (``_Torno``): cada lectura, alta o baja de una
cookie espera su turno en un guion. Con Chromium real, cuatro conexiones CDP al mismo navegador (dos por cuenta), cada
una en su hilo. Cuentas y cookies sintéticas; ningún servidor sale de 127.0.0.1."""
import contextlib
import logging
import threading
import time

import pytest

from talos import _marca_cuenta as MC
from talos import account as A
from talos.account import SessionHost

LW = "url:/login"


# ---- dobles -------------------------------------------------------------------------------------------------------
class _Jar:
    """El almacén de cookies de UN contexto del navegador, como Chromium: cada operación es atómica, la clave es
    (nombre, dominio, ruta) y un alta con ``expires`` en el pasado borra la cookie (``honra_vencida``; medido)."""

    def __init__(self, honra_vencida=True):
        self.mu = threading.Lock()
        self.c = {}
        self.honra_vencida = honra_vencida

    def leer(self):
        with self.mu:
            return [dict(v) for v in self.c.values()]

    def alta(self, cookies):
        ahora = time.time()
        with self.mu:
            for x in cookies:
                r = dict({"path": "/", "expires": -1, "httpOnly": False, "secure": False, "sameSite": "Lax"}, **x)
                k = (r["name"], r["domain"], r["path"])
                if self.honra_vencida and r["expires"] not in (None, -1) and r["expires"] < ahora:
                    self.c.pop(k, None)
                else:
                    self.c[k] = r

    def quitar(self, name=None, domain=None, path=None):
        with self.mu:
            for k in [k for k in self.c if (name is None or k[0] == name) and (domain is None or k[1] == domain)
                      and (path is None or k[2] == path)]:
                del self.c[k]

    def nombres_marca(self):
        return sorted(r["name"] for r in self.leer() if MC.es_marca(r))

    def fichas(self):
        return {MC.ficha_de(n) for n in self.nombres_marca()}


class _Torno:
    """Guion de operaciones del navegador: ``("A", "leer")``, ``("B", "alta")``, ``("B", "quitar")``... La operación
    de una conexión con actor espera a que la cabeza del guion sea la suya y se hace con el turno tomado; agotado el
    guion, todas corren libres. Si el protocolo no hace lo que dice el guion, la operación falla (guion atascado)."""

    def __init__(self, guion, plazo_s=10.0):
        self.guion = list(guion)
        self.cv = threading.Condition()
        self.hecho = []
        self.plazo_s = plazo_s

    def hacer(self, actor, op, fn):
        with self.cv:
            fin = time.monotonic() + self.plazo_s
            while self.guion and self.guion[0] != (actor, op):
                resto = fin - time.monotonic()
                if resto <= 0:
                    raise AssertionError(f"guion atascado: {actor}:{op} esperando {self.guion[0]}; hecho {self.hecho}")
                self.cv.wait(resto)
            if self.guion:
                self.guion.pop(0)
            self.hecho.append((actor, op))
            try:
                return fn()
            finally:
                self.cv.notify_all()


class _Conexion:
    """Un objeto de contexto (una conexión CDP) sobre ``jar``, sin ``clear_cookies``. Con ``actor`` y ``torno``, cada
    operación va por el guion."""

    def __init__(self, jar, actor=None, torno=None):
        self.jar, self.actor, self.torno = jar, actor, torno

    def _op(self, op, fn):
        if self.torno is None or self.actor is None:
            return fn()
        return self.torno.hacer(self.actor, op, fn)

    def cookies(self, urls=None):
        return self._op("leer", self.jar.leer)

    def add_cookies(self, cookies):
        vencida = any(c.get("expires") not in (None, -1) and c["expires"] < time.time() for c in cookies)
        return self._op("quitar" if vencida else "alta", lambda: self.jar.alta(cookies))


class _ConFiltro(_Conexion):
    """``clear_cookies(name=, domain=, path=)`` como Playwright."""

    def clear_cookies(self, name=None, domain=None, path=None):
        return self._op("limpiar", lambda: self.jar.quitar(name, domain, path))


class _QueVaciaTodo(_Conexion):
    """``clear_cookies(**kw)`` que ignora el filtro y vacía el jar entero: Talos no debe llamarlo nunca."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.vaciados = 0

    def clear_cookies(self, **_kw):
        self.vaciados += 1
        self.jar.quitar()


@contextlib.contextmanager
def _cuentas(tmp_path, *nombres):
    hs = [SessionHost(n, storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when=LW, browser_mark=True)
          for n in nombres]
    try:
        yield hs
    finally:
        for h in hs:
            h.close()


def _por_ficha(*hs):
    return sorted(hs, key=lambda h: h._ficha())


def _correr(clave, fn, res):
    try:
        fn()
        res[clave] = "ok"
    except A.ForeignContextError:
        res[clave] = "ajena"
    except BaseException as exc:  # noqa: BLE001 — cualquier otra cosa es un fallo de la prueba
        res[clave] = repr(exc)


def _lanzar(llamadas):
    """Lanza cada ``(clave, fn)`` en su hilo; devuelve ``(res, esperar)``. ``res[clave]``: "ok", "ajena" o el error."""
    res = {}
    hilos = [threading.Thread(target=_correr, args=(c, fn, res), daemon=True) for c, fn in llamadas]
    for t in hilos:
        t.start()

    def esperar():
        for t in hilos:
            t.join(30)
        assert not any(t.is_alive() for t in hilos)
        return res
    return res, esperar


def _en_hilos(llamadas):
    return _lanzar(llamadas)[1]()


def _vieja(h):
    """La marca de antes de la marca con sufijo (sin sufijo) de la cuenta ``h``."""
    return A._cookie_marca(MC.PREFIJO + h._ficha(), h._ficha())


def _entrada(x, y):
    """Las operaciones de ``_check_ctx`` de dos cuentas sobre un jar vacío, alternadas: leer al entrar, leer, poner la
    suya y releer. Hasta aquí es igual con el código de antes (``c658f2e``)."""
    return [(x, "leer"), (y, "leer"), (x, "leer"), (y, "leer"), (x, "alta"), (y, "alta"), (x, "leer"), (y, "leer")]


# ---- 1. la carrera simétrica ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("primero", ["menor", "mayor"])
def test_carrera_simetrica_pasa_exactamente_una_y_el_contexto_no_queda_de_nadie(tmp_path, primero):
    """Las dos leen «vacío», ponen la suya y ven las dos. Antes fallaban las dos y el contexto quedaba de nadie; ahora
    la de mayor ficha quita la suya y falla, y la de menor la ve irse y pasa (también si fue la segunda en todo)."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        jar = _Jar()
        x, y = ("m", "M") if primero == "menor" else ("M", "m")
        torno = _Torno(_entrada(x, y))
        cm, cM = _Conexion(jar, "m", torno), _Conexion(jar, "M", torno)
        res = _en_hilos([("m", lambda: menor._check_ctx(cm)), ("M", lambda: mayor._check_ctx(cM))])
        assert res == {"m": "ok", "M": "ajena"}, (res, torno.hecho)
        assert ("M", "quitar") in torno.hecho                           # la que perdió quitó la suya
        assert jar.fichas() == {menor._ficha()} and len(jar.nombres_marca()) == 1
        menor._check_ctx(cm)                                            # otra llamada de la ganadora pasa
        menor._check_ctx(_Conexion(jar))                                # también por otra conexión
        menor._marca_sigue(cm)
        for c in (cM, _Conexion(jar)):
            with pytest.raises(A.ForeignContextError, match="otra conexión CDP"):
                mayor._check_ctx(c)
        assert jar.fichas() == {menor._ficha()}


# ---- 2. la asimétrica: una pasó y la otra llega tarde ------------------------------------------------------------
@pytest.mark.parametrize("tarde", ["menor", "mayor"])
def test_carrera_asimetrica_falla_la_que_llega_tarde_y_la_que_paso_sigue(tmp_path, tarde):
    """La tarde leyó «vacío» antes de que la otra pusiera la suya, y pone la suya cuando la otra ya pasó. Ve las dos y
    falla: con mayor ficha enseguida; con menor, tras esperar en vano. En los dos casos quita la suya (antes se quedaba
    y la que había pasado ya no podía volver a entrar)."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        ht, hp = (menor, mayor) if tarde == "menor" else (mayor, menor)
        jar = _Jar()
        torno = _Torno([("T", "leer"), ("T", "leer"),
                        ("P", "leer"), ("P", "leer"), ("P", "alta"), ("P", "leer"),
                        ("T", "alta"), ("T", "leer")])
        ct, cp = _Conexion(jar, "T", torno), _Conexion(jar, "P", torno)
        t0 = time.monotonic()
        res = _en_hilos([("T", lambda: ht._check_ctx(ct)), ("P", lambda: hp._check_ctx(cp))])
        assert res == {"T": "ajena", "P": "ok"}, (res, torno.hecho)
        if tarde == "menor":
            assert time.monotonic() - t0 >= A._MARCA_ESPERA_S             # esperó a que se fuera la otra
        assert ("T", "quitar") in torno.hecho
        assert jar.fichas() == {hp._ficha()} and len(jar.nombres_marca()) == 1
        hp._check_ctx(cp)
        hp._check_ctx(_Conexion(jar))
        with pytest.raises(A.ForeignContextError):
            ht._check_ctx(ct)                                           # ya ve la otra: falla sin poner la suya
        assert jar.fichas() == {hp._ficha()}


# ---- 3. tres procesos: A-p1 pasó, A-p2 contra B ------------------------------------------------------------------
@pytest.mark.parametrize("misma_instancia", [False, True], ids=["dos_procesos", "dos_conexiones"])
@pytest.mark.parametrize("a_menor", [False, True], ids=["a_mayor", "a_menor"])
def test_tres_procesos_la_de_a_p1_sigue_y_b_nunca_pasa(tmp_path, a_menor, misma_instancia):
    """B lee «vacío»; A-p1 entra y pasa; A-p2 (otro proceso de la cuenta A, u otra conexión de la misma instancia al
    mismo jar) y B ponen la suya a la vez y ven las tres. B nunca pasa: ve la de A-p1, que no se va. A-p2 pasa en los
    dos casos: si A es la menor, por ficha; si es la mayor, porque la de A-p1 ya estaba antes que la suya y no cede por
    ficha, sino que espera a que B se rinda (antes A-p2 quitaba la suya y fallaba). Con un sufijo solo por
    instancia, en ``dos_conexiones`` A-p2 quitaría la cookie con la que pasó A-p1 y B entraría a su jar vivo."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        a1, hb = (menor, mayor) if a_menor else (mayor, menor)
        with (contextlib.nullcontext([a1]) if misma_instancia else _cuentas(tmp_path, a1.name)) as (a2,):
            assert a2._ficha() == a1._ficha() and (a2 is a1) == misma_instancia
            jar = _Jar()
            torno = _Torno([("B", "leer"), ("B", "leer"),
                            ("A1", "leer"), ("A1", "leer"), ("A1", "alta"), ("A1", "leer"),
                            ("A2", "leer"), ("A2", "leer"), ("A2", "alta"), ("B", "alta"),
                            ("A2", "leer"), ("B", "leer")])
            c1, c2, cb = (_Conexion(jar, n, torno) for n in ("A1", "A2", "B"))
            res = _en_hilos([("A1", lambda: a1._check_ctx(c1)), ("A2", lambda: a2._check_ctx(c2)),
                             ("B", lambda: hb._check_ctx(cb))])
            assert res == {"A1": "ok", "A2": "ok", "B": "ajena"}, (res, torno.hecho)
            de_a1 = MC.nombre(a1._ficha(), a1._estado_marca(c1).sufijo)
            de_a2 = MC.nombre(a2._ficha(), a2._estado_marca(c2).sufijo)
            assert de_a1 != de_a2
            assert jar.nombres_marca() == sorted([de_a1, de_a2])       # la de A-p1, intacta
            a1._check_ctx(c1)
            a2._check_ctx(c2)                                           # A-p2 entra como la cuenta que es
            with pytest.raises(A.ForeignContextError):
                hb._check_ctx(_Conexion(jar))
            assert jar.fichas() == {a1._ficha()}


# ---- 4. la marca de antes, sin sufijo ---------------------------------------------------------------------------------
def test_marca_de_antes_cuenta_como_de_su_cuenta_y_nadie_la_quita(tmp_path):
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as (ha, hb):
        jar = _Jar()
        jar.alta([_vieja(hb)])                                          # de otra cuenta: falla sin poner nada
        for _ in range(2):
            with pytest.raises(A.ForeignContextError):
                ha._check_ctx(_Conexion(jar))
        assert jar.nombres_marca() == [MC.PREFIJO + hb._ficha()]
        assert A._marcas_navegador(_Conexion(jar)) == {hb._ficha()}
        hb._check_ctx(_Conexion(jar))                                   # y su cuenta pasa (pone la suya al lado)
        assert jar.fichas() == {hb._ficha()} and len(jar.nombres_marca()) == 2

        jar = _Jar()
        jar.alta([_vieja(ha)])                                          # de la misma cuenta: cuenta como suya
        ha._check_ctx(_Conexion(jar))
        assert jar.fichas() == {ha._ficha()} and MC.PREFIJO + ha._ficha() in jar.nombres_marca()
        with pytest.raises(A.ForeignContextError):
            hb._check_ctx(_Conexion(jar))
        assert MC.PREFIJO + ha._ficha() in jar.nombres_marca()


@pytest.mark.parametrize("nueva_menor", [True, False])
def test_una_version_de_antes_que_entra_a_la_vez_no_deja_pasar_a_la_nueva_y_su_marca_queda(tmp_path, nueva_menor):
    """Una instancia de antes de la marca con sufijo (otra cuenta) pone la suya justo después del alta de la nueva: la nueva ve las dos
    y falla (con menor ficha, tras esperar en vano: la de antes nunca se quita) y quita solo la suya."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        nueva, vieja = (menor, mayor) if nueva_menor else (mayor, menor)

        class ConVieja(_Conexion):
            def add_cookies(self, cookies):
                super().add_cookies(cookies)
                if not any(MC.ficha_de(n) == vieja._ficha() for n in self.jar.nombres_marca()):
                    self.jar.alta([_vieja(vieja)])                     # la de antes, que leyó «vacío» a la vez

        jar = _Jar()
        with pytest.raises(A.ForeignContextError):
            nueva._check_ctx(ConVieja(jar))
        assert jar.nombres_marca() == [MC.PREFIJO + vieja._ficha()]


# ---- 5. un contexto que no deja quitar una cookie concreta -----------------------------------------------------------
@pytest.mark.parametrize("clase", [_Conexion, _QueVaciaTodo, _ConFiltro],
                         ids=["sin_clear_cookies", "clear_cookies_sin_filtro", "clear_cookies_con_filtro"])
def test_sin_como_quitar_una_cookie_concreta_cae_a_lo_de_antes(tmp_path, caplog, clase):
    """El alta vencida no la borra: la marca se queda y fallan las dos, como antes (falla cerrado), con un aviso.
    ``clear_cookies`` no se llama nunca, tenga filtro o no (en Playwright 1.50–1.60 el filtro vacía el jar entero
    un momento; ver ``test_r8_quitar_la_marca_nunca_usa_clear_cookies_que_vacia_el_jar_un_momento``)."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        jar = _Jar(honra_vencida=False)
        jar.alta([{"name": "sid", "value": "s", "domain": "127.0.0.1"}])
        torno = _Torno(_entrada("m", "M"))
        cm, cM = clase(jar, "m", torno), clase(jar, "M", torno)
        with caplog.at_level(logging.WARNING, logger="talos.account"):
            res = _en_hilos([("m", lambda: menor._check_ctx(cm)), ("M", lambda: mayor._check_ctx(cM))])
        assert res == {"m": "ajena", "M": "ajena"}, (res, torno.hecho)
        assert jar.fichas() == {menor._ficha(), mayor._ficha()}          # de nadie, como antes
        assert sum("no se pudo quitar su marca" in r.getMessage() for r in caplog.records) == 2
        assert "sid" in {r["name"] for r in jar.leer()}
        assert all(getattr(c, "vaciados", 0) == 0 for c in (cm, cM))
        assert not any(op == "limpiar" for _a, op in torno.hecho)
        for h in (menor, mayor):
            with pytest.raises(A.ForeignContextError):
                h._check_ctx(clase(jar))


class _SinDebil:
    """Un contexto con el atributo de la marca pero sin referencia débil: no se puede recordar si pasó."""
    __slots__ = ("jar", "actor", "torno", "talos_identity")
    __init__ = _Conexion.__init__
    _op = _Conexion._op
    cookies = _Conexion.cookies
    add_cookies = _Conexion.add_cookies
    clear_cookies = _ConFiltro.clear_cookies


def test_un_contexto_sin_referencia_debil_no_quita_nunca_su_marca(tmp_path):
    """Sin poder recordar «pasé con ella aquí», la marca no se quita nunca (falla cerrado, como antes): en la carrera
    simétrica fallan las dos y quedan las dos marcas."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        jar = _Jar()
        torno = _Torno(_entrada("m", "M"))
        cm, cM = _SinDebil(jar, "m", torno), _SinDebil(jar, "M", torno)
        res = _en_hilos([("m", lambda: menor._check_ctx(cm)), ("M", lambda: mayor._check_ctx(cM))])
        assert res == {"m": "ajena", "M": "ajena"}, (res, torno.hecho)
        assert not any(op in ("quitar", "limpiar") for _a, op in torno.hecho)
        assert jar.fichas() == {menor._ficha(), mayor._ficha()}
        assert menor._estado_marca(cm) is menor._marca_nav_fija and not menor._marca_nav_fija.recuerda
        jar = _Jar()
        c = _SinDebil(jar)
        menor._check_ctx(c)                                             # sola, pasa como siempre
        menor._check_ctx(c)
        with pytest.raises(A.ForeignContextError):
            mayor._check_ctx(_SinDebil(jar))


class _PlaywrightViejo(_Conexion):
    """``clear_cookies(name=, domain=, path=)`` como Playwright 1.50–1.60 (sus fuentes, ``browserContext.js``): lee el
    jar, lo vacía ENTERO y vuelve a poner lo que no casa con el filtro. ``en_el_hueco`` corre una vez, con el jar
    vacío: otra conexión que entra justo entonces (medido con Chromium: entra)."""

    def __init__(self, *a, en_el_hueco=None, **kw):
        super().__init__(*a, **kw)
        self.en_el_hueco, self.llamadas = en_el_hueco, 0

    def clear_cookies(self, name=None, domain=None, path=None):
        def fn():
            self.llamadas += 1
            antes = self.jar.leer()
            self.jar.quitar()
            hueco, self.en_el_hueco = self.en_el_hueco, None
            if hueco is not None:
                hueco()
            self.jar.alta([c for c in antes if not ((name is None or c["name"] == name)
                                                    and (domain is None or c["domain"] == domain)
                                                    and (path is None or c["path"] == path))])
        return self._op("limpiar", fn)


def test_r8_quitar_la_marca_nunca_usa_clear_cookies_que_vacia_el_jar_un_momento(tmp_path):
    """r8. A-p1 pasó; A-p2 (otro proceso de A) pierde contra B (menor ficha) y quita la suya en un contexto donde el
    alta vencida no la borra. Antes caía a ``clear_cookies(name=...)``, que en Playwright 1.50–1.60 vacía el jar
    entero un momento: C entraba en ese hueco, el jar volvía a tener la marca de A-p1 y pasaban las dos (A-p1 por el
    paso 1, C por el suyo). Ahora no se llama nunca: la de A-p2 se queda (falla cerrado) y C no entra."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b", "cuenta-c") as hs:
        hb, a1, hc = _por_ficha(*hs)                                    # B, la menor ficha; A, mayor que B
        with _cuentas(tmp_path, a1.name) as (a2,):
            jar = _Jar(honra_vencida=False)
            cc = _Conexion(jar)                                         # la conexión de C (sin guion)
            entro_c = []

            def c_en_el_hueco():
                try:
                    hc._check_ctx(cc)
                    entro_c.append("ok")
                except A.ForeignContextError:
                    entro_c.append("ajena")
            torno = _Torno([("B", "leer"), ("B", "leer"),
                            ("A1", "leer"), ("A1", "leer"), ("A1", "alta"), ("A1", "leer"),
                            ("A2", "leer"), ("A2", "leer"), ("A2", "alta"), ("B", "alta"),
                            ("A2", "leer"), ("B", "leer")])
            c1 = _PlaywrightViejo(jar, "A1", torno)
            c2 = _PlaywrightViejo(jar, "A2", torno, en_el_hueco=c_en_el_hueco)
            cb = _PlaywrightViejo(jar, "B", torno)
            res = _en_hilos([("A1", lambda: a1._check_ctx(c1)), ("A2", lambda: a2._check_ctx(c2)),
                             ("B", lambda: hb._check_ctx(cb))])
            assert res == {"A1": "ok", "A2": "ajena", "B": "ajena"}, (res, torno.hecho)
            assert entro_c == [], "C entró con el jar vaciado un momento, con A-p1 dentro"
            a1._check_ctx(c1)                                           # la dueña sigue
            with pytest.raises(A.ForeignContextError):
                hc._check_ctx(cc)                                       # y C no entra
            assert hc._ficha() not in jar.fichas()
            assert [c.llamadas for c in (c1, c2, cb)] == [0, 0, 0], torno.hecho


@pytest.mark.parametrize("exc", [KeyboardInterrupt, RuntimeError], ids=["ctrl_c", "navegador_no_responde"])
def test_r8_la_que_sale_a_mitad_sin_haber_pasado_quita_la_suya(tmp_path, exc):
    """r8. En la carrera simétrica la de menor ficha espera, y mientras espera le llega Ctrl+C (o SIGTERM con
    ``graceful_signals``) o una lectura falla. No pasó: quita la suya al salir. Antes se quedaba y, como la otra quitó
    la suya, el contexto quedaba con la marca de una cuenta que ya no está (otra cuenta no entraba hasta cerrar el
    navegador)."""

    class Interrumpe(_Conexion):
        lecturas = 0

        def cookies(self, urls=None):
            self.lecturas += 1
            if self.lecturas == 4:                                      # la primera relectura mientras espera
                raise exc("sintético")
            return super().cookies(urls)

    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        jar = _Jar()
        torno = _Torno(_entrada("m", "M"))
        cm, cM = Interrumpe(jar, "m", torno), _Conexion(jar, "M", torno)
        res = _en_hilos([("m", lambda: menor._check_ctx(cm)), ("M", lambda: mayor._check_ctx(cM))])
        assert res == {"m": repr(exc("sintético")), "M": "ajena"}, (res, torno.hecho)
        assert ("m", "quitar") in torno.hecho
        assert jar.fichas() == set()
        mayor._check_ctx(_Conexion(jar))                                # el contexto no quedó de nadie


def test_quitar_marca_no_toca_ninguna_otra_cookie(tmp_path):
    with _cuentas(tmp_path, "cuenta-a", "cuenta-a") as (a1, a2):
        jar = _Jar()
        jar.alta([{"name": "sid", "value": "s", "domain": "127.0.0.1"}, _vieja(a1)])
        c1, c2 = _Conexion(jar), _Conexion(jar)
        a1._check_ctx(c1)
        a2._check_ctx(c2)
        antes = jar.leer()
        de_a2 = MC.nombre(a2._ficha(), a2._estado_marca(c2).sufijo)
        assert A._quitar_marca(c2, de_a2) is True
        assert [r for r in antes if r["name"] != de_a2] == jar.leer()


# ---- 6. _marca_sigue con el jar vaciado ---------------------------------------------------------------------------
def test_marca_sigue_con_el_jar_vaciado_vuelve_a_poner_la_suya(tmp_path):
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as (ha, hb):
        jar = _Jar()
        c = _Conexion(jar)
        ha._check_ctx(c)
        antes = jar.nombres_marca()
        jar.quitar()                                                    # clear_cookies(), «borrar datos»...
        ha._marca_sigue(c)
        assert jar.nombres_marca() == antes                             # la misma, con su sufijo
        with pytest.raises(A.ForeignContextError):
            hb._check_ctx(_Conexion(jar))
        ha._marca_sigue(c)
        assert jar.nombres_marca() == antes


def test_marca_sigue_con_el_jar_vaciado_y_otra_cuenta_dentro_falla_sin_poner_la_suya(tmp_path):
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as (ha, hb):
        jar = _Jar()
        ca, cb = _Conexion(jar), _Conexion(jar)
        ha._check_ctx(ca)
        jar.quitar()
        hb._check_ctx(cb)                                               # entró por otra conexión tras el vaciado
        for _ in range(2):
            with pytest.raises(A.ForeignContextError):
                ha._marca_sigue(ca)
        assert jar.fichas() == {hb._ficha()} and len(jar.nombres_marca()) == 1
        hb._check_ctx(cb)                                               # no queda de nadie: es de la que entró
        hb._marca_sigue(cb)


class _Ganchos(_Conexion):
    """Corre cada gancho ``(op, fn)`` justo antes de la primera operación ``op`` que llegue tras el anterior: ``"jar"``
    es la lectura entera (la de la sesión, ``cookies()`` sin URL) y ``"marca"`` la de la marca (con URL)."""

    def __init__(self, jar, ganchos=()):
        super().__init__(jar)
        self.ganchos = list(ganchos)

    def cookies(self, urls=None):
        if self.ganchos and self.ganchos[0][0] == ("jar" if urls is None else "marca"):
            self.ganchos.pop(0)[1]()
        return super().cookies(urls)


@pytest.mark.parametrize("donde", ["_store_login", "adopt_session", "Lease.sync"])
def test_r8_el_jar_que_cambia_de_cuenta_mientras_se_lee_no_se_guarda_como_de_esta(tmp_path, donde):
    """r8. A pasó; justo antes de que lea el jar para guardarlo, el jar se vacía y B entra por otra conexión y pone su
    sesión. Antes: el inicio de sesión y ``adopt_session`` comprobaban la marca y LUEGO leían, y guardaban la sesión de
    B como de A (con época nueva). ``Lease.sync`` leía y luego comprobaba: con un segundo vaciado entre medias (que se
    lleva la marca de B) volvía a poner la de A, pasaba y subía la sesión de B al almacén de A. Ahora la marca se mira
    en la misma lectura que la sesión."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as (ha, hb):
        jar = _Jar()
        ca, cb = _Ganchos(jar), _Conexion(jar)
        ha._check_ctx(ca)
        ca.add_cookies([{"name": "sid", "value": "de-a", "domain": "127.0.0.1"}])

        def entra_b():
            jar.quitar()                                                # clear_cookies(), «borrar datos»...
            hb._check_ctx(cb)
            cb.add_cookies([{"name": "sid", "value": "de-b", "domain": "127.0.0.1"}])
        ls = A.Lease(ha, ca, None, ha._store.read())
        if donde == "Lease.sync":
            ca.ganchos = [("jar", entra_b), ("marca", jar.quitar)]      # vaciado tras vaciado: lo leído no sube
            ha._sync(ls)
        else:
            ca.ganchos = [("jar", entra_b)]
            with pytest.raises(A.ForeignContextError):
                ha._store_login(ca) if donde == "_store_login" else ha.adopt_session(ca)
            assert "de-b" in {r["value"] for r in jar.leer()}           # la sesión de B sigue en el jar, no en A
        assert not ca.ganchos
        assert "de-b" not in {r.get("value") for r in ha._store.read().records}


@pytest.mark.parametrize("sigue_menor", [True, False])
def test_marca_sigue_tras_el_vaciado_en_carrera_con_otra_cuenta_nunca_pasan_las_dos(tmp_path, sigue_menor):
    """El jar se vacía con la cuenta S dentro, y S vuelve a poner la suya (``_marca_sigue``) mientras E entra. Con S de
    menor ficha, pasa S. Con S de mayor, S no quita la suya (ya pasó con ella: otro hilo suyo puede estar usando el
    contexto), así que fallan las dos y el contexto sigue siendo de S (su siguiente llamada pasa); E no entra."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        hs_, he = (menor, mayor) if sigue_menor else (mayor, menor)
        jar = _Jar()
        cs = _Conexion(jar)
        hs_._check_ctx(cs)                                              # pasó antes del vaciado
        jar.quitar()
        torno = _Torno([("S", "leer"), ("E", "leer"), ("E", "leer"), ("S", "alta"), ("E", "alta"),
                        ("S", "leer"), ("E", "leer")])
        cs.actor, cs.torno = "S", torno
        ce = _Conexion(jar, "E", torno)
        res = _en_hilos([("S", lambda: hs_._marca_sigue(cs)), ("E", lambda: he._check_ctx(ce))])
        assert res == {"S": "ok" if sigue_menor else "ajena", "E": "ajena"}, (res, torno.hecho)
        assert ("S", "quitar") not in torno.hecho and ("E", "quitar") in torno.hecho
        assert jar.fichas() == {hs_._ficha()} and len(jar.nombres_marca()) == 1
        hs_._marca_sigue(cs)
        hs_._check_ctx(cs)
        with pytest.raises(A.ForeignContextError):
            he._check_ctx(_Conexion(jar))


def test_tras_el_vaciado_si_las_dos_ya_habian_pasado_fallan_las_dos_y_quedan_sus_marcas(tmp_path):
    """El límite de ``uso``: la menor pasó por su conexión; el jar se vació y la mayor entró por la suya; se vació
    otra vez y las dos vuelven a ponerla a la vez. Las dos ya pasaron con esa conexión (otro hilo suyo puede estar
    usando el contexto), así que ninguna quita la suya: fallan las dos y el contexto queda de nadie, como antes de la marca con sufijo,
    hasta otro vaciado. Nunca pasan las dos."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        jar = _Jar()
        cm, cM = _Conexion(jar), _Conexion(jar)
        menor._check_ctx(cm)
        jar.quitar()
        mayor._check_ctx(cM)
        jar.quitar()
        torno = _Torno(_entrada("m", "M"))
        cm.actor, cm.torno, cM.actor, cM.torno = "m", torno, "M", torno
        res = _en_hilos([("m", lambda: menor._check_ctx(cm)), ("M", lambda: mayor._check_ctx(cM))])
        assert res == {"m": "ajena", "M": "ajena"}, (res, torno.hecho)
        assert ("m", "quitar") not in torno.hecho and ("M", "quitar") not in torno.hecho
        assert jar.fichas() == {menor._ficha(), mayor._ficha()} and len(jar.nombres_marca()) == 2
        for h in (menor, mayor):
            with pytest.raises(A.ForeignContextError):
                h._check_ctx(_Conexion(jar))
        jar.quitar()
        menor._check_ctx(cm)                                            # tras otro vaciado entra la primera que llega
        with pytest.raises(A.ForeignContextError):
            mayor._check_ctx(cM)


# ---- 7. la dueña no falla mientras la que perdió espera ---------------------------------------------------------------
def test_la_duena_pasa_mientras_la_que_llego_tarde_espera(tmp_path, monkeypatch):
    """Paso 1: con la suya puesta desde que pasó, ninguna marca ajena que vea pudo pasar, así que la dueña pasa (y
    ``_marca_sigue`` también) mientras la de menor ficha, que llegó tarde, espera; luego esa falla y quita la suya."""
    monkeypatch.setattr(A, "_MARCA_ESPERA_S", 3.0)
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        jar = _Jar()
        torno = _Torno([("T", "leer"), ("T", "leer"),
                        ("D", "leer"), ("D", "leer"), ("D", "alta"), ("D", "leer"),
                        ("T", "alta"), ("T", "leer")])
        ct, cd = _Conexion(jar, "T", torno), _Conexion(jar, "D", torno)
        res, esperar = _lanzar([("T", lambda: menor._check_ctx(ct)), ("D", lambda: mayor._check_ctx(cd))])
        fin = time.monotonic() + 10
        while ((torno.guion or "D" not in res or jar.fichas() != {menor._ficha(), mayor._ficha()})
               and time.monotonic() < fin):
            time.sleep(0.01)
        assert not torno.guion and res.get("D") == "ok" and "T" not in res   # la tarde está esperando
        t0 = time.monotonic()
        mayor._check_ctx(cd)
        mayor._marca_sigue(cd)
        assert time.monotonic() - t0 < 1.0 and jar.fichas() == {menor._ficha(), mayor._ficha()}
        assert esperar() == {"T": "ajena", "D": "ok"}
        assert jar.fichas() == {mayor._ficha()}


@pytest.mark.parametrize("misma_instancia", [False, True], ids=["otro_proceso", "otro_objeto"])
def test_r8_una_entrada_nueva_de_la_duena_espera_a_la_tarde_y_pasa(tmp_path, monkeypatch, misma_instancia):
    """r8, F2. Como arriba, la dueña (mayor ficha) pasó y la tarde (menor) espera en vano. Una entrada NUEVA de la cuenta
    dueña (otro proceso, otra conexión u otro objeto de contexto de la misma instancia) ve la marca de la tarde y la de
    su cuenta. Antes fallaba enseguida sin poner la suya, aunque el contexto era de su cuenta. Ahora pone la suya y, como
    la de su cuenta ya estaba, no cede por ficha: espera a que la tarde se rinda y pasa. La tarde no pasa nunca."""
    monkeypatch.setattr(A, "_MARCA_ESPERA_S", 1.5)
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        with (contextlib.nullcontext([mayor]) if misma_instancia else _cuentas(tmp_path, mayor.name)) as (nueva,):
            jar = _Jar()
            torno = _Torno([("T", "leer"), ("T", "leer"),
                            ("D", "leer"), ("D", "leer"), ("D", "alta"), ("D", "leer"),
                            ("T", "alta"), ("T", "leer")])
            ct, cd = _Conexion(jar, "T", torno), _Conexion(jar, "D", torno)
            res, esperar = _lanzar([("T", lambda: menor._check_ctx(ct)), ("D", lambda: mayor._check_ctx(cd))])
            fin = time.monotonic() + 10
            while (torno.guion or "D" not in res) and time.monotonic() < fin:
                time.sleep(0.01)
            assert not torno.guion and res.get("D") == "ok" and "T" not in res   # la tarde está esperando
            cn = _Conexion(jar)
            t0 = time.monotonic()
            nueva._check_ctx(cn)                                        # espera a que la tarde se rinda y pasa
            assert time.monotonic() - t0 < 2 * A._MARCA_ESPERA_S
            assert esperar() == {"T": "ajena", "D": "ok"}
            de_n = MC.nombre(nueva._ficha(), nueva._estado_marca(cn).sufijo)
            assert jar.fichas() == {mayor._ficha()} and de_n in jar.nombres_marca()
            assert len(jar.nombres_marca()) == 2
            nueva._check_ctx(cn)
            with pytest.raises(A.ForeignContextError):
                menor._check_ctx(_Conexion(jar))


@pytest.mark.parametrize("a_menor", [False, True], ids=["a_mayor", "a_menor"])
def test_r8_la_marca_de_su_cuenta_en_carrera_no_deja_pasar_a_dos(tmp_path, a_menor):
    """r8, F2: la otra cara. A-p1 aún no pasó (está en la carrera con B) cuando A-p2 la ve y entra. Si A es la mayor,
    A-p1 cede por ficha; A-p2, al ver que la de A-p1 se fue, también, y pasa B. Si A es la menor, B cede y pasan las
    dos de A. Nunca pasan A y B."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        a1, hb = (menor, mayor) if a_menor else (mayor, menor)
        with _cuentas(tmp_path, a1.name) as (a2,):
            jar = _Jar()
            torno = _Torno([("B", "leer"), ("B", "leer"),
                            ("A1", "leer"), ("A1", "leer"), ("A1", "alta"),
                            ("A2", "leer"), ("A2", "leer"), ("A2", "alta"), ("B", "alta"),
                            ("A1", "leer"), ("A2", "leer"), ("B", "leer")])
            c1, c2, cb = (_Conexion(jar, n, torno) for n in ("A1", "A2", "B"))
            res = _en_hilos([("A1", lambda: a1._check_ctx(c1)), ("A2", lambda: a2._check_ctx(c2)),
                             ("B", lambda: hb._check_ctx(cb))])
            esperado = {"A1": "ok", "A2": "ok", "B": "ajena"} if a_menor else {"A1": "ajena", "A2": "ajena", "B": "ok"}
            assert res == esperado, (res, torno.hecho)
            dentro = a1 if a_menor else hb
            assert jar.fichas() == {dentro._ficha()}


def test_r8_la_espera_de_la_carrera_no_pasa_del_plazo(tmp_path, monkeypatch):
    """r8, F5. La de menor ficha espera a que la otra se vaya, pero no más allá del ``deadline`` del préstamo o del inicio
    de sesión (antes, hasta ``_MARCA_ESPERA_S`` más). Al vencer, quita la suya y falla. La otra es una marca de mayor
    ficha que aparece justo tras el alta de la menor y no se va (murió a mitad)."""
    monkeypatch.setattr(A, "_MARCA_ESPERA_S", 5.0)
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as hs:
        menor, mayor = _por_ficha(*hs)
        jar = _Jar()
        de_mayor = A._cookie_marca(MC.nombre(mayor._ficha(), "9" * 16), mayor._ficha())

        class TrasElAlta(_Conexion):
            def add_cookies(self, cookies):
                super().add_cookies(cookies)
                if mayor._ficha() not in self.jar.fichas():
                    self.jar.alta([de_mayor])
        t0 = time.monotonic()
        with pytest.raises(A.ForeignContextError, match="otra conexión CDP"):
            menor._check_ctx(TrasElAlta(jar), deadline=time.monotonic() + 0.3)
        assert 0.25 <= time.monotonic() - t0 < 1.5                      # esperó, pero solo hasta el plazo
        assert jar.nombres_marca() == [de_mayor["name"]]                # quitó la suya


def test_r8_el_estado_de_la_marca_no_retiene_los_contextos(tmp_path):
    """``_marcas_nav`` guarda una entrada por objeto de contexto sin retenerlo: 300 contextos que pasaron y se
    sueltan no dejan ninguna (la referencia débil la quita), y la instancia no los mantiene vivos."""
    import gc
    import weakref
    with _cuentas(tmp_path, "cuenta-a") as (ha,):
        refs = []
        for _ in range(300):
            c = _Conexion(_Jar())
            ha._check_ctx(c)
            refs.append(weakref.ref(c))
        del c
        gc.collect()
        assert all(r() is None for r in refs)
        assert ha._marcas_nav == {}


# ---- 8. muchas carreras con hilos de verdad --------------------------------------------------------------------------
def test_muchas_carreras_nunca_pasan_dos_cuentas_y_no_queda_marca_de_quien_no_paso(tmp_path):
    """3 cuentas × 2 conexiones × 2 hilos, 150 vueltas sobre un jar nuevo cada vez: nunca pasan dos cuentas; al
    terminar solo quedan marcas de la que pasó (o ninguna), y una llamada nueva de esa cuenta (o de cualquiera, si no
    pasó ninguna) pasa: el contexto nunca queda de nadie."""
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b", "cuenta-c") as hs:
        una = 0
        for _ in range(150):
            jar = _Jar()
            conexiones = [(h, _Conexion(jar)) for h in hs for _c in range(2)]
            barrera = threading.Barrier(len(conexiones) * 2)

            def entrar(h, c):
                barrera.wait()
                h._check_ctx(c)
            res = _en_hilos([((h.name, id(c), i), lambda h=h, c=c: entrar(h, c))
                             for h, c in conexiones for i in range(2)])
            assert set(res.values()) <= {"ok", "ajena"}, res
            pasan = {k[0] for k, r in res.items() if r == "ok"}
            assert len(pasan) <= 1, res
            if pasan:
                una += 1
                gana = next(h for h in hs if h.name in pasan)
                assert jar.fichas() == {gana._ficha()}
                gana._check_ctx(_Conexion(jar))
            else:
                assert jar.fichas() == set()
                hs[0]._check_ctx(_Conexion(jar))
        print(f"\ndobles: {una} de 150 vueltas con exactamente una cuenta dentro")
        assert una >= 140, una                                          # medido: 150 de 150 en la máquina de pruebas


# ---- 9. Chromium real: cuatro conexiones CDP, dos cuentas a la vez ----------------------------------------------------
def _chromium_ok() -> bool:
    try:
        from test_browser_cdp import _EXE
        return _EXE is not None
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_r8_chromium_quitar_marca_desde_otra_conexion_solo_quita_la_suya(tmp_path):
    """r8. Con Chromium real y dos conexiones CDP al mismo jar: la marca la pone una y la quita la otra
    (``_quitar_marca``, la cookie vencida). Quedan intactas la cookie del sitio, una del sitio con el MISMO nombre (puesta
    por un servidor local con ``Set-Cookie``), otra con el mismo nombre en ``talos-cuenta.invalid`` pero otra ruta, la
    marca de la misma cuenta con otro sufijo y la de otra cuenta. Una cookie vencida de otra clave no crea nada."""
    import http.server

    from playwright.sync_api import sync_playwright
    from test_browser_cdp import chrome_ajeno
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as (ha, hb):
        mia = MC.nombre(ha._ficha(), "1" * 16)
        resto = [A._cookie_marca(MC.nombre(ha._ficha(), "2" * 16), "x"), A._cookie_marca(MC.nombre(hb._ficha(),
                 "3" * 16), "x"), A._cookie_marca(mia, "x", path="/otra")]

        class Sitio(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Set-Cookie", f"{mia}=del-sitio; Path=/")
                self.send_header("Set-Cookie", "sid=s; Path=/")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sitio)
        hilo = threading.Thread(target=srv.serve_forever, daemon=True)
        hilo.start()
        try:
            with chrome_ajeno() as (cdp, _proc), sync_playwright() as p:
                c1 = p.chromium.connect_over_cdp(cdp).contexts[0]
                c2 = p.chromium.connect_over_cdp(cdp).contexts[0]
                pg = c1.new_page()
                pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/", wait_until="load")
                pg.close()
                c1.add_cookies([A._cookie_marca(mia, "x")] + resto)
                antes = sorted((c["name"], c["domain"], c["path"], c["value"]) for c in c1.cookies())
                assert A._quitar_marca(c2, mia) is True
                despues = sorted((c["name"], c["domain"], c["path"], c["value"]) for c in c1.cookies())
                quitadas = set(antes) - set(despues)
                assert len(quitadas) == 1 and set(despues) <= set(antes), (antes, despues)
                (n, d, ruta, _v), = quitadas
                assert (n, d.lstrip("."), ruta) == (mia, MC.HOST, "/")
                assert {(x[0], x[3]) for x in despues if x[1] == "127.0.0.1"} == {(mia, "del-sitio"), ("sid", "s")}
                assert A._quitar_marca(c2, mia) is True                 # ya no está: no crea nada
                assert sorted((c["name"], c["domain"], c["path"], c["value"]) for c in c1.cookies()) == despues
        finally:
            srv.shutdown()
            srv.server_close()


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_chromium_dos_cuentas_por_cuatro_conexiones_cdp_pasa_siempre_exactamente_una(tmp_path):
    """Un Chromium con CDP en 127.0.0.1 y cuatro hilos, dos por cuenta. Hasta 80 rondas (o 150 s, con al menos 20: en
    Linux con la máquina cargada, 80 no cabían en 300 s; ninguna ronda se trababa). En cada una cada hilo abre su
    ``TalosBrowser`` por ``cdp_url`` (``cdp_default_context``: el mismo jar), entran los cuatro a la vez
    (``_check_ctx``), se mira qué quedó y se vacían las marcas. Siempre pasa exactamente una cuenta y solo quedan marcas
    suyas. Cada ronda va por conexiones nuevas, como entradas nuevas: con la misma conexión de una ronda a otra, la que
    pasó en una anterior y pierde tras el vaciado deja la suya (``uso``; ver
    ``test_tras_el_vaciado_si_las_dos_ya_habian_pasado_fallan_las_dos_y_quedan_sus_marcas``)."""
    from test_browser_cdp import chrome_ajeno
    from talos.browser import TalosBrowser
    from talos.config import Config
    rondas, minimo, fin = 80, 20, time.monotonic() + 150
    with _cuentas(tmp_path, "cuenta-a", "cuenta-b") as (ha, hb), chrome_ajeno() as (cdp, _proc):
        cfg = Config(cdp_url=cdp, cdp_default_context=True, storage_dir=str(tmp_path / "perfiles"))
        quienes = [("A1", ha), ("A2", ha), ("B1", hb), ("B2", hb)]
        barrera = threading.Barrier(len(quienes))
        res = {r: {} for r in range(rondas)}
        quedan, errores, seguir = {}, [], {}

        def hilo(clave, h):
            try:
                for r in range(rondas):
                    with TalosBrowser(cfg) as b, b.context("x") as ctx:
                        barrera.wait(60)
                        t = time.perf_counter()
                        try:
                            h._check_ctx(ctx)
                            out = "ok"
                        except A.ForeignContextError:
                            out = "ajena"
                        res[r][clave] = (out, time.perf_counter() - t)
                        barrera.wait(60)
                        if clave == "A1":
                            quedan[r] = {MC.ficha_de(c["name"]) for c in ctx.cookies([MC.URL]) if MC.es_marca(c)}
                            ctx.clear_cookies(domain=MC.HOST)
                            seguir[r] = time.monotonic() < fin
                        barrera.wait(60)
                    if not seguir[r]:                          # lo decide A1 antes de la barrera: todos paran a la vez
                        break
            except BaseException as exc:  # noqa: BLE001
                errores.append(f"{clave}: {exc!r}")
                barrera.abort()
        hilos = [threading.Thread(target=hilo, args=q, daemon=True) for q in quienes]
        for t in hilos:
            t.start()
        for t in hilos:
            t.join(300)
        assert not errores and not any(t.is_alive() for t in hilos), errores
    rondas = len(seguir)
    assert rondas >= minimo, rondas
    fichas = {"A": ha._ficha(), "B": hb._ficha()}
    gana = []
    for r in range(rondas):
        pasan = {k[0] for k, (out, _s) in res[r].items() if out == "ok"}
        assert len(pasan) == 1, (r, res[r])
        gana.append(pasan.pop())
        assert quedan[r] == {fichas[gana[-1]]}, (r, res[r], quedan[r])
    ok = [s for r in range(rondas) for out, s in res[r].values() if out == "ok"]
    ajena = [s for r in range(rondas) for out, s in res[r].values() if out == "ajena"]
    print(f"\nChromium: {rondas} rondas, ganó A {gana.count('A')} y B {gana.count('B')} (menor ficha: "
          f"{min(fichas, key=fichas.get)}); ok máx {max(ok) * 1000:.0f} ms, ajena máx {max(ajena) * 1000:.0f} ms")
