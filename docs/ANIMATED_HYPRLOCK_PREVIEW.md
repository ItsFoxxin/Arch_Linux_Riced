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

- Running Hyprland session with `hyprctl`, `hyprlock`, `mpvpaper`, Bash and Python 3.9+ on Linux with `os.pidfd_open`, `signal.pidfd_send_signal`, `O_NOFOLLOW`, `O_DIRECTORY`, `O_CLOEXEC` and compatible runtime kernel support. The supervisor checks API and pidfd availability before compositor mutation. Python's JSON parser replaces the launcher's `jq` dependency. The kernel must support pidfds (Linux 5.3+); availability is checked before mutation.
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
| Exclusive guard / preflight | Nonblocking per-user flock on checked runtime inode; validate Python/kernel APIs, commands, files, eDP-1, numbered workspace, xray=false and `hyprctl locked=false` | Reject without compositor changes |
| Workspace selection | Create exclusive owner-only marker using O_EXCL/O_NOFOLLOW and directory fd; hold descriptor throughout run, check inode/ownership/type/mode before mutation or deletion | Refuse retries if marker exists; tampering causes degraded recovery |
| Player startup / limited readiness | Start direct child, retain pidfd, observe one second of liveness; recheck monitor/workspace/client snapshot | Attempt verified cleanup; liveness is not opacity |
| Xray enablement | Record attempted mutation before IPC; verify true; recheck workspace/monitor/clients and player | Attempt verified reset even if enable command failed |
| Lock invocation | Start Hyprlock in its own session; observe `hyprctl locked=true` within bounded time, and require normal exit plus `locked=false` before cleanup | Abnormal exit, uncertain/timeout lock state, or running lock: preserve xray/player and marker; no watchdog or forced unlock |
| Normal completion | Hyprlock returns zero after lock state was observed and compositor reports unlocked | These observations do not prove PAM success or continued display opacity |
| Cleanup | First reject ambiguous lock state; then verify xray=false before signaling direct child via pidfd (or Popen sole-reaper fallback if pidfd acquisition failed); bounded workspace checks immediately before focus | Player exit is not proof that the overlay vanished; compositor state may change after checks; degraded on failed checks |
| Degraded recovery | Exit 2; do not start another preview while marker exists | Manual recovery only after safe unlock |

IPC commands have a three-second timeout each. The player receives SIGTERM and, only after xray is confirmed false, SIGKILL through its pidfd if needed, with bounded waits. If pidfd acquisition fails immediately after Popen, the sole unreaped direct-child handle can be used for narrow termination in pre-lock recovery; never use process names or marker PIDs to signal. The launcher never signals Hyprlock. The guard inode is never unlinked; the OS releases the advisory lock on exit, including SIGKILL. The recovery marker is created with 0600 permissions, exclusive creation and no symlink following before workspace mutation. The supervisor retains an open descriptor, checks mode/owner/link count and the path's inode/device using a pinned directory fd, then unlinks only that inode after successful process-level cleanup. Same-UID hostile modification and runtime-directory loss remain outside guarantees. It is not a stale-PID lock, and its recorded PIDs are diagnostic only. The runtime directory is session-scoped, not durable across reboot or runtime-directory removal.

Exit codes: 0 = normal process-level completion with observed compositor unlocked and xray=false, not verified authentication or visual coverage; 1 = prerequisite/launch/player failure or duplicate invocation (cleanup completed at process level if needed); 2 = degraded/unresolved recovery; 128 + signal = interrupted launcher with process-level cleanup (e.g. 143 for SIGTERM). A degraded result takes precedence over other exit codes.

### Failure model and unresolved confidentiality risks

| Failure | Behavior / remaining limitation |
| --- | --- |
| Missing/unreadable media or config | Fail before workspace/xray changes; file readability does not prove decodability |
| Player startup failure or exit before locking | Abort and attempt cleanup; a race between last liveness check and lock startup remains |
| Player exits during lock | Warn; do not alter lock state; wait for Hyprlock to exit. Underlying content may be visible |
| Hyprlock spawn error | If no lock was started, cleanup only while compositor reports unlocked; if lock was started but exits abnormally, or never visibly enters lock state, preserve xray, video and marker without automatic removal/restoration |
| Launcher SIGINT/SIGTERM/SIGHUP | Record signal; before lock, abort at checkpoint; while lock runs, defer until exit. Separate child sessions reduce terminal process-group signal propagation, not arbitrary external signals |
| SIGKILL, power loss, interpreter failure | No guaranteed cleanup; surviving overlay/lock and xray may persist; marker may survive within the runtime directory |
| IPC failure or reset not verified | Do not intentionally remove live overlay or restore workspace; report degraded recovery |
| Monitor/workspace changes | Check snapshots before locking, during cleanup and immediately before workspace dispatch; leave marker and report degraded on mismatch. IPC snapshots/dispatch are not atomic; external changes still race after the last check |
| Duplicate launch | Reject while flock held; unresolved marker also blocks retries |
| Player forks/detaches or renderer stalls | Direct child exit does not verify compositor layer removal or visual opacity; detached descendants or compositor layers may remain; real mpvpaper foreground and Hyprland IPC semantics require later independent runtime review |

**F-01–F-07 correction disposition:** F-01: bounded by observed compositor lock state and abnormal-exit inhibition, not proof of PAM or fail-closed security; F-02: narrower immediate checks, async race remains; F-03: directory-fd, inode, type, mode, owner and exclusive marker checks; F-04: no assertion of confirmed overlay removal; F-05: unreaped direct-child fallback on pidfd acquisition error; F-06: process-level diagnostics only; F-07: fail-before-mutation Linux/Python/pidfd API checks and mocked failure regression. These are source-level mitigations, not independent workstation findings.

Xray may render underlying workspace content. A temporary workspace is not an isolation boundary. External video cannot guarantee confidentiality; monitor/workspace changes, player loss, asynchronous compositor state and untrappable failures remain intrinsic risks. Normal authentication success does not establish abnormal-exit security. Static Hyprlock remains the normal lock. Issue #12's production NO-GO remains in force.

### Source-only regression tests

From the repository root, on Linux with Python/pidfd support:

    bash -n hypr/.config/hypr/scripts/foxden-lock-animated-test.sh
    python3 -m unittest discover -s tests -p test_animated_lock_preview.py -v

The tests substitute isolated mock executables for hyprctl, mpvpaper and Hyprlock. They cover normal/repeated lifecycle, cleanup idempotence, missing media, concurrent invocation/deferred SIGTERM, owned-player isolation, xray ordering and failure, player startup/pidfd acquisition failure, abnormal Hyprlock exit (compositor locked and unlocked), lost player during lock, unexpected workspace and restoration races, symlink/replaced/permission-altered recovery markers, unknown lock status and missing pidfd Python API. They do not invoke PAM or a real compositor. They do not establish rendering or lock security.

## Security and exceptional recovery

- The password is authenticated by the normal Hyprlock PAM module; the MP4 is **visual-only**. Do not change PAM or bypass authentication to debug art.
- Do **not** bind the preview to the normal Lock command, use it on multiple displays, or start `hyprlock-animated.conf` alone. The normal launcher in `waybar/.config/waybar/scripts/foxden-launcher.sh` calls static `hyprlock`.
- If the test exits abnormally, once you are safely back in a working unlocked Hyprland session, explicitly turn off xray **before** interacting with sensitive windows:

  ```bash
  hyprctl eval 'hl.config({ misc = { session_lock_xray = false } })'
  hyprctl getoption misc:session_lock_xray
  ```

- **Do not interpret process exit as proof of unlock.** For manual recovery, inspect `hyprctl locked` and ensure the compositor reports unlocked, but recognize even that is not independent authentication evidence. On abnormal lock exits, do not automatically disable xray, stop the video or change workspace; consult trusted recovery procedures if lock state is uncertain.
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
