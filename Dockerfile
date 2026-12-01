# Talos en un contenedor (Linux, Chromium estandar de Playwright, usuario no root).
#
# Construir (desde la raiz del repo):
#   docker build -t talos .                                  # extras por defecto: fast
#   docker build -t talos --build-arg TALOS_EXTRAS=fast,read,pdf,ocr .
#   docker build -t talos-dev --build-arg TALOS_EXTRAS=fast,dev .   # con pytest; la imagen solo copia talos/, monta tests/ si quieres correr las pruebas dentro
#
# Base: python:3.12-slim (Debian; imagen oficial de Docker, licencia PSF; Chromium lo baja Playwright, BSD-3-Clause).
# Lo medido (tamano, arranque en frio, comparacion con la imagen oficial de Playwright) esta en docs/GUIA.md, «Docker».
#
# Ejecutar (ver examples/docker/docker-compose.yml):
#   docker run --rm --init --shm-size=1g -v talos-cuenta1:/data talos python -m talos.cli --help
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}

# Extras de pip (lista separada por comas, sin corchetes). `dev` solo para correr las pruebas dentro (monta tests/ en el contenedor).
ARG TALOS_EXTRAS=fast
ARG UID=1000
# Donde vive Chromium. Con la imagen oficial de Playwright (BASE_IMAGE=mcr.microsoft.com/playwright/python:...)
# usar --build-arg PW_PATH=/ms-playwright para reutilizar sus navegadores.
ARG PW_PATH=/opt/ms-playwright

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=${PW_PATH} \
    HOME=/home/talos

# Usuario sin privilegios: su HOME y /data son lo unico donde escribe.
RUN useradd --create-home --uid ${UID} --shell /usr/sbin/nologin talos \
    && mkdir -p /data /app \
    && chown talos:talos /data /app

WORKDIR /app
COPY --chown=talos:talos pyproject.toml README.md LICENSE NOTICE ./
COPY --chown=talos:talos talos ./talos

# Talos + extras; luego Chromium con sus dependencias del sistema (apt, como root) y se limpia la lista de apt.
RUN pip install ".[${TALOS_EXTRAS}]" \
    && playwright install --with-deps chromium \
    && apt-get update && apt-get install -y --no-install-recommends xvfb tini \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix \
    && chmod -R a+rX ${PW_PATH}

COPY --chmod=0755 docker/entrypoint.sh /usr/local/bin/talos-entrypoint

USER talos
# Perfiles, cookies, cache y evidencia viven en /data (un volumen POR CUENTA o grupo de cuentas).
# Config.storage_dir es relativo a este directorio por defecto (./.talos/profiles).
WORKDIR /data
VOLUME ["/data"]

# Cada contenedor ejecuta su propio script: `python /data/mi_script.py` o `python -m talos.cli ...`.
#
# tini (PID 1) recoge los procesos zombi que deja Chromium; el entrypoint levanta Xvfb si no hay DISPLAY.
# Con `docker run --init`/`init: true` Docker pone su propio tini delante: es inofensivo.
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/usr/local/bin/talos-entrypoint"]
CMD ["python", "-m", "talos.cli", "--help"]
