# Fox Den Midnight animated Hyprlock — isolated manual preview

> **PREVIEW ONLY:** The animated lock screen is **not** the production lock, a login screen, an autostart service, or a replacement for `hyprlock.conf`. It uses the user's local lock animation, a transparent Hyprlock background and Hyprland `session_lock_xray` to render an overlay. Review the security and recovery section **before** attempting it.

## Current source location — no obsolete feature branch required

The preview files have already been merged into `dev`:

- `hypr/.config/hypr/hyprlock-animated.conf`
- `hypr/.config/hypr/scripts/foxden-lock-animated-test.sh`

**Do not fetch or switch to `feat/foxden-animated-hyprlock`** as previous revisions of this guide advised. The standalone preview can run **directly from an existing reviewed `dev` checkout**, without installing either file into `~/.config`, changing lock bindings or replacing the running desktop's Stow links:

```bash
# Run from the repository root containing the two tracked preview files.
bash hypr/.config/hypr/scripts/foxden-lock-animated-test.sh
```

If you specifically want a separate worktree, fetch `dev` and create it **once**, from a clean primary repository:

```bash
git fetch origin dev
git worktree add --detach ../Arch_Linux_Riced_locktest origin/dev
bash ../Arch_Linux_Riced_locktest/hypr/.config/hypr/scripts/foxden-lock-animated-test.sh
```

The `worktree add` command fails if that directory is already a registered worktree. **Do not rerun it over an existing directory.** To reuse one, inspect `git worktree list` and `git -C ../Arch_Linux_Riced_locktest status --short --branch`; only if its changes are safely saved, update that worktree to the reviewed `origin/dev` revision. Never discard uncommitted desktop modifications just to preview a lock. You do **not** need a worktree if your main checkout is already at the desired reviewed revision.

The preview script resolves the `.conf` relative to its own location, so it works from a checkout or an installed Stow package. Override the local video/config with `FOX_DEN_LOCK_VIDEO` and `FOX_DEN_LOCK_CONFIG` **only after checking each file**.

## Intended layout and prerequisites

The lock panel is approximately **560 × 610** pixels near the **left bench** on the intended **1920 × 1080** laptop display, keeping the fox visible on the right. It contains a mint rule, a small bilingual status line, Pennsylvania and Seoul 24-hour clocks, and a password field handled by PAM. The static layout uses fixed pixel offsets; other screen dimensions and scales require human visual review.

The tracked launcher enforces these prerequisites **before** it opens a lock:

- Running Hyprland session with `hyprctl`, `hyprlock`, `mpvpaper`, Bash and Python 3.9+ with Linux `pidfd_open` and `pidfd_send_signal` available. Python's JSON parser replaces the launcher's `jq` dependency. The kernel must support pidfds (Linux 5.3+); availability is checked before mutation.
- A private, user-owned `XDG_RUNTIME_DIR` and no unresolved preview recovery marker.
- Exactly **one active monitor**, named `eDP-1`.
- Current workspace with a positive integer ID; no special workspace.
- `hyprctl getoption misc:session_lock_xray` reporting **`bool: false`** at start.
- Readable `~/Pictures/Wallpapers/FoxDen/foxden_hyprlock_animated.mp4` (local-only, not in Git).
- Readable animated config and the two theme fonts `Monaspace Radon NF` and `LXGW WenKai Mono KR` for matching appearance.

The full source-video resolution and frame rate are **not verified from repository contents**, because the MP4 is intentionally untracked. The command uses `mpvpaper` with `--panscan=1.0` and infinite looping to fill the preview layer; a wide source may be cropped. The preview does **not** alter or re-encode the video.

## How the launcher works

The shell entry point now replaces itself with a Python supervisor, retaining the existing command, video path, overlay options and animated configuration. No system service is introduced.

### Lifecycle and permitted transitions

| State | Entry / transition | Failure behavior |
| --- | --- | --- |
| Exclusive guard / preflight | Nonblocking per-user advisory flock on a private runtime inode; verify commands, files, pidfd support, one eDP-1, numbered workspace and xray=false | Reject without compositor changes |
| Workspace selection | Create exclusive recovery marker before first mutation; focus unique named workspace; check monitor, workspace and reported clients | Attempt verified cleanup |
| Player startup / limited readiness | Start direct child, retain pidfd, observe one second of liveness; recheck monitor/workspace/client snapshot | Attempt verified cleanup; liveness is not opacity |
| Xray enablement | Record attempted mutation before IPC; verify true; recheck workspace/monitor/clients and player | Attempt verified reset even if enable command failed |
| Lock invocation | Start Hyprlock in its own session; wait for exit, observe player liveness only | No watchdog changes to lock state; defer launcher signals |
| Normal completion | Hyprlock returns zero; this is a process result, not independent PAM evidence | Player loss or pending signal produces nonzero launcher status |
| Cleanup | Verify xray=false before intentional overlay removal; signal/reap only direct child using pidfd; restore recorded workspace only if still on preview workspace and monitor check passes | Preserve recovery marker and report degraded state on unverified steps |
| Degraded recovery | Exit 2; do not start another preview while marker exists | Manual recovery only after safe unlock |

IPC commands have a three-second timeout each. The player receives SIGTERM and, only after xray is confirmed false, SIGKILL through its pidfd if needed, with bounded waits. The launcher never signals Hyprlock. The guard inode is never unlinked; the OS releases the advisory lock on exit, including SIGKILL. The recovery marker is created before workspace mutation and removed only after verified cleanup. It is not a stale-PID lock, and its recorded PIDs are diagnostic only. The runtime directory is session-scoped, not durable across reboot or runtime-directory removal.

Exit codes: 0 = normal process completion and verified cleanup; 1 = prerequisite/launch/player failure or duplicate invocation (cleanup verified if needed); 2 = degraded or unresolved recovery; 128 + signal = interrupted launcher with verified cleanup (e.g. 143 for SIGTERM). A degraded result takes precedence over other exit codes.

### Failure model and unresolved confidentiality risks

| Failure | Behavior / remaining limitation |
| --- | --- |
| Missing/unreadable media or config | Fail before workspace/xray changes; file readability does not prove decodability |
| Player startup failure or exit before locking | Abort and attempt cleanup; a race between last liveness check and lock startup remains |
| Player exits during lock | Warn; do not alter lock state; wait for Hyprlock to exit. Underlying content may be visible |
| Hyprlock spawn error | Attempt verified cleanup; nonzero child exit is treated as ambiguous and workspace restoration deferred |
| Launcher SIGINT/SIGTERM/SIGHUP | Record signal; before lock, abort at checkpoint; while lock runs, defer until exit. Separate child sessions reduce terminal process-group signal propagation, not arbitrary external signals |
| SIGKILL, power loss, interpreter failure | No guaranteed cleanup; surviving overlay/lock and xray may persist; marker may survive within the runtime directory |
| IPC failure or reset not verified | Do not intentionally remove live overlay or restore workspace; report degraded recovery |
| Monitor/workspace changes | Check snapshots before locking and during cleanup; do not override unexpected workspace; changes during lock are not prevented or monitored |
| Duplicate launch | Reject while flock held; unresolved marker also blocks retries |
| Player forks/detaches or renderer stalls | Direct child pidfd does not track arbitrary descendants or prove video output; real mpvpaper foreground behavior remains to be validated |

Xray may render underlying workspace content. A temporary workspace is not an isolation boundary. External video cannot guarantee confidentiality; monitor/workspace changes, player loss, asynchronous compositor state and untrappable failures remain intrinsic risks. Normal authentication success does not establish abnormal-exit security. Static Hyprlock remains the normal lock. Issue #12's production NO-GO remains in force.

### Source-only regression tests

From the repository root, on Linux with Python/pidfd support:

    bash -n hypr/.config/hypr/scripts/foxden-lock-animated-test.sh
    python3 -m unittest discover -s tests -p test_animated_lock_preview.py -v

The tests substitute isolated mock executables for hyprctl, mpvpaper and Hyprlock. They cover normal/repeated lifecycle, cleanup idempotence, missing media, concurrent invocation and deferred SIGTERM, owned player isolation, reset ordering, reset failure and retry refusal, player startup failure, nonzero Hyprlock exit, player loss during lock and unexpected workspace. They do not invoke PAM or a real compositor. They do not establish rendering or lock security.

## Security and exceptional recovery

- The password is authenticated by the normal Hyprlock PAM module; the MP4 is **visual-only**. Do not change PAM or bypass authentication to debug art.
- Do **not** bind the preview to the normal Lock command, use it on multiple displays, or start `hyprlock-animated.conf` alone. The normal launcher in `waybar/.config/waybar/scripts/foxden-launcher.sh` calls static `hyprlock`.
- If the test exits abnormally, once you are safely back in a working unlocked Hyprland session, explicitly turn off xray **before** interacting with sensitive windows:

  ```bash
  hyprctl eval 'hl.config({ misc = { session_lock_xray = false } })'
  hyprctl getoption misc:session_lock_xray
  ```

- After a safe unlock, ensure no preview launcher is active. Inspect the recovery marker at `$XDG_RUNTIME_DIR/foxden-animated-lock.recovery` and verify xray is false using the commands above. If the compositor is unavailable or the state is ambiguous, use a trusted TTY/recovery session; do not force-unlock or kill Hyprlock. Do not remove the overlay while xray is unverified.
- If a preview player survived, independently establish its identity and ownership before stopping it. Never signal a PID merely because it appears in the marker; never use a broad `pkill mpvpaper`. Restore the original workspace only when safe. After verifying no preview or lock is active, xray=false, no preview-owned player remains and the workspace is safe, acquire the same guard for the manual recovery operation (for example, using `flock -n` on the existing guard file with a command that removes only the recovery marker after the checks). Never unlink the guard inode. If any check is uncertain, leave the marker and seek review.
- Source rollback before merge: close the draft PR or abandon the isolated branch after preserving any needed work. If later integrated under separate authorization, revert the reviewed Issue #19 commits via a new PR, not a destructive reset. Source rollback does not reset a live compositor; complete safe recovery separately.
- For ordinary locking, retain `hypr/.config/hypr/hyprlock.conf`, which uses the two tracked static PNGs and **does not require xray or the local MP4**. Fix its host-specific absolute asset paths when moving between users.
- If the configuration looks wrong on a different resolution, stop after a safe unlock, inspect the fixed offsets and local clip outside a lock. Do not relax the single-display or xray precondition as a cosmetic workaround.

## Owner-only acceptance checks

After the owner intentionally runs the test on a recoverable device, record:

- [ ] The correct local lock video plays full-bleed and loops acceptably; the fox remains visible to the right of the bench-side panel.
- [ ] Both clocks, Korean labels, focus and password check/failure feedback remain readable.
- [ ] Normal PAM authentication unlocks without a forced kill.
- [ ] The original numbered workspace is restored.
- [ ] The preview player is gone and `misc:session_lock_xray` reports **`bool: false`**.
- [ ] The normal static lock path still works; no production binding or greeter files changed.

These are **not** CI checks and have not been executed under Issue #19's source-only authorization. See [full manual runtime checklist](VALIDATION_RUNTIME_CHECKLIST.md), [desktop configuration](DESKTOP_CONFIGURATION.md), and [greeter/media recovery](GREETER_WALLPAPER_RECOVERY.md).
