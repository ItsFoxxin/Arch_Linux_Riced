#!/usr/bin/env bash
# Fox Den Midnight — supervised animated desktop wallpaper.
#
# One long-lived foreground supervisor PER HYPRLAND SESSION:
#   1. validates the session and scopes every lock/record to it,
#   2. takes the session lock (a duplicate start exits; an orphan from a
#      killed supervisor must finish terminating before a new one proceeds),
#   3. starts the static Hyprpaper fallback BEFORE monitor detection,
#   4. detects outputs with bounded retries and runs one worker per output;
#      each worker keeps one mpvpaper alive with bounded backoff and shuts
#      itself down if its supervisor disappears,
#   5. watches the compositor and shuts everything down if it goes away.
#
# Ownership is by recorded pid + process start time, never by process name.
# This script never calls pkill/killall.
#
# Usage: foxden-wallpaper.sh [run|status|stop|resolve|--help]
set -Eeuo pipefail

variant="${FOX_DEN_WALLPAPER_VARIANT:-max}"
asset_dir="${FOX_DEN_ASSET_DIR:-$HOME/Pictures/Wallpapers/FoxDen}"
max_failures="${FOX_DEN_WALLPAPER_MAX_FAILURES:-5}"
stable_seconds="${FOX_DEN_WALLPAPER_STABLE_SECONDS:-30}"
retry_delay="${FOX_DEN_WALLPAPER_RETRY_DELAY:-2}"
retry_cap="${FOX_DEN_WALLPAPER_RETRY_CAP:-30}"
watch_interval="${FOX_DEN_WALLPAPER_WATCH_INTERVAL:-2}"
compositor_failures="${FOX_DEN_WALLPAPER_COMPOSITOR_FAILURES:-3}"
detect_attempts="${FOX_DEN_WALLPAPER_DETECT_ATTEMPTS:-10}"
detect_delay="${FOX_DEN_WALLPAPER_DETECT_DELAY:-1}"
orphan_wait="${FOX_DEN_WALLPAPER_ORPHAN_WAIT:-10}"
resolver_timeout="${FOX_DEN_WALLPAPER_RESOLVER_TIMEOUT:-3}"
static_settle="${FOX_DEN_WALLPAPER_STATIC_SETTLE:-1}"
term_grace="${FOX_DEN_WALLPAPER_TERM_GRACE:-3}"
mpv_options="${FOX_DEN_WALLPAPER_MPV_OPTIONS:-no-audio --loop-file=inf}"

self="$(readlink -f -- "${BASH_SOURCE[0]}")"
self_name="foxden-wallpaper"
runtime_root=""   # set by init_runtime: <base>/<session id>
lockfd=""         # set once the session lock is held
max_worker_restarts="${FOX_DEN_WALLPAPER_MAX_WORKER_RESTARTS:-3}"

usage() {
    cat <<'USAGE'
Usage: foxden-wallpaper.sh [command]

  run       (default) supervise the wallpaper in the foreground
  status    report this session's supervisor and static-fallback state
  stop      ask this session's supervisor (verified by identity) to shut down
  resolve   print the video, static image and outputs it would use; starts nothing

Environment:
  FOX_DEN_ASSET_DIR              asset directory (default ~/Pictures/Wallpapers/FoxDen)
  FOX_DEN_WALLPAPER_VARIANT      max (default) | medium | minimal
  FOX_DEN_WALLPAPER_VIDEO        absolute video path (skips resolution)
  FOX_DEN_WALLPAPER_STATIC       absolute static image path
  FOX_DEN_WALLPAPER_OUTPUTS      space-separated outputs (skips monitor detection)
  FOX_DEN_ASSET_RESOLVER         path to assets/fetch-assets.sh, when installed
  FOX_DEN_WALLPAPER_MAX_FAILURES consecutive fast failures per output (5)
  FOX_DEN_WALLPAPER_WATCH_INTERVAL seconds between ownership/compositor checks (2)
  FOX_DEN_WALLPAPER_MAX_WORKER_RESTARTS restarts of a crashed per-output worker (3)
  FOX_DEN_WALLPAPER_RUNTIME_DIR  runtime base directory (default $XDG_RUNTIME_DIR/foxden-wallpaper).
                                 Must be absolute, free of symlinks and "..", owned by you, and either
                                 absent, empty or previously created by this script; anything else is refused.
USAGE
}

log() {
    printf '%s: %s\n' "$self_name" "$*" >&2
    if [[ -n "$runtime_root" && -d "$runtime_root" ]]; then
        printf '%s %s\n' "$(date +%H:%M:%S)" "$*" >>"$runtime_root/wallpaper.log" 2>/dev/null || true
    fi
}

die() { printf '%s: %s\n' "$self_name" "$1" >&2; exit "${2:-1}"; }

is_uint() { [[ "$1" =~ ^[0-9]+$ ]]; }
is_num() { [[ "$1" =~ ^[0-9]+(\.[0-9]+)?$ ]]; }
for setting in "$max_failures" "$stable_seconds" "$retry_delay" "$retry_cap" \
               "$compositor_failures" "$detect_attempts" "$resolver_timeout" "$max_worker_restarts"; do
    is_uint "$setting" || die "numeric setting expected, got: $setting" 2
done
for setting in "$watch_interval" "$detect_delay" "$orphan_wait" "$static_settle" "$term_grace"; do
    is_num "$setting" || die "numeric setting expected, got: $setting" 2
done
((max_failures >= 1 && compositor_failures >= 1 && detect_attempts >= 1)) \
    || die "failure/attempt limits must be at least 1" 2

case "$variant" in
    max|medium|minimal) ;;
    *) die "unknown variant: $variant (use max, medium or minimal)" 2 ;;
esac

# ---- process identity ---------------------------------------------------------
# A process is "the same" only if pid AND start time (clock ticks since boot,
# /proc/<pid>/stat field 22) match what was recorded, so a reused pid never
# matches. Zombies count as gone.
proc_stat_fields() { # pid -> sets stat_fields array (field 3 onward); returns 1 if absent
    local raw
    raw="$(cat -- "/proc/$1/stat" 2>/dev/null)" || return 1
    read -r -a stat_fields <<<"${raw##*) }"
}

proc_start() { local -a stat_fields; proc_stat_fields "$1" || return 1; printf '%s\n' "${stat_fields[19]}"; }

proc_alive() { # pid [expected start]
    local -a stat_fields
    proc_stat_fields "$1" || return 1
    [[ "${stat_fields[0]}" != Z && "${stat_fields[0]}" != X ]] || return 1
    [[ -z "${2:-}" || "${stat_fields[19]}" == "$2" ]]
}

rec_pid=""; rec_start=""
read_record() { # file -> rec_pid rec_start; returns 1 if missing/malformed
    rec_pid=""; rec_start=""
    [[ -f "$1" ]] || return 1
    read -r rec_pid rec_start <"$1" || true
    is_uint "${rec_pid:-x}" && is_uint "${rec_start:-x}"
}

write_record() { # file pid
    local start tmp
    start="$(proc_start "$2")" || return 1
    tmp="$1.tmp.$$"
    printf '%s %s\n' "$2" "$start" >"$tmp" && mv -f -- "$tmp" "$1"
}

# Terminate a process we own by recorded identity: TERM, then KILL after a grace
# period. Does nothing if the identity no longer matches.
terminate_owned() { # pid start
    local waited=0
    proc_alive "$1" "$2" || return 0
    kill -TERM "$1" 2>/dev/null || true
    while proc_alive "$1" "$2"; do
        if awk -v w="$waited" -v g="$term_grace" 'BEGIN { exit !(w >= g) }'; then
            proc_alive "$1" "$2" && kill -KILL "$1" 2>/dev/null || true
            return 0
        fi
        sleep 0.1
        waited="$(awk -v w="$waited" 'BEGIN { printf "%.1f", w + 0.1 }')"
    done
}

# Run a command with the session-lock descriptor closed, so a long-lived child can
# never keep the lock alive after the process that owns it has gone.
nolock() {
    if [[ -n "$lockfd" ]]; then "$@" {lockfd}>&-; else "$@"; fi
}

# Prints the HYPRLAND_INSTANCE_SIGNATURE in a process's environment.
# Returns 1 if the environment cannot be read, 2 if the variable is absent.
env_signature() { # pid
    local e found=""
    [[ -r "/proc/$1/environ" ]] || return 1
    while IFS= read -r -d '' e; do
        [[ "$e" == HYPRLAND_INSTANCE_SIGNATURE=* ]] && found="${e#*=}"
    done < <(cat -- "/proc/$1/environ" 2>/dev/null || true)
    [[ -n "$found" ]] || return 2
    printf '%s\n' "$found"
}

# Sanity check on top of the exact pid + start-time match: the program is mpvpaper
# (its comm, or one of its first two arguments for a wrapper/script launch).
is_mpvpaper() {
    local comm arg n=0
    comm="$(cat -- "/proc/$1/comm" 2>/dev/null || true)"
    [[ "$comm" == mpvpaper ]] && return 0
    while IFS= read -r -d '' arg; do
        [[ "$(basename -- "$arg")" == mpvpaper ]] && return 0
        ((++n < 2)) || break
    done < <(cat -- "/proc/$1/cmdline" 2>/dev/null || true)
    return 1
}

# A record may be stale or planted, so it is never trusted on its own. A recorded
# player is terminated only if pid + start time still match AND it is mpvpaper AND
# its environment names this Hyprland session.
owned_player_ok() { # pid start
    proc_alive "$1" "$2" || return 1
    is_mpvpaper "$1" || return 1
    [[ "$(env_signature "$1" 2>/dev/null || true)" == "$sid" ]]
}

terminate_recorded_player() { # record-file; always removes the record
    if read_record "$1"; then
        if owned_player_ok "$rec_pid" "$rec_start"; then
            log "stopping recorded mpvpaper pid $rec_pid"
            terminate_owned "$rec_pid" "$rec_start"
        elif proc_alive "$rec_pid" "$rec_start"; then
            log "recorded pid $rec_pid is not this session's mpvpaper; leaving it alone"
        fi
    fi
    rm -f -- "$1"
}

# ---- asset resolution ----------------------------------------------------------
# Role filename, then legacy filename. This table is only the fallback used when
# the asset resolver (assets/fetch-assets.sh) is not installed or unusable; it
# is not a second manifest and verifies nothing.
asset_names() { # id -> "role-name legacy-name"
    case "$1" in
        desktop-max)     echo "foxden-desktop-max.mp4 foxden_max_animation_wallpaper" ;;
        desktop-medium)  echo "foxden-desktop-medium.mp4 foxden_medium_animation_wallpaper" ;;
        desktop-minimal) echo "foxden-desktop-minimal.mp4 foxden_minimal_animation_wallpaper" ;;
        desktop-static)  echo "foxden-desktop-static.png foxden_static_wallpaper" ;;
        *) return 1 ;;
    esac
}

find_resolver() {
    local candidate
    for candidate in "${FOX_DEN_ASSET_RESOLVER:-}" "$(dirname -- "$self")/../../../../assets/fetch-assets.sh"; do
        [[ -n "$candidate" && -f "$candidate" && -x "$candidate" ]] && { printf '%s\n' "$candidate"; return 0; }
    done
    return 1
}

resolver_disabled=0
resolved=""
# Sets $resolved to an absolute readable file for asset id $1; returns 1 if none.
# Runs in the caller's shell (not a subshell) so one resolver timeout disables the
# resolver for the rest of the run instead of being paid once per asset.
resolve_asset() {
    local id="$1" resolver out_file rc name
    resolved=""
    if ((! resolver_disabled)) && resolver="$(find_resolver)"; then
        out_file="$(mktemp)"
        rc=0
        # Output goes to a file, not a pipe, so a stray grandchild cannot block us.
        nolock env FOX_DEN_ASSET_DIR="$asset_dir" timeout -k 1 "$resolver_timeout" "$resolver" --print-path "$id" \
            >"$out_file" 2>/dev/null </dev/null || rc=$?
        if ((rc == 124 || rc == 137)); then
            resolver_disabled=1
            log "asset resolver timed out after ${resolver_timeout}s; using filename lookup only"
        elif ((rc == 0)); then
            resolved="$(head -n 1 -- "$out_file")"
        fi
        rm -f -- "$out_file"
        if [[ "$resolved" == /* && -f "$resolved" && -r "$resolved" ]]; then
            return 0
        fi
        resolved=""
    fi
    for name in $(asset_names "$id"); do
        if [[ -f "$asset_dir/$name" && -r "$asset_dir/$name" ]]; then
            resolved="$asset_dir/$name"; return 0
        fi
    done
    return 1
}

video=""
static_image=""
resolve_static() {
    static_image="${FOX_DEN_WALLPAPER_STATIC:-}"
    if [[ -n "$static_image" ]]; then
        if [[ "$static_image" != /* || ! -f "$static_image" || ! -r "$static_image" ]]; then
            log "FOX_DEN_WALLPAPER_STATIC must be an absolute readable file; ignoring it"
            static_image=""
        fi
    elif resolve_asset desktop-static; then
        static_image="$resolved"
    fi
}
resolve_video() {
    video="${FOX_DEN_WALLPAPER_VIDEO:-}"
    if [[ -n "$video" ]]; then
        if [[ "$video" != /* || ! -f "$video" || ! -r "$video" ]]; then
            log "FOX_DEN_WALLPAPER_VIDEO must be an absolute readable file; ignoring it"
            video=""
        fi
    elif resolve_asset "desktop-$variant"; then
        video="$resolved"
    fi
}

# Hyprlang treats '#', '$', backslashes, quotes and newlines specially. No escaping
# syntax is assumed: only this conservative character set is written to a config.
static_path_safe() { [[ "$1" =~ ^/[A-Za-z0-9\ _.+/-]*$ ]]; }

# ---- session and runtime -----------------------------------------------------------
sid="${HYPRLAND_INSTANCE_SIGNATURE:-}"

check_session() {
    [[ -n "${XDG_RUNTIME_DIR:-}" && "$XDG_RUNTIME_DIR" == /* && -d "$XDG_RUNTIME_DIR" && -O "$XDG_RUNTIME_DIR" ]] \
        || die "XDG_RUNTIME_DIR is not set to a directory you own; not inside a user session" 2
    [[ -n "$sid" ]] || die "HYPRLAND_INSTANCE_SIGNATURE is not set; not inside Hyprland" 2
    [[ "$sid" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || die "unsafe HYPRLAND_INSTANCE_SIGNATURE; refusing to use it in a path" 2
    [[ -n "${WAYLAND_DISPLAY:-}" ]] || die "WAYLAND_DISPLAY is not set; no Wayland session" 2
}

runtime_base=""
runtime_magic="foxden-wallpaper-runtime-v1"
session_magic="foxden-wallpaper-session-v1"

marker_ok() { # file expected-content
    [[ -f "$1" && ! -L "$1" && -O "$1" ]] && [[ "$(head -c 128 -- "$1" 2>/dev/null)" == "$2" ]]
}

# Validate the runtime base. An override is accepted only when it cannot make this
# script touch anything it did not create: absolute, normalised (no "..", ".", or
# symlink components), owned by the user, and absent, empty, or already marked as
# a foxden-wallpaper runtime directory.
validate_runtime_base() { # base is_override
    local base="$1" override="$2" parent entries
    [[ "$base" == /* && "$base" != "/" ]] || die "runtime directory must be an absolute path other than /" 2
    case "$base/" in *"/../"*|*"/./"*|*"//"*) die "runtime directory must be normalised (no '..', '.' or '//')" 2 ;; esac
    [[ "$base" != "${HOME:-/nonexistent-home}" ]] || die "refusing to use the home directory as the runtime directory" 2
    if [[ -e "$base" || -L "$base" ]]; then
        [[ ! -L "$base" && -d "$base" && -O "$base" ]] || die "runtime directory is a symlink or not a directory you own: $base" 2
        if ((override)) && ! marker_ok "$base/.foxden-wallpaper-runtime" "$runtime_magic"; then
            entries="$(find "$base" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null || true)"
            [[ -z "$entries" ]] || die "refusing a non-empty runtime directory that this script did not create: $base" 2
        fi
    else
        parent="$(dirname -- "$base")"
        [[ -d "$parent" && -O "$parent" ]] || die "parent of the runtime directory must be an existing directory you own" 2
    fi
    if ((override)); then
        [[ "$(readlink -f -- "$base")" == "$base" ]] || die "runtime directory must not contain symlinks: $base" 2
    fi
}

init_runtime() { # sets runtime_root = <base>/<session>; creates it when $1 = create
    local override=0
    check_session
    if [[ -n "${FOX_DEN_WALLPAPER_RUNTIME_DIR:-}" ]]; then
        runtime_base="${FOX_DEN_WALLPAPER_RUNTIME_DIR%/}"; override=1
    else
        runtime_base="$XDG_RUNTIME_DIR/foxden-wallpaper"
    fi
    validate_runtime_base "$runtime_base" "$override"
    runtime_root="$runtime_base/$sid"
    if [[ "${1:-}" == create ]]; then
        [[ ! -L "$runtime_root" ]] || die "refusing a symlinked session directory" 2
        mkdir -p -- "$runtime_root/players"
        chmod 0700 -- "$runtime_base" "$runtime_root" "$runtime_root/players"
        [[ -e "$runtime_base/.foxden-wallpaper-runtime" ]] || printf '%s\n' "$runtime_magic" >"$runtime_base/.foxden-wallpaper-runtime"
        printf '%s %s\n' "$session_magic" "$sid" >"$runtime_root/.foxden-session"
    fi
}

# ---- monitors ----------------------------------------------------------------------
# Output names become mpvpaper positional arguments: they must start alphanumeric
# so they can never be read as options (and `--` is also passed).
output_re='^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$'
outputs=()

validate_override() {
    local name
    [[ -n "${FOX_DEN_WALLPAPER_OUTPUTS:-}" ]] || return 0
    for name in ${FOX_DEN_WALLPAPER_OUTPUTS}; do
        [[ "$name" =~ $output_re ]] || die "refusing unsafe output name: $name" 2
    done
}

try_detect() { # returns 1 when nothing usable was found (caller may retry)
    local raw name
    outputs=()
    if [[ -n "${FOX_DEN_WALLPAPER_OUTPUTS:-}" ]]; then
        raw="${FOX_DEN_WALLPAPER_OUTPUTS// /$'\n'}"
    else
        command -v hyprctl >/dev/null 2>&1 || die "hyprctl not found" 2
        command -v jq >/dev/null 2>&1 || die "jq not found (needed for monitor detection)" 2
        raw="$(nolock timeout 5 hyprctl -j monitors 2>/dev/null | jq -r '.[] | select((.disabled // false) | not) | .name' 2>/dev/null)" || raw=""
    fi
    while IFS= read -r name; do
        [[ -n "$name" ]] || continue
        if [[ "$name" =~ $output_re ]]; then
            outputs+=("$name")
        else
            log "ignoring output with an unsafe name"
        fi
    done <<<"$raw"
    ((${#outputs[@]}))
}

compositor_ok() {
    command -v hyprctl >/dev/null 2>&1 || return 0   # cannot check; do not guess
    nolock timeout 3 hyprctl -j monitors >/dev/null 2>&1
}

# ---- identity checks used by `stop` ------------------------------------------------
verify_supervisor() { # pid start -> 0 only for this session's real supervisor
    local pid="$1" start="$2" arg cwd resolved_arg script_ok=0 env_ok=0
    proc_alive "$pid" "$start" || return 1
    while IFS= read -r -d '' arg; do
        [[ "$(basename -- "$arg")" == "$self_name.sh" ]] || continue
        if [[ "$arg" != /* ]]; then
            cwd="$(readlink -- "/proc/$pid/cwd" 2>/dev/null)" || continue
            arg="$cwd/$arg"
        fi
        resolved_arg="$(readlink -f -- "$arg" 2>/dev/null || true)"
        [[ "$resolved_arg" == "$self" ]] && script_ok=1
    done < <(cat -- "/proc/$pid/cmdline" 2>/dev/null || true)
    [[ "$(env_signature "$pid" 2>/dev/null || true)" == "$sid" ]] && env_ok=1
    ((script_ok && env_ok)) && proc_alive "$pid" "$start"
}

# ---- subcommands that do not supervise --------------------------------------------
cmd="${1:-run}"
case "$cmd" in
    -h|--help|help) usage; exit 0 ;;
    resolve)
        validate_override
        resolve_static
        resolve_video
        try_detect || die "no enabled monitors detected" 1
        static_cfg="n/a"
        if [[ -n "$static_image" ]]; then
            if static_path_safe "$static_image"; then static_cfg="safe"; else static_cfg="unsafe-characters"; fi
        fi
        printf 'variant=%s\nvideo=%s\nstatic=%s\nstatic_config=%s\noutputs=%s\n' \
            "$variant" "${video:--}" "${static_image:--}" "$static_cfg" "${outputs[*]}"
        exit 0 ;;
    status|stop)
        init_runtime
        [[ -d "$runtime_root" ]] || { echo "not running"; [[ "$cmd" == status ]] && exit 3; exit 0; }
        exec {probe}>"$runtime_root/lock"
        if flock -n "$probe"; then
            echo "not running"; [[ "$cmd" == status ]] && exit 3; exit 0
        fi
        if ! read_record "$runtime_root/pid"; then
            [[ "$cmd" == status ]] && { echo "lock held but no valid supervisor record (previous instance shutting down?)"; exit 3; }
            die "no valid supervisor record; not signalling anything" 1
        fi
        if [[ "$cmd" == status ]]; then
            if verify_supervisor "$rec_pid" "$rec_start"; then
                echo "running (supervisor pid $rec_pid, session $sid)"
                echo "static fallback: $(cat -- "$runtime_root/static.state" 2>/dev/null || echo unknown)"
                tail -n 5 -- "$runtime_root/wallpaper.log" 2>/dev/null || true
                exit 0
            fi
            echo "lock held but the recorded supervisor is gone (orphan shutting down)"; exit 3
        fi
        verify_supervisor "$rec_pid" "$rec_start" \
            || die "recorded pid $rec_pid is not this session's supervisor (stale record or reused pid); not signalling it" 1
        kill -TERM "$rec_pid"
        for _ in $(seq 1 50); do
            proc_alive "$rec_pid" "$rec_start" || { echo "stopped"; exit 0; }
            sleep 0.1
        done
        die "supervisor $rec_pid did not stop within 5s" 1 ;;
    run) ;;
    *) usage >&2; die "unknown command: $cmd" 2 ;;
esac

# ---- run ---------------------------------------------------------------------------
validate_override
init_runtime create

# Tidy runtime directories left by other (finished) sessions. Only directories this
# script positively created are touched: the base must carry the runtime marker, and a
# session directory must be a real directory you own with a matching session marker, a
# regular lock file that nobody holds and that is not brand new. Only the files this
# script creates are removed; there is never a recursive delete.
tidy_other_sessions() {
    local dir name fd age
    marker_ok "$runtime_base/.foxden-wallpaper-runtime" "$runtime_magic" || return 0
    for dir in "$runtime_base"/*/; do
        dir="${dir%/}"; name="${dir##*/}"
        [[ "$name" != "$sid" && -d "$dir" && ! -L "$dir" && -O "$dir" ]] || continue
        [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || continue
        marker_ok "$dir/.foxden-session" "$session_magic $name" || continue
        [[ -f "$dir/lock" && ! -L "$dir/lock" && -O "$dir/lock" ]] || continue
        age=$(( $(date +%s) - $(stat -c %Y -- "$dir/lock" 2>/dev/null || echo 0) ))
        ((age >= 10)) || continue   # a session that is still starting up
        exec {fd}>>"$dir/lock"
        if flock -n "$fd"; then
            rm -f -- "$dir"/pid "$dir"/static.state "$dir"/wallpaper.log "$dir"/hyprpaper.conf \
                     "$dir"/.foxden-session "$dir"/lock
            [[ -L "$dir/players" ]] || rm -f -- "$dir"/players/*
            rmdir -- "$dir"/players "$dir" 2>/dev/null || true
        fi
        exec {fd}>&-
    done
}
tidy_other_sessions || true

exec {lockfd}>"$runtime_root/lock"
if ! flock -n "$lockfd"; then
    # Held by a live supervisor of this session, or by an orphan worker left by a
    # killed supervisor. Give a record that is merely being written a moment first.
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if read_record "$runtime_root/pid" && verify_supervisor "$rec_pid" "$rec_start"; then
            log "another supervisor is already running for this session; exiting"
            exit 0
        fi
        sleep 0.1
    done
    log "the lock is held but no live supervisor owns it; waiting up to ${orphan_wait}s for the previous instance to finish"
    flock -w "$orphan_wait" "$lockfd" || die "previous instance is still shutting down; not starting a duplicate" 1
fi
write_record "$runtime_root/pid" "$$" || die "cannot record supervisor identity" 1

children=(); child_out=(); child_state=(); worker_restarts=()
cleanup() {
    local i f
    trap - EXIT
    # Only workers still marked running, with a real pid: a finished worker's pid has
    # been reaped and may belong to someone else, and pid 0 would mean our own group.
    for i in "${!children[@]}"; do
        if [[ "${child_state[i]:-}" == run && "${children[i]}" =~ ^[1-9][0-9]*$ ]]; then
            kill -TERM "${children[i]}" 2>/dev/null || true
        fi
    done
    for i in "${!children[@]}"; do
        if [[ "${child_state[i]:-}" == run && "${children[i]}" =~ ^[1-9][0-9]*$ ]]; then
            wait "${children[i]}" 2>/dev/null || true
        fi
    done
    # Backstop: players recorded for this session that a worker could not stop.
    for f in "$runtime_root"/players/*; do
        if [[ -f "$f" ]]; then terminate_recorded_player "$f"; fi
    done
    rm -f -- "$runtime_root/pid"
}
trap cleanup EXIT
trap 'exit 0' TERM INT

# Players recorded by a previous instance of this session that outlived both its
# supervisor and its worker. Identity (pid + start time + program name) is verified.
reap_stale_players() {
    local f
    for f in "$runtime_root"/players/*; do
        if [[ -f "$f" ]]; then terminate_recorded_player "$f"; fi
    done
}
reap_stale_players

# ---- step 1: static fallback (before monitor detection) -----------------------------
static_state="not-started"
set_static_state() { static_state="$1"; printf '%s\n' "$1" >"$runtime_root/static.state"; }

# Classify every hyprpaper of this user by the Hyprland session in its environment.
hyprpaper_ours=0; hyprpaper_other=0; hyprpaper_unknown=0
scan_hyprpaper() {
    local pid sig rc
    hyprpaper_ours=0; hyprpaper_other=0; hyprpaper_unknown=0
    while IFS= read -r pid; do
        [[ "$pid" =~ ^[0-9]+$ ]] || continue
        proc_alive "$pid" || continue
        rc=0; sig="$(env_signature "$pid" 2>/dev/null)" || rc=$?
        if ((rc != 0)); then
            hyprpaper_unknown=$((hyprpaper_unknown + 1))      # environment unreadable or unset
        elif [[ "$sig" == "$sid" ]]; then
            hyprpaper_ours=$((hyprpaper_ours + 1))
        else
            hyprpaper_other=$((hyprpaper_other + 1))
        fi
    done < <(pgrep -u "$(id -u)" -x hyprpaper 2>/dev/null || true)
}

start_static() {
    local cfg i
    resolve_static
    if [[ -z "$static_image" ]]; then
        log "no static wallpaper found in $asset_dir; there is no static fallback"
        set_static_state "missing-image"; return 0
    fi
    if ! static_path_safe "$static_image"; then
        log "static image path has characters that are not safe to write into a Hyprpaper config; no static fallback (use a plain path under FOX_DEN_ASSET_DIR)"
        set_static_state "rejected-unsafe-path"; return 0
    fi
    command -v hyprpaper >/dev/null 2>&1 || { log "hyprpaper not installed; no static fallback"; set_static_state "hyprpaper-missing"; return 0; }
    scan_hyprpaper
    if ((hyprpaper_ours > 0)); then
        log "a hyprpaper belonging to this session already exists; leaving it untouched. It was not started by this supervisor and what it displays is not verified"
        set_static_state "existing-session-process-unverified"; return 0
    fi
    if ((hyprpaper_unknown > 0)); then
        log "a hyprpaper exists but its session cannot be determined; not starting another and not claiming a static fallback"
        set_static_state "existing-process-session-unknown"; return 0
    fi
    # Hyprpaper processes of other sessions (hyprpaper_other) are unrelated and are left alone.
    cfg="$runtime_root/hyprpaper.conf"
    printf 'splash = false\n\nwallpaper {\n\tmonitor =\n\tpath = %s\n\tfit_mode = cover\n}\n' "$static_image" >"$cfg"
    # Detached on purpose: it must outlive a stopped or failing video player.
    setsid -f hyprpaper --config "$cfg" {lockfd}>&- >/dev/null 2>&1 </dev/null || true
    for i in 1 2 3 4 5 6 7 8 9 10; do
        scan_hyprpaper
        ((hyprpaper_ours > 0)) && break
        sleep 0.2
    done
    sleep "$static_settle"   # hyprpaper exits quickly when it cannot load its config
    scan_hyprpaper
    if ((hyprpaper_ours > 0)); then
        log "hyprpaper started for this session and still running after ${static_settle}s; its display of $static_image is not verified"
        set_static_state "started-unverified"
    else
        log "hyprpaper did not stay running for this session; there is no static fallback"
        set_static_state "failed"
    fi
}
start_static

# ---- step 2: monitor detection with bounded retries ----------------------------------
attempt=1
until try_detect; do
    if ((attempt >= detect_attempts)); then
        log "no enabled monitors after $attempt attempts; static wallpaper only (state: $static_state)"
        exit 1
    fi
    log "monitor detection attempt $attempt/$detect_attempts found nothing; retrying"
    attempt=$((attempt + 1))
    sleep "$detect_delay"
done

resolve_video
if [[ -z "$video" ]]; then
    log "no desktop video found for variant '$variant' in $asset_dir; static wallpaper only (state: $static_state)"
    exit 0
fi
command -v mpvpaper >/dev/null 2>&1 || { log "mpvpaper not installed; static wallpaper only (state: $static_state)"; exit 0; }

# ---- step 3: one self-terminating worker per output ----------------------------------
sup_pid=$$
sup_start="$(proc_start "$$")"
worker_gave_up=10   # worker exit status meaning "player restart limit reached" (not a crash)

worker() { # runs in a background subshell; keeps the session lock descriptor open
    local out="$1" failures=0 delay="$retry_delay" player=0 pstart="" sleeper=0 began runtime
    local record="$runtime_root/players/$out"
    # shellcheck disable=SC2329  # invoked through the trap and the helpers below
    stop_worker() {
        if ((sleeper)); then kill -TERM "$sleeper" 2>/dev/null || true; fi
        if ((player)); then terminate_owned "$player" "$pstart"; fi
        rm -f -- "$record"
        exit 0
    }
    # Ownership is re-verified before every launch and at every polling step.
    owner_check() {
        if ! proc_alive "$sup_pid" "$sup_start"; then
            log "supervisor $sup_pid is gone; stopping worker for $out"
            stop_worker
        fi
    }
    # Sleep for $1 seconds in steps of at most the watch interval, checking
    # ownership before each step. The sleep child never holds the session lock.
    nap() {
        local remaining="$1" step
        while awk -v r="$remaining" 'BEGIN { exit !(r > 0) }'; do
            owner_check
            step="$(awk -v r="$remaining" -v w="$watch_interval" 'BEGIN { print (r < w ? r : w) }')"
            sleep "$step" {lockfd}>&- &
            sleeper=$!
            wait "$sleeper" 2>/dev/null || true
            sleeper=0
            remaining="$(awk -v r="$remaining" -v s="$step" 'BEGIN { print r - s }')"
        done
    }
    trap stop_worker TERM INT
    while :; do
        owner_check
        began=$SECONDS
        # The player must not inherit the lock: the worker alone holds it.
        mpvpaper --auto-stop --auto-mode FULL -o "$mpv_options" -- "$out" "$video" {lockfd}>&- </dev/null &
        player=$!
        pstart="$(proc_start "$player" || true)"
        if [[ -n "$pstart" ]]; then printf '%s %s\n' "$player" "$pstart" >"$record"; fi
        while proc_alive "$player" "$pstart"; do
            nap "$watch_interval"
        done
        wait "$player" 2>/dev/null || true
        player=0; rm -f -- "$record"
        runtime=$((SECONDS - began))
        if ((runtime >= stable_seconds)); then
            failures=0; delay="$retry_delay"
        fi
        failures=$((failures + 1))
        if ((failures >= max_failures)); then
            log "mpvpaper on $out failed $failures times in a row; giving up (static wallpaper remains)"
            exit "$worker_gave_up"
        fi
        log "mpvpaper on $out exited after ${runtime}s (failure $failures/$max_failures); restarting in ${delay}s"
        nap "$delay"
        delay=$((delay * 2)); if ((delay > retry_cap)); then delay="$retry_cap"; fi
    done
}

# child_state (run | finished) and worker_restarts (per output, independent of the player
# restart counters) run parallel to children.
spawn_worker() { # index
    worker "${child_out[$1]}" &
    children[$1]=$!
}
for out in "${outputs[@]}"; do
    child_out+=("$out"); children+=(0); child_state+=(run); worker_restarts+=(0)
    spawn_worker "$((${#children[@]} - 1))"
    log "supervising mpvpaper on $out with $video"
done

# ---- step 4: watch workers and compositor ------------------------------------------------
failed=0
bad=0
while :; do
    running=0
    for i in "${!children[@]}"; do
        [[ "${child_state[i]}" == run ]] || continue
        child="${children[i]}"
        if proc_alive "$child"; then
            running=$((running + 1)); continue
        fi
        rc=0; wait "$child" 2>/dev/null || rc=$?
        if ((rc == worker_gave_up)); then
            log "worker for ${child_out[i]} gave up after repeated player failures; static wallpaper remains"
            child_state[i]=finished; failed=1; continue
        fi
        # Unexpected worker exit: stop whatever player it left (by verified identity),
        # then replace the worker, a bounded number of times per output.
        log "worker for ${child_out[i]} exited unexpectedly (status $rc)"
        if [[ -f "$runtime_root/players/${child_out[i]}" ]]; then terminate_recorded_player "$runtime_root/players/${child_out[i]}"; fi
        if ((worker_restarts[i] < max_worker_restarts)); then
            worker_restarts[i]=$((worker_restarts[i] + 1))
            log "restarting the worker for ${child_out[i]} (${worker_restarts[i]}/$max_worker_restarts)"
            spawn_worker "$i"
            running=$((running + 1))
        else
            log "worker for ${child_out[i]} exceeded $max_worker_restarts restarts; leaving that output on the static wallpaper"
            child_state[i]=finished; failed=1
        fi
    done
    ((running > 0)) || break
    if compositor_ok; then
        bad=0
    else
        bad=$((bad + 1))
        if ((bad >= compositor_failures)); then
            log "compositor is not responding ($bad checks); shutting down wallpaper processes"
            exit 0
        fi
    fi
    sleep "$watch_interval" {lockfd}>&- &
    wait $! 2>/dev/null || true
done
if ((failed != 0)); then exit 1; fi
