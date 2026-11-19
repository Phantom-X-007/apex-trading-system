# The Hyperliquid loops, for a server. The image holds no keys. The testnet ones come from the environment of tick and watch; the mainnet
# agent key reaches only the mainnet service, from an env file on the server (deploy/compose.yml, profile "mainnet"; deploy/README.md).
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY deploy/requirements.txt requirements.lock ./
# wheels only: a source build is slow and can hang on a small server, and fails here instead of half-way. Every version, the transitive
# ones included, is the one the test suite passed with (requirements.lock, scripts/make_lock.py); until 2026-11-18 only the top level was
# pinned, and to older versions than the tests ran on.
RUN pip install --no-cache-dir --only-binary :all: -r requirements.txt -c requirements.lock

COPY pyproject.toml ./
COPY apex ./apex
COPY configs ./configs
COPY scripts/hl_tick.py ./scripts/hl_tick.py
COPY scripts/prune_data.py ./scripts/prune_data.py

RUN useradd --create-home --uid 1000 apex && mkdir -p data state logs reports && chown -R apex data state logs reports
USER apex
