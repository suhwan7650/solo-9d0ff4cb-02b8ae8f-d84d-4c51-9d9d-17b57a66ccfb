# Diagnostic service image.
#
# The API is Python 3.11 standard library only (no pip dependencies).
# The timer-driven Linux ELF sample is built from elf/elf_sampler.c with
# `make elf` (gcc) and the resulting verified x86-64 ELF is shipped at
# /usr/local/bin/elf-sampler; the C source is also kept at /opt/elf-sample.
#
# To compile the ELF inside a build stage instead, see the multi-stage
# alternative documented in README.md ("Building the ELF from source").

FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DIAG_API_HOST=0.0.0.0 \
    DIAG_API_PORT=8080 \
    DIAG_DEFAULT_INTERVAL_MS=1000

WORKDIR /app

# Diagnostic API package.
COPY service ./service

# Companion timerfd-driven ELF sample (already compiled; rebuild with `make elf`).
COPY bin/elf-sampler /usr/local/bin/elf-sampler
COPY elf/elf_sampler.c /opt/elf-sample/elf_sampler.c
RUN chmod +x /usr/local/bin/elf-sampler \
    && /usr/local/bin/elf-sampler --help | head -3 \
    && python -c "import service.engine, service.server; print('service package import OK')"

EXPOSE 8080

HEALTHCHECK --interval=5s --timeout=3s --start-period=2s --retries=12 \
  CMD python -c "import json,urllib.request; r=json.load(urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=2)); raise SystemExit(0 if r.get('ok') else 1)"

CMD ["python", "-m", "service"]
