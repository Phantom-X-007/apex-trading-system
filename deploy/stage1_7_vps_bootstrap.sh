#!/usr/bin/env bash
# APEX Wave 60 PR-A3 — Stage 1-7 production VPS bootstrap (Ubuntu 24.04 LTS, x86_64 or arm64). Pure Lane A.
#
# Roles (one checkout per host; the region split is in deploy/env_templates/):
#   --role tokyo   ap-northeast-1: Stage 1 HyperEVM MEV / V3 / Atom / Sui / EVM, Stage 2 HL mainnet + carry + fade,
#                  Stage 3 Binance / Bybit / OKX, Stage 5 Deribit, Stage 7 DeFi CLMM.
#   --role eu      Germany FSN1 (or Frankfurt / Amsterdam): Stage 1 Solana Jito + Meme Jito (eu-solana-meme),
#                  Stage 3 Coinbase, Stage 4 IC Markets MT5 bridge, Stage 6 Polymarket / Kalshi.
#
# Two runs, never one root run of the app (same split as mev_bot/setup_tokyo_vps.sh, which must run first: it installs the
# SHA-256-pinned Node.js and pm2 and creates the non-root user):
#   1. As root, over a TAILNET SSH session (or the provider console with --console):
#        sudo --preserve-env=SSH_CONNECTION bash deploy/stage1_7_vps_bootstrap.sh --role tokyo
#      Low-latency sysctl profile, chrony NTS clock sync, the non-root `apex` user, root-owned chmod 700 /etc/apex with one
#      chmod 600 secret env stub per stage, a clock-gate drop-in for the trading fleet unit, then (tailnet / console only)
#      the sshd drop-in and ufw. It refuses to touch sshd/ufw from a session it cannot place on the tailnet or console.
#   2. As `apex`, from its own checkout:
#        bash deploy/stage1_7_vps_bootstrap.sh --role tokyo
#      Verifies Docker + the Compose plugin, the pinned Node 22, Python 3.13, the Rust cargo toolchain; creates the
#      Python 3.13 .venv; builds rust/apex-napi and rust/apex-core with `cargo build --release --locked`; runs the
#      clock gate and the read-only preflight.
#   Either run with --dry-run prints every action and changes nothing (any user, any OS).
#
# It never arms anything: APEX_FLEET_LIVE_ARMED=0 and APEX_UNIVERSAL_FLEET_MASTER_ARMED=0 are forced in its own environment,
# it refuses to run if any *_ARMED variable in the calling shell is not 0, it never creates state/mainnet/ARMED, it never
# writes a key, and it never starts or restarts a trading service. Risk reductions (HALT / FLATTEN, the Telegram kill
# switch) are never gated by the clock check.
set -euo pipefail
umask 077

APEX_USER="${APEX_USER:-apex}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TOKYO_SETUP="$REPO_ROOT/mev_bot/setup_tokyo_vps.sh"

SYSCTL_FILE="/etc/sysctl.d/99-apex-lowlatency.conf"
MODULES_FILE="/etc/modules-load.d/apex-bbr.conf"
CHRONY_CONF="/etc/chrony/conf.d/apex-lowlatency.conf"
CHRONY_SOURCES="/etc/chrony/sources.d/apex-nts.sources"
CLOCK_GATE_BIN="/usr/local/sbin/apex-clock-gate"
FLEET_DROPIN_DIR="/etc/systemd/system/apex-mev-fleet.service.d"
SSHD_DROPIN="/etc/ssh/sshd_config.d/00-apex-hardening.conf"
APEX_ETC="/etc/apex"
# W62: the gate was 5 ms. Over NTS on a cloud VPS a few ms of offset is routine while chrony slews, and with the fleet unit's
# ExecStartPre gate that left the fleet down for nothing. Now: start is refused at >= 50 ms; 5 ms is an alarm (journal + status
# file) that does not keep anything down; a 5-minute timer (apex-clock-drift.timer) runs the same check while the fleet runs.
MAX_CLOCK_OFFSET_S="0.050"   # 50 ms: trading services stay down at or above this (timing only, never money)
CLOCK_ALARM_OFFSET_S="0.005" # 5 ms: logged at err priority and written to the drift status file; nothing is stopped
CLOCK_DRIFT_STATUS="/var/lib/apex/clock_drift.json"
CLOCK_DRIFT_SERVICE="/etc/systemd/system/apex-clock-drift.service"
CLOCK_DRIFT_TIMER="/etc/systemd/system/apex-clock-drift.timer"
REQUIRED_PYTHON="python3.13"
REQUIRED_NODE_MAJOR="22"

# Per-stage secret env stubs: one root-owned chmod 600 file per stage, so no service ever reads another stage's keys.
readonly STAGE_ENV_FILES_TOKYO=(
  "$APEX_ETC/mev-fleet.env"
  "$APEX_ETC/mainnet.env"
  "$APEX_ETC/carry.env"
  "$APEX_ETC/cex.env"
  "$APEX_ETC/deribit.env"
  "$APEX_ETC/defi.env"
  "$APEX_ETC/telegram.env"
)
readonly STAGE_ENV_FILES_EU=(
  "$APEX_ETC/mev-fleet.env"
  "$APEX_ETC/cex.env"
  "$APEX_ETC/mt5.env"
  "$APEX_ETC/prediction.env"
  "$APEX_ETC/telegram.env"
)

ROLE=""
DRY_RUN=0
CONSOLE_ASSERTED=0
SKIP_BUILD=0

die() { echo "ERROR: $*" >&2; exit 1; }
note() { echo "--- $*"; }
step() { echo "=== $* ==="; }

usage() {
  cat <<USAGE
usage: sudo --preserve-env=SSH_CONNECTION bash $0 --role tokyo|eu [--console] [--dry-run]   (root: system bootstrap)
       bash $0 --role tokyo|eu [--skip-build] [--dry-run]                                    (as ${APEX_USER}: toolchain + builds)
USAGE
}

# ------------------------------------------------------------------------------------------------ dry-run aware actions
run() {
  if [ "$DRY_RUN" = 1 ]; then
    echo "DRY-RUN: $*"
    return 0
  fi
  "$@"
}

# run_optional: like run, but a failure is reported and tolerated (units that may legitimately be absent)
run_optional() {
  if [ "$DRY_RUN" = 1 ]; then
    echo "DRY-RUN: $* (optional)"
    return 0
  fi
  "$@" >/dev/null 2>&1 || note "optional step skipped: $*"
}

# soft_fail MSG: a note in --dry-run (the probe ran on a machine that is not the VPS), a hard stop in a real run
soft_fail() {
  if [ "$DRY_RUN" = 1 ]; then
    note "$1 (dry-run continues; a real run refuses)"
    return 0
  fi
  die "$1"
}

# write_file PATH MODE CONTENT: atomic (temp file + rename), root-owned. Prints only the path and mode in --dry-run.
write_file() {
  local dest="$1" mode="$2" content="$3" tmp
  if [ "$DRY_RUN" = 1 ]; then
    echo "DRY-RUN: write $dest (mode $mode, $(printf '%s\n' "$content" | wc -l | tr -d ' ') lines)"
    return 0
  fi
  install -d -m 755 "$(dirname "$dest")"
  tmp="$(mktemp "$(dirname "$dest")/.apex-tmp.XXXXXX")"
  printf '%s\n' "$content" >"$tmp"
  chmod "$mode" "$tmp"
  chown root:root "$tmp"
  mv -f "$tmp" "$dest"
}

# ------------------------------------------------------------------------------------------------ fail-closed guards
refuse_armed_environment() {
  # Any *_ARMED variable in the calling shell that is not exactly 0 stops the run before anything changes.
  local name value
  while IFS='=' read -r name value; do
    case "$name" in
      *_ARMED)
        [ "$value" = "0" ] || die "$name is '$value' in this shell: unset it or set it to 0 (this bootstrap never arms anything)"
        ;;
    esac
  done < <(env)
}

check_os() {
  local id="" ver=""
  if [ -r /etc/os-release ]; then
    id="$(. /etc/os-release && printf '%s' "${ID:-}")"
    ver="$(. /etc/os-release && printf '%s' "${VERSION_ID:-}")"
  fi
  if [ "$id" = "ubuntu" ] && [ "$ver" = "24.04" ]; then
    note "OS: Ubuntu 24.04 LTS"
    return 0
  fi
  if [ "$DRY_RUN" = 1 ]; then
    note "OS: '${id:-unknown} ${ver:-}' is not Ubuntu 24.04 LTS (dry-run continues; a real run refuses)"
    return 0
  fi
  die "this bootstrap supports Ubuntu 24.04 LTS only (found '${id:-unknown} ${ver:-}')"
}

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
  # True only for a session we can PLACE: SSH from a Tailscale address, a real console terminal, or an explicit --console.
  # An empty SSH_CONNECTION alone proves nothing (sudo's env_reset strips it), so: fail closed.
  local client="${SSH_CONNECTION:-}" t peer
  if [ -n "$client" ]; then
    is_tailnet_ip "${client%% *}"
    return
  fi
  [ "$CONSOLE_ASSERTED" = 1 ] && return 0
  t="$(tty 2>/dev/null || true)"
  case "$t" in
    /dev/tty[0-9]*|/dev/ttyS*|/dev/hvc*) return 0 ;;
  esac
  peer="$(who -m 2>/dev/null | sed -n 's/.*(\([^)]*\)).*/\1/p' | head -1)"
  [ -n "$peer" ] && is_tailnet_ip "$peer"
}

tailscale_up() {
  ip link show tailscale0 >/dev/null 2>&1 && command -v tailscale >/dev/null 2>&1 && [ -n "$(tailscale ip -4 2>/dev/null || true)" ]
}

pinned_node_version() {
  # The single source of truth for the Node pin is mev_bot/setup_tokyo_vps.sh (sealed); read it, never retype it.
  [ -r "$TOKYO_SETUP" ] || return 0
  sed -n 's/^NODE_VERSION="\(v22\.[0-9]*\.[0-9]*\)"$/\1/p' "$TOKYO_SETUP" | head -1
}

# ------------------------------------------------------------------------------------------------ clock gate (chrony)
# Prints the absolute offset in seconds from `chronyc tracking` and succeeds only when it is below MAX_CLOCK_OFFSET_S and the
# leap status is Normal; at or above CLOCK_ALARM_OFFSET_S it still succeeds but raises an alarm. Used by the bootstrap and
# installed verbatim as /usr/local/sbin/apex-clock-gate. `--watch` (the 5-minute drift timer) never waits for sync, always
# writes the status file and exits 0 unless the offset is at or above the gate; it never stops or starts a service.
CLOCK_GATE_SCRIPT='#!/usr/bin/env bash
# APEX clock gate (written by deploy/stage1_7_vps_bootstrap.sh). Exit 0 only when chrony is synchronised with
# |System time offset| < 50 ms and leap status Normal; 5 ms or more is an alarm (journal at err priority + status file)
# that keeps nothing down. ExecStartPre of trading units; never used for HALT / FLATTEN paths.
# --watch: the runtime drift check of apex-clock-drift.timer (no waitsync; alarms only; stops nothing).
set -euo pipefail
max="${APEX_CLOCK_MAX_OFFSET_S:-0.050}"
alarm="${APEX_CLOCK_ALARM_OFFSET_S:-0.005}"
status="${APEX_CLOCK_DRIFT_STATUS:-/var/lib/apex/clock_drift.json}"
mode="gate"
[ "${1:-}" = "--watch" ] && mode="watch"
say_err() {
  echo "apex-clock-gate: $1" >&2
  command -v logger >/dev/null 2>&1 && logger -p user.err -t apex-clock-gate -- "$1" || true
}
record() {
  # $1 state (ok | alarm | blocked | unsynced), $2 offset or empty. Whole-or-nothing; a failure here never changes the verdict.
  local dir tmp
  dir="$(dirname "$status")"
  mkdir -p "$dir" 2>/dev/null || return 0
  tmp="$(mktemp "$dir/.clock_drift.XXXXXX" 2>/dev/null)" || return 0
  printf "{\"schema\":\"apex.clock_drift.v1\",\"at_utc\":\"%s\",\"mode\":\"%s\",\"state\":\"%s\",\"offset_s\":\"%s\",\"alarm_s\":\"%s\",\"gate_s\":\"%s\"}\n" \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$mode" "$1" "$2" "$alarm" "$max" >"$tmp" && chmod 644 "$tmp" && mv -f "$tmp" "$status" || rm -f "$tmp"
}
command -v chronyc >/dev/null 2>&1 || { say_err "chronyc missing"; record unsynced ""; exit 1; }
[ "$mode" = gate ] && { chronyc -n waitsync 30 "$max" 0 1 >/dev/null 2>&1 || true; }
out="$(chronyc -n tracking 2>/dev/null)" || { say_err "chronyc tracking failed"; record unsynced ""; exit 1; }
leap="$(printf "%s\n" "$out" | awk -F": " "/^Leap status/ {print \$2}")"
off="$(printf "%s\n" "$out" | awk -F": " "/^System time/ {split(\$2, a, \" \"); print a[1]}")"
[ "$leap" = "Normal" ] || { say_err "leap status \"$leap\" (not synchronised)"; record unsynced "$off"; exit 1; }
[ -n "$off" ] || { say_err "no System time offset"; record unsynced ""; exit 1; }
if ! awk -v o="$off" -v m="$max" "BEGIN { if (o < 0) o = -o; exit !(o < m) }"; then
  say_err "offset ${off}s >= ${max}s: trading services stay down"
  record blocked "$off"
  exit 1
fi
if awk -v o="$off" -v m="$alarm" "BEGIN { if (o < 0) o = -o; exit !(o >= m) }"; then
  say_err "ALARM offset ${off}s >= ${alarm}s (gate ${max}s): check chrony sources; nothing is stopped"
  record alarm "$off"
else
  echo "apex-clock-gate: offset ${off}s < ${alarm}s OK"
  record ok "$off"
fi'

clock_gate() {
  if [ "$DRY_RUN" = 1 ]; then
    echo "DRY-RUN: clock gate (chronyc tracking: leap Normal and |offset| < ${MAX_CLOCK_OFFSET_S}s before any trading service; alarm at ${CLOCK_ALARM_OFFSET_S}s)"
    return 0
  fi
  APEX_CLOCK_MAX_OFFSET_S="$MAX_CLOCK_OFFSET_S" APEX_CLOCK_ALARM_OFFSET_S="$CLOCK_ALARM_OFFSET_S" \
    APEX_CLOCK_DRIFT_STATUS="$CLOCK_DRIFT_STATUS" bash -c "$CLOCK_GATE_SCRIPT"
}

# ------------------------------------------------------------------------------------------------ system phase (root)
SYSCTL_CONTENT='# APEX low-latency trading profile (deploy/stage1_7_vps_bootstrap.sh). Timing knobs only.
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
# tcp_low_latency is a no-op on kernels >= 4.14 (Ubuntu 24.04 runs 6.8): the leading "-" lets systemd-sysctl skip it.
-net.ipv4.tcp_low_latency=1
net.ipv4.tcp_fastopen=3
net.ipv4.tcp_tw_reuse=1
net.core.rmem_max=16777216
net.core.wmem_max=16777216
net.core.netdev_max_backlog=16384'

# key=expected pairs verified after the profile is applied (tcp_low_latency is reported, not required)
readonly SYSCTL_REQUIRED=(
  "net.core.default_qdisc=fq"
  "net.ipv4.tcp_congestion_control=bbr"
  "net.ipv4.tcp_fastopen=3"
  "net.ipv4.tcp_tw_reuse=1"
  "net.core.rmem_max=16777216"
  "net.core.wmem_max=16777216"
  "net.core.netdev_max_backlog=16384"
)

CHRONY_CONF_CONTENT='# APEX chrony hardening (deploy/stage1_7_vps_bootstrap.sh)
# Step only during the first three updates, then slew; keep the RTC in sync; refuse to trust a single source.
makestep 0.1 3
rtcsync
minsources 2
maxupdateskew 100.0'

CHRONY_SOURCES_CONTENT='# APEX authenticated (NTS) time sources (deploy/stage1_7_vps_bootstrap.sh)
server time.cloudflare.com iburst nts
server nts.netnod.se iburst nts
server ptbtime1.ptb.de iburst nts'

FLEET_DROPIN_CONTENT='# APEX clock gate (deploy/stage1_7_vps_bootstrap.sh): the trading fleet does not start with a drifting clock.
# The Telegram kill switch and every HALT / FLATTEN path are deliberately NOT gated.
[Service]
ExecStartPre=/usr/local/sbin/apex-clock-gate'

# Runtime drift check (W62): the start gate alone never looks again once the fleet runs. Alarm only: it logs and writes
# /var/lib/apex/clock_drift.json; it never stops, restarts or halts anything (HALT / FLATTEN stay ungated and owner-driven).
CLOCK_DRIFT_SERVICE_CONTENT='# APEX runtime clock drift check (deploy/stage1_7_vps_bootstrap.sh). Alarm only; stops nothing.
[Unit]
Description=APEX clock drift check (alarm at 5 ms, gate 50 ms)
After=chrony.service

[Service]
Type=oneshot
# Exit 1 (>= 50 ms or unsynchronised) marks this oneshot failed in `systemctl --failed`: visible, and it stops nothing.
ExecStart=/usr/local/sbin/apex-clock-gate --watch'

CLOCK_DRIFT_TIMER_CONTENT='# APEX runtime clock drift check timer (deploy/stage1_7_vps_bootstrap.sh)
[Unit]
Description=APEX clock drift check every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
AccuracySec=10s

[Install]
WantedBy=timers.target'

SSHD_CONTENT='# APEX Stage 1-7 VPS hardening (deploy/stage1_7_vps_bootstrap.sh). First match wins: sorts before cloud-init 50-*.conf.
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PermitRootLogin no
PubkeyAuthentication yes
X11Forwarding no'

stage_env_stub() {
  # Header only: key NAMES as comments, never values. The owner fills values with sudoedit.
  local file="$1" stage keys
  case "$(basename "$file")" in
    mev-fleet.env)  stage="Stage 1 zero-capital fleet (deploy/fleet_supervisor.mjs via compose env_file)"
                    keys="per-bot hot gas-only operator keys and private RPC URLs" ;;
    mainnet.env)    stage="Stage 2 Hyperliquid mainnet (compose profile mainnet)"
                    keys="HL_MAINNET_ADDRESS, HL_MAINNET_AGENT_KEY (API agent wallet; never the master key)" ;;
    carry.env)      stage="Stage 2 cross-venue carry (apex/carry_exec)"
                    keys="carry pair venue credentials" ;;
    cex.env)        stage="Stage 3 CEX multi-venue perp / spot"
                    keys="APEX_BN_API_KEY, APEX_BN_API_SECRET and the Bybit / OKX / Coinbase trade-only keys" ;;
    mt5.env)        stage="Stage 4 IC Markets MT5 bridge"
                    keys="MT5 login, trading password, bridge shared secret" ;;
    deribit.env)    stage="Stage 5 Deribit options"
                    keys="trade-scope client id and client secret" ;;
    prediction.env) stage="Stage 6 prediction markets (Polymarket / Kalshi)"
                    keys="Polymarket L2 API credentials and signer, Kalshi key id and RSA key file path" ;;
    defi.env)       stage="Stage 7 DeFi active CLMM LP"
                    keys="hot LP operator key (own cap)" ;;
    telegram.env)   stage="Telegram phone kill switch (read-only /status, fail-closed /halt all)"
                    keys="APEX_TELEGRAM_BOT_TOKEN, APEX_TELEGRAM_OWNER_CHAT_ID" ;;
    *)              die "unknown stage env file $file" ;;
  esac
  printf '%s\n' \
    "# $file — $stage" \
    "# Root-owned, mode 600, created empty by deploy/stage1_7_vps_bootstrap.sh. Fill with: sudoedit $file" \
    "# Expected keys (names only): $keys" \
    "# Arming never belongs here: APEX_FLEET_LIVE_ARMED=0 and APEX_UNIVERSAL_FLEET_MASTER_ARMED=0 stay pinned by compose / systemd."
}

create_apex_etc() {
  local file
  local -a files
  if [ "$ROLE" = tokyo ]; then files=("${STAGE_ENV_FILES_TOKYO[@]}"); else files=("${STAGE_ENV_FILES_EU[@]}"); fi
  run install -d -m 700 -o root -g root "$APEX_ETC"
  run chown root:root "$APEX_ETC"
  run chmod 700 "$APEX_ETC"
  for file in "${files[@]}"; do
    if [ "$DRY_RUN" = 0 ] && [ -e "$file" ]; then
      # never overwrite an existing secret file: only re-assert its owner and mode
      [ -L "$file" ] && die "$file is a symlink: refusing to touch it"
      chown root:root "$file"
      chmod 600 "$file"
      note "kept existing $file (root:root, chmod 600 re-asserted)"
      continue
    fi
    run install -m 600 -o root -g root /dev/null "$file"
    if [ "$DRY_RUN" = 0 ]; then
      stage_env_stub "$file" >"$file"
    fi
    run chmod 600 "$file"
  done
}

apply_sysctl() {
  local pair key want got
  write_file "$MODULES_FILE" 644 "tcp_bbr"
  run modprobe tcp_bbr
  write_file "$SYSCTL_FILE" 644 "$SYSCTL_CONTENT"
  run systemctl restart systemd-sysctl
  [ "$DRY_RUN" = 1 ] && return 0
  for pair in "${SYSCTL_REQUIRED[@]}"; do
    key="${pair%%=*}"; want="${pair#*=}"
    got="$(sysctl -n "$key" 2>/dev/null || true)"
    [ "$got" = "$want" ] || die "sysctl $key is '$got', expected '$want' after applying $SYSCTL_FILE"
  done
  if sysctl -n net.ipv4.tcp_low_latency >/dev/null 2>&1; then
    note "net.ipv4.tcp_low_latency=$(sysctl -n net.ipv4.tcp_low_latency)"
  else
    note "net.ipv4.tcp_low_latency not present on this kernel (no-op since 4.14): skipped"
  fi
  note "low-latency sysctl profile active (fq + bbr, 16 MiB socket buffers, backlog 16384)"
}

setup_chrony() {
  write_file "$CHRONY_CONF" 644 "$CHRONY_CONF_CONTENT"
  write_file "$CHRONY_SOURCES" 644 "$CHRONY_SOURCES_CONTENT"
  # chrony replaces systemd-timesyncd on 24.04 (the package conflict may already have removed the unit)
  run_optional systemctl disable --now systemd-timesyncd.service
  run systemctl enable chrony.service
  run systemctl restart chrony.service
  write_file "$CLOCK_GATE_BIN" 755 "$CLOCK_GATE_SCRIPT"
  write_file "$FLEET_DROPIN_DIR/10-apex-clock-gate.conf" 644 "$FLEET_DROPIN_CONTENT"
  run install -d -m 755 "$(dirname "$CLOCK_DRIFT_STATUS")"
  write_file "$CLOCK_DRIFT_SERVICE" 644 "$CLOCK_DRIFT_SERVICE_CONTENT"
  write_file "$CLOCK_DRIFT_TIMER" 644 "$CLOCK_DRIFT_TIMER_CONTENT"
  run systemctl daemon-reload
  # The drift timer only reads chrony and writes a status file; enabling it starts no trading service.
  run systemctl enable --now apex-clock-drift.timer
}

create_apex_user() {
  if id -u "$APEX_USER" >/dev/null 2>&1; then
    note "user '$APEX_USER' exists"
    return 0
  fi
  run adduser --disabled-password --gecos "" "$APEX_USER"
}

harden_ssh_and_firewall() {
  if ! tailscale_up; then
    if [ "$DRY_RUN" = 1 ]; then
      echo "DRY-RUN: Tailscale is not up here; a real run leaves sshd/ufw untouched and exits 2"
      return 0
    fi
    echo "Tailscale is not up (no tailscale0). Install it from Tailscale's signed apt repository, run 'tailscale up', then rerun." >&2
    echo "sshd and ufw were NOT changed." >&2
    exit 2
  fi
  if ! in_tailnet_session; then
    if [ "$DRY_RUN" = 1 ]; then
      echo "DRY-RUN: this session is not on the tailnet or console; a real run refuses to touch sshd/ufw (no lockout)"
      return 0
    fi
    echo "Cannot place this session on the tailnet (100.64.0.0/10, fd7a:115c:a1e0::/48) or the console, so sshd/ufw were NOT changed." >&2
    echo "Reconnect over the tailnet and run: sudo --preserve-env=SSH_CONNECTION bash $0 --role $ROLE (provider console: add --console)" >&2
    exit 2
  fi
  local home
  home="$(getent passwd "$APEX_USER" | cut -d: -f6 || true)"
  if [ "$DRY_RUN" = 0 ]; then
    [ -n "$home" ] && [ -s "$home/.ssh/authorized_keys" ] \
      || die "$APEX_USER has no SSH key in $home/.ssh/authorized_keys: run mev_bot/setup_tokyo_vps.sh --bootstrap-system first (it copies the admin's keys)"
    grep -Eq '^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config\.d/\*\.conf' /etc/ssh/sshd_config \
      || die "/etc/ssh/sshd_config does not include sshd_config.d/*.conf: add the drop-in settings by hand"
  fi
  write_file "$SSHD_DROPIN" 644 "$SSHD_CONTENT"
  if [ "$DRY_RUN" = 0 ] && ! sshd -t; then
    rm -f "$SSHD_DROPIN"
    die "sshd -t rejected the drop-in: removed it, sshd unchanged"
  fi
  run systemctl reload-or-restart ssh
  # the tailnet SSH rule goes in FIRST, so there is no moment with SSH reachable on neither path
  run ufw allow in on tailscale0 to any port 22 proto tcp
  run ufw allow 41641/udp comment 'tailscale direct (WireGuard)'
  run ufw default deny incoming
  run ufw default allow outgoing
  if [ "$DRY_RUN" = 1 ]; then
    echo "DRY-RUN: ufw delete allow OpenSSH / 22/tcp (public SSH), then ufw --force enable"
  else
    ufw delete allow OpenSSH >/dev/null 2>&1 || true
    ufw delete allow 22/tcp >/dev/null 2>&1 || true
    ufw --force enable
  fi
}

system_phase() {
  if [ "$DRY_RUN" = 0 ] && [ "${EUID}" -ne 0 ]; then
    die "the system phase must run as root"
  fi
  export DEBIAN_FRONTEND=noninteractive

  step "[1/7] Packages (chrony, ufw, build toolchain, unattended security upgrades)"
  run apt-get update -y
  run apt-get install -y --no-install-recommends ca-certificates curl xz-utils git ufw unattended-upgrades \
    openssh-server chrony build-essential pkg-config libssl-dev jq
  run_optional systemctl enable --now unattended-upgrades

  step "[2/7] Low-latency kernel profile ($SYSCTL_FILE)"
  apply_sysctl

  step "[3/7] Chrony NTS clock sync + clock gate ($CLOCK_GATE_BIN, < 50 ms, alarm at 5 ms) + 5-minute drift timer"
  setup_chrony

  step "[4/7] Non-root '$APEX_USER' user"
  create_apex_user

  step "[5/7] Root-owned chmod 700 $APEX_ETC with one chmod 600 secret stub per stage (role $ROLE)"
  create_apex_etc

  step "[6/7] Clock check (trading services stay down until it passes)"
  if [ "$DRY_RUN" = 1 ]; then
    clock_gate
  elif ! clock_gate; then
    note "clock not yet within 50 ms (chrony may still be converging); the fleet unit's ExecStartPre gate keeps trading down"
  fi

  step "[7/7] sshd + ufw (tailnet / console sessions only)"
  harden_ssh_and_firewall

  cat <<NEXT

System bootstrap for role '$ROLE' complete. Nothing was armed, started or restarted except chrony, systemd-sysctl and sshd.
Next, as ${APEX_USER} from its checkout:   bash deploy/stage1_7_vps_bootstrap.sh --role $ROLE
Then fill only this host's stage files with sudoedit (names are listed in each file's header).
NEXT
}

# ------------------------------------------------------------------------------------------------ app phase (apex user)
require_tool() {
  local name="$1" hint="$2"
  if command -v "$name" >/dev/null 2>&1; then
    return 0
  fi
  if [ "$DRY_RUN" = 1 ]; then
    note "$name: missing here ($hint); a real run refuses"
    return 1
  fi
  die "$name is missing: $hint"
}

verify_docker() {
  if require_tool docker "install Docker Engine from Docker's signed apt repository (docs.docker.com/engine/install/ubuntu)"; then
    if [ "$DRY_RUN" = 1 ]; then
      echo "DRY-RUN: docker version && docker compose version"
    else
      docker version --format '{{.Server.Version}}' >/dev/null 2>&1 \
        || die "docker daemon unreachable for $(id -un): add it to the docker group from the console, or run compose as an admin"
      docker compose version >/dev/null 2>&1 || die "Docker Compose plugin missing: apt-get install docker-compose-plugin"
      note "docker $(docker version --format '{{.Server.Version}}') + $(docker compose version --short 2>/dev/null || echo compose)"
    fi
  fi
}

verify_node() {
  local pin have
  pin="$(pinned_node_version)"
  if require_tool node "run 'sudo --preserve-env=SSH_CONNECTION bash mev_bot/setup_tokyo_vps.sh --bootstrap-system' first"; then
    have="$(node -v)"
    if [ "$(printf '%s' "$have" | cut -d. -f1 | tr -d v)" != "$REQUIRED_NODE_MAJOR" ]; then
      soft_fail "node $have is not Node $REQUIRED_NODE_MAJOR"
    elif [ -n "$pin" ] && [ "$have" != "$pin" ]; then
      soft_fail "node $have differs from the sealed pin $pin (mev_bot/setup_tokyo_vps.sh)"
    else
      note "node $have (pin ${pin:-unknown})"
    fi
  fi
}

verify_python_and_venv() {
  if require_tool "$REQUIRED_PYTHON" "install Python 3.13 (e.g. 'uv python install 3.13' or a signed PPA you trust)"; then
    run "$REQUIRED_PYTHON" -m venv "$REPO_ROOT/.venv"
    run "$REPO_ROOT/.venv/bin/pip" install --only-binary :all: -r "$REPO_ROOT/deploy/requirements.txt" -c "$REPO_ROOT/requirements.lock"
  fi
}

build_rust() {
  if [ "$SKIP_BUILD" = 1 ]; then
    note "--skip-build: rust/apex-napi and rust/apex-core not built"
    return 0
  fi
  if require_tool cargo "install the Rust toolchain for $(id -un) with rustup (rustup.rs), then rerun"; then
    run cargo build --release --locked --manifest-path "$REPO_ROOT/rust/apex-napi/Cargo.toml"
    run cargo build --release --locked --manifest-path "$REPO_ROOT/rust/apex-core/Cargo.toml"
    local so="$REPO_ROOT/rust/apex-napi/target/release/libapex_napi.so"
    if [ "$DRY_RUN" = 1 ]; then
      echo "DRY-RUN: install -m 644 $so rust/apex-napi/apex_napi.node"
    else
      [ -f "$so" ] || die "cargo did not produce $so"
      install -m 644 "$so" "$REPO_ROOT/rust/apex-napi/apex_napi.node"
      note "rust/apex-napi/apex_napi.node built (Release); rust/apex-core built (Release)"
    fi
  fi
}

app_phase() {
  if [ "$DRY_RUN" = 0 ] && [ "${EUID}" -eq 0 ]; then
    die "refusing to build or run the app as root: rerun as ${APEX_USER}"
  fi
  step "[1/5] Docker Engine + Compose plugin"
  verify_docker
  step "[2/5] Node $REQUIRED_NODE_MAJOR (sealed pin from mev_bot/setup_tokyo_vps.sh)"
  verify_node
  step "[3/5] Python 3.13 .venv (locked wheels only)"
  verify_python_and_venv
  step "[4/5] Release builds: rust/apex-napi + rust/apex-core"
  build_rust
  step "[5/5] Clock gate + read-only preflight"
  if [ "$DRY_RUN" = 1 ]; then
    clock_gate
    echo "DRY-RUN: node deploy/preflight_stage1_7_vps.mjs --host $ROLE"
  else
    clock_gate || die "clock offset is not below 50 ms: do not start trading services"
    node "$REPO_ROOT/deploy/preflight_stage1_7_vps.mjs" --host "$ROLE"
  fi
  cat <<NEXT

App setup for role '$ROLE' complete. Everything is still disarmed (APEX_FLEET_LIVE_ARMED=0, APEX_UNIVERSAL_FLEET_MASTER_ARMED=0).
Copy the template:  install -m 600 deploy/env_templates/stage1_7_${ROLE}.env.example deploy/.env
Measure venue RTT:  node deploy/preflight_stage1_7_vps.mjs --host $ROLE --probe-rtt
NEXT
}

# ------------------------------------------------------------------------------------------------ main
while [ $# -gt 0 ]; do
  case "$1" in
    --role)
      [ $# -ge 2 ] || { usage >&2; exit 2; }
      ROLE="$2"; shift 2 ;;
    --role=*) ROLE="${1#--role=}"; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --console) CONSOLE_ASSERTED=1; shift ;;
    --skip-build) SKIP_BUILD=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

case "$ROLE" in
  tokyo|eu) ;;
  *) usage >&2; exit 2 ;;
esac

refuse_armed_environment
# pinned AFTER the check, so a non-zero value in the calling shell is refused rather than silently masked
readonly APEX_FLEET_LIVE_ARMED=0
readonly APEX_UNIVERSAL_FLEET_MASTER_ARMED=0
export APEX_FLEET_LIVE_ARMED APEX_UNIVERSAL_FLEET_MASTER_ARMED
echo "APEX Stage 1-7 VPS bootstrap: role=$ROLE dry_run=$DRY_RUN user=$(id -un 2>/dev/null || echo unknown)"
echo "Posture: APEX_FLEET_LIVE_ARMED=0 APEX_UNIVERSAL_FLEET_MASTER_ARMED=0 (pinned readonly above; never armed here)"
check_os

if [ "$DRY_RUN" = 1 ]; then
  echo "### system phase (root) ###"
  system_phase
  echo "### app phase (${APEX_USER}) ###"
  app_phase
  echo "DRY-RUN complete: nothing was changed."
elif [ "${EUID}" -eq 0 ]; then
  system_phase
else
  app_phase
fi
