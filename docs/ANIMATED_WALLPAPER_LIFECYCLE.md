# Animated desktop wallpaper lifecycle

`hypr/.config/hypr/scripts/foxden-wallpaper.sh` replaces the two independent launches (`hyprpaper` and `mpvpaper --fork ... eDP-1`) that autostart used to fire at Hyprland start. It is source-level only: CI exercises it with fake programs, and **nothing here has been activated on a workstation**. Lock screen, greeter, PAM and SSH are not involved.

## Session scoping

Everything is keyed by `HYPRLAND_INSTANCE_SIGNATURE`: the lock, supervisor record, player records, generated Hyprpaper config and log live in `$XDG_RUNTIME_DIR/foxden-wallpaper/<signature>/` (mode 0700). The signature must match `[A-Za-z0-9][A-Za-z0-9._-]*` (max 128) and `XDG_RUNTIME_DIR` must be a directory you own, otherwise the script exits `2` before building any path. Two sessions never share a lock, so a previous session cannot block a new one. Directories of finished sessions (lock not held) are tidied at the next start; only the files this script creates are removed, never a recursive delete.

## What `run` does, in order

1. Checks the session environment (above) and validates `FOX_DEN_WALLPAPER_OUTPUTS`.
2. Takes the session lock with `flock`. If a live supervisor of **this session** holds it, the new start logs and exits `0`. If the lock is held but no live supervisor owns it (an orphan from a killed supervisor), the new start **waits up to 10 s** for that orphan to finish before continuing; it never runs beside it.
3. Stops any `mpvpaper` recorded by a previous instance of this session that survived both its supervisor and worker (identity: recorded pid **and** start time, plus the program being `mpvpaper`).
4. **Starts the static fallback before monitor detection** (see below).
5. Detects enabled outputs with `hyprctl -j monitors`, retrying up to 10 times, 1 s apart. If none appear, it exits `1` and the static wallpaper stays.
6. Starts one worker per output; each keeps one `mpvpaper` alive.
7. Watches the workers and the compositor every 2 s.

## Static fallback semantics

The script starts Hyprpaper with a generated config for the resolved static image and records one of these states in `static.state` (shown by `status`):

| State | Meaning |
| --- | --- |
| `started-unverified` | Hyprpaper was started and was still running after the settle time. **Whether it actually displays the image is not verified**; Hyprpaper's IPC is a binary protocol the script does not speak. |
| `existing-process-unverified` | A Hyprpaper already existed and was left untouched. It was not started by this script, and what it displays is not known (it may use an old config). |
| `failed` | Hyprpaper exited during the settle time. No static fallback. |
| `missing-image`, `hyprpaper-missing`, `rejected-unsafe-path` | Nothing was started, with the reason logged. |

Hyprpaper is started detached so it outlives a stopped or failing player.

**Path safety.** Only static image paths made of letters, digits, space and `_ . + / -` are written into a Hyprpaper config. Paths containing `#`, `$`, backslash, quotes, braces, newlines or other characters are **rejected** (`rejected-unsafe-path`); no escaping syntax is assumed. Spaces are accepted, but accepting them in a real Hyprpaper config has not been exercised on a workstation. Use a plain directory via `FOX_DEN_ASSET_DIR` if a path is rejected.

## Failure handling and bounds

- **Player exits:** the worker restarts it after 2 s, doubling to 30 s. A run of at least 30 s resets the counter. After **5 consecutive fast failures** on one output the worker stops retrying it; the static wallpaper stays. If every worker gave up, the script exits `1`.
- **Compositor disappears:** every 2 s the supervisor runs `hyprctl -j monitors`; after **3 consecutive failures** (about 6-9 s) it stops all workers and players and exits `0`.
- **Supervisor killed (`SIGKILL`, crash):** each worker checks every 2 s that its supervisor is the same process (pid and start time); when it is not, the worker stops its player and exits, so an orphan lives about 2 s. The worker, not the player, holds the session lock, so a new supervisor waits for it (step 2) instead of creating a duplicate. If a worker is killed too, the leftover player is stopped by identity at the next start (step 3). If only a worker dies, the live supervisor stops that player.
- **`SIGTERM`/`SIGINT`:** workers stop their players (`TERM`, then `KILL` after 3 s for that exact recorded process), the pid record is removed and the lock released. Hyprpaper is left running.
- **No video, no `mpvpaper`:** static only, exit `0`. No static image and no video: nothing starts.
- **Bad output names:** `FOX_DEN_WALLPAPER_OUTPUTS` entries and hyprctl names must start with a letter or digit (max 64 chars, `[A-Za-z0-9._:-]`); overrides that fail exit `2`, bad hyprctl names are skipped. `mpvpaper` is also called with `--` before the output so a name can never be read as an option. Video and static overrides must be absolute paths.

## Ownership and `stop`

Nothing is signalled by name. The supervisor and each player are identified by **recorded pid + process start time** (`/proc/<pid>/stat` field 22), so a reused pid never matches, and zombies count as gone. `stop` signals only a process that:

1. holds this session's lock directory record with a matching start time,
2. has an argument that resolves (through symlinks and its working directory) to this exact script, and
3. has this session's `HYPRLAND_INSTANCE_SIGNATURE` in its environment.

Anything else (stale record, reused pid, a process that only mentions the script's name) is refused with exit `1` and left alone.

## Commands

```bash
foxden-wallpaper.sh            # run (what autostart calls)
foxden-wallpaper.sh resolve    # print video, static image, config safety and outputs; starts nothing
foxden-wallpaper.sh status     # exit 0 running, 3 not running; shows static state and recent log
foxden-wallpaper.sh stop       # stop this session's supervisor only
```

## Asset resolution and compatibility

Directory: `$FOX_DEN_ASSET_DIR`, default `~/Pictures/Wallpapers/FoxDen`. Variant: `FOX_DEN_WALLPAPER_VARIANT` = `max` (default), `medium` or `minimal`.

For each asset id (`desktop-<variant>`, `desktop-static`):

1. The asset resolver `assets/fetch-assets.sh --print-path <id>` **if installed** (`$FOX_DEN_ASSET_RESOLVER`, or `assets/` beside the checkout the script really lives in, found through Stow symlinks). Output goes to a file and is accepted only as an absolute readable file. A resolver that times out (3 s) is **skipped for the rest of the run**, so a hung resolver delays startup once, not once per asset.
2. The role filename (`foxden-desktop-max.mp4`, `foxden-desktop-static.png`, ...).
3. The existing legacy filename (`foxden_max_animation_wallpaper`, `foxden_static_wallpaper`, ...).

Works with today's extensionless files and without the asset tooling. The filename table inside the script is a lookup fallback, not a manifest, and does no checksum verification.

## Migration from the old detached wallpaper

The old autostart left a detached `hyprpaper` and a forked `mpvpaper` that this script neither adopts nor stops. Do it deliberately, in this order:

1. Run `foxden-wallpaper.sh resolve` and check the video, static image and outputs.
2. Preferred: log out and back in. The old processes end with the session and the new autostart takes over.
3. Without logging out: stop the old `mpvpaper` yourself, by pid (`pgrep -a mpvpaper`, then `kill <pid>` for the wallpaper one only; do not touch an animated lock-preview player). Then run `foxden-wallpaper.sh`. A running `hyprpaper` is left as it is (`existing-process-unverified`).
4. Confirm with `foxden-wallpaper.sh status`.

The script never ends existing `mpvpaper` processes itself. Starting it while the old player runs gives two players on that output.

## Manual verification (owner-run, not performed by CI)

Use a disposable session or accept a brief wallpaper flicker:

1. `status` shows `running`, and `static fallback: started-unverified` (or existing-process).
2. Start a second copy: it exits `0` immediately; still one supervisor and one player per output.
3. `kill` one `mpvpaper` pid: it is restarted. `stop`: players exit, the static wallpaper remains.
4. `kill -9` the supervisor pid: players stop within a few seconds; starting again works without a duplicate.
5. Log out and in quickly: the new session gets its own wallpaper.

## Rollback

Restore the previous `hypr/.config/hypr/foxden/autostart.lua`, which launched `hyprpaper` and `mpvpaper` directly. The tracked `hyprpaper.conf` is unchanged, so the old behaviour works as before.

## Remaining limitations

- Monitors are detected once at start; a hot-plugged output needs a supervisor restart.
- Static fallback display is never verified (see above); an existing Hyprpaper may show something else.
- Tested only with fake `hyprctl`, `mpvpaper`, `hyprpaper` and `pgrep`; real compositor, real Hyprpaper config parsing (including spaces in paths) and real `mpvpaper` restarts are unverified.
- Orphan shutdown, compositor-loss detection and ownership checks poll, so they are bounded by the 2 s interval and not instantaneous.
- A worker killed with `SIGKILL` while the supervisor is alive is not restarted for that output until the supervisor restarts.
