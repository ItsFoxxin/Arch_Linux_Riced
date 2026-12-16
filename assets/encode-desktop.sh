#!/usr/bin/env bash
# Fox Den Midnight — optional silent 1080p desktop wallpaper encode.
#
# Produces a new, audio-free H.264 file sized for a 1920x1080 panel. The input
# is only read; the output must be a different path and an existing output is
# never overwritten unless --force is given. The result is written to a
# temporary file and moved into place atomically after it is probed.
set -Eeuo pipefail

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
  --output FILE   Result (default: foxden-desktop-max-1080p.mp4 beside the input)
  --size WxH      Output size (default 1920x1080)
  --crf N         x264 quality 14-30 (default 20; lower is larger)
  --force         Replace an existing output file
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
for tool in ffmpeg ffprobe; do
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
output="$(realpath -m -- "$output")"
[[ "$input" != "$output" ]] || die "output must differ from input (originals are preserved)"
if [[ -e "$output" ]] && ((! force)); then
    die "output exists: $output (use --force to replace)"
fi

mkdir -p -- "$(dirname -- "$output")"
tmp="$(mktemp -- "$(dirname -- "$output")/.encode-desktop.XXXXXX.mp4")"
trap 'rm -f -- "$tmp"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Scale to cover the target, then crop: no letterbox bars. -an drops audio.
ffmpeg -hide_banner -nostdin -loglevel error -y -i "$input" \
    -map 0:v:0 -an \
    -vf "scale=${width}:${height}:force_original_aspect_ratio=increase,crop=${width}:${height},setsar=1,format=yuv420p" \
    -c:v libx264 -preset medium -crf "$crf" -movflags +faststart -f mp4 "$tmp"

probe="$(ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,width,height \
    -of csv=p=0 -- "$tmp")"
[[ "$probe" == "h264,${width},${height}" ]] || die "unexpected encode result: $probe"
if [[ -n "$(ffprobe -v error -select_streams a -show_entries stream=index -of csv=p=0 -- "$tmp")" ]]; then
    die "encode unexpectedly contains audio"
fi

chmod 0644 -- "$tmp"
mv -f -- "$tmp" "$output"
trap - EXIT
printf 'Wrote %s (%s bytes)\n' "$output" "$(stat -c %s -- "$output")"
