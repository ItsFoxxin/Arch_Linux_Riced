#!/usr/bin/env bash
# Fox Den Midnight — verified animated asset installer.
#
# Installs the media listed in assets/manifest.toml into a per-user directory.
# Every file is size- and SHA-256-verified in a private temporary directory
# BEFORE it is installed. The script never uses sudo, never writes to system
# directories and never deletes originals.
#
# Installation is per asset, not all-or-nothing for the set: each asset is
# installed or refused on its own and the exit status reports any refusal.
#
# A missing destination is filled with an atomic no-clobber operation (link(2)
# or renameat2 NOREPLACE, see fsop.py), so a file that appears while the asset
# is being staged is preserved and reported, never overwritten. --force replaces
# a differing regular file only if it is still the very file that was inspected
# (device, inode, size and mtime recorded before staging); the old file is first
# kept as a hard link (or verified copy) under a freshly reserved backup name and
# is swapped out with renameat2 EXCHANGE where the filesystem supports it.
#
# Exit status: 0 success | 1 check failed or some assets failed
#              2 usage, unsafe manifest or unsafe destination
#              3 nothing could be fetched because assets are unpublished
#
# Cooperating installers are serialized with flock on DEST/.fetch-assets.lock.
# The lock descriptor is opened by fsop.py with O_NOFOLLOW|O_NONBLOCK and must be
# a regular file, so a symlink or FIFO at that path is refused instead of being
# followed or blocking. The lock only serializes copies of this script; it is NOT
# what protects the destination from other programs (the no-clobber and identity
# checks above do). Supported model: a trusted, user-controlled destination
# directory and a stable lock pathname. Replacing the lock file while installers
# run, or an arbitrary same-user process rewriting the directory, is out of scope.
#
# A replaced file is preserved under a unique NAME.replaced-<UTC>-<pid>[-n] name
# that is reserved atomically; if the backup cannot be made, the file is not
# replaced. Only regular files are ever replaced: symlinks, directories and other
# objects are refused.
#
# If a forced swap displaced an unexpected file and could not be undone
# (fsop.py swap status 5), the work directory and the backup are KEPT, the paths
# are printed, and the run stops with status 1; nothing is deleted.
set -Eeuo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
manifest="$script_dir/manifest.toml"
dest="${FOX_DEN_ASSET_DIR:-$HOME/Pictures/Wallpapers/FoxDen}"
mode="install"
from_dir=""
base_url_override=""
only=""
only_given=0
only_ids=()
select_all=0
force=0
legacy_links=1
strict=0
verify_print=0
print_id=""

usage() {
    cat <<'USAGE'
Usage: assets/fetch-assets.sh [options]

Modes (default: install the default asset set):
  --check               Verify only. Writes nothing, uses no network.
  --list                Show manifest assets and their selection.
  --print-path ID       Print the resolved path of one asset (add --verify to
                        also check its checksum). Exit 1 if it is absent.

Options:
  --dest DIR            Destination (default: $FOX_DEN_ASSET_DIR or
                        ~/Pictures/Wallpapers/FoxDen)
  --from DIR            Import from local files (role or legacy filenames).
                        Sources are only read, never modified or moved.
  --only ID[,ID...]     Select specific assets instead of the default set
  --all                 Select every asset, including optional variants
  --force               Replace a differing regular destination file. The old
                        file is kept as NAME.replaced-<UTC>-<pid>[-n]; if the
                        backup fails, or the file changed while the new one was
                        being fetched, it is left alone. Symlinks and
                        directories are always refused. Missing destinations are
                        never overwritten, with or without --force.
  --no-legacy           Do not create legacy-name compatibility symlinks
  --strict              With --check, require role filenames (not legacy only)
  --manifest FILE       Use another manifest (default: assets/manifest.toml)
  --base-url URL        Download from URL/<release_asset> (https:// only)
  -h, --help            Show this help

While the manifest says "unpublished" there is no remote source: use --from.
System directories are refused for installs (--check, --list and --print-path
only read and are not restricted). Downloads are HTTPS only; no environment
variable changes that.
USAGE
}

die() { printf 'fetch-assets: %s\n' "$*" >&2; exit 2; }

while (($#)); do
    case "$1" in
        --check) mode="check" ;;
        --list) mode="list" ;;
        --print-path) mode="print"; shift; (($#)) || die "--print-path needs an asset id"; print_id="$1" ;;
        --verify) verify_print=1 ;;
        --dest) shift; (($#)) || die "--dest needs a directory"; dest="$1" ;;
        --from) shift; (($#)) || die "--from needs a directory"; from_dir="$1" ;;
        --only) shift; (($#)) || die "--only needs ids"
                [[ "$1" != *$'\n'* ]] || die "--only must not contain a newline"
                only="$1"; only_given=1 ;;
        --all) select_all=1 ;;
        --force) force=1 ;;
        --no-legacy) legacy_links=0 ;;
        --strict) strict=1 ;;
        --manifest) shift; (($#)) || die "--manifest needs a file"; manifest="$1" ;;
        --base-url) shift; (($#)) || die "--base-url needs a URL"; base_url_override="$1" ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
    shift
done

for tool in python3 sha256sum; do
    command -v "$tool" >/dev/null 2>&1 || die "missing required command: $tool"
done

# ---- destination safety ------------------------------------------------------
[[ -n "$dest" ]] || die "empty destination"
dest="$(realpath -m -- "$dest")"
if [[ "$mode" == "install" ]]; then
    ((EUID != 0)) || die "refusing to run as root; assets are per-user files"
    case "$dest" in
        /|/usr|/usr/*|/etc|/etc/*|/boot|/boot/*|/opt|/opt/*|/var|/var/*|/bin|/bin/*|/sbin|/sbin/*|\
        /lib|/lib/*|/lib64|/lib64/*|/sys|/sys/*|/proc|/proc/*|/dev|/dev/*|/root|/root/*|\
        /run|/run/*|/srv|/srv/*)
            die "refusing system destination: $dest (no sudo or system writes)" ;;
    esac
fi

# ---- manifest ----------------------------------------------------------------
manifest_tsv="$(python3 -I "$script_dir/manifest_tool.py" tsv "$manifest")" || exit 2

dist_state="unpublished"
dist_base=""
declare -a ids=() names=() legacies=() sizes=() shas=() rels=() defaults=()
while IFS=$'\t' read -r tag f1 f2 f3 f4 f5 f6 f7; do
    case "$tag" in
        D) dist_state="$f1"; dist_base="${f2:-}" ;;
        A) ids+=("$f1"); names+=("$f2"); legacies+=("$f3"); sizes+=("$f4")
           shas+=("$f5"); rels+=("$f6"); defaults+=("$f7") ;;
    esac
done <<<"$manifest_tsv"

if [[ -n "$base_url_override" ]]; then
    case "$base_url_override" in
        https://*) ;;
        *) die "--base-url must start with https://" ;;
    esac
    dist_state="published"
    dist_base="$base_url_override"
fi

# ---- selection ---------------------------------------------------------------
selected() { # index
    local i="$1" id
    if ((only_given)); then
        for id in "${only_ids[@]}"; do [[ "$id" == "${ids[i]}" ]] && return 0; done
        return 1
    fi
    ((select_all)) && return 0
    [[ "${defaults[i]}" == "1" ]]
}

# --only is split on commas only and every id is validated literally; nothing is
# word-split or glob-expanded.
if ((only_given)); then
    IFS=',' read -r -a only_ids <<<"$only"
    ((${#only_ids[@]})) || die "--only needs at least one asset id"
    for want in "${only_ids[@]}"; do
        [[ "$want" =~ ^[a-z0-9][a-z0-9-]{0,63}$ ]] || die "invalid asset id in --only: $want"
        found=0
        for id in "${ids[@]}"; do [[ "$id" == "$want" ]] && found=1; done
        ((found)) || die "unknown asset id: $want"
    done
fi
[[ -z "$from_dir" || -d "$from_dir" ]] || die "--from directory not found: $from_dir"

# Descriptor 9 (the installer lock, see below) is closed in every child that can
# run for a while, so no child can outlive a hard-killed installer holding the lock.
hash_of() { sha256sum -- "$1" 9>&- | cut -d' ' -f1; }
size_of() { stat -c %s -- "$1" 9>&-; }

# True when file $1 is a regular file matching size $2 and checksum $3.
file_ok() {
    [[ -f "$1" && ! -L "$1" ]] || return 1
    [[ "$(size_of "$1")" == "$2" ]] || return 1
    [[ "$(hash_of "$1")" == "$3" ]]
}

# ---- read-only modes ---------------------------------------------------------
if [[ "$mode" == "list" ]]; then
    printf 'distribution: %s\n' "$dist_state"
    for i in "${!ids[@]}"; do
        mark=" "; selected "$i" && mark="*"
        printf '%s %-16s %-30s %10s  %s\n' "$mark" "${ids[i]}" "${names[i]}" "${sizes[i]}" "${shas[i]}"
    done
    printf '(* = selected by the current options)\n'
    exit 0
fi

if [[ "$mode" == "print" ]]; then
    for i in "${!ids[@]}"; do
        [[ "${ids[i]}" == "$print_id" ]] || continue
        for candidate in "$dest/${names[i]}" "${legacies[i]/#-/}"; do
            [[ -n "$candidate" ]] || continue
            [[ "$candidate" == /* ]] || candidate="$dest/$candidate"
            if [[ -f "$candidate" ]]; then
                if ((verify_print)) && ! file_ok "$(realpath -- "$candidate")" "${sizes[i]}" "${shas[i]}"; then
                    printf 'fetch-assets: %s failed verification\n' "$candidate" >&2
                    exit 1
                fi
                printf '%s\n' "$candidate"
                exit 0
            fi
        done
        printf 'fetch-assets: %s is not installed in %s\n' "$print_id" "$dest" >&2
        exit 1
    done
    die "unknown asset id: $print_id"
fi

# ---- check-only --------------------------------------------------------------
failures=0
if [[ "$mode" == "check" ]]; then
    for i in "${!ids[@]}"; do
        selected "$i" || continue
        target="$dest/${names[i]}"; legacy="${legacies[i]}"
        if file_ok "$target" "${sizes[i]}" "${shas[i]}"; then
            printf 'OK        %s\n' "${names[i]}"
        elif [[ -e "$target" || -L "$target" ]]; then
            if [[ -L "$target" ]]; then
                printf 'SYMLINK   %s (a symlink; the installer refuses symlinked targets)\n' "${names[i]}"
            elif [[ ! -f "$target" ]]; then
                printf 'SPECIAL   %s (not a regular file; the installer refuses it)\n' "${names[i]}"
            else
                printf 'DIFFERS   %s (present but size/checksum do not match)\n' "${names[i]}"
            fi
            ((++failures))
        elif [[ "$legacy" != "-" ]] && file_ok "$dest/$legacy" "${sizes[i]}" "${shas[i]}"; then
            if ((strict)); then
                printf 'LEGACY    %s only under legacy name %s\n' "${names[i]}" "$legacy"; ((++failures))
            else
                printf 'OK-LEGACY %s (verified under legacy name %s)\n' "${names[i]}" "$legacy"
            fi
        else
            printf 'MISSING   %s\n' "${names[i]}"; ((++failures))
        fi
    done
    ((failures == 0)) || { printf 'fetch-assets: check failed for %d asset(s)\n' "$failures" >&2; exit 1; }
    exit 0
fi

# ---- install -----------------------------------------------------------------
[[ -d "$dest" ]] || mkdir -p -- "$dest"
[[ -w "$dest" ]] || die "destination is not writable: $dest"

# Destination lock, held by a small helper (fsop.py lock) that opens the lock
# path with O_NOFOLLOW|O_NONBLOCK, requires a regular file and flocks it within a
# bounded time. The helper keeps the lock for as long as descriptor 9 (the write
# end of its stdin) stays open, so the lock also ends if this script is killed.
# Descriptor 9 is closed in curl, cp, cmp, ln, sha256sum, stat and the fsop.py
# helpers so they cannot extend the lock's life; only instantaneous utilities
# (mktemp, chmod, rm, date, readlink) still inherit it.
lock="$dest/.fetch-assets.lock"
lock_timeout="${FOX_DEN_LOCK_TIMEOUT:-300}"
[[ "$lock_timeout" =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "FOX_DEN_LOCK_TIMEOUT must be a number of seconds"
fsop() { python3 -I "$script_dir/fsop.py" "$@" 9>&-; }
ident_of() { fsop ident "$1" 2>/dev/null; }
coproc LOCKER { exec python3 -I "$script_dir/fsop.py" lock "$lock" "$lock_timeout"; }
lock_pid="$LOCKER_PID"
exec 9>&"${LOCKER[1]}"
lock_reply=""
read -r -t "$(( ${lock_timeout%%.*} + 30 ))" lock_reply <&"${LOCKER[0]}" || true
lock_r="${LOCKER[0]}"; lock_w="${LOCKER[1]}"
exec {lock_r}<&- {lock_w}>&-
case "$lock_reply" in
    LOCKED) ;;
    SYMLINK) die "refusing symlinked lock path: $lock (remove it and retry)" ;;
    SPECIAL) die "refusing non-regular lock path: $lock (remove it and retry)" ;;
    BUSY) die "another fetch-assets run holds $lock" ;;
    CHANGING) die "lock file $lock keeps changing; refusing to continue" ;;
    ERROR*) die "cannot take the install lock: ${lock_reply#ERROR }" ;;
    *) die "cannot take the install lock (helper failed)" ;;
esac
work="$(mktemp -d -- "$dest/.fetch-assets.XXXXXX")"
keep_work=0 # set when the work directory holds the only copy of a displaced file
cleanup() {
    if ((keep_work)); then
        printf 'fetch-assets: kept %s because it holds a file that must be recovered\n' "$work" >&2
    else
        rm -rf -- "$work"
    fi
    exec 9>&- # end of input tells the lock helper to release and exit
    wait "$lock_pid" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

unavailable=0
changed=0

# ok | missing | mismatch | special (symlink, directory or other object)
state_of() { # index
    local t="$dest/${names[$1]}"
    if [[ -L "$t" ]]; then printf special; return; fi
    [[ -e "$t" ]] || { printf missing; return; }
    [[ -f "$t" ]] || { printf special; return; }
    if file_ok "$t" "${sizes[$1]}" "${shas[$1]}"; then printf ok; else printf mismatch; fi
}

# Preserve $1 under a backup name reserved by this call; print the name.
# $2 is the identity of $1 recorded before staging. Returns 0 on success, 1 when
# no backup could be made, 4 when $1 is no longer that file (nothing is left behind).
#   1. ln (link(2)) reserves the name atomically: it cannot replace anything and
#      the backup is the same inode as the file about to be replaced.
#   2. Without hard links, the name is reserved with a noclobber (O_EXCL) empty
#      file and the content is copied into it, then verified.
# A name that already exists, whoever made it, is skipped and never deleted or
# modified; only a file this call created is ever removed.
make_backup() {
    local target="$1" expected="$2" stamp n=0 candidate
    stamp="$(date -u +%Y%m%dT%H%M%SZ)"
    while ((n < 1000)); do
        candidate="$target.replaced-$stamp-$$"
        ((n == 0)) || candidate+="-$n"
        ((++n))
        if [[ -e "$candidate" || -L "$candidate" ]]; then continue; fi
        # -T: $candidate is the exact new name, never "a directory to link into", so a
        # directory (or symlink to one) that appears there makes ln fail instead of
        # creating a link inside it.
        if ln -T -- "$target" "$candidate" 2>/dev/null 9>&-; then
            # We created this link, so it is ours to remove if it is the wrong file.
            if [[ "$(ident_of "$candidate")" == "$expected" ]]; then printf '%s' "$candidate"; return 0; fi
            rm -f -- "$candidate"; return 4
        fi
        if [[ -e "$candidate" || -L "$candidate" ]]; then continue; fi # lost a race for the name
        # No hard links here: reserve the name, then copy into our own file.
        if ! ( set -C; : >"$candidate" ) 2>/dev/null; then continue; fi
        if [[ "$(ident_of "$target")" == "$expected" ]] \
           && cp -p -- "$target" "$candidate" 2>/dev/null 9>&- \
           && cmp -s -- "$target" "$candidate" 9>&- \
           && [[ "$(ident_of "$target")" == "$expected" ]]; then
            printf '%s' "$candidate"; return 0
        fi
        rm -f -- "$candidate"
        [[ "$(ident_of "$target")" == "$expected" ]] || return 4
        return 1
    done
    return 1
}

# Stage a verified copy of asset $1 at "$work/<name>". Returns 0 when staged,
# 1 on failure (reported), 3 when no source exists at all.
stage() {
    local i="$1" src="" url out
    out="$work/${names[i]}.part"
    if [[ -n "$from_dir" ]]; then
        [[ -f "$from_dir/${names[i]}" ]] && src="$from_dir/${names[i]}"
        [[ -z "$src" && "${legacies[i]}" != "-" && -f "$from_dir/${legacies[i]}" ]] && src="$from_dir/${legacies[i]}"
    fi
    if [[ -n "$src" ]]; then
        cp -- "$src" "$out" 9>&- || { printf 'FAILED    %s (cannot read %s)\n' "${names[i]}" "$src" >&2; return 1; }
    elif [[ "$dist_state" == "published" ]]; then
        command -v curl >/dev/null 2>&1 || { printf 'FAILED    %s (curl not found)\n' "${names[i]}" >&2; return 1; }
        url="${dist_base%/}/${rels[i]}"
        # 9>&-: the child must not inherit (and so outlive) the installer lock.
        # -q must be the first argument: it stops curl reading ~/.curlrc (or $CURL_HOME),
        # which could otherwise disable certificate verification or add proxies.
        if ! curl -q --fail --silent --show-error --location \
                --proto '=https' --proto-redir '=https' \
                --connect-timeout 15 --max-time 900 --max-filesize "${sizes[i]}" \
                --output "$out" -- "$url" 9>&-; then
            printf 'FAILED    %s (download failed or interrupted; nothing installed)\n' "${names[i]}" >&2
            return 1
        fi
    else
        printf 'UNAVAILABLE %s (assets are unpublished; use --from DIR)\n' "${names[i]}" >&2
        return 3
    fi
    if [[ "$(size_of "$out")" != "${sizes[i]}" ]]; then
        printf 'FAILED    %s (size %s, expected %s; rejected)\n' "${names[i]}" "$(size_of "$out")" "${sizes[i]}" >&2
        return 1
    fi
    if [[ "$(hash_of "$out")" != "${shas[i]}" ]]; then
        printf 'FAILED    %s (checksum mismatch; rejected)\n' "${names[i]}" >&2
        return 1
    fi
    return 0
}

link_legacy() { # index
    local i="$1" link
    link="$dest/${legacies[i]}"
    ((legacy_links)) && [[ "${legacies[i]}" != "-" ]] || return 0
    if [[ -L "$link" ]]; then
        [[ "$(readlink -- "$link")" == "${names[i]}" ]] && return 0
        printf 'NOTE      legacy name %s is another symlink; left unchanged\n' "${legacies[i]}"
    elif [[ -e "$link" ]]; then
        printf 'NOTE      legacy file %s kept as-is (original preserved)\n' "${legacies[i]}"
    else
        # -T: never create the link inside a directory (or symlinked directory) that
        # appeared at this name after the checks above; ln then fails and we leave it.
        if ln -s -T -- "${names[i]}" "$link" 2>/dev/null 9>&-; then
            printf 'LINKED    %s -> %s\n' "${legacies[i]}" "${names[i]}"
        else
            printf 'NOTE      legacy name %s appeared during installation; left unchanged\n' "${legacies[i]}"
        fi
    fi
}

for i in "${!ids[@]}"; do
    selected "$i" || continue
    target="$dest/${names[i]}"
    state="$(state_of "$i")"
    before=""
    case "$state" in
        ok)
            printf 'UNCHANGED %s\n' "${names[i]}"
            link_legacy "$i"
            continue ;;
        special)
            printf 'REFUSED   %s is not a regular file (symlink, directory or other); left untouched\n' "${names[i]}" >&2
            ((++failures)); continue ;;
        mismatch)
            if ((! force)); then
                printf 'REFUSED   %s exists but differs; keeping it (use --force to replace)\n' "${names[i]}" >&2
                ((++failures)); continue
            fi
            before="$(ident_of "$target")" ;;
    esac
    rc=0; stage "$i" || rc=$?
    case "$rc" in
        0) ;;
        3) ((++unavailable)); continue ;;
        *) ((++failures)); continue ;;
    esac
    chmod 0644 -- "$work/${names[i]}.part"
    part="$work/${names[i]}.part"
    backup=""
    if [[ "$state" == mismatch ]]; then
        # Forced replacement of the file inspected before staging, and only that file.
        if [[ -L "$target" || ! -f "$target" || "$(ident_of "$target")" != "$before" ]]; then
            printf 'REFUSED   %s changed while the new file was being fetched; keeping it\n' "${names[i]}" >&2
            rm -f -- "$part"; ((++failures)); continue
        fi
        brc=0; backup="$(make_backup "$target" "$before")" || brc=$?
        if ((brc == 4)); then
            printf 'REFUSED   %s changed while it was being preserved; keeping it\n' "${names[i]}" >&2
            rm -f -- "$part"; ((++failures)); continue
        elif ((brc != 0)); then
            printf 'FAILED    %s (could not preserve the existing file; not replaced)\n' "${names[i]}" >&2
            rm -f -- "$part"; ((++failures)); continue
        fi
        irc=0; fsop swap "$part" "$target" "$before" || irc=$?
        if ((irc == 5)); then
            # The swap could not be undone: $target holds the new file and the
            # unexpected file it displaced is at $part. Keep both that file (the work
            # directory) and the backup; delete nothing and stop.
            keep_work=1
            printf 'RECOVERY  %s: the file at %s was replaced, but it was not the file that was inspected\n' "${names[i]}" "$target" >&2
            printf 'RECOVERY  and undoing the replacement failed. Nothing was deleted. Recover from:\n' >&2
            printf 'RECOVERY    displaced file (what was at the target): %s\n' "$part" >&2
            printf 'RECOVERY    backup of the file that was inspected:   %s\n' "$backup" >&2
            printf 'RECOVERY    the target now holds the new, verified %s\n' "${names[i]}" >&2
            printf 'fetch-assets: stopped after a failed recovery; remaining assets were not processed\n' >&2
            exit 1
        fi
    else
        irc=0; fsop noclobber "$part" "$target" || irc=$?
    fi
    case "$irc" in
        0) ;;
        17|4)
            if [[ -n "$backup" ]]; then rm -f -- "$backup"; fi # our own, now unnecessary, link
            printf 'REFUSED   %s was created or changed by something else during installation; keeping it\n' "${names[i]}" >&2
            ((++failures)); continue ;;
        *)
            if [[ -n "$backup" ]]; then rm -f -- "$backup"; fi
            printf 'FAILED    %s (could not install)\n' "${names[i]}" >&2
            ((++failures)); continue ;;
    esac
    [[ -z "$backup" ]] || printf 'BACKUP    %s\n' "$backup"
    printf 'INSTALLED %s\n' "${names[i]}"
    ((++changed))
    link_legacy "$i"
done

if ((failures > 0)); then
    printf 'fetch-assets: %d asset(s) failed or were refused\n' "$failures" >&2
    exit 1
fi
if ((unavailable > 0)); then
    printf 'fetch-assets: %d asset(s) unavailable; manifest state is "%s"\n' "$unavailable" "$dist_state" >&2
    exit 3
fi
printf 'fetch-assets: done (%d installed)\n' "$changed"
