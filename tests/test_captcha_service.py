"""La clave de API del servicio de captcha no sale en el registro INFO de httpx (que escribe la URL entera)."""
import logging

import pytest

httpx = pytest.importorskip("httpx")

from talos.captcha import service as svc  # noqa: E402
from talos.captcha.service import ServiceConfig, ServiceSolver  # noqa: E402

CLAVE = "CLAVE-SINTETICA-77c1"


def test_2captcha_poll_no_deja_la_clave_en_el_registro(monkeypatch, caplog):
    monkeypatch.setattr(svc.time, "sleep", lambda s: None)
    vistas = []

    def atender(req: httpx.Request) -> httpx.Response:
        vistas.append(req)
        if req.url.path == "/in.php":
            return httpx.Response(200, json={"status": 1, "request": "42"})
        return httpx.Response(200, json={"status": 1, "request": "ABCD"})

    s = ServiceSolver(ServiceConfig(api_key=CLAVE, base_url="http://127.0.0.1:9", poll_interval_s=0.0))
    s._client = httpx.Client(transport=httpx.MockTransport(atender))
    with caplog.at_level(logging.INFO):
        assert s.solve(b"img", "texto") == "ABCD"
    s.close()
    assert [r.url.path for r in vistas] == ["/in.php", "/res.php"]
    # res.php sigue siendo GET con la clave en el query, como lo documenta 2Captcha…
    assert vistas[1].method == "GET" and vistas[1].url.params.get("key") == CLAVE
    # …pero el registro INFO de httpx (que escribe la URL entera) ya no la lleva
    assert "res.php" in caplog.text and CLAVE not in caplog.text
