#!/bin/sh
# Entrada del contenedor de Talos.
#
# El modo por defecto de Talos (Headless.INVISIBLE) lanza Chromium CON ventana, y en Linux eso exige un servidor
# X: sin DISPLAY, Chromium muere al arrancar (medido: TargetClosedError). Si no hay DISPLAY se levanta un Xvfb
# privado de este contenedor (sin escuchar en TCP). Con TALOS_XVFB=0 no se levanta (modos NEW u OLD no lo necesitan).
#
# Xvfb pide una cookie MIT-MAGIC-COOKIE-1 (en XAUTHORITY, 0600). Sin ella, en Linux escucha también en un socket
# abstracto, que no depende de /tmp sino de la red del contenedor: otro contenedor que la comparta (network_mode:
# host, service:… o container:…, p. ej. varias cuentas detrás de un mismo contenedor de VPN) se conectaba sin
# autenticarse y podía ver y teclear en las ventanas de esta cuenta (medido; `-nolisten local` no lo cerró).
# TALOS_XVFB_AUTH=0 vuelve a lo de antes (sin cookie).
set -e

if [ -z "${DISPLAY:-}" ] && [ "${TALOS_XVFB:-1}" != "0" ]; then
    export DISPLAY=:99
    AUTH=""
    if [ "${TALOS_XVFB_AUTH:-1}" != "0" ]; then
        XAUTHORITY=$(mktemp /tmp/.talos-xauth.XXXXXX)          # 0600, nombre único
        export XAUTHORITY
        # Formato de Xauthority: familia FamilyWild (vale para cualquier dirección), display, nombre y cookie.
        python3 - "$XAUTHORITY" "${DISPLAY#:}" <<'EOF'
import os, secrets, struct, sys
def campo(b): return struct.pack(">H", len(b)) + b
reg = struct.pack(">H", 0xFFFF) + campo(b"") + campo(sys.argv[2].encode()) + campo(b"MIT-MAGIC-COOKIE-1") \
    + campo(secrets.token_bytes(16))
with open(sys.argv[1], "wb") as f:
    f.write(reg)
EOF
        AUTH="-auth $XAUTHORITY"
    fi
    # shellcheck disable=SC2086
    Xvfb "$DISPLAY" -screen 0 1920x1080x24 -nolisten tcp $AUTH >/dev/null 2>&1 &
    # Esperar a que cree su socket (hasta ~5 s) para que el primer Chromium no corra contra un X que no existe.
    i=0
    while [ $i -lt 50 ]; do
        if [ -S /tmp/.X11-unix/X99 ]; then break; fi
        i=$((i + 1))
        sleep 0.1
    done
fi
exec "$@"
