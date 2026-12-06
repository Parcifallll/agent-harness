FROM python:3.12-slim

RUN useradd -m -u 1000 app

WORKDIR /app

COPY pyproject.toml mcp_server.py telemetry.py ./
COPY providers ./providers
RUN pip install --no-cache-dir .

USER app

CMD ["python", "-m", "mcp_server"]
