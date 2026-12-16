#!/usr/bin/env bash
# Fox Den Midnight — supervised animated desktop wallpaper.
#
# One long-lived foreground supervisor per Hyprland session:
#   1. verifies the Hyprland/Wayland session environment,
#   2. takes a single-instance lock (a second start exits quietly),
#   3. starts the static Hyprpaper fallback first (never kills an existing one),
#   4. runs one mpvpaper per enabled output on top of it, restarting a crashed
#      player with bounded backoff and giving up after repeated fast failures,
#      which leaves the static wallpaper in place.
# Only processes this script started are ever signalled, by pid; it never
# signals processes by name.
#
# Usage: foxden-wallpaper.sh [run|status|stop|resolve|--help]
set -Eeuo pipefail

variant="${FOX_DEN_WALLPAPER_VARIANT:-max}"
asset_dir="${FOX_DEN_ASSET_DIR:-$HOME/Pictures/Wallpapers/FoxDen}"
max_failures="${FOX_DEN_WALLPAPER_MAX_FAILURES:-5}"
stable_seconds="${FOX_DEN_WALLPAPER_STABLE_SECONDS:-30}"
retry_delay="${FOX_DEN_WALLPAPER_RETRY_DELAY:-2}"
retry_cap="${FOX_DEN_WALLPAPER_RETRY_CAP:-30}"
runtime_root="${FOX_DEN_WALLPAPER_RUNTIME_DIR:-${XDG_RUNTIME_DIR:-}/foxden-wallpaper}"
mpv_options="${FOX_DEN_WALLPAPER_MPV_OPTIONS:-no-audio --loop-file=inf}"

self="$(readlink -f -- "${BASH_SOURCE[0]}")"
self_name="foxden-wallpaper"

usage() {
    cat <<'USAGE'
Usage: foxden-wallpaper.sh [command]

  run       (default) supervise the wallpaper in the foreground
  status    report whether a supervisor is running
  stop      ask the running supervisor (only it) to shut down
  resolve   print the video, static image and outputs it would use; starts nothing

Environment:
  FOX_DEN_ASSET_DIR              asset directory (default ~/Pictures/Wallpapers/FoxDen)
  FOX_DEN_WALLPAPER_VARIANT      max (default) | medium | minimal
  FOX_DEN_WALLPAPER_VIDEO        explicit video path (skips resolution)
  FOX_DEN_WALLPAPER_STATIC       explicit static image path
  FOX_DEN_WALLPAPER_OUTPUTS      space-separated outputs (skips monitor detection)
  FOX_DEN_ASSET_RESOLVER         path to assets/fetch-assets.sh, when installed
  FOX_DEN_WALLPAPER_MAX_FAILURES consecutive fast failures before giving up (5)
USAGE
}

log() {
    printf '%s: %s\n' "$self_name" "$*" >&2
    if [[ -d "$runtime_root" ]]; then
        printf '%s %s\n' "$(date +%H:%M:%S)" "$*" >>"$runtime_root/wallpaper.log" 2>/dev/null || true
    fi
}

die() { printf '%s: %s\n' "$self_name" "$1" >&2; exit "${2:-1}"; }

is_uint() { [[ "$1" =~ ^[0-9]+$ ]]; }
for setting in "$max_failures" "$stable_seconds" "$retry_delay" "$retry_cap"; do
    is_uint "$setting" || die "numeric setting expected, got: $setting" 2
done
((max_failures >= 1)) || die "FOX_DEN_WALLPAPER_MAX_FAILURES must be at least 1" 2

case "$variant" in
    max|medium|minimal) ;;
    *) die "unknown variant: $variant (use max, medium or minimal)" 2 ;;
esac

# ---- asset resolution ----------------------------------------------------------
# Role filename, then legacy filename. This table is only the fallback used when
# the asset resolver (assets/fetch-assets.sh from the asset-distribution work) is
# not installed; it is not a second manifest and verifies nothing.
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

resolve_asset() { # id -> absolute readable file path, or return 1
    local id="$1" resolver path name
    if resolver="$(find_resolver)"; then
        # Resolution only: no network, no writes. Anything odd falls through.
        path="$(FOX_DEN_ASSET_DIR="$asset_dir" timeout 10 "$resolver" --print-path "$id" 2>/dev/null)" || path=""
        if [[ "$path" == /* && -f "$path" && -r "$path" ]]; then
            printf '%s\n' "$path"; return 0
        fi
    fi
    for name in $(asset_names "$id"); do
        if [[ -f "$asset_dir/$name" && -r "$asset_dir/$name" ]]; then
            printf '%s\n' "$asset_dir/$name"; return 0
        fi
    done
    return 1
}

video=""
static_image=""
pick_assets() {
    video="${FOX_DEN_WALLPAPER_VIDEO:-}"
    if [[ -n "$video" ]]; then
        [[ -f "$video" && -r "$video" ]] || video=""
    else
        video="$(resolve_asset "desktop-$variant" || true)"
    fi
    static_image="${FOX_DEN_WALLPAPER_STATIC:-}"
    if [[ -n "$static_image" ]]; then
        [[ -f "$static_image" && -r "$static_image" ]] || static_image=""
    else
        static_image="$(resolve_asset desktop-static || true)"
    fi
}

# ---- session and monitors --------------------------------------------------------
check_session() {
    [[ -n "${XDG_RUNTIME_DIR:-}" && -d "$XDG_RUNTIME_DIR" ]] || die "XDG_RUNTIME_DIR is not set; not inside a user session" 2
    [[ -n "${HYPRLAND_INSTANCE_SIGNATURE:-}" ]] || die "HYPRLAND_INSTANCE_SIGNATURE is not set; not inside Hyprland" 2
    [[ -n "${WAYLAND_DISPLAY:-}" ]] || die "WAYLAND_DISPLAY is not set; no Wayland session" 2
}

outputs=()
detect_outputs() {
    local raw name
    outputs=()
    if [[ -n "${FOX_DEN_WALLPAPER_OUTPUTS:-}" ]]; then
        raw="${FOX_DEN_WALLPAPER_OUTPUTS// /$'\n'}"
    else
        command -v hyprctl >/dev/null 2>&1 || die "hyprctl not found" 2
        command -v jq >/dev/null 2>&1 || die "jq not found (needed for monitor detection)" 2
        raw="$(hyprctl -j monitors 2>/dev/null | jq -r '.[] | select((.disabled // false) | not) | .name' 2>/dev/null)" || raw=""
    fi
    while IFS= read -r name; do
        [[ -n "$name" ]] || continue
        [[ "$name" =~ ^[A-Za-z0-9._:-]{1,64}$ ]] || die "refusing unsafe output name: $name" 2
        outputs+=("$name")
    done <<<"$raw"
    ((${#outputs[@]})) || die "no enabled monitors detected" 1
}

# ---- subcommands that do not supervise ------------------------------------------
cmd="${1:-run}"
case "$cmd" in
    -h|--help|help) usage; exit 0 ;;
    resolve)
        pick_assets
        detect_outputs
        printf 'variant=%s\nvideo=%s\nstatic=%s\noutputs=%s\n' "$variant" "${video:--}" "${static_image:--}" "${outputs[*]}"
        exit 0 ;;
    status|stop)
        [[ -d "$runtime_root" ]] || { echo "not running"; [[ "$cmd" == status ]] && exit 3; exit 0; }
        exec {probe}>"$runtime_root/lock"
        if flock -n "$probe"; then
            echo "not running"; [[ "$cmd" == status ]] && exit 3; exit 0
        fi
        pid="$(cat -- "$runtime_root/pid" 2>/dev/null || true)"
        if [[ "$cmd" == status ]]; then
            echo "running (supervisor pid ${pid:-unknown})"
            tail -n 5 -- "$runtime_root/wallpaper.log" 2>/dev/null || true
            exit 0
        fi
        is_uint "${pid:-x}" || die "no valid supervisor pid recorded" 1
        # Signal only a process that really is this script.
        is_supervisor=0
        while IFS= read -r -d '' arg; do
            [[ "$(basename -- "$arg")" == "$self_name.sh" ]] && is_supervisor=1
        done < <(cat -- "/proc/$pid/cmdline" 2>/dev/null || true)
        ((is_supervisor)) || die "pid $pid is not a $self_name supervisor; not signalling it" 1
        kill -TERM "$pid"
        for _ in $(seq 1 50); do
            # A zombie (exited, not yet reaped by its parent) counts as stopped.
            state="$(sed -n 's/^[^)]*) \(.\).*/\1/p' "/proc/$pid/stat" 2>/dev/null || true)"
            if [[ -z "$state" || "$state" == Z ]]; then echo "stopped"; exit 0; fi
            sleep 0.1
        done
        die "supervisor $pid did not stop within 5s" 1 ;;
    run) ;;
    *) usage >&2; die "unknown command: $cmd" 2 ;;
esac

# ---- run -------------------------------------------------------------------------
check_session
mkdir -p -- "$runtime_root"
chmod 0700 -- "$runtime_root"

exec {lockfd}>"$runtime_root/lock"
if ! flock -n "$lockfd"; then
    log "another supervisor is already running; exiting"
    exit 0
fi
printf '%s\n' "$$" >"$runtime_root/pid"

children=()
cleanup() {
    local child
    trap - EXIT
    for child in "${children[@]}"; do kill -TERM "$child" 2>/dev/null || true; done
    for child in "${children[@]}"; do wait "$child" 2>/dev/null || true; done
    rm -f -- "$runtime_root/pid"
}
trap cleanup EXIT
trap 'exit 0' TERM INT

pick_assets
detect_outputs

# Step 1: static fallback first, so a player failure never leaves a bare desktop.
start_static() {
    local cfg out
    [[ -n "$static_image" ]] || { log "no static wallpaper found in $asset_dir; skipping the Hyprpaper fallback"; return 0; }
    command -v hyprpaper >/dev/null 2>&1 || { log "hyprpaper not installed; no static fallback"; return 0; }
    if pgrep -u "$(id -u)" -x hyprpaper >/dev/null 2>&1; then
        log "hyprpaper already running; leaving it untouched"
        return 0
    fi
    cfg="$runtime_root/hyprpaper.conf"
    {
        printf 'splash = false\n\nwallpaper {\n\tmonitor =\n\tpath = %s\n\tfit_mode = cover\n}\n' "$static_image"
    } >"$cfg"
    # Detached on purpose: it must outlive a crashing or stopped video player.
    setsid -f hyprpaper --config "$cfg" {lockfd}>&- >/dev/null 2>&1 </dev/null || { log "could not start hyprpaper"; return 0; }
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        pgrep -u "$(id -u)" -x hyprpaper >/dev/null 2>&1 && { log "static fallback started: $static_image"; return 0; }
        sleep 0.2
    done
    log "hyprpaper did not report running; continuing"
}
start_static

if [[ -z "$video" ]]; then
    log "no desktop video found for variant '$variant' in $asset_dir; static wallpaper only"
    exit 0
fi
command -v mpvpaper >/dev/null 2>&1 || { log "mpvpaper not installed; static wallpaper only"; exit 0; }

# Step 2: one supervised mpvpaper per output.
supervise_output() { # runs in a background subshell
    local out="$1" failures=0 delay="$retry_delay" player=0 sleeper=0 began runtime
    exec {lockfd}>&-
    # shellcheck disable=SC2329  # invoked through the trap below
    stop_all() {
        ((player)) && kill -TERM "$player" 2>/dev/null || true
        ((sleeper)) && kill -TERM "$sleeper" 2>/dev/null || true
        exit 0
    }
    trap stop_all TERM INT
    while :; do
        began=$SECONDS
        mpvpaper --auto-stop --auto-mode FULL -o "$mpv_options" "$out" "$video" </dev/null &
        player=$!
        wait "$player" || true
        player=0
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
        wait "$sleeper" || true
        sleeper=0
        delay=$((delay * 2)); ((delay <= retry_cap)) || delay="$retry_cap"
    done
}

for out in "${outputs[@]}"; do
    supervise_output "$out" &
    children+=("$!")
    log "supervising mpvpaper on $out with $video"
done

failed=0
for child in "${children[@]}"; do
    wait "$child" 2>/dev/null || failed=1
done
((failed == 0)) || exit 1
