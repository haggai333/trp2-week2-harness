#!/usr/bin/env bash
# Creates persistent systemd --user timers named trp2-rem-*. Times are Africa/Addis_Ababa.
set -euo pipefail
D=~/.config/systemd/user; mkdir -p "$D"
now=$(date +%s)
add() { # "YYYY-MM-DD HH:MM" "message"
  local when="$1" msg="$2"
  local ts; ts=$(TZ=Africa/Addis_Ababa date -d "$when" +%s)
  if (( ts <= now )); then echo "skip (past): $when $msg"; return; fi
  local name="trp2-rem-$(TZ=Africa/Addis_Ababa date -d "$when" +%m%d-%H%M)"
  cat > "$D/$name.service" <<S
[Unit]
Description=TRP2 reminder: $msg
[Service]
Type=oneshot
ExecStart=/usr/bin/notify-send -u critical -a TRP2 "TRP2 Week 2" "$msg"
S
  cat > "$D/$name.timer" <<T
[Unit]
Description=TRP2 reminder timer: $msg
[Timer]
OnCalendar=$when:00 Africa/Addis_Ababa
Persistent=false
[Install]
WantedBy=timers.target
T
  echo "added: $when  $msg"
  NAMES+=("$name.timer")
}
NAMES=()
add "2026-12-16 15:00" "Check health + contract + free contract-check run"
add "2026-12-16 15:55" "Tutorial 16:00"
add "2026-12-16 19:00" "GRADED RUN 1"
add "2026-12-16 21:00" "Last start for run 2"
add "2026-12-16 22:00" "SUBMIT AS FINAL"
add "2026-12-16 22:30" "Interim due 23:00"
add "2026-12-17 11:55" "Standup"
add "2026-12-17 13:25" "Tutorial #2"
add "2026-12-17 18:00" "NorthBridge: questions saved BEFORE Additional info?"
add "2026-12-18 09:00" "Friday scenario open"
add "2026-12-18 10:25" "Standup + Delivery presentation"
add "2026-12-18 18:00" "Expected decisions before AI runs?"
add "2026-12-19 10:00" "Freeze V2 before D2"
add "2026-12-19 18:00" "Docs match code? secret scan"
add "2026-12-19 20:00" "Submit everything"
add "2026-12-19 22:00" "1 hour left"
systemctl --user daemon-reload
systemctl --user enable --now "${NAMES[@]}" >/dev/null 2>&1
