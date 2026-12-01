"""Un peso del detector ya presente en disco solo se carga si su sha256 es el fijado en el código."""
import types

import pytest

from talos.captcha import objectdet as od


class _Ort:
    """ORT falso: anota qué rutas se intentaron abrir."""
    abiertas: list = []

    class SessionOptions:
        log_severity_level = 3

    class InferenceSession:
        def __init__(self, ruta, sess_options=None, providers=None):
            _Ort.abiertas.append(str(ruta))

        def get_inputs(self):
            return [types.SimpleNamespace(shape=[1, 3, 640, 640], name="images")]


@pytest.fixture
def entorno(tmp_path, monkeypatch):
    _Ort.abiertas = []
    monkeypatch.setattr(od, "ort", _Ort)
    monkeypatch.setattr(od, "cv2", object())
    monkeypatch.setattr(od, "np", object())
    monkeypatch.setenv("TALOS_WEIGHTS_DIR", str(tmp_path))
    monkeypatch.delenv("TALOS_DETECTOR_WEIGHTS", raising=False)
    monkeypatch.delenv("TALOS_DETECTOR_MODEL", raising=False)
    return tmp_path


def test_peso_presente_con_otro_sha_no_se_carga(entorno):
    (entorno / "yolox_s.onnx").write_bytes(b"no es el peso fijado")
    assert od._construir_default(allow_download=False) is None
    assert _Ort.abiertas == []


def test_peso_presente_con_el_sha_fijado_si_se_carga(entorno, monkeypatch):
    contenido = b"peso sintetico"
    import hashlib
    monkeypatch.setitem(od._PESOS, "yolox_s", od._Peso("yolox_s.onnx", len(contenido),
                                                        hashlib.sha256(contenido).hexdigest(), 640))
    (entorno / "yolox_s.onnx").write_bytes(contenido)
    det = od._construir_default(allow_download=False)
    assert det is not None and _Ort.abiertas == [str(entorno / "yolox_s.onnx")]
