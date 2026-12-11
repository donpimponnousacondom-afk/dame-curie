# Check that the bot container is healthy after "up". deploy.sh and rollback.sh source this file.
# It uses their D (Docker command) and account.

seat_problem() {
  # Print each reason why the seat is not healthy. No output means healthy.
  # Arguments: status, restart count, running revision, expected revision.
  [[ $1 == running ]] || echo "the status is '$1', not running"
  [[ $2 == 0 ]] || echo "the restart count is '$2', not 0"
  [[ $3 == "$4" ]] || echo "the revision is '$3', not '$4'"
}

check_seat() {
  # Print the state of the bot container. Return 1 when it is not healthy.
  local expected=$1 line status restarts revision started problem
  line=$("${D[@]}" inspect "$account-bot-1" --format \
    '{{.State.Status}} {{.RestartCount}} {{index .Config.Labels "org.opencontainers.image.revision"}} {{.State.StartedAt}}') ||
    { echo "STOP: cannot inspect $account-bot-1" >&2; return 1; }
  read -r status restarts revision started <<<"$line"
  echo "rev=$revision started=$started restarts=$restarts status=$status"
  problem=$(seat_problem "$status" "$restarts" "$revision" "$expected")
  [[ -z "$problem" ]] || { echo "STOP: the bot is not healthy: $problem" >&2; return 1; }
}
