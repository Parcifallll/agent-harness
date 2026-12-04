FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 -s /bin/bash sandbox \
    && mkdir -p /app /workspace \
    && chown 1000:1000 /workspace

WORKDIR /app
COPY --chown=root:root runner.py /app/runner.py
RUN chmod 0555 /app/runner.py

USER sandbox
EXPOSE 8090

CMD ["python3", "/app/runner.py"]
