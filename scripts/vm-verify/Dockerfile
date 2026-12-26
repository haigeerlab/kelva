ARG PYTHON_VERSION=3.12
FROM python:${PYTHON_VERSION}-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash kelva-tester \
    && mkdir -p /workspace/kelva \
    && chown kelva-tester:kelva-tester /workspace/kelva

WORKDIR /workspace/kelva
COPY --chown=kelva-tester:kelva-tester . /workspace/kelva

USER kelva-tester
CMD ["bash", "scripts/vm-verify/verify-container.sh", "--local-sandbox"]
