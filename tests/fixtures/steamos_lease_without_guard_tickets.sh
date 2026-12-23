# The lease device script of the first clients with a line, whose waiting
# guards had no ticket. Frozen: do not edit.
set -eu
action=$1 holder=$2 purpose=$3 seconds=$4 grace=$5 reason=$6 prevent_sleep=$7
shift 7
allow_sleep=0 kind='' ticket='' order=''
while :; do
  case ${1-} in
    allow_sleep=1) allow_sleep=1 ;;
    kind=*) kind=${1#*=} ;;
    ticket=*) ticket=${1#*=} ;;
    order=*) order=${1#*=} ;;
    *) break ;;
  esac
  shift
done
legacy_paths=$*
lock=$HOME/.agent-kit-steamos-lease
info=$lock/info
mutex=$lock.mutex
log=$HOME/.agent-kit-steamos-lease.log
line=$HOME/.agent-kit-steamos-line
guards=$HOME/.agent-kit-steamos-guards
tab=$(printf '\t')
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
lease_kind() {
  known=$(field kind)
  if [ "${known:-$(cat "$lock/kind" 2>/dev/null)}" = timing ]; then echo timing
  else echo shared
  fi
}
available() { case $(state) in free|reclaimable) ;; *) return 1 ;; esac; }
# live DIRECTORY: names of the records that count, oldest first.
live() {
  [ -d "$1" ] || return 0
  names=$(find "$1" -type f ! -name '.*' ! -mmin +3 2>/dev/null) || return 1
  printf '%s\n' "$names" | sed 's|.*/||' | LC_ALL=C sort
}
show_records() {
  for name in $(live "$2"); do
    text=$(cat "$2/$name" 2>/dev/null) || continue
    printf '%s=%s\t%s\n' "$1" "$name" "$text"
  done
}
# The timing ticket whose turn it is: next in line for an available lease, or
# its holder has the lease already. It waits only for guarded commands, so no
# new one may start.
timing_next() {
  next=1
  waiters=$(live "$line") || return 0
  for name in $waiters; do
    IFS=$tab read -r a_kind a_order a_holder a_purpose \
      2>/dev/null <"$line/$name" || continue
    if [ "$a_kind" = timing ]; then
      if [ "$a_holder" = "$(field holder)" ]; then return 0; fi
      if [ -n "$next" ] && available; then return 0; fi
    fi
    next=''
  done
  return 1
}
timing_held() { ! available && [ "$(lease_kind)" = timing ]; }
# touch_record DIRECTORY: renew this client's record, if it is still there.
touch_record() {
  for path in "$1"/[0-9]*-"$ticket"; do
    [ -f "$path" ] && touch -c "$path" 2>/dev/null && [ -f "$path" ] &&
      return 0
  done
  return 1
}
gone() { [ -n "$ticket" ] && [ -e "$line/.gone-$ticket" ]; }
# add_record DIRECTORY: needs the mutex. A returning client names its order
# and so keeps its place.
add_record() {
  if gone; then finish cancelled 1; fi
  mkdir -p "$1" || return 1
  find "$1" -type f -mmin +3 -exec rm -f {} + 2>/dev/null || true
  if [ -z "$order" ]; then
    order=$now
    last=$(live "$1" | tail -n 1)
    last=${last%%-*}
    if [ -n "$last" ] && [ "$last" -ge "$order" ]; then
      order=$((last + 1))
    fi
  fi
  printf '%s\t%s\t%s\t%s\n' "${kind:-shared}" "$order" "$holder" \
    "$purpose" >"$1/.new.$$" || return 1
  mv -f "$1/.new.$$" "$1/$order-$ticket"
}
# out_of_turn: someone else's ticket is first in line.
out_of_turn() {
  waiters=$(live "$line") || return 0
  for name in $waiters; do
    if [ "${name#*-}" = "$ticket" ]; then return 1; fi
    # A ticket that just went away says nothing about those after it.
    IFS=$tab read -r a_kind a_order a_holder a_purpose \
      2>/dev/null <"$line/$name" || continue
    [ "$a_holder" != "$holder" ]
    return
  done
  return 1
}
# timing_blocked: this would start a timing lease, or revive an expired one,
# while guarded commands run. Clients may differ about the grace period, so
# only an active timing lease is its holder's to renew without a look.
timing_blocked() {
  wanted=$kind
  if mine; then
    if [ "$(state)" = active ] && [ "$(lease_kind)" = timing ]; then return 1
    fi
    wanted=${kind:-$(lease_kind)}
  fi
  [ "$wanted" = timing ] || return 1
  running=$(live "$guards") || return 0
  [ -n "$running" ]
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
  if [ -d "$lock" ]; then echo "kind=$(lease_kind)"; fi
  show_records line "$line"
  show_records guard "$guards"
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
  if [ -n "$owned" ]; then return 0; fi
  # The owner first, then the age: whoever took it in between differs.
  stale=$(cat "$mutex/owner" 2>/dev/null || echo none)
  if [ -n "$(find "$mutex" -maxdepth 0 -mmin +2 2>/dev/null)" ]; then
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
# save_lease: what `leave` puts back if this ticket's retake is cancelled. A
# repeated poll keeps the first copy.
save_lease() {
  case $ticket in "$(field ticket)"|"$(field retake)") return 0 ;; esac
  # Without an earlier ticket's mark, which this write drops as any other.
  { sed -e '/^kind=/d' -e '/^ticket=/d' -e '/^retake=/d' "$info" &&
    echo "kind=$(lease_kind)"; } >"$lock/before"
}
restore_lease() {
  [ -s "$lock/before" ] || return 1
  kind=$(sed -n 's/^kind=//p' "$lock/before")
  running=$(live "$guards") || running=unknown
  # A build may have started since the lease was made shared.
  if [ -n "$running" ] && [ "$(lease_kind)" = shared ]; then kind=shared; fi
  { sed '/^kind=/d' "$lock/before" && echo "kind=$kind"; } \
    >"$lock/info.new.$$" &&
    mv -f "$lock/info.new.$$" "$info" || return 1
  rm -f "$lock/before"
  copy_kind
  if [ "$(field allow_sleep)" = 1 ]; then stop_inhibitor || true
  else start_inhibitor || true
  fi
}
copy_kind() {
  [ -n "$kind" ] || return 0
  if [ "$(cat "$lock/kind" 2>/dev/null)" = "$kind" ]; then return 0; fi
  { printf '%s\n' "$kind" >"$lock/kind.new.$$" &&
    mv -f "$lock/kind.new.$$" "$lock/kind"; } || rm -f "$lock/kind" || true
}
write() {
  # The record names the ticket whose cleanup may undo it. Any later write,
  # also by a client of before the line, drops that mark.
  mark=''
  if [ -n "$ticket" ]; then
    if [ -n "$fresh" ] || [ "$(field ticket)" = "$ticket" ]; then mark=ticket
    else mark=retake
    fi
  fi
  if [ -z "$kind" ] && { [ -n "$(field kind)" ] || [ -f "$lock/kind" ]; }
  then kind=$(lease_kind)
  fi
  new=$lock/info.new.$$
  printf 'holder=%s\npurpose=%s\nstart=%s\nexpires=%s\n' \
    "$holder" "$purpose" "$1" "$((now + seconds))" >"$new" || return 1
  if [ -n "$kind" ]; then
    printf 'kind=%s\n' "$kind" >>"$new" || return 1
  fi
  if [ -n "$mark" ]; then
    printf '%s=%s\n' "$mark" "$ticket" >>"$new" || return 1
  fi
  if [ "$allow_sleep" = 1 ] ||
      { mine && [ "$(field allow_sleep)" = 1 ]; }; then
    printf 'allow_sleep=1\n' >>"$new" || return 1
  fi
  mv -f "$new" "$info" || return 1
  copy_kind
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
    if [ -n "$ticket" ]; then
      if [ -z "$kind" ] && mine && [ "$(lease_kind)" = timing ]; then
        kind=timing
      fi
      # Waiting takes no mutex, so it makes nobody else's command busy.
      if ! touch_record "$line"; then
        lock_mutex || finish busy 1
        add_record "$line" || finish failed 1
      fi
      if ! mine; then
        if ! available; then finish held 1; fi
        if out_of_turn; then finish line 1; fi
      fi
    fi
    lock_mutex || finish busy 1
    if gone; then finish cancelled 1; fi
    current=$(state)
    if ! mine; then
      if ! available; then finish held 1; fi
      if out_of_turn; then finish line 1; fi
    fi
    if timing_blocked; then finish guarded 1; fi
    if [ -n "$ticket" ]; then
      rm -f -- "$line"/[0-9]*-"$ticket"
      if mine; then save_lease || finish failed 1; fi
    fi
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
      if timing_blocked; then finish guarded 1; fi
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
  guard)
    # Without a ticket this only looks; with one it registers a command.
    if timing_held; then finish timing 1; fi
    if [ -n "$ticket" ]; then
      # A repeated call, after a lost reply, finds its own record.
      if touch_record "$guards"; then finish clear 0; fi
      if timing_next; then finish timing 1; fi
      lock_mutex || finish busy 1
      if timing_held || timing_next; then finish timing 1; fi
      add_record "$guards" || finish failed 1
    fi
    finish clear 0 ;;
  beat)
    if ! touch_record "$guards"; then
      lock_mutex || finish busy 1
      add_record "$guards" || finish failed 1
    fi
    finish beating 0 ;;
  leave)
    # Undo whatever this ticket did, including a lease it won unnoticed. A
    # call still under way either holds the mutex or will find the mark.
    mkdir -p "$line" && : >"$line/.gone-$ticket" || finish failed 1
    rm -f -- "$line"/[0-9]*-"$ticket" "$guards"/[0-9]*-"$ticket"
    lock_mutex || finish busy 1
    rm -f -- "$line"/[0-9]*-"$ticket" "$guards"/[0-9]*-"$ticket"
    if [ "$(field ticket)" = "$ticket" ]; then
      remove_lock released 'its waiting take ended' || finish gone 1
    elif [ "$(field retake)" = "$ticket" ]; then
      restore_lease || finish failed 1
    fi
    find "$line" -type f -mmin +3 -exec rm -f {} + 2>/dev/null || true
    finish left 0 ;;
esac
