#!/usr/bin/env bash
# APEX MEV kit v2 — Tokyo Ubuntu VPS setup (Ubuntu 22.04 / 24.04, ap-northeast-1).
#   bash mev_bot/setup_tokyo_vps.sh
# Installs exactly the locked dependencies (npm ci, no dev tools), recompiles with the pinned solc and refuses to
# continue unless the bytecode matches the sealed launch lock, then runs the read-only pre-flight. It never arms
# anything: the keeper starts in DRY_RUN until you set APEX_MEV_LIVE_ARMED=1 in mev_bot/.env yourself.
set -euo pipefail

echo "=== [1/5] Node.js 22 LTS + PM2 ==="
if ! command -v node >/dev/null 2>&1 || [ "$(node -v | cut -d. -f1 | tr -d v)" -lt 20 ]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi
if ! command -v pm2 >/dev/null 2>&1; then
  sudo npm install -g pm2@5.4.3
fi

echo "=== [2/5] Exact locked dependencies (no dev dependencies on the key host) ==="
cd "$(dirname "$0")"
npm ci --omit=dev --no-audit --no-fund

echo "=== [3/5] Recompile with the pinned solc and verify the launch lock (bytecode must match the seal) ==="
npm run compile
npm run verify-lock

echo "=== [4/5] mev_bot/.env (permissions 600) ==="
if [ ! -f ".env" ]; then
  cp env.example .env
  chmod 600 .env
  echo "Created mev_bot/.env from env.example. Fill in the RPC URLs, cold owner/treasury ADDRESSES and the hot operator key."
fi
chmod 600 .env

echo "=== [5/5] Read-only HyperEVM chain 999 pre-flight ==="
npm run preflight

cat <<'NEXT'

Setup complete. Next steps (see README_DEPLOY.md):
  1. Edit mev_bot/.env: private RPC/WS URLs, APEX_OWNER_ADDRESS + APEX_TREASURY_ADDRESS (cold), APEX_DEPLOYER_KEY (hot gas wallet).
  2. Dry-run the keeper first (prices the sealed bytecode against live state, sends nothing):
       pm2 start hyperevm_ws_keeper.mjs --name apex-hyperevm-mev --max-restarts 20 --restart-delay 5000 -- --poll-ms 1000
  3. Deploy:            APEX_DEPLOY_ARMED=1 npm run deploy:live   (switches big blocks on for the deploy, then off)
  4. Add APEX_EXECUTOR_ADDRESS to .env, then arm: APEX_MEV_LIVE_ARMED=1 in .env and `pm2 restart apex-hyperevm-mev`.
  5. Logs: pm2 logs apex-hyperevm-mev   |   Kill switch: touch ../state/paper/mev_bot/HALT
  6. Survive reboots: pm2 install pm2-logrotate && pm2 save && pm2 startup
NEXT
