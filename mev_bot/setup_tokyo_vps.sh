#!/usr/bin/env bash
# APEX MEV kit v2.2 — Tokyo Ubuntu VPS setup (Ubuntu 22.04 / 24.04, x86_64 or arm64).
#
# Two steps, never one root run of the app:
#   1. As root, once, over a TAILNET SSH session:
#        sudo --preserve-env=SSH_CONNECTION bash mev_bot/setup_tokyo_vps.sh --bootstrap-system
#      or from the provider's out-of-band console:
#        sudo bash mev_bot/setup_tokyo_vps.sh --bootstrap-system --console
#        (sudo's env_reset drops SSH_CONNECTION: without it the script cannot tell a public SSH session from the
#        console, so it refuses rather than guess.)
#        Unattended security upgrades; Node.js from the official tarball pinned by SHA-256 (no piped installers);
#        pm2 pinned; a non-root `apex` user (APEX_USER overrides the name) given the invoking admin's SSH keys
#        ($SUDO_USER's, else root's; forced-command lines such as a cloud image's "Please login as ubuntu" are
#        dropped); then, only when Tailscale is up: an sshd drop-in (keys only, no root login) and ufw (deny
#        incoming, SSH only on tailscale0, added before any public SSH rule is removed). It refuses to touch
#        sshd/ufw from a session it cannot place on the tailnet or console (no lockout).
#   2. As `apex`, from its own checkout:   bash mev_bot/setup_tokyo_vps.sh
#        Exactly the locked dependencies (npm ci, no dev tools), a recompile with the pinned solc that must match the
#        sealed launch lock, mev_bot/.env created with mode 600, ~/.pm2 mode 700, then the read-only pre-flight.
# It never arms anything: the keeper starts in DRY_RUN until you set APEX_MEV_LIVE_ARMED=1 in mev_bot/.env yourself.
set -euo pipefail
umask 077

NODE_VERSION="v22.23.5"
# SHA-256 of the official tarballs, from https://nodejs.org/dist/v22.23.5/SHASUMS256.txt (checked 2026-11-27; the x64
# tarball was also downloaded and hashed). Bump both together, never one without the other.
NODE_SHA256_X64="cdeb8670a0c81f51b4dc4ac61919f9b1ad917b304bf8221eb939570663d240f8"
NODE_SHA256_ARM64="2babb9eb5264860d540849f4b064a6fbdebcdc323657d9d382ce23d313fd5e09"
PM2_VERSION="5.4.3"
APEX_USER="${APEX_USER:-apex}"
SSHD_DROPIN="/etc/ssh/sshd_config.d/00-apex-hardening.conf"

CONSOLE_ASSERTED=0

die() { echo "ERROR: $*" >&2; exit 1; }

is_tailnet_ip() {
  # 100.64.0.0/10 (Tailscale IPv4) or fd7a:115c:a1e0::/48 (Tailscale IPv6)
  local ip="${1:-}" a b
  case "$ip" in
    fd7a:115c:a1e0:*) return 0 ;;
  esac
  IFS=. read -r a b _ _ <<<"$ip" || return 1
  [[ "$a" == 100 && "$b" =~ ^[0-9]+$ && "$b" -ge 64 && "$b" -le 127 ]]
}

in_tailnet_session() {
  # True only for a session we can PLACE: an SSH session from a Tailscale address, a real console terminal, or an
  # explicit --console. An empty SSH_CONNECTION alone proves nothing (sudo's env_reset strips it), so: fail closed.
  local client="${SSH_CONNECTION:-}"
  if [ -n "$client" ]; then
    is_tailnet_ip "${client%% *}"
    return
  fi
  [ "$CONSOLE_ASSERTED" = 1 ] && return 0
  local t peer
  t="$(tty 2>/dev/null || true)"
  case "$t" in
    /dev/tty[0-9]*|/dev/ttyS*|/dev/hvc*) return 0 ;;   # a real (virtual/serial/hypervisor) console
  esac
  # a pseudo-terminal: who -m names the login's remote peer, e.g. "admin pts/0 2026-11-27 10:00 (100.101.2.3)"
  peer="$(who -m 2>/dev/null | sed -n 's/.*(\([^)]*\)).*/\1/p' | head -1)"
  [ -n "$peer" ] && is_tailnet_ip "$peer"
}

usable_keys() {
  # authorized_keys lines that can log in: no comments, no blanks, no forced-command wrappers
  # (cloud images put 'command="echo Please login as the user ubuntu ..."' on root's keys)
  [ -f "$1" ] || return 0
  grep -Ev '^[[:space:]]*(#|$)' "$1" | grep -v 'command="' || true
}

install_node() {
  local arch sha tarball tmpd
  case "$(uname -m)" in
    x86_64) arch="x64"; sha="$NODE_SHA256_X64" ;;
    aarch64|arm64) arch="arm64"; sha="$NODE_SHA256_ARM64" ;;
    *) die "unsupported CPU $(uname -m) (x86_64 or arm64 only)" ;;
  esac
  if command -v node >/dev/null 2>&1 && [ "$(node -v)" = "$NODE_VERSION" ]; then
    echo "Node.js $NODE_VERSION already installed at $(command -v node)"
    return 0
  fi
  tarball="node-${NODE_VERSION}-linux-${arch}.tar.xz"
  tmpd="$(mktemp -d)"
  curl -fsSL --proto '=https' --tlsv1.2 -o "$tmpd/$tarball" "https://nodejs.org/dist/${NODE_VERSION}/${tarball}"
  # refuse anything but the pinned bytes
  echo "${sha}  $tmpd/$tarball" | sha256sum -c - || { rm -rf "$tmpd"; die "Node.js tarball SHA-256 mismatch: not installed"; }
  (
    umask 022
    install -d -m 755 /opt/node
    tar -xJf "$tmpd/$tarball" -C /opt/node --no-same-owner
    ln -sfn "/opt/node/node-${NODE_VERSION}-linux-${arch}" /opt/node/current
    for b in node npm npx; do ln -sf "/opt/node/current/bin/$b" "/usr/local/bin/$b"; done
  )
  rm -rf "$tmpd"
  [ "$(/usr/local/bin/node -v)" = "$NODE_VERSION" ] || die "Node.js install did not take"
  echo "Node.js $NODE_VERSION installed in /opt/node (SHA-256 verified)"
}

bootstrap_system() {
  [ "${EUID}" -eq 0 ] || die "--bootstrap-system must run as root (sudo --preserve-env=SSH_CONNECTION bash $0 --bootstrap-system)"
  export DEBIAN_FRONTEND=noninteractive

  echo "=== [1/6] Packages + unattended security upgrades ==="
  apt-get update -y
  apt-get install -y --no-install-recommends ca-certificates curl xz-utils git ufw unattended-upgrades openssh-server
  (
    umask 022
    cat >/etc/apt/apt.conf.d/20auto-upgrades <<'APT'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT
  )
  systemctl enable --now unattended-upgrades >/dev/null 2>&1 || true

  echo "=== [2/6] Node.js ${NODE_VERSION} (pinned tarball, SHA-256 verified) + pm2 ${PM2_VERSION} ==="
  install_node
  local npm_bin pm2_bin
  npm_bin="$(command -v npm)" || die "npm not found next to Node.js"
  if ! command -v pm2 >/dev/null 2>&1 || [ "$(pm2 --version 2>/dev/null || true)" != "$PM2_VERSION" ]; then
    ( umask 022; "$npm_bin" install -g --no-audit --no-fund "pm2@${PM2_VERSION}" )
    # wherever this Node.js lives (/opt/node or a Node installed before this script), link ITS global pm2
    pm2_bin="$("$npm_bin" prefix -g)/bin/pm2"
    [ -x "$pm2_bin" ] || die "pm2 ${PM2_VERSION} did not install at $pm2_bin"
    [ "$pm2_bin" = /usr/local/bin/pm2 ] || ln -sf "$pm2_bin" /usr/local/bin/pm2
  fi

  echo "=== [3/6] Non-root '${APEX_USER}' user ==="
  if ! id -u "$APEX_USER" >/dev/null 2>&1; then
    adduser --disabled-password --gecos "" "$APEX_USER"
  fi
  local home keys src filtered
  home="$(getent passwd "$APEX_USER" | cut -d: -f6)"
  keys="$home/.ssh/authorized_keys"
  if [ -z "$(usable_keys "$keys")" ]; then
    # the keys of the admin who ran sudo, else root's; forced-command wrapper lines are never copied
    src="/root/.ssh/authorized_keys"
    if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
      src="$(getent passwd "$SUDO_USER" | cut -d: -f6)/.ssh/authorized_keys"
    fi
    filtered="$(usable_keys "$src")"
    if [ -n "$filtered" ]; then
      install -d -m 700 -o "$APEX_USER" -g "$APEX_USER" "$home/.ssh"
      printf '%s\n' "$filtered" >"$keys"
      chown "$APEX_USER:$APEX_USER" "$keys"
      chmod 600 "$keys"
      echo "Copied $(printf '%s\n' "$filtered" | wc -l) usable SSH public key(s) from $src to $keys"
    fi
  fi

  echo "=== [4/6] Tailscale must be up before SSH is locked to it ==="
  if ! ip link show tailscale0 >/dev/null 2>&1 || ! command -v tailscale >/dev/null 2>&1 || [ -z "$(tailscale ip -4 2>/dev/null || true)" ]; then
    cat <<'TS'
Tailscale is not up (no tailscale0 interface). Install it from Tailscale's signed apt repository
(https://tailscale.com/kb/1031/install-linux), run `tailscale up`, then rerun this step. sshd and ufw were NOT changed.
TS
    exit 2
  fi
  in_tailnet_session || die "cannot place this session on the tailnet or console, so sshd/ufw were NOT changed. Reconnect with ssh <admin>@$(tailscale ip -4 | head -1) and run: sudo --preserve-env=SSH_CONNECTION bash $0 --bootstrap-system (from the provider console: add --console)"
  [ -n "$(usable_keys "$keys")" ] || die "$APEX_USER has no usable SSH key in $keys (forced-command lines do not count): add one before root login and passwords are disabled"

  echo "=== [5/6] sshd hardening drop-in (keys only, no root login) ==="
  grep -Eq '^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config\.d/\*\.conf' /etc/ssh/sshd_config \
    || die "/etc/ssh/sshd_config does not include sshd_config.d/*.conf: add the drop-in settings by hand"
  (
    umask 022
    cat >"$SSHD_DROPIN" <<'SSHD'
# APEX MEV VPS hardening (setup_tokyo_vps.sh). First match wins: this file sorts before cloud-init's 50-*.conf.
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PermitRootLogin no
PubkeyAuthentication yes
X11Forwarding no
SSHD
  )
  if ! sshd -t; then
    rm -f "$SSHD_DROPIN"
    die "sshd -t rejected the drop-in: removed it, sshd unchanged"
  fi
  systemctl reload-or-restart ssh 2>/dev/null || systemctl reload-or-restart sshd

  echo "=== [6/6] Firewall: deny incoming, SSH only on tailscale0 ==="
  # the tailnet SSH rule goes in FIRST, so no moment exists with SSH reachable on neither path
  ufw allow in on tailscale0 to any port 22 proto tcp
  ufw allow 41641/udp comment 'tailscale direct (WireGuard)'
  ufw default deny incoming
  ufw default allow outgoing
  ufw delete allow OpenSSH >/dev/null 2>&1 || true
  ufw delete allow 22/tcp >/dev/null 2>&1 || true
  ufw --force enable
  ufw status verbose

  cat <<NEXT

System bootstrap complete. Root login and SSH passwords are off; SSH answers only on the tailnet.
Next, as the app user:   ssh ${APEX_USER}@$(tailscale ip -4 | head -1)
  git clone <your APEX remote> && bash apex-trading-system/mev_bot/setup_tokyo_vps.sh
(${APEX_USER} has no sudo: administer the host from the provider console, or grant an admin user sudo yourself.)
NEXT
}

setup_app() {
  if [ "${EUID}" -eq 0 ]; then
    die "refusing to set up or run the keeper as root. Run 'sudo --preserve-env=SSH_CONNECTION bash $0 --bootstrap-system' once (it creates the non-root '${APEX_USER}' user), then rerun this script as ${APEX_USER}"
  fi
  command -v node >/dev/null 2>&1 || die "Node.js is missing: run the --bootstrap-system step as root first"
  [ "$(node -v | cut -d. -f1 | tr -d v)" -ge 20 ] || die "Node.js $(node -v) is older than 20: run the --bootstrap-system step"
  command -v pm2 >/dev/null 2>&1 || die "pm2 is missing: run the --bootstrap-system step as root first"

  echo "=== [1/5] Exact locked dependencies (no dev dependencies on the key host) ==="
  cd "$(dirname "$0")"
  npm ci --omit=dev --no-audit --no-fund

  echo "=== [2/5] Recompile with the pinned solc and verify the launch lock (bytecode must match the seal) ==="
  npm run compile
  npm run verify-lock

  echo "=== [3/5] mev_bot/.env (mode 600) and private state directories (mode 700) ==="
  if [ ! -f ".env" ]; then
    install -m 600 env.example .env
    echo "Created mev_bot/.env from env.example. Fill in the RPC URLs, cold owner/treasury ADDRESSES and the hot operator key."
  fi
  chmod 600 .env
  install -d -m 700 ../state ../state/paper ../state/paper/mev_bot
  mkdir -p "$HOME/.pm2"
  chmod 700 "$HOME/.pm2"

  echo "=== [4/5] Read-only HyperEVM chain 999 pre-flight ==="
  npm run preflight

  echo "=== [5/5] Done ==="
  cat <<'NEXT'

Setup complete. Next steps (see README_DEPLOY.md):
  1. Edit mev_bot/.env: private RPC URL(s) (APEX_HYPEREVM_RPC_URLS for failover) and WS URL, APEX_OWNER_ADDRESS +
     APEX_TREASURY_ADDRESS (cold), APEX_DEPLOYER_KEY (hot gas wallet, $50-$100 of HYPE).
  2. Dry-run the keeper first (prices the sealed bytecode against live state, sends nothing):
       pm2 start hyperevm_ws_keeper.mjs --name apex-hyperevm-mev --max-restarts 20 --restart-delay 5000 -- --poll-ms 1000
  3. Deploy:            APEX_DEPLOY_ARMED=1 npm run deploy:live   (switches big blocks on for the deploy, then off)
  4. Add APEX_EXECUTOR_ADDRESS to .env, then arm: APEX_MEV_LIVE_ARMED=1 in .env and `pm2 restart apex-hyperevm-mev`.
  5. Logs: pm2 logs apex-hyperevm-mev   |   Kill switch: touch ../state/paper/mev_bot/HALT
  6. Survive reboots: pm2 install pm2-logrotate && pm2 save && pm2 startup  (run the printed command from the console)
NEXT
}

usage="usage: sudo --preserve-env=SSH_CONNECTION bash $0 --bootstrap-system [--console]   |   bash $0   (as the non-root ${APEX_USER} user)"
case "${1:-}" in
  --bootstrap-system)
    case "${2:-}" in
      "") ;;
      --console) CONSOLE_ASSERTED=1 ;;
      *) die "$usage" ;;
    esac
    bootstrap_system
    ;;
  "") setup_app ;;
  *) die "$usage" ;;
esac
