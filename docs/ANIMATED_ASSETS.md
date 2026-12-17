# Animated background assets

Reproducible, checksum-verified handling of the Fox Den Midnight animated media. This is **source-only tooling**: no video is committed, nothing is installed system-wide, and no desktop, lock or greeter configuration is changed by it.

> **Distribution state: unpublished.** No GitHub Release exists and no download URL is recorded. `assets/manifest.toml` says `state = "unpublished"` until the owner separately approves publication and confirms redistribution rights. Until then, import your own local copies with `--from`. Nothing here claims remote assets are available.

## Files

| Path | Purpose |
| --- | --- |
| `assets/manifest.toml` | Versioned manifest: role filenames, legacy names, sizes, full SHA-256, media metadata, distribution state |
| `assets/fetch-assets.sh` | Verify and install assets into a per-user directory (no sudo, no system paths) |
| `assets/encode-desktop.sh` | Optional silent 1080p desktop encode that never overwrites originals |
| `assets/manifest_tool.py` | Manifest validator used by the fetcher (rejects unsafe names and bad checksums) |
| `assets/fsop.py` | Small atomic helpers shared by both scripts: no-clobber install, identity-checked swap, no-follow lock |
| `tests/test_fetch_assets.py` | Fixture tests run by the existing `unittest discover` CI step; the encoder tests need FFmpeg and FFprobe and are required (not skipped) in CI |

`assets/` is **not** a Stow package and is not part of the seven-package home deployment.

## Role-based filenames and legacy compatibility

| Asset id | Role filename | Legacy (existing) name | Default |
| --- | --- | --- | --- |
| `desktop-max` | `foxden-desktop-max.mp4` | `foxden_max_animation_wallpaper` | yes |
| `desktop-static` | `foxden-desktop-static.png` | `foxden_static_wallpaper` | yes (Hyprpaper fallback) |
| `lock-animated` | `foxden-lock-animated.mp4` | `foxden_hyprlock_animated.mp4` | yes |
| `login-source` | `foxden-login-source.mp4` | `foxden_login_animated.mp4` | yes |
| `desktop-medium` | `foxden-desktop-medium.mp4` | `foxden_medium_animation_wallpaper` | optional |
| `desktop-minimal` | `foxden-desktop-minimal.mp4` | `foxden_minimal_animation_wallpaper` | optional |

Desktop, lock and login are **distinct visuals** and stay separate assets. The processed login video and the staged `/usr/share/backgrounds/foxden/` files are *derived* by the existing `greetd/process-login-video.sh` and `greetd/stage-assets.sh`, which are unchanged; they are not manifest assets.

Existing configuration still reads the legacy names. The installer therefore adds a **relative symlink** from each legacy name to the role file, but only when that name is absent. An existing legacy file is an original and is never replaced or moved (`--no-legacy` disables links).

## Install, verify, import

Default destination: `$FOX_DEN_ASSET_DIR`, else `~/Pictures/Wallpapers/FoxDen`. Any directory can be given with `--dest`. Installing refuses to run as root and refuses system directories (`/usr`, `/etc`, `/var`, `/run`, `/srv`, `/opt`, `/boot`, `/dev`, `/proc`, `/sys`, `/root`, `/bin`, `/sbin`, `/lib*`, `/`). `--check`, `--list` and `--print-path` only read, never create anything and are not restricted by destination. The encoder applies the same list to its output directory.

```bash
assets/fetch-assets.sh --list                 # what the manifest contains
assets/fetch-assets.sh --check                # verify only: no writes, no network
assets/fetch-assets.sh --check --strict       # also require the role filenames
```

**Import existing local files** (the supported path while unpublished). Sources are read only; matching files are copied under their role names after verification:

```bash
assets/fetch-assets.sh --from ~/Pictures/Wallpapers/FoxDen          # defaults
assets/fetch-assets.sh --from ~/Pictures/Wallpapers/FoxDen --all    # + Medium/Minimal
assets/fetch-assets.sh --from ~/somewhere --dest ~/Pictures/Wallpapers/FoxDen
```

### Safety guarantees and their limits

**Verification.** Every file is checked for size and SHA-256 in a private `.fetch-assets.*` directory inside the destination before anything is installed. A failed or interrupted fetch leaves nothing behind. Re-running is idempotent (`UNCHANGED`).

**Per asset, not all-or-nothing.** Each asset is installed or refused on its own. If one is refused (for example because it differs and `--force` was not given) the others still install, and the exit status is `1`. There is no rollback of the set as a whole.

**Atomic no-clobber for missing files.** A destination that is missing when inspected is filled with `link(2)` (falling back to `renameat2` `RENAME_NOREPLACE`), which fails atomically if *anything* exists at that name, including a dangling symlink. A file or link that another process creates while the asset is being fetched is therefore kept and reported as `REFUSED`; it is never overwritten, with or without `--force`. If the filesystem supports neither operation the install fails instead of risking an overwrite.

**Forced replacement.** A differing regular file is **refused** unless `--force`. With `--force`:

1. the file's identity (device, inode, size, mtime) is recorded *before* the download;
2. after the download the file must still be exactly that file, otherwise the asset is refused (`changed while the new file was being fetched`) and the file is left alone;
3. the old file is preserved under a backup name `NAME.replaced-<UTC>-<pid>[-n]` that is reserved atomically (a hard link, so the backup *is* the replaced inode; or, without hard links, an exclusively created file that is copied and verified). A name that already exists is skipped and never modified or deleted, and only a file the installer itself created is ever removed;
4. if no backup can be made, the file is **not** replaced;
5. the new file is swapped in with `renameat2(RENAME_EXCHANGE)` after re-checking the identity; the displaced file is compared with the backup's identity and the swap is undone if it differs. `fsop.py swap` reports that outcome explicitly: status `4` means "refused, and the swap is undone (or never happened)"; status `5` means "the swap could not be undone". On `5` the target holds the new verified file, the unexpected file it displaced is still in the installer's work directory (`.fetch-assets.*/NAME.part`) and the backup is untouched. Nothing is deleted: the installer keeps the work directory, prints a `RECOVERY` block naming the displaced file, the backup and the work directory, releases the lock, stops without processing further assets and exits `1`; `encode-desktop.sh` keeps its temporary file, names it, and exits `2`. Restore by moving the displaced file back over the target if you want it, then delete the kept work directory. Neither script reports a successful backup or install in that case. Where the filesystem lacks `RENAME_EXCHANGE`, the identity is re-checked immediately before an ordinary rename.

Symlinks, directories and other non-regular targets are always refused.

**Trusted destination directory.** The supported model is a destination directory you own and control, and a lock pathname that stays put. The installer is not a defence against an arbitrary process running as you that rewrites the directory at will. Residual same-user races: on filesystems without `RENAME_EXCHANGE` a change in the microseconds between the final identity check and the rename can still be overwritten (the backup then preserves the file that was inspected, not the one that appeared); and a further change made between a swap and its rollback can make the rollback fail; that case is detected and reported as above (status `5`) rather than hidden, but it needs manual recovery. Backup hard links and the legacy-name symlinks are created with `ln -T`, so a directory (or symlink to a directory) that appears at the new name makes `ln` fail instead of creating a link inside it: a backup-name collision is retried under the next name and the colliding object is left alone, and a legacy name that appears during installation is reported (`NOTE ... appeared during installation; left unchanged`) and left unchanged. This relies on GNU `ln` (coreutils).

**Locking.** Cooperating installers are serialized with `flock` on `DEST/.fetch-assets.lock` (an empty file that is safe to keep), so concurrent runs install each asset once and make no spurious backups. A small helper opens the lock path with `O_NOFOLLOW|O_NONBLOCK` and requires a regular file, so a symlink, FIFO, directory or device there is refused with a message (remove it and retry) instead of being followed or blocking; the wait for the lock itself is bounded by `FOX_DEN_LOCK_TIMEOUT` (default 300 seconds). The lock follows a file replaced while it was being waited for, but the lock is advisory and only serializes copies of this script: it does not stop other programs from changing the destination, which is why the no-clobber and identity checks above exist. Replacing the lock file while several installers are running is outside the supported model. The lock is held by the helper process and is released when the helper's stdin reaches EOF, i.e. when every holder of the installer's write end of that pipe (file descriptor 9) has exited. When the installer exits normally or by `SIGINT`/`SIGTERM` that is immediate. After `SIGKILL` it is immediate only if no child still holds descriptor 9: the installer closes it explicitly in `curl`, `cp`, `cmp`, `ln`, `sha256sum`, `stat` and the `fsop.py` helpers (and bash 5.3 already makes coproc descriptors close-on-exec), but instantaneous utilities such as `mktemp`, `chmod`, `rm`, `date` and `readlink` still inherit it, so a hard kill landing while one of those runs can delay release by the milliseconds that utility lives. The lock never outlives that.

`--only` takes literal comma-separated asset ids; it is never glob-expanded and a value containing a newline is rejected.

Exit codes: `0` ok, `1` check failed or an asset failed or was refused, `2` usage, unsafe manifest or unsafe destination, `3` assets unavailable because the manifest is unpublished.

`--base-url https://.../` downloads `<url>/<release_asset>` with `curl` and applies the same verification. Transport is **HTTPS only**: a published manifest must use an `https://` `base_url`, `curl` runs with `-q` as its first argument (so `~/.curlrc` or `$CURL_HOME` can never switch off certificate checks or add a proxy) and with `--proto =https --proto-redir =https` (so redirects cannot leave HTTPS); normal certificate verification stays on, and no environment variable or option enables `file://` or `http://`. The unit tests use a stand-in `curl` and a synthetic `https://fixture.invalid/...` URL. Do not point `--base-url` at a source you do not trust to be the intended release.

## Optional silent 1080p desktop encode

`assets/encode-desktop.sh` makes a new audio-free H.264 file sized for a 1920×1080 panel (the Max source is 2560×1440 with an AAC track, which mpvpaper ignores). It reads the Max asset, writes `foxden-desktop-max-1080p.mp4` beside it and probes the result before installing it. Scaling covers the target size and **center-crops** any excess, so a source that is not 16:9 loses its edges. The output is protected: it is refused if it is a symlink, a directory or other non-regular file, the input, a system path, any manifest filename or legacy alias (by name, or by hard-link identity), and an existing derived file is replaced only with `--force`. Sizes must be even. Originals are never modified.

The destination is checked before encoding and again just before installation, because an encode can take a while. Without `--force` the result is installed with an atomic no-clobber operation, so an output that another process created in the meantime is kept and the run fails with status `2` (no `Wrote` line). With `--force` the destination is revalidated (symlink, non-regular file, input and protected-asset aliases) and replaced only if it is still the file that was validated; otherwise the run fails with status `2` and leaves it alone. With `--force`, a regular derived file that appeared during the encode is replaced like any other. The same trusted-directory assumption and residual same-user race limits as the installer apply.

```bash
assets/encode-desktop.sh                         # defaults
assets/encode-desktop.sh --size 1920x1080 --crf 20 --output ~/Videos/desktop-1080p.mp4
```

The encode is local and optional; it is not in the manifest.

## Rollback

Everything installed is a plain file or symlink in the destination:

1. Remove the symlinks you do not want: `find "$FOX_DEN_ASSET_DIR" -maxdepth 1 -type l -lname 'foxden-*' -print` (review, then delete).
2. Remove role-named files you installed; originals under legacy names were never touched.
3. If `--force` replaced a file, restore it from its `NAME.replaced-<UTC>-<pid>[-n]` backup.
4. Delete any stray `.fetch-assets.*` directory left by a hard kill (`SIGKILL`, power loss). `SIGINT` and `SIGTERM` clean up after themselves. A `curl` already running when its parent is hard-killed is not cancelled, but it has descriptor 9 closed, so it does not hold the lock, and it can only write inside the removed work directory. If a run printed `RECOVERY`, keep its `.fetch-assets.*` directory until you have recovered the file named in the message.

## Asset-path interface for Issue #22 (wallpaper lifecycle)

This work defines **how to find an asset**; it does not change how any wallpaper process is started, supervised or de-duplicated.

- **Directory:** `$FOX_DEN_ASSET_DIR`, default `$HOME/Pictures/Wallpapers/FoxDen`.
- **Resolve one asset:** `assets/fetch-assets.sh --print-path <id>` prints one absolute path (role filename first, then the legacy name) and exits `1` if absent. It performs no network access and no writes. Add `--verify` to also require the checksum. Ids: `desktop-max`, `desktop-medium`, `desktop-minimal`, `desktop-static`, `lock-animated`, `login-source`.
- **Default desktop animation:** `desktop-max`; the static fallback for Hyprpaper is `desktop-static`.
- **Stability:** the ids, role filenames and the `--print-path` contract are the interface. Callers should not hard-code `/home/<user>` paths.

Example consumer (not wired into any config by this change): `video="$(assets/fetch-assets.sh --print-path desktop-max)"`.

## Proposed release inventory (NOT published)

Proposal only. No tag, release or upload exists, and publication needs separate owner approval and a redistribution-rights decision (`redistribution_rights = "unreviewed"`). Proposed tag: `assets-v1`. Sizes and checksums are those of the current local originals and are enforced by the manifest.

| Release asset | Size (bytes) | SHA-256 | Media | Role |
| --- | ---: | --- | --- | --- |
| `foxden-desktop-max.mp4` | 3,912,557 | `972d3b34ecd72396654562a8e51667b8d28556b32e95b880bf681088e79512c0` | h264 2560×1440 @24 fps, 5.17s, audio=yes | desktop-max (default) |
| `foxden-desktop-medium.mp4` | 2,588,287 | `9c85b92c5bdfa830b18b409386f93eba9a09c62272dbb40e64c45d6f4ae21eee` | h264 2560×1440 @24 fps, 5.17s, audio=yes | desktop-medium (optional) |
| `foxden-desktop-minimal.mp4` | 2,890,214 | `8ada287b45f4184c036ffdcb2911b03a3477ca1983d69c0a7664a0613d2efabb` | h264 2560×1440 @24 fps, 5.17s, audio=yes | desktop-minimal (optional) |
| `foxden-desktop-static.png` | 2,162,304 | `7aaaaee1f5ceb77dad262f26954d6b6a7cbc41192d61ab42c46bea6c309be5e1` | png 1672×941 | desktop-static (default) |
| `foxden-lock-animated.mp4` | 2,483,144 | `e396cd418af541ab68811e7cedefa864d208d645db597853e6ded965c44bf5cb` | h264 1920×1080 @24 fps, 4.67s, audio=no | lock-animated (default) |
| `foxden-login-source.mp4` | 2,813,075 | `53d068fa69e8b0fc692881b0c0964618799d1ca5a6e7fde8aa94111a3df322c0` | h264 2944×1248 @24 fps, 5.17s, audio=yes | login-source (default) |

Not proposed for release: `foxden_midnight_animated_v2.mp4` (a legacy asset: unreferenced by any configuration, preserved locally and excluded from the manifest and the install set), `foxden_login_processed.mp4` and the staged greeter files (derived by existing scripts).

## Limitations and gates

- Distribution is unpublished; remote download is implemented and fixture-tested only.
- Needs `python3` (3.11+, for `tomllib`), `sha256sum` and (installs only) `flock` and `cmp` (diffutils, used when a backup cannot be a hard link); `curl` only for downloads; `ffmpeg`/`ffprobe` only for encoding.
- CI covers the fixture tests and syntax checks. It does not run the tool against real media or on a desktop.
- The CI archive (`git archive` list) does not include `assets/`; changing that is out of scope here.
- Publication, redistribution rights, and wiring configuration to these paths (Issue #22) are separate approvals.
