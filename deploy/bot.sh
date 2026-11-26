#!/usr/bin/env bash
set -eo pipefail

cd "$(dirname "$0")/.."
host=${VOICE_BOT_HOST:-ubuntu@51.20.53.78}
project=/home/ubuntu/voice_generation
ssh_options=(-o IdentitiesOnly=yes -i site.pem)
files=(
  telegram_bot.py billing.py bot_channels.py bot_menu.py bot_media.py
  sqs_rpc.py voice.py model_runtime.py linux_tts.py transcribe.py
  requirements-bot.txt
)

case "${1:-}" in
  "") options=() ;;
  --dry-run) options=(--dry-run) ;;
  *) echo "Usage: bash deploy/bot.sh [--dry-run]" >&2; exit 2 ;;
esac

rsync -ti --checksum --delay-updates "${options[@]}" \
  -e "ssh ${ssh_options[*]}" "${files[@]}" "$host:$project/"
if [[ ${1:-} == --dry-run ]]; then
  exit 0
fi

ssh "${ssh_options[@]}" "$host" "cd $project &&
  .venv/bin/python -m pip install -r requirements-bot.txt &&
  .venv/bin/python -c 'import telegram_bot' &&
  sudo -n systemctl restart voice-bot &&
  systemctl is-active voice-bot"
