#!/usr/bin/env bash
# APEX MEV Bot — 2-Minute Tokyo Ubuntu VPS Setup Script
# Run on a fresh Ubuntu 22.04 / 24.04 VPS in Tokyo (ap-northeast-1):
#   bash mev_bot/setup_tokyo_vps.sh
set -euo pipefail

echo "=== [1/4] Installing Node.js 22 LTS + PM2 process supervisor ==="
if ! command -v node >/dev/null 2>&1 || [ "$(node -v | cut -d. -f1 | tr -d v)" -lt 20 ]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi
if ! command -v pm2 >/dev/null 2>&1; then
  sudo npm install -g pm2
fi

echo "=== [2/4] Installing APEX MEV Bot dependencies ==="
cd "$(dirname "$0")"
npm install --no-audit --no-fund

echo "=== [3/4] Compiling ApexAtomicFlashExecutor.sol & Verifying Integrity Lock ==="
npm run compile
npm run verify-lock

echo "=== [4/4] Running read-only HyperEVM Chain 999 Pre-Flight ==="
if [ ! -f ".env" ]; then
  cp env.example .env
  chmod 600 .env
  echo "Created mev_bot/.env from env.example (permissions 600). Edit it with your Chainstack RPC URL before arming."
fi
npm run preflight

echo ""
echo "Setup complete. Next steps:"
echo "  1. Edit mev_bot/.env with your Chainstack WS/HTTPS URL + fresh gas-only wallet."
echo "  2. Deploy contract:  APEX_DEPLOY_ARMED=1 npm run deploy:live"
echo "  3. Start 24/7 bot:   pm2 start hyperevm_ws_keeper.mjs --name apex-hyperevm-mev -- --poll-ms 1000"
echo "  4. Watch live logs:  pm2 logs apex-hyperevm-mev"
echo "  5. Auto-boot on reboot: pm2 save && pm2 startup"
