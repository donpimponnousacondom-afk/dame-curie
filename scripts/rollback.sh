#!/bin/bash
# Restore the live seat from a backup folder that scripts/deploy.sh wrote.
# The script restores each file the folder holds: compose.yaml, instance.py, deploy.env, bot.env,
# bot_control.json, and dame-curie-rag*.db when present. The current files go to a new rollback folder first.
# deploy.env holds APP_IMAGE, so the old image comes back with it. The /opt source export is not restored;
# run scripts/deploy.sh <old tag> for that.
# Checks and copies that can run while the bot runs come before the stop. A failure there changes nothing.
# Usage: scripts/rollback.sh <backup folder>
set -uo pipefail
backup=${1:?usage: $0 <backup folder>}
account=dame-curie
uid=$(id -u "$account") || exit 1
source "$(dirname "$0")/seat_health.sh" || exit 1
D=(sudo -n runuser -u "$account" -- env XDG_RUNTIME_DIR="/run/user/$uid" docker --host "unix:///run/user/$uid/docker.sock")
I=(sudo -n -H -u "$account" -- /opt/dame-curie/.venv/bin/python -I -B /opt/dame-curie/scripts/instance.py "$account")
data=/srv/dame-curie/data
names=(compose.yaml instance.py deploy.env bot.env bot_control.json)
targets=(/opt/dame-curie/compose.yaml /opt/dame-curie/scripts/instance.py /srv/dame-curie/deploy.env
  /srv/dame-curie/config/bot.env "$data/bot_control.json")
state=""
restored=()
fail() {
  echo "STOP: $1" >&2
  if [[ -n "$state" ]]; then
    echo "$state Restored: ${restored[*]:-nothing}. The state from before the rollback is in $keep." >&2
    echo "Start the bot with: ${I[*]} up" >&2
  fi
  exit 1
}

echo "=== $(date -u +%FT%TZ) rollback from $backup"
sudo -n test -f "$backup/deploy.env" || fail "$backup/deploy.env is missing"
db=$(sudo -n find "$backup" -maxdepth 1 -name 'dame-curie-rag*.db' -printf '%f\n') || fail "cannot list $backup"
[[ "$db" != *$'\n'* ]] || fail "$backup holds more than one database: ${db//$'\n'/, }"
links=$(sudo -n find "$backup" "${targets[@]}" -maxdepth 1 -type l) || fail "cannot read $backup or a live file"
[[ -z "$links" ]] || fail "the rollback does not follow links: ${links//$'\n'/, }"
image=$(sudo -n sed -n 's/^APP_IMAGE=//p' "$backup/deploy.env") || fail "cannot read APP_IMAGE in $backup/deploy.env"
revision=$("${D[@]}" image inspect "$image" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}') ||
  fail "the image '$image' of the backup is not present"
keep=/var/backups/dame-curie-v2-recovery/rollback-$(date -u +%Y%m%dT%H%M%SZ)
sudo -n install -d -m 0700 "$keep" || fail "cannot create $keep"
modes=()
for target in "${targets[@]}"; do
  modes+=("$(sudo -n stat -c '%u %g %a' "$target")") || fail "cannot read the owner and mode of $target"
done
sudo -n cp -a "${targets[@]}" "$keep/" || fail "cannot copy the current files to $keep"

stop=$("${I[@]}" stop 2>&1) || { tail -2 <<<"$stop"; fail "instance.py stop failed; nothing was restored; check whether the bot runs"; }
tail -2 <<<"$stop"
state="The bot is stopped."
# The bot writes these files. The copy from before the stop can be old.
sudo -n cp -a "$data/bot_control.json" "$keep/" || fail "cannot copy bot_control.json to $keep"
if [[ -n "$db" ]]; then
  sudo -n find "$data" -maxdepth 1 -name 'dame-curie-rag.db*' -exec cp -a -t "$keep" {} + || fail "cannot copy the database to $keep"
fi
echo "current state kept in $keep"

for i in "${!names[@]}"; do
  sudo -n test -f "$backup/${names[i]}" || continue
  # The bot can make a link in its data folder. install -T and mv -T replace a link; they never follow it.
  read -r owner group mode <<<"${modes[i]}"
  sudo -n install -T -o "$owner" -g "$group" -m "$mode" "$backup/${names[i]}" "${targets[i]}" || fail "cannot restore ${targets[i]}"
  restored+=("${targets[i]}")
  echo "restored ${targets[i]}"
done
if [[ -n "$db" ]]; then
  sudo -n install -T -o "$account" -g "$account" -m 0600 "$backup/$db" "$data/rollback-new.db" || fail "cannot copy $db to $data"
  sudo -n rm -f "$data/dame-curie-rag.db-wal" "$data/dame-curie-rag.db-shm" || fail "cannot remove the old database journal"
  # A rollback folder can hold the journal of its database, with rows that are not in the database file.
  if sudo -n test -f "$backup/$db-wal"; then
    sudo -n install -T -o "$account" -g "$account" -m 0600 "$backup/$db-wal" "$data/dame-curie-rag.db-wal" || fail "cannot restore the database journal"
  fi
  sudo -n mv -fT "$data/rollback-new.db" "$data/dame-curie-rag.db" || fail "cannot restore the database"
  restored+=("$data/dame-curie-rag.db")
  echo "restored $data/dame-curie-rag.db"
fi
sudo -n -u "$account" grep '^APP_IMAGE=' /srv/dame-curie/deploy.env
state="The bot is stopped or does not run correctly."
up=$("${I[@]}" up 2>&1) || { tail -3 <<<"$up"; fail "instance.py up failed"; }
tail -3 <<<"$up"
sleep 25
check_seat "$revision" || fail "the health check failed"
echo "=== rollback done; the state from before the rollback is in $keep"
