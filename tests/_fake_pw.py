"""Playwright falso para probar ``TalosBrowser.context()`` sin Chromium: registra lo que Talos le pide."""
from __future__ import annotations


def _key(c):
    return (c.get("name"), c.get("domain"), c.get("path") or "/", c.get("partitionKey"))


class FakeContext:
    def __init__(self, *, jar=None, dead=False, close_raises=False, reject=(), init_raises=False):
        self.jar = {_key(c): dict(c) for c in (jar or [])}
        self.calls: list[tuple] = []
        self.routes: list[tuple] = []
        self.pages: list = []
        self.dead = dead
        self.close_raises = close_raises
        self.reject = set(reject)            # nombres que el "navegador" rechaza (simula Invalid cookie fields)
        self.init_raises = init_raises
        self.closed = False

    def add_init_script(self, script):
        self.calls.append(("add_init_script",))
        if self.init_raises:
            raise RuntimeError("init script falló")

    def set_default_navigation_timeout(self, ms):
        self.calls.append(("set_default_navigation_timeout", ms))

    def set_default_timeout(self, ms):
        self.calls.append(("set_default_timeout", ms))

    def route(self, pattern, handler):
        self.calls.append(("route", pattern))
        self.routes.append((pattern, handler))

    def cookies(self):
        self.calls.append(("cookies",))
        if self.dead:
            raise RuntimeError("Target page, context or browser has been closed")
        return [dict(c) for c in self.jar.values()]

    def add_cookies(self, cookies):
        self.calls.append(("add_cookies", len(cookies)))
        if self.dead:
            raise RuntimeError("Target page, context or browser has been closed")
        if any(c.get("name") in self.reject for c in cookies):
            raise RuntimeError("Protocol error (Storage.setCookies): Invalid cookie fields")   # todo-o-nada
        for c in cookies:
            self.jar[_key(c)] = dict(c, expires=c.get("expires", -1))

    def close(self):
        self.calls.append(("close",))
        self.closed = True
        if self.close_raises:
            raise RuntimeError("Target closed")


class FakeChromium:
    def __init__(self, factory):
        self.factory = factory
        self.launches: list[tuple] = []

    def launch_persistent_context(self, user_data_dir, **kw):
        self.launches.append((user_data_dir, kw))
        ctx = self.factory()
        if isinstance(ctx, BaseException):
            raise ctx
        return ctx


class FakePW:
    def __init__(self, factory=FakeContext):
        self.chromium = FakeChromium(factory)

    def stop(self):
        pass


def browser_with(cfg, factory=FakeContext):
    """``TalosBrowser`` con el Playwright falso ya "iniciado"."""
    from talos.browser import TalosBrowser
    br = TalosBrowser(cfg)
    br._pw = FakePW(factory)
    return br
