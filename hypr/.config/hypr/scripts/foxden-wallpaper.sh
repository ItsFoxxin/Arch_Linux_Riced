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
               "$compositor_failures" "$detect_attempts" "$resolver_timeout"; do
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
        FOX_DEN_ASSET_DIR="$asset_dir" timeout -k 1 "$resolver_timeout" "$resolver" --print-path "$id" \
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
init_runtime() { # sets runtime_root = <base>/<session>; creates it when $1 = create
    check_session
    runtime_base="${FOX_DEN_WALLPAPER_RUNTIME_DIR:-$XDG_RUNTIME_DIR/foxden-wallpaper}"
    [[ "$runtime_base" == /* ]] || die "runtime directory must be absolute" 2
    runtime_root="$runtime_base/$sid"
    if [[ "${1:-}" == create ]]; then
        [[ ! -L "$runtime_base" && ! -L "$runtime_root" ]] || die "refusing a symlinked runtime directory" 2
        mkdir -p -- "$runtime_root/players"
        chmod 0700 -- "$runtime_base" "$runtime_root" "$runtime_root/players"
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
        raw="$(timeout 5 hyprctl -j monitors 2>/dev/null | jq -r '.[] | select((.disabled // false) | not) | .name' 2>/dev/null)" || raw=""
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
    timeout 3 hyprctl -j monitors >/dev/null 2>&1
}

# ---- identity checks used by `stop` ------------------------------------------------
verify_supervisor() { # pid start -> 0 only for this session's real supervisor
    local pid="$1" start="$2" arg cwd resolved_arg e script_ok=0 env_ok=0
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
    while IFS= read -r -d '' e; do
        [[ "$e" == "HYPRLAND_INSTANCE_SIGNATURE=$sid" ]] && env_ok=1
    done < <(cat -- "/proc/$pid/environ" 2>/dev/null || true)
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

# Tidy runtime directories left by other (finished) sessions. A session whose lock
# is still held is never touched.
tidy_other_sessions() {
    local dir name fd
    for dir in "$runtime_base"/*/; do
        dir="${dir%/}"; name="${dir##*/}"
        [[ "$name" != "$sid" && -d "$dir" && ! -L "$dir" && -f "$dir/lock" ]] || continue
        [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || continue
        exec {fd}>"$dir/lock"
        if flock -n "$fd"; then
            # Only files this script creates; never a recursive delete.
            rm -f -- "$dir"/pid "$dir"/static.state "$dir"/wallpaper.log "$dir"/hyprpaper.conf "$dir"/players/* "$dir"/lock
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

children=(); child_out=()
cleanup() {
    local child f
    trap - EXIT
    for child in "${children[@]}"; do kill -TERM "$child" 2>/dev/null || true; done
    for child in "${children[@]}"; do wait "$child" 2>/dev/null || true; done
    # Backstop: players recorded for this session that a worker could not stop.
    for f in "$runtime_root"/players/*; do
        [[ -f "$f" ]] || continue
        if read_record "$f"; then terminate_owned "$rec_pid" "$rec_start"; fi
        rm -f -- "$f"
    done
    rm -f -- "$runtime_root/pid"
}
trap cleanup EXIT
trap 'exit 0' TERM INT

# Players recorded by a previous instance of this session that outlived both its
# supervisor and its worker. Identity (pid + start time + program name) is verified.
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

reap_stale_players() {
    local f
    for f in "$runtime_root"/players/*; do
        [[ -f "$f" ]] || continue
        if read_record "$f" && proc_alive "$rec_pid" "$rec_start"; then
            if is_mpvpaper "$rec_pid"; then
                log "stopping leftover mpvpaper pid $rec_pid from a previous instance"
                terminate_owned "$rec_pid" "$rec_start"
            fi
        fi
        rm -f -- "$f"
    done
}
reap_stale_players

# ---- step 1: static fallback (before monitor detection) -----------------------------
static_state="not-started"
set_static_state() { static_state="$1"; printf '%s\n' "$1" >"$runtime_root/static.state"; }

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
    if pgrep -u "$(id -u)" -x hyprpaper >/dev/null 2>&1; then
        log "a hyprpaper process already exists; leaving it untouched. It was not started by this supervisor and what it displays is not verified"
        set_static_state "existing-process-unverified"; return 0
    fi
    cfg="$runtime_root/hyprpaper.conf"
    printf 'splash = false\n\nwallpaper {\n\tmonitor =\n\tpath = %s\n\tfit_mode = cover\n}\n' "$static_image" >"$cfg"
    # Detached on purpose: it must outlive a stopped or failing video player.
    setsid -f hyprpaper --config "$cfg" {lockfd}>&- >/dev/null 2>&1 </dev/null || true
    for i in 1 2 3 4 5 6 7 8 9 10; do
        pgrep -u "$(id -u)" -x hyprpaper >/dev/null 2>&1 && break
        sleep 0.2
    done
    sleep "$static_settle"   # hyprpaper exits quickly when it cannot load its config
    if pgrep -u "$(id -u)" -x hyprpaper >/dev/null 2>&1; then
        log "hyprpaper started and still running after ${static_settle}s; its display of $static_image is not verified"
        set_static_state "started-unverified"
    else
        log "hyprpaper did not stay running; there is no static fallback"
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

worker() { # runs in a background subshell; keeps the session lock descriptor open
    local out="$1" failures=0 delay="$retry_delay" player=0 pstart="" sleeper=0 began runtime
    local record="$runtime_root/players/$out"
    # shellcheck disable=SC2329  # invoked through the trap below
    stop_worker() {
        ((sleeper)) && kill -TERM "$sleeper" 2>/dev/null || true
        ((player)) && terminate_owned "$player" "$pstart"
        rm -f -- "$record"
        exit 0
    }
    trap stop_worker TERM INT
    while :; do
        began=$SECONDS
        # The player must not inherit the lock: the worker alone holds it.
        mpvpaper --auto-stop --auto-mode FULL -o "$mpv_options" -- "$out" "$video" {lockfd}>&- </dev/null &
        player=$!
        pstart="$(proc_start "$player" || true)"
        [[ -n "$pstart" ]] && printf '%s %s\n' "$player" "$pstart" >"$record"
        while proc_alive "$player" "$pstart"; do
            if ! proc_alive "$sup_pid" "$sup_start"; then
                log "supervisor $sup_pid is gone; stopping mpvpaper on $out"
                stop_worker
            fi
            sleep "$watch_interval" &
            sleeper=$!
            wait "$sleeper" 2>/dev/null || true
            sleeper=0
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
            exit 1
        fi
        log "mpvpaper on $out exited after ${runtime}s (failure $failures/$max_failures); restarting in ${delay}s"
        sleep "$delay" &
        sleeper=$!
        wait "$sleeper" 2>/dev/null || true
        sleeper=0
        delay=$((delay * 2)); ((delay <= retry_cap)) || delay="$retry_cap"
    done
}

for out in "${outputs[@]}"; do
    worker "$out" &
    children+=("$!")
    child_out+=("$out")
    log "supervising mpvpaper on $out with $video"
done

# ---- step 4: watch workers and compositor ------------------------------------------------
failed=0
bad=0
live=("${children[@]}")
while ((${#live[@]})); do
    still=()
    for i in "${!live[@]}"; do
        child="${live[i]}"
        if proc_alive "$child"; then
            still+=("$child")
        else
            rc=0; wait "$child" 2>/dev/null || rc=$?
            ((rc == 0)) || failed=1
            # A worker that died abnormally may have left its player behind.
            for j in "${!children[@]}"; do
                if [[ "${children[j]}" == "$child" && -f "$runtime_root/players/${child_out[j]}" ]]; then
                    if read_record "$runtime_root/players/${child_out[j]}"; then terminate_owned "$rec_pid" "$rec_start"; fi
                    rm -f -- "$runtime_root/players/${child_out[j]}"
                fi
            done
        fi
    done
    live=("${still[@]}")
    ((${#live[@]})) || break
    if compositor_ok; then
        bad=0
    else
        bad=$((bad + 1))
        if ((bad >= compositor_failures)); then
            log "compositor is not responding ($bad checks); shutting down wallpaper processes"
            exit 0
        fi
    fi
    sleep "$watch_interval" &
    wait $! 2>/dev/null || true
done
((failed == 0)) || exit 1
