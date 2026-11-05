# The Hyperliquid recorder and hourly tick, for a server. Holds no keys: they come from the environment, and only the testnet ones are used.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY deploy/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml ./
COPY apex ./apex
COPY configs ./configs
COPY scripts/hl_tick.py ./scripts/hl_tick.py

RUN useradd --create-home --uid 1000 apex && mkdir -p data state logs && chown -R apex data state logs
USER apex
