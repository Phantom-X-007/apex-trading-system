# The Hyperliquid loops, for a server. The image holds no keys. The testnet ones come from the environment of tick and watch; the mainnet
# agent key reaches only the mainnet service, from an env file on the server (deploy/compose.yml, profile "mainnet"; deploy/README.md).
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY deploy/requirements.txt .
# wheels only: a source build is slow and can hang on a small server, and fails here instead of half-way
RUN pip install --no-cache-dir --only-binary :all: -r requirements.txt

COPY pyproject.toml ./
COPY apex ./apex
COPY configs ./configs
COPY scripts/hl_tick.py ./scripts/hl_tick.py

RUN useradd --create-home --uid 1000 apex && mkdir -p data state logs && chown -R apex data state logs
USER apex
