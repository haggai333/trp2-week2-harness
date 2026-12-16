#!/usr/bin/env bash
systemctl --user disable --now 'trp2-rem-*.timer' 2>/dev/null
rm -f ~/.config/systemd/user/trp2-rem-*.{timer,service}
systemctl --user daemon-reload; echo "TRP2 reminders removed"
