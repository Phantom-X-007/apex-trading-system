#!/bin/bash
# Run on the PC's shell from the repository root: bash state/app/deploy_v28.sh
# Expects state/app/incoming_v29.tgz, v29_before.md5, ops_note_1119.md, sec106.md, sec107.md beside it.
set -u
cd "$HOME/mnt/apex-trading-system" || exit 1
A=state/app
echo "== tarball"; md5sum "$A/incoming_v29.tgz" | grep -q e9d0791ddb4077bc81bc8f7a775c5c6c || { echo "tarball md5 wrong: stop"; exit 2; }
echo "== the files it replaces must be the versions it was built on"
bad=0
while read -r h f; do
  if [ "$h" = "d41d8cd98f00b204e9800998ecf8427e" ]; then
    [ -e "$f" ] && { echo "exists but should be new: $f"; bad=1; }
  else
    now=$(md5sum "$f" 2>/dev/null | cut -c1-32)
    [ "$now" = "$h" ] || { echo "changed on the PC since: $f ($now)"; bad=1; }
  fi
done < "$A/v29_before.md5"
[ $bad = 0 ] || { echo "stop: merge by hand"; exit 3; }
tar xzf "$A/incoming_v29.tgz" || exit 4
python3 -c "import ast,sys; [ast.parse(open(f).read()) for f in sys.argv[1:]]; print('syntax ok')" $(awk '{print $2}' "$A/v29_before.md5" | grep '\.py$') || exit 5
echo "== leg_exits must not have run before its suite was registered"
ls reports/research/leg_exits_* 2>/dev/null && echo "NOTE: leg_exits ran before 106/107 were appended: say so in the doc" || echo "leg_exits has not run"
cat "$A/ops_note_1119.md" "$A/sec106.md" "$A/sec107.md" >> docs/HL_EDGE.md
git add $(awk '{print $2}' "$A/v29_before.md5") docs/HL_EDGE.md
git -c user.name=theplugXE -c user.email=theplugxe@gmail.com commit -q -m "Determinism, SWEEP_SPLIT, exit_suite (279), vwap_ema (278), exit_learn (280), xyz_mm development-only; HL_EDGE 106-107 and the 19 Nov operations note

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
Claude-Session: https://claude.ai/code/session_01NPHR6jaGVNvPe1bzX8BL8F" && git log --oneline -1
echo "== owner's go 2026-11-19: switches"
echo "owner go 2026-11-19" > state/testnet/SWEEP_SPLIT
echo "owner go 2026-11-19" > state/testnet/EXCH_STOPS
ls state/testnet/SWEEP_SPLIT state/testnet/EXCH_STOPS
echo "== research queue (take-profit first)"
cat state/app/research_queue.txt 2>/dev/null
printf "exit_suite\nexit_learn\nvwap_ema\nxyz_mm\n" > state/app/research_queue.txt
ls reports/research/ | tail -5
echo "done: now in the app: mainnet.config {exch_stops:true}, testnet.restart, job research_queue, then tests_all and git_push"
