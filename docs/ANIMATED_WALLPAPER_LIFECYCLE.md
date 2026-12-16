# Animated desktop wallpaper lifecycle

`hypr/.config/hypr/scripts/foxden-wallpaper.sh` replaces the two independent launches (`hyprpaper` and `mpvpaper --fork ... eDP-1`) that autostart used to fire at Hyprland start. It is source-level only: CI exercises it with fake programs, and **nothing here has been activated on a workstation**. Lock screen, greeter, PAM and SSH are not involved.

## What it does, in order

1. **Checks the session**: `XDG_RUNTIME_DIR`, `HYPRLAND_INSTANCE_SIGNATURE` and `WAYLAND_DISPLAY` must be set, otherwise it exits `2` without starting anything.
2. **Takes a single-instance lock** (`flock` on `$XDG_RUNTIME_DIR/foxden-wallpaper/lock`). A second start logs "already running" and exits `0`; the child programs do not inherit the lock, so a crashed supervisor never leaves it held.
3. **Resolves assets** (below) and **detects outputs** from `hyprctl -j monitors` (disabled monitors skipped; names must match `[A-Za-z0-9._:-]`).
4. **Starts the static fallback first.** If no `hyprpaper` is running it writes `$XDG_RUNTIME_DIR/foxden-wallpaper/hyprpaper.conf` for the resolved static image and starts it detached, so it survives player failures. A Hyprpaper that is already running is left untouched.
5. **Supervises one `mpvpaper` per output** in the foreground, with the same options as before (`--auto-stop --auto-mode FULL`, `no-audio --loop-file=inf`). Hyprland's autostart runs the script as its own long-lived process.

## Failure handling

- A player that exits is restarted after a delay that doubles from 2 s up to 30 s.
- A run lasting at least 30 s resets the counter. After **5 consecutive fast failures** on an output the supervisor stops retrying it; the static wallpaper stays on screen. If every output gave up, the script exits `1`.
- No video found, or `mpvpaper` not installed: the static wallpaper only, exit `0`. No static image and no video: nothing is started, exit `0`.
- `SIGTERM`/`SIGINT` stops the players it started, removes its pid file and releases the lock. Hyprpaper is deliberately left running.
- It never signals anything by name (no `pkill`/`killall`). `stop` signals only the pid recorded in the lock directory, and only if that process's command line contains `foxden-wallpaper.sh`.

## Commands

```bash
foxden-wallpaper.sh            # run (what autostart calls)
foxden-wallpaper.sh resolve    # print video, static image and outputs; starts nothing
foxden-wallpaper.sh status     # exit 0 running, 3 not running; shows the last log lines
foxden-wallpaper.sh stop       # stop this supervisor only
```

Runtime files live under `$XDG_RUNTIME_DIR/foxden-wallpaper/` (`lock`, `pid`, `wallpaper.log`, `hyprpaper.conf`) and disappear at logout.

## Asset resolution and compatibility

Directory: `$FOX_DEN_ASSET_DIR`, default `~/Pictures/Wallpapers/FoxDen`. Variant: `FOX_DEN_WALLPAPER_VARIANT` = `max` (default), `medium` or `minimal`.

For each asset id (`desktop-<variant>`, `desktop-static`) the order is:

1. The asset resolver, `assets/fetch-assets.sh --print-path <id>`, **if it is installed** (`$FOX_DEN_ASSET_RESOLVER`, or `assets/fetch-assets.sh` next to the repository checkout the script lives in). Its output is used only if it is an absolute path to a readable file.
2. The role filename in the directory (`foxden-desktop-max.mp4`, `foxden-desktop-static.png`, ...).
3. The existing legacy filename (`foxden_max_animation_wallpaper`, `foxden_static_wallpaper`, ...).

The resolver is optional, so this works with today's extensionless filenames and before the asset-distribution tooling exists on the branch. The filename table inside the script is a fallback lookup only; it is not a manifest and does no checksum verification. `FOX_DEN_WALLPAPER_VIDEO`, `FOX_DEN_WALLPAPER_STATIC` and `FOX_DEN_WALLPAPER_OUTPUTS` override resolution and detection.

## Manual verification (owner-run, not performed by CI)

Do this in a disposable Hyprland session or after a snapshot; the live wallpaper processes were not touched when this was written.

1. `foxden-wallpaper.sh resolve` shows your video, static image and outputs.
2. Start it twice; confirm one supervisor (`status`) and one `mpvpaper` per output.
3. `kill` one `mpvpaper` by its pid; confirm it is restarted. Stop the supervisor with `stop`; confirm the players exit and the static wallpaper remains.
4. Rename the video temporarily; confirm only the static wallpaper shows.

## Rollback

Restore the previous `hypr/.config/hypr/foxden/autostart.lua` (it launched `hyprpaper` and `mpvpaper` directly). The tracked `hyprpaper.conf` is unchanged, so the old behaviour works as before. An already-running old wallpaper is not disturbed by this script.

## Limitations

- Existing live processes started by the old autostart are not adopted or restarted; the script sees a running Hyprpaper and leaves it, and a running `mpvpaper` from the old launch is not detected, so log out/in (or stop the old players) when switching.
- Monitors are detected once at start; hot-plugged outputs need a restart of the supervisor.
- Fixture tests use fake `hyprctl`, `mpvpaper`, `hyprpaper` and `pgrep`; real compositor behaviour is unverified.
