# Imagen oficial de Playwright de la MISMA versión que requirements.txt (navegadores incluidos).
# Multiarquitectura: amd64 y arm64 (Oracle Ampere A1). Comprobado el 03/11/2026 en el registro de MCR.
FROM mcr.microsoft.com/playwright/python:v1.64.1-noble

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Madrid \
    GYMBOT_STATE_DIR=/state \
    GYMBOT_DATA_DIR=/data

WORKDIR /app

# Ubuntu 24.04 marca el Python del sistema como «externally managed»; dentro del
# contenedor no hay nada más que romper, así que se instala directamente.
COPY requirements.txt .
RUN python3 -m pip install --break-system-packages -r requirements.txt

COPY gymbot ./gymbot

# Usuario sin privilegios que trae la imagen. Las carpetas de los volúmenes son suyas.
RUN mkdir -p /state /data /app/debug && chown -R pwuser:pwuser /state /data /app/debug
USER pwuser

CMD ["python3", "-m", "gymbot", "run"]
