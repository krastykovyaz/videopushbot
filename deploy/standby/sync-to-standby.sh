#!/bin/bash
# Runs every 10 minutes from cron on the MAIN server. Pushes the bot's state, tokens
# and settings to the standby, plus a heartbeat saying whether the bot is running.
# The key may only write into the standby's incoming folder (rrsync -wo).
set -u
APP=/home/alex/videopushbot
STANDBY=videopushbot@2.26.22.251
KEY=$HOME/.ssh/videopushbot_standby
cd "$APP" || exit 1
printf '%s %s %s\n' "$(date +%s)" "$(systemctl is-active notebooklm-bot)" "$(git rev-parse --short HEAD)" > .standby_heartbeat
rsync -a --timeout=60 -e "ssh -i $KEY -o BatchMode=yes -o ConnectTimeout=20 -o StrictHostKeyChecking=accept-new" \
    .env client_secret_*.json youtube_token_*.pickle processed_*.json checker_last_run.json \
    daily_publish_count.json handled_messages.json last_upload.json .standby_heartbeat "$STANDBY:./" \
    || echo "$(date -Is) sync to standby failed" >&2
