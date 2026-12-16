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
| `tests/test_fetch_assets.py` | Fixture tests run by the existing `unittest discover` CI step |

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

Behaviour guarantees: every file is verified (size and SHA-256) in a private `.fetch-assets.*` directory inside the destination before an atomic `mv` replaces anything; re-running is idempotent (`UNCHANGED`); a differing existing regular file is **refused** unless `--force`, which first preserves it under a unique `NAME.replaced-<UTC>-<pid>[-n]` name (a hard link, or a no-clobber copy) that never overwrites an earlier backup, and does **not** replace the file if that backup cannot be made; symlinks, directories and other non-regular targets are always refused (the remaining selected assets still install); a failed or interrupted fetch leaves nothing behind. Installs are serialized with `flock` on `DEST/.fetch-assets.lock` (an empty file that is safe to keep), so concurrent runs install each asset once and make no spurious backups. The lock path is never followed through a symlink and never created through one: a symlinked or non-regular lock path is refused with a message (remove it and retry), and if the lock file is replaced while it is being acquired the open is repeated. The lock descriptor is not passed to `curl` or `cp`. `--only` takes literal comma-separated asset ids; it is never glob-expanded and a value containing a newline is rejected.

Exit codes: `0` ok, `1` check failed or an asset failed or was refused, `2` usage, unsafe manifest or unsafe destination, `3` assets unavailable because the manifest is unpublished.

`--base-url https://.../` downloads `<url>/<release_asset>` with `curl` and applies the same verification. Transport is **HTTPS only**: a published manifest must use an `https://` `base_url`, `curl` runs with `--proto =https --proto-redir =https` (so redirects cannot leave HTTPS), and no environment variable or option enables `file://` or `http://`. The unit tests use a stand-in `curl` and a synthetic `https://fixture.invalid/...` URL. Do not point `--base-url` at a source you do not trust to be the intended release.

## Optional silent 1080p desktop encode

`assets/encode-desktop.sh` makes a new audio-free H.264 file sized for a 1920×1080 panel (the Max source is 2560×1440 with an AAC track, which mpvpaper ignores). It reads the Max asset, writes `foxden-desktop-max-1080p.mp4` beside it and probes the result before an atomic move. Scaling covers the target size and **center-crops** any excess, so a source that is not 16:9 loses its edges. The output is protected: it is refused if it is a symlink, a directory or other non-regular file, the input, a system path, any manifest filename or legacy alias (by name, or by hard-link identity), and an existing derived file is replaced only with `--force`. Sizes must be even. Originals are never modified.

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
4. Delete any stray `.fetch-assets.*` directory left by a hard kill (`SIGKILL`, power loss). `SIGINT` and `SIGTERM` clean up after themselves. A `curl` already running when its parent is hard-killed is not cancelled, but it holds no lock and can only write inside the removed work directory.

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
