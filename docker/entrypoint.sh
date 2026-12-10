#!/usr/bin/env bash
set -euo pipefail

cd /app

# `make run` mounts the host's working directory at /app, and the container runs as root, so every
# file that the session creates there (the .venv, logs, transcripts, call graphs and merged
# sources) would be owned by the host's root, which the host's user can neither modify nor
# delete. On exit, give each such file to the owner of /app. With rootless docker or podman,
# /app is owned by the container's root, which already maps to the host's user, and nothing is
# changed.
# shellcheck disable=SC2329
restore_ownership() {
  local owner
  owner="$(stat -c %u:%g /app)"
  if [ "$(id -u)" -eq 0 ] && [ "${owner%%:*}" -ne 0 ]; then
    find /app -xdev -user 0 -exec chown -h "$owner" {} + 2>/dev/null \
      || echo "entrypoint: could not give some files under /app to $owner" >&2
  fi
}
trap restore_ownership EXIT

if [ -f pyproject.toml ] && [ -f uv.lock ]; then
  uv sync --frozen
fi

export VIRTUAL_ENV=/app/.venv
export PATH=/app/.venv/bin:$PATH

# The command cannot be exec'ed, because the EXIT trap must run after it. But this shell is PID 1,
# which ignores any signal it has no handler for, and Bash defers a trapped signal until a
# foreground command finishes, so `docker stop` would never reach the command. Instead, run the
# command in the background, forward stop signals to it, and wait for it. A background command
# would read /dev/null and ignore SIGINT and SIGQUIT, so keep this shell's stdin and restore the
# default dispositions. A terminal already sends SIGINT and SIGQUIT to the command (which shares
# this shell's process group), so forward those only when there is no terminal.
env --default-signal=INT,QUIT "$@" <&0 &
child=$!
# A trapped signal makes `wait` return early, with 128 plus the signal's number rather than the
# command's status. A handler runs only after `wait` returns, so if the command still exists when
# the handler runs, `wait` was interrupted and must be repeated to collect the command's status;
# otherwise `wait` has already collected it. Check before forwarding the signal, which might make
# the command exit before any later check.
on_signal() {
  if kill -0 "$child" 2>/dev/null; then
    interrupted=1
    if [ -n "$1" ]; then
      kill -s "$1" "$child" 2>/dev/null || true
    fi
  fi
}
trap 'on_signal TERM' TERM
trap 'on_signal HUP' HUP
if [ -t 0 ]; then
  trap 'on_signal ""' INT QUIT
else
  trap 'on_signal INT' INT
  trap 'on_signal QUIT' QUIT
fi
while :; do
  interrupted=0
  status=0
  wait "$child" || status=$?
  [ "$interrupted" -eq 1 ] || break
done
# If a signal interrupted the last `wait` (which then returns a status above 128) and the command
# exited before `kill -0`, then `status` is not the command's. Wait again to collect the command's
# own status. If the last `wait` already collected it (for example, 143 when SIGTERM killed the
# command), then this `wait` fails with 127, and `status` is kept.
if [ "$status" -gt 128 ]; then
  final=0
  wait "$child" || final=$?
  [ "$final" -eq 127 ] || status=$final
fi
exit "$status"
