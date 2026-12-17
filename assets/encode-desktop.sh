#!/usr/bin/env bash
# Fox Den Midnight — optional silent 1080p desktop wallpaper encode.
#
# Produces a new, audio-free H.264 file sized for a 1920x1080 panel. The input
# is only read; the output must be a different path and an existing output is
# never overwritten unless --force is given. The result is written to a
# temporary file and installed after it is probed.
#
# Output protection: the output must be a new or existing regular file that is
# not a symlink, not a manifest asset or legacy alias (by name or by identity),
# and not the input. --force replaces only such a derived file. Scaling covers
# the target and CENTER-CROPS any excess, so a non-16:9 source loses its edges.
#
# The destination is checked before encoding AND again immediately before
# installation, because the encode can take a long time:
#   * without --force the result is installed with an atomic no-clobber
#     operation (fsop.py noclobber), so an output another process created in
#     the meantime is kept and the run fails with status 2;
#   * with --force the destination is revalidated and then swapped out only if it
#     is still the file that was validated (fsop.py swap); a symlink, directory or
#     protected-asset alias that appeared meanwhile is refused.
# Supported model: a trusted, user-controlled output directory. A same-user
# process rewriting that directory at will is out of scope; a microsecond window
# remains on filesystems without renameat2 EXCHANGE.
set -Eeuo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
manifest="$script_dir/manifest.toml"
dir="${FOX_DEN_ASSET_DIR:-$HOME/Pictures/Wallpapers/FoxDen}"
input=""
output=""
width=1920
height=1080
crf=20
force=0

usage() {
    cat <<'USAGE'
Usage: assets/encode-desktop.sh [--input FILE] [--output FILE] [options]

  --input FILE    Source video (default: foxden-desktop-max.mp4, or the legacy
                  foxden_max_animation_wallpaper, in $FOX_DEN_ASSET_DIR)
  --output FILE   Result (default: foxden-desktop-max-1080p.mp4 beside the input).
                  Never a symlink, directory, system path or manifest asset name.
  --size WxH      Output size (default 1920x1080)
  --crf N         x264 quality 14-30 (default 20; lower is larger)
  --force         Replace an existing derived output (regular file only)

Scaling covers the target size and center-crops the excess (no letterbox bars).
USAGE
}
die() { printf 'encode-desktop: %s\n' "$*" >&2; exit 2; }

while (($#)); do
    case "$1" in
        --input) shift; (($#)) || die "--input needs a file"; input="$1" ;;
        --output) shift; (($#)) || die "--output needs a file"; output="$1" ;;
        --size) shift; (($#)) || die "--size needs WxH"
                [[ "$1" =~ ^([0-9]{3,5})x([0-9]{3,5})$ ]] || die "invalid size: $1"
                width="${BASH_REMATCH[1]}"; height="${BASH_REMATCH[2]}" ;;
        --crf) shift; (($#)) || die "--crf needs a number"; crf="$1" ;;
        --force) force=1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
    shift
done

[[ "$crf" =~ ^[0-9]+$ ]] || die "--crf must be 14-30"
((crf >= 14 && crf <= 30)) || die "--crf must be 14-30"
((width % 2 == 0 && height % 2 == 0)) || die "--size must have even width and height for yuv420p"
for tool in python3 ffmpeg ffprobe; do
    command -v "$tool" >/dev/null 2>&1 || die "missing required command: $tool"
done

if [[ -z "$input" ]]; then
    for candidate in "$dir/foxden-desktop-max.mp4" "$dir/foxden_max_animation_wallpaper"; do
        [[ -f "$candidate" ]] && { input="$candidate"; break; }
    done
fi
[[ -n "$input" && -s "$input" ]] || die "missing or empty source video (run assets/fetch-assets.sh first)"
input="$(realpath -- "$input")"
[[ -n "$output" ]] || output="$(dirname -- "$input")/foxden-desktop-max-1080p.mp4"
[[ "$output" != */ ]] || die "output must be a file path, not a directory: $output"

# Resolve the parent directory only. The final component is never dereferenced.
out_name="$(basename -- "$output")"
out_dir="$(realpath -m -- "$(dirname -- "$output")")"
output="$out_dir/$out_name"
case "$out_dir" in
    /|/usr|/usr/*|/etc|/etc/*|/boot|/boot/*|/opt|/opt/*|/var|/var/*|/bin|/bin/*|/sbin|/sbin/*|\
    /lib|/lib/*|/lib64|/lib64/*|/sys|/sys/*|/proc|/proc/*|/dev|/dev/*|/root|/root/*|\
    /run|/run/*|/srv|/srv/*)
        die "refusing system directory for output: $out_dir" ;;
esac

protected="$(python3 -I "$script_dir/manifest_tool.py" names "$manifest")" || die "cannot read the asset manifest"
fsop() { python3 -I "$script_dir/fsop.py" "$@"; }

# Refuse a destination that is unsafe to create or replace. Run before encoding
# and again right before installing.
check_output() {
    [[ "$output" != "$input" ]] || die "output must differ from input (originals are preserved)"
    [[ ! -L "$output" ]] || die "refusing symlink output: $output"
    if [[ -e "$output" ]]; then
        [[ -f "$output" ]] || die "refusing non-regular output: $output"
        [[ ! "$output" -ef "$input" ]] || die "output is the same file as the input"
    fi
    local name where
    while IFS= read -r name; do
        [[ -n "$name" ]] || continue
        [[ "$out_name" != "$name" ]] || die "refusing to write over manifest asset name: $name"
        if [[ -e "$output" ]]; then
            for where in "$out_dir" "$(dirname -- "$input")" "$dir"; do
                [[ ! -e "$where/$name" || ! "$output" -ef "$where/$name" ]] || die "output is the same file as asset $name"
            done
        fi
    done <<<"$protected"
}

check_output
if [[ -e "$output" ]] && ((! force)); then
    die "output exists: $output (use --force to replace)"
fi

mkdir -p -- "$out_dir"
tmp="$(mktemp -- "$out_dir/.encode-desktop.XXXXXX.mp4")"
trap 'rm -f -- "$tmp"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Scale to cover the target, then crop: no letterbox bars. -an drops audio.
if ! ffmpeg -hide_banner -nostdin -loglevel error -y -i "$input" \
    -map 0:v:0 -an \
    -vf "scale=${width}:${height}:force_original_aspect_ratio=increase,crop=${width}:${height},setsar=1,format=yuv420p" \
    -c:v libx264 -preset medium -crf "$crf" -movflags +faststart -f mp4 "$tmp"; then
    die "ffmpeg could not encode $input; no output written"
fi

probe="$(ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,width,height \
    -of csv=p=0 -- "$tmp")"
[[ "$probe" == "h264,${width},${height}" ]] || die "unexpected encode result: $probe"
if [[ -n "$(ffprobe -v error -select_streams a -show_entries stream=index -of csv=p=0 -- "$tmp")" ]]; then
    die "encode unexpectedly contains audio"
fi

chmod 0644 -- "$tmp"

# Install. The destination may have changed during the encode, so it is checked
# again and then written to atomically.
# The identity is recorded BEFORE validation, so whatever is validated is exactly
# what swap will replace; anything else makes swap refuse.
expected=""
if ((force)); then expected="$(fsop ident "$output" 2>/dev/null || true)"; fi
check_output
rc=0
if [[ -n "$expected" ]]; then
    fsop swap "$tmp" "$output" "$expected" || rc=$?
    # swap leaves the replaced file at $tmp; the EXIT trap removes it, except after
    # status 5 (failed rollback), where that file is the only copy and is kept.
else
    fsop noclobber "$tmp" "$output" || rc=$?
fi
case "$rc" in
    0) ;;
    17) die "output appeared while encoding and was left untouched: $output (use --force to replace a derived file)" ;;
    4)  die "output changed while it was being replaced; left untouched: $output" ;;
    5)  trap - EXIT # keep $tmp: it is the only copy of the displaced file
        printf 'encode-desktop: RECOVERY FAILED: %s was replaced by the new encode, but it was not the file that was validated, and undoing the replacement failed. Nothing was deleted.\n' "$output" >&2
        printf 'encode-desktop: the displaced file is preserved at: %s\n' "$tmp" >&2
        exit 2 ;;
    *)  die "could not install $output" ;;
esac
trap - EXIT
rm -f -- "$tmp" 2>/dev/null || true
printf 'Wrote %s (%s bytes)\n' "$output" "$(stat -c %s -- "$output")"
