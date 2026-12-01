"""Genera ``examples/docker/seccomp-chromium.json``: el perfil seccomp por defecto de Docker más una regla que deja a
Chromium armar su sandbox sin ``CAP_SYS_ADMIN`` ni ``--privileged``.

El sandbox de Chromium en Linux crea espacios de usuarios, de PID y de red (``clone``/``unshare`` con
``CLONE_NEWUSER|CLONE_NEWPID|CLONE_NEWNET``) y hace ``chroot`` dentro. El perfil de Docker solo deja crear espacios con
``CAP_SYS_ADMIN`` (y ``chroot`` con ``CAP_SYS_CHROOT``), que ``cap_drop: [ALL]`` quita, así que Chromium no arranca con
su sandbox. Las reglas de aquí dejan ``clone``/``unshare`` con esos tres espacios y ninguno más (montajes, cgroup,
UTS e IPC siguen negados; ``mount``, ``setns`` y ``pivot_root`` también, como en el de Docker) y ``chroot``. Medido en
t23 (Docker 29.6.1 en WSL, imagen del ``Dockerfile``, ``cap_drop: ALL`` y ``no-new-privileges``): con este perfil
arranca, y sus renderers corren en otro espacio de usuarios, de PID y de red, con un segundo filtro seccomp (el de
Chromium); sin ``chroot``, sin ``unshare``, sin ``clone`` o sin ``CLONE_NEWNET`` no arranca. El perfil que publica
Playwright (``utils/docker/seccomp_profile.json``) tampoco arranca con ``cap_drop: ALL`` (sí con las capacidades por
defecto de Docker).

Base: ``seccomp/default.json`` de https://github.com/moby/profiles (Apache-2.0; commit ``6fe7deb``, 2026-09-17).

Uso (desde la raíz del repo, con el ``default.json`` de moby bajado aparte)::

    python docker/seccomp_chromium.py default.json examples/docker/seccomp-chromium.json
"""
from __future__ import annotations

import json
import sys

COMENTARIO = "TalosBrowser: sandbox de Chromium (espacios de usuarios, PID y red, y chroot) sin CAP_SYS_ADMIN"
# clone/unshare se dejan solo si NO piden estos espacios: montajes, cgroup, UTS e IPC. Chromium pide usuario, PID y red
# (medido: sin CLONE_NEWNET no arranca; con esta máscara arranca igual que sin ella).
PROHIBIDOS = 0x00020000 | 0x02000000 | 0x04000000 | 0x08000000   # CLONE_NEWNS|NEWCGROUP|NEWUTS|NEWIPC = 0x0E020000


def _flags(indice: int) -> list:
    return [{"index": indice, "value": PROHIBIDOS, "valueTwo": 0, "op": "SCMP_CMP_MASKED_EQ"}]


REGLAS = [
    {"names": ["clone"], "action": "SCMP_ACT_ALLOW", "args": _flags(0), "excludes": {"arches": ["s390", "s390x"]},
     "comment": COMENTARIO},
    {"names": ["clone"], "action": "SCMP_ACT_ALLOW", "args": _flags(1), "includes": {"arches": ["s390", "s390x"]},
     "comment": COMENTARIO + " (s390: los flags van en el segundo argumento)"},
    {"names": ["unshare"], "action": "SCMP_ACT_ALLOW", "args": _flags(0), "comment": COMENTARIO},
    {"names": ["chroot"], "action": "SCMP_ACT_ALLOW", "comment": COMENTARIO},
]


def generar(base: dict) -> dict:
    perfil = json.loads(json.dumps(base))
    propias = [r for r in perfil["syscalls"] if str(r.get("comment", "")).startswith("TalosBrowser:")]
    perfil["syscalls"] = [r for r in perfil["syscalls"] if r not in propias] + json.loads(json.dumps(REGLAS))
    return perfil


def main(argv: list) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    with open(argv[1], encoding="utf-8") as f:
        perfil = generar(json.load(f))
    with open(argv[2], "w", encoding="utf-8", newline="\n") as f:
        json.dump(perfil, f, indent=1)
        f.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
