"""El perfil seccomp del ejemplo de Docker (``examples/docker/seccomp-chromium.json``, t23): el de Docker por defecto
más lo justo para el sandbox de Chromium sin ``CAP_SYS_ADMIN``. Sin Docker: se evalúan las reglas del JSON para un
proceso sin capacidades en x86_64. Que Chromium arranque con él en un contenedor lo mide ``test_recursos_opt.py``
(``test_chromium_sandbox_en_el_cmdline_de_los_procesos[True]``) corrida dentro; ver docs/GUIA.md, «Sandbox de Chromium»."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parent.parent
PERFIL = RAIZ / "examples" / "docker" / "seccomp-chromium.json"

NEWNS, NEWCGROUP, NEWUTS, NEWIPC = 0x00020000, 0x02000000, 0x04000000, 0x08000000
NEWUSER, NEWPID, NEWNET = 0x10000000, 0x20000000, 0x40000000
SIGCHLD = 17
HILO = 0x003D0F00                 # CLONE_VM|FS|FILES|SIGHAND|THREAD|SYSVSEM|SETTLS|PARENT_SETTID|CHILD_CLEARTID


@pytest.fixture(scope="module")
def perfil() -> dict:
    return json.loads(PERFIL.read_text(encoding="utf-8"))


def _permite(perfil: dict, llamada: str, flags: int = 0) -> bool:
    """¿Lo deja el perfil a un proceso SIN capacidades en x86_64? (``flags``: el primer argumento)."""
    for r in perfil["syscalls"]:
        if llamada not in r["names"] or r["action"] != "SCMP_ACT_ALLOW":
            continue
        inc, exc = r.get("includes", {}), r.get("excludes", {})
        if inc.get("caps") or (inc.get("arches") and "amd64" not in inc["arches"]):
            continue
        if "amd64" in exc.get("arches", []) or inc.get("minKernel"):
            continue
        if all((flags & a["value"]) == a.get("valueTwo", 0) for a in r.get("args", []) if a["index"] == 0) and \
                all(a["op"] == "SCMP_CMP_MASKED_EQ" for a in r.get("args", [])):
            return True
    return perfil["defaultAction"] == "SCMP_ACT_ALLOW"


def test_deja_los_espacios_que_pide_chromium_y_ninguno_mas(perfil):
    assert perfil["defaultAction"] == "SCMP_ACT_ERRNO"
    for llamada in ("clone", "unshare"):
        assert _permite(perfil, llamada, NEWUSER | NEWPID | NEWNET | SIGCHLD)
        for prohibido in (NEWNS, NEWCGROUP, NEWUTS, NEWIPC):
            assert not _permite(perfil, llamada, NEWUSER | prohibido), (llamada, hex(prohibido))
    assert _permite(perfil, "clone", SIGCHLD) and _permite(perfil, "clone", HILO)     # fork e hilos, como siempre
    assert _permite(perfil, "chroot")


def test_lo_demas_sigue_como_en_el_perfil_de_docker(perfil):
    for llamada in ("mount", "umount2", "setns", "pivot_root", "bpf", "keyctl", "open_by_handle_at", "fsopen"):
        assert not _permite(perfil, llamada), llamada
    for llamada in ("read", "openat", "getpid", "futex"):
        assert _permite(perfil, llamada), llamada
    propias = [r for r in perfil["syscalls"] if str(r.get("comment", "")).startswith("TalosBrowser:")]
    assert sorted(n for r in propias for n in r["names"]) == ["chroot", "clone", "clone", "unshare"]


def test_el_generador_es_idempotente_y_da_el_mismo_archivo(perfil, tmp_path):
    spec = importlib.util.spec_from_file_location("seccomp_chromium", RAIZ / "docker" / "seccomp_chromium.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    assert gen.generar(perfil) == perfil
    salida = tmp_path / "p.json"
    assert gen.main(["x", str(PERFIL), str(salida)]) == 0
    assert salida.read_bytes() == PERFIL.read_bytes()


def test_el_ejemplo_de_compose_lo_usa_con_el_sandbox_de_chromium():
    compose = (RAIZ / "examples" / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "- seccomp=./seccomp-chromium.json" in compose and "cap_drop: [ALL]" in compose
    assert "chromium_sandbox=True" in (RAIZ / "examples" / "docker" / "cuenta.py").read_text(encoding="utf-8")
