# The lease device script as clients sent it before the waiting line and
# kinds. Frozen: it stands for clients that are not updated. Do not edit.
set -eu
action=$1 holder=$2 purpose=$3 seconds=$4 grace=$5 reason=$6 prevent_sleep=$7
shift 7
allow_sleep=0
if [ "${1-}" = allow_sleep=1 ]; then allow_sleep=1; shift; fi
legacy_paths=$*
lock=$HOME/.agent-kit-steamos-lease
info=$lock/info
mutex=$lock.mutex
log=$HOME/.agent-kit-steamos-lease.log
now=$(date +%s)
token=$$.$now
fresh='' owned='' pending_unit='' inhibit_failed=''
unit=agent-kit-steamos-lease-inhibit
cleanup() {
  if [ -n "$pending_unit" ]; then
    systemctl --user stop "$unit" >/dev/null 2>&1 || true
  fi
  if [ -n "$fresh" ]; then rm -rf -- "$lock"; fi
  if [ -n "$owned" ] && [ "$(cat "$mutex/owner" 2>/dev/null)" = "$token" ]
  then rm -rf -- "$mutex"
  fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
field() { sed -n "s/^$1=//p" "$info" 2>/dev/null | head -n 1; }
user_manager_available() {
  command -v systemctl >/dev/null 2>&1 &&
    systemctl --user show-environment >/dev/null 2>&1
}
inhibitor_active() {
  [ "$(systemctl --user is-active "$unit" 2>/dev/null)" = active ]
}
inhibitor_holds() {
  inhibitor_active && systemd-inhibit --list 2>/dev/null |
    awk '$1 == "agent-kit-steamos" { found=1 } END { exit !found }'
}
stop_inhibitor() {
  user_manager_available || return 0
  # A missing collected unit also returns nonzero from stop. Refuse only
  # if the unit is still active; never signal a PID from a lease record.
  if ! systemctl --user stop "$unit" >/dev/null 2>&1; then
    inhibitor_active && return 1
  fi
  return 0
}
inhibit_available() {
  command -v systemd-run >/dev/null 2>&1 &&
    command -v systemd-inhibit >/dev/null 2>&1 &&
    user_manager_available
}
start_inhibitor() {
  stop_inhibitor || return 1
  [ "$prevent_sleep" = true ] || return 0
  inhibit_available || return 0
  left=$(( $(field expires) - $(date +%s) ))
  [ "$left" -gt 0 ] || return 0
  # The user manager owns this process outside sshd's session scope, so
  # logind session cleanup cannot kill it. sleep bounds its lifetime.
  pending_unit=1
  systemd-run --user --unit="$unit" --collect --quiet \
    systemd-inhibit --what=sleep:idle --who=agent-kit-steamos \
    --why="steamos lease: $holder" --mode=block sleep "$left" \
    >/dev/null 2>&1 || return 1
  sleep 0.5
  inhibitor_holds || return 1
  pending_unit=''
  return 0
}
# state: free, broken (a lock without info: being taken, or left behind),
# active, expired (within grace) or reclaimable.
state() {
  if [ ! -d "$lock" ]; then echo free
  elif [ ! -f "$info" ]; then
    if [ -n "$(find "$lock" -maxdepth 0 -mmin +"$grace" 2>/dev/null)" ]; then
      echo reclaimable
    else
      echo broken
    fi
  else
    expires=$(field expires)
    case $expires in
      ''|*[!0-9]*) echo broken; return ;;
    esac
    if [ "$now" -lt "$expires" ]; then echo active
    elif [ "$now" -lt $((expires + grace * 60)) ]; then echo expired
    else echo reclaimable
    fi
  fi
}
legacy=''
for path in $legacy_paths; do
  if [ -e "$HOME/$path" ]; then legacy=$path; fi
done
# Only allow-sleep records use this observation; leave legacy reporting alone.
observe_allow_sleep() {
  allow_sleep_inhibit=unknown
  if user_manager_available; then
    observed=$(systemctl --user is-active "$unit" 2>/dev/null) && code=0 ||
      code=$?
    case "$observed:$code" in
      active:0) allow_sleep_inhibit=active ;;
      inactive:3|inactive:4|failed:3) allow_sleep_inhibit=inactive ;;
    esac
  fi
}
emit() {
  printf 'state=%s\nnow=%s\n' "$(state)" "$now"
  # Reads without the mutex may race a removal; a vanished file is free.
  sed 's/^/lease_/' "$info" 2>/dev/null || true
  if [ "$(field allow_sleep)" = 1 ]; then
    observe_allow_sleep
    echo "inhibit=$allow_sleep_inhibit"
  elif [ -n "$inhibit_failed" ]; then echo inhibit=failed
  elif inhibit_available && inhibitor_holds; then echo inhibit=active
  elif [ ! -d "$lock" ]; then echo inhibit=inactive
  elif [ "$prevent_sleep" != true ]; then echo inhibit=disabled
  elif ! inhibit_available; then echo inhibit=unavailable
  else echo inhibit=inactive
  fi
  for path in $legacy_paths; do
    if [ -e "$HOME/$path" ]; then
      printf 'legacy=%s\n' "$path"
      if [ -f "$HOME/$path/info" ]; then
        printf 'legacy_info=%s: %s\n' "$path" \
          "$(tr '\n' ' ' <"$HOME/$path/info" 2>/dev/null || true)"
      fi
    fi
  done
}
finish() {
  printf 'result=%s\n' "$1"
  emit
  case $1 in
    took|refreshed|reclaimed)
      if [ "$(field allow_sleep)" = 1 ]; then
        case $allow_sleep_inhibit in
          active)
            echo 'Warning: inhibitor is still active; lease taken but sleep' \
              'remains inhibited.' >&2
            exit 1 ;;
          unknown)
            echo 'Warning: cannot determine inhibitor state; lease taken but' \
              'sleep may remain inhibited.' >&2
            exit 1 ;;
        esac
      fi ;;
  esac
  exit "$2"
}
mine() { [ -f "$info" ] && [ "$(field holder)" = "$holder" ]; }
record() { printf '%s %s by=%s %s\n' "$now" "$1" "$holder" "$2" >>"$log"; }
lock_mutex() {
  if [ -n "$(find "$mutex" -maxdepth 0 -mmin +2 2>/dev/null)" ]; then
    stale=$(cat "$mutex/owner" 2>/dev/null || echo none)
    aside=$mutex.stale.$$
    if mv "$mutex" "$aside" 2>/dev/null; then
      if [ "$(cat "$aside/owner" 2>/dev/null || echo none)" = "$stale" ]
      then
        rm -rf -- "$aside"
      elif [ ! -e "$mutex" ]; then
        # Someone else's live mutex: put it back. If that fails it stays
        # aside for the sweep, never deleted while it may be in use.
        mv "$aside" "$mutex" 2>/dev/null || true
      fi
    fi
  fi
  mkdir "$mutex" 2>/dev/null || return 1
  owned=1
  printf '%s\n' "$token" >"$mutex/owner" || return 1
  # Leftovers of interrupted runs, once they are older than the grace.
  find "$HOME" -maxdepth 1 \( -name '.agent-kit-steamos-lease.removed.*' \
    -o -name '.agent-kit-steamos-lease.mutex.stale.*' \) \
    -mmin +"$grace" -exec rm -rf {} + 2>/dev/null || true
}
# remove_lock EVENT DETAIL: moves the lock aside in one rename, logs its
# info, then deletes it.
remove_lock() {
  stop_inhibitor || [ "$allow_sleep" = 1 ] || return 1
  aside=$lock.removed.$now.$$
  mv "$lock" "$aside" 2>/dev/null || return 1
  record "$1" "$2 $(tr '\n' ' ' <"$aside/info" 2>/dev/null || true)" ||
    true
  rm -rf -- "$aside"
}
write() {
  new=$lock/info.new.$$
  printf 'holder=%s\npurpose=%s\nstart=%s\nexpires=%s\n' \
    "$holder" "$purpose" "$1" "$((now + seconds))" >"$new" || return 1
  if [ "$allow_sleep" = 1 ] ||
      { mine && [ "$(field allow_sleep)" = 1 ]; }; then
    printf 'allow_sleep=1\n' >>"$new" || return 1
  fi
  mv -f "$new" "$info" || return 1
  if [ "$(field allow_sleep)" = 1 ]; then
    stop_inhibitor || true
    return 0
  fi
  if ! start_inhibitor; then
    inhibit_failed=1
    if [ -n "$pending_unit" ]; then
      systemctl --user stop "$unit" >/dev/null 2>&1 || true
    fi
  fi
  return 0
}
take_new() {
  mkdir "$lock" 2>/dev/null || return 1
  fresh=1
  write "$now" || return 1
  fresh=''
}
case $action in
  take)
    if [ -n "$legacy" ]; then finish legacy 1; fi
    lock_mutex || finish busy 1
    current=$(state)
    if [ "$current" = free ]; then
      take_new && finish took 0 || finish failed 1
    elif mine; then
      write "$(field start)" && finish refreshed 0 || finish failed 1
    elif [ "$current" = reclaimable ]; then
      remove_lock reclaimed '' || finish gone 1
      take_new && finish reclaimed 0 || finish failed 1
    fi
    finish held 1 ;;
  renew)
    lock_mutex || finish busy 1
    if mine; then
      write "$(field start)" && finish refreshed 0 || finish failed 1
    fi
    finish notmine 1 ;;
  release)
    lock_mutex || finish busy 1
    if [ ! -d "$lock" ]; then finish free 0; fi
    if mine; then
      remove_lock released '' && finish released 0
      finish gone 1
    fi
    finish notmine 1 ;;
  break)
    lock_mutex || finish busy 1
    if [ ! -d "$lock" ]; then finish free 0; fi
    remove_lock broken "reason=$reason" && finish broke 0
    finish gone 1 ;;
  check)
    if mine; then
      if [ "$(state)" = active ]; then finish ok 0; fi
      finish expired 1
    fi
    finish notmine 1 ;;
  show) finish shown 0 ;;
esac
