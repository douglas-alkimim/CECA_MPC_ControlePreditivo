# syntax=docker/dockerfile:1
FROM python:3.13-slim

LABEL maintainer="Douglas Alkimim <douglas@alkimim.com>"
LABEL description="Painel supervisório e controlador preditivo DMC (irrestrito e restrito com folga)"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    NIVEL_HOST=0.0.0.0 \
    NIVEL_PORTA=10000

WORKDIR /app

# Instala dependências aproveitando cache de camadas
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copia código enxuto e ganho pré-calculado em dmc/
COPY main.py README.md GUIA_EXPLICACAO_DMC.md ./
COPY dmc ./dmc
COPY src ./src

# Usuário não-root com escrita liberada apenas em /app/dmc e /app/logs
RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /app/logs /app/dmc \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 10000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; p = os.environ.get('NIVEL_PORTA', '10000'); urllib.request.urlopen(f'http://127.0.0.1:{p}/api/estado', timeout=3)" || exit 1

CMD ["python", "main.py"]
