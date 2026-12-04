FROM python:3.12-slim

RUN useradd -m -u 1000 app && mkdir -p /app /workspace && chown 1000:1000 /workspace

WORKDIR /app

COPY pyproject.toml ./
COPY core ./core
RUN pip install --no-cache-dir .

USER app

CMD ["python", "-m", "core.main"]
