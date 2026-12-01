"""TSA (RFC 3161) LOCAL para las pruebas: una PKI propia (raíz -> intermedia -> certificado de sellado) y un servidor
HTTP en 127.0.0.1 con puerto libre que responde cada consulta con ``openssl ts -reply``.

Nada sale de la máquina: la raíz es de prueba y solo vale para estas pruebas. ``openssl`` se busca en el PATH y en
las rutas de Git para Windows; sin él, quien usa esto se omite (``pytest.skip``)."""
from __future__ import annotations

import datetime as _dt
import http.server
import os
import shutil
import socket
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Optional

_RUTAS_OPENSSL = (r"C:\Program Files\Git\mingw64\bin\openssl.exe", r"C:\Program Files\Git\usr\bin\openssl.exe")


def openssl_path() -> Optional[str]:
    p = shutil.which("openssl")
    if p:
        return p
    for c in _RUTAS_OPENSSL:
        if os.path.exists(c):
            return c
    return None


def _clave():
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec.generate_private_key(ec.SECP256R1())


def _cert(sujeto: str, clave, emisor_nombre, emisor_clave, *, ca: bool, tsa: bool = False,
          dias: int = 30, critica_eku: bool = True, relleno: str = ""):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    ahora = _dt.datetime.now(_dt.timezone.utc)
    nombre = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, sujeto)])
    b = (x509.CertificateBuilder().subject_name(nombre).issuer_name(emisor_nombre or nombre)
         .public_key(clave.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(ahora - _dt.timedelta(days=1)).not_valid_after(ahora + _dt.timedelta(days=dias))
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    if relleno:                                   # extensión de relleno (solo alarga ESTE certificado)
        b = b.add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier(relleno)]), critical=False)
    if ca:
        b = b.add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                          data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                          crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
    if tsa:
        b = b.add_extension(x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False,
                                          data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                          crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        b = b.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=critica_eku)
    return b.sign(emisor_clave or clave, hashes.SHA256()), nombre


def _pem_cert(c) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return c.public_bytes(serialization.Encoding.PEM)


def _pem_clave(k) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                           serialization.NoEncryption())


class PKI:
    """Raíz -> intermedia -> TSA, más una raíz AJENA (para el caso «certificado no confiable»)."""

    def __init__(self, carpeta: Path, *, set_ordenado: bool = True):
        self.dir = Path(carpeta)
        self.dir.mkdir(parents=True, exist_ok=True)
        kr, ki, kt, ka = _clave(), _clave(), _clave(), _clave()
        self.root, nr = _cert("Talos Test Root", kr, None, None, ca=True)
        # ``openssl ts -reply`` escribe el SET OF certificates en el orden signer, certs= SIN ordenar (DER exige
        # orden por bytes), igual que la TSA de DigiCert en la prueba real, y rfc3161-client lo rechaza
        # (InvalidSetOrdering). Con la intermedia más LARGA que la TSA (su DER empieza por la longitud) el orden de
        # openssl coincide con el de DER. ``set_ordenado=False`` reproduce el desorden a propósito.
        relleno = "https://example.invalid/" + "x" * 300 if set_ordenado else ""
        self.inter, ni = _cert("Talos Test Intermedia", ki, nr, kr, ca=True, relleno=relleno)
        self.tsa, _ = _cert("Talos Test TSA", kt, ni, ki, ca=False, tsa=True)
        self.ajena, _ = _cert("Raiz Ajena", ka, None, None, ca=True)
        from cryptography.hazmat.primitives import serialization as _s
        largos = (len(self.inter.public_bytes(_s.Encoding.DER)), len(self.tsa.public_bytes(_s.Encoding.DER)))
        assert (largos[0] > largos[1]) == set_ordenado
        self.root_pem, self.inter_pem, self.tsa_pem = _pem_cert(self.root), _pem_cert(self.inter), _pem_cert(self.tsa)
        self.ajena_pem = _pem_cert(self.ajena)
        (self.dir / "root.pem").write_bytes(self.root_pem)
        (self.dir / "tsa.pem").write_bytes(self.tsa_pem)
        (self.dir / "chain.pem").write_bytes(self.inter_pem)       # va EMBEBIDA en la respuesta (certs=)
        (self.dir / "tsa.key").write_bytes(_pem_clave(kt))
        (self.dir / "serial").write_bytes(b"01\n")


def _cnf(pki: PKI) -> Path:
    def q(p: Path) -> str:
        return str(p).replace("\\", "/")
    texto = f"""
[ tsa ]
default_tsa = tsa_config1

[ tsa_config1 ]
serial = {q(pki.dir / 'serial')}
crypto_device = builtin
signer_cert = {q(pki.dir / 'tsa.pem')}
certs = {q(pki.dir / 'chain.pem')}
signer_key = {q(pki.dir / 'tsa.key')}
signer_digest = sha256
default_policy = 1.3.6.1.4.1.99999.1
other_policies = 1.3.6.1.4.1.99999.2
digests = sha256, sha384, sha512
accuracy = secs:1
clock_precision_digits = 0
ordering = no
tsa_name = yes
ess_cert_id_chain = no
ess_cert_id_alg = sha256
"""
    p = pki.dir / "tsa.cnf"
    p.write_bytes(texto.encode("ascii"))
    return p


class LocalTSA:
    """Servidor TSA en 127.0.0.1:<puerto libre>. ``with LocalTSA(pki) as tsa: tsa.url``. ``tsa.peticiones`` cuenta
    las consultas atendidas. ``respuesta=`` (opcional) reemplaza los bytes devueltos (para casos de manipulación)."""

    def __init__(self, pki: PKI, openssl: Optional[str] = None):
        self.pki = pki
        self.openssl = openssl or openssl_path()
        if not self.openssl:
            raise RuntimeError("sin openssl")
        self.cnf = _cnf(pki)
        self.peticiones = 0
        self.ultima_consulta = b""                # bytes de la última TimeStampReq recibida
        self.alterar = None                       # callable(bytes)->bytes sobre la respuesta, o None
        self._cerrojo = threading.Lock()
        self._srv: Optional[http.server.ThreadingHTTPServer] = None
        self._hilo: Optional[threading.Thread] = None

    def _responder(self, consulta: bytes) -> bytes:
        with self._cerrojo, tempfile.TemporaryDirectory(dir=self.pki.dir) as tmp:
            q, r = Path(tmp) / "q.tsq", Path(tmp) / "r.tsr"
            q.write_bytes(consulta)
            self.ultima_consulta = consulta
            subprocess.run([self.openssl, "ts", "-reply", "-config", str(self.cnf), "-queryfile", str(q),
                            "-out", str(r)], check=True, capture_output=True, timeout=30)
            self.peticiones += 1
            out = r.read_bytes()
        return self.alterar(out) if self.alterar else out

    def __enter__(self) -> "LocalTSA":
        tsa = self

        class _H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                cuerpo = self.rfile.read(n)
                try:
                    out = tsa._responder(cuerpo)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/timestamp-reply")
                except Exception:  # noqa: BLE001
                    out = b"error"
                    self.send_response(500)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):  # silencio
                pass

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self._hilo = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._hilo.start()
        return self

    @property
    def url(self) -> str:
        assert self._srv is not None
        return f"http://127.0.0.1:{self._srv.server_address[1]}/tsr"

    def __exit__(self, *exc):
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
        if self._hilo is not None:
            self._hilo.join(5)


def puerto_cerrado() -> str:
    """URL a un puerto de 127.0.0.1 que nadie escucha (TSA caída)."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}/tsr"
