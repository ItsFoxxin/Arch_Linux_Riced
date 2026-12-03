#!/usr/bin/env bash
# Manual preview only. Never bind this to the production lock hotkey.
set -Eeuo pipefail
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
command -v python3 >/dev/null || { echo 'Missing requirement: python3' >&2; exit 1; }
# Replace Bash so signals reach the supervisor even while Hyprlock is running.
exec python3 - "$script_dir" <<'PY'
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid

OUTPUT = 'eDP-1'
OPTION = 'misc:session_lock_xray'
video = Path(os.environ.get('FOX_DEN_LOCK_VIDEO', str(Path.home() / 'Pictures/Wallpapers/FoxDen/foxden_hyprlock_animated.mp4')))
cfg = Path(os.environ.get('FOX_DEN_LOCK_CONFIG', str(Path(sys.argv[1]) / '../hyprlock-animated.conf')))
interrupted = 0


def log(message):
    print(message, file=sys.stderr, flush=True)


def on_signal(signum, _frame):
    global interrupted
    interrupted = interrupted or signum


def checkpoint():
    if interrupted:
        raise RuntimeError('Launcher interrupted')


def ipc(*args):
    return subprocess.run(['hyprctl', *args], capture_output=True, text=True,
                          check=True, timeout=3).stdout


def xray(expected):
    return [line for line in ipc('getoption', OPTION).splitlines() if line.startswith('bool:')] == [f'bool: {str(expected).lower()}']


def set_xray(value):
    ipc('eval', 'hl.config({ misc = { session_lock_xray = ' + str(value).lower() + ' } })')
    if not xray(value):
        raise RuntimeError(f'Could not confirm session_lock_xray={str(value).lower()}')


def single_monitor():
    monitors = json.loads(ipc('-j', 'monitors'))
    if len(monitors) != 1 or monitors[0]['name'] != OUTPUT:
        raise RuntimeError('Preview requires only eDP-1 enabled')


def workspace():
    return json.loads(ipc('-j', 'activeworkspace'))


def focus(target):
    ipc('dispatch', 'hl.dsp.focus({ workspace = ' + target + ' })')


def verify_temp(name):
    single_monitor()
    if workspace()['name'] != name:
        raise RuntimeError('Temporary workspace is not active')
    if any(c['workspace']['name'] == name for c in json.loads(ipc('-j', 'clients'))):
        raise RuntimeError('Temporary workspace contains clients')


def runtime_guard():
    runtime = Path(os.environ['XDG_RUNTIME_DIR'])
    st = runtime.lstat()
    if not runtime.is_absolute() or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise RuntimeError('XDG_RUNTIME_DIR must be a private, owned directory')
    fd = os.open(runtime / 'foxden-animated-lock.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1 or st.st_mode & 0o077:
            raise RuntimeError('Unsafe preview guard file')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd, runtime / 'foxden-animated-lock.recovery'


class Preview:
    def __init__(self, marker):
        self.marker = marker
        self.name = 'foxden-lock-test-' + uuid.uuid4().hex
        self.previous = None
        self.player = None
        self.pidfd = None
        self.xray_attempted = False
        self.lock = None
        self.lock_normal = False
        self.marked = False

    def run(self):
        log('Preflight')
        for cmd in ('hyprctl', 'hyprlock', 'mpvpaper'):
            if not shutil.which(cmd):
                raise RuntimeError('Missing requirement: ' + cmd)
        for path in (video, cfg):
            if not path.is_file() or not os.access(path, os.R_OK):
                raise RuntimeError('Missing or unreadable local file: ' + str(path))
        # Fail before changing compositor state if Linux pidfds are unavailable.
        os.close(os.pidfd_open(os.getpid()))
        if not hasattr(signal, 'pidfd_send_signal'):
            raise RuntimeError('Python pidfd_send_signal unavailable')
        single_monitor()
        self.previous = workspace()['id']
        if type(self.previous) is not int or self.previous <= 0:
            raise RuntimeError('Start from a numbered workspace')
        if not xray(False):
            raise RuntimeError('Session lock xray must start disabled')
        checkpoint()
        with self.marker.open('x') as marker:
            self.marked = True
            marker.write(f'launcher={os.getpid()}\nprevious={self.previous}\ntemporary={self.name}\n')
        log('Selecting temporary workspace')
        focus('"name:' + self.name + '"')
        verify_temp(self.name)
        checkpoint()
        log('Starting preview-owned player')
        self.player = subprocess.Popen(['mpvpaper', '--layer', 'overlay', '-o',
            'no-audio --loop-file=inf --panscan=1.0', OUTPUT, str(video)],
            stdin=subprocess.DEVNULL, start_new_session=True)
        self.pidfd = os.pidfd_open(self.player.pid)
        with self.marker.open('a') as marker:
            marker.write(f'player={self.player.pid}\n')
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            checkpoint()
            if self.player.poll() is not None:
                raise RuntimeError('Player exited during startup')
            time.sleep(0.05)
        verify_temp(self.name)
        checkpoint()
        if not xray(False) or self.player.poll() is not None:
            raise RuntimeError('Pre-lock readiness changed')
        log('Enabling temporary xray (player liveness is not proof of opacity)')
        self.xray_attempted = True
        set_xray(True)
        verify_temp(self.name)
        checkpoint()
        if self.player.poll() is not None:
            raise RuntimeError('Player exited before locking')
        log('Starting Hyprlock; launcher signals are deferred until it exits')
        self.lock = subprocess.Popen(['hyprlock', '--config', str(cfg)],
                                stdin=subprocess.DEVNULL, start_new_session=True)
        player_lost = False
        while True:
            if not player_lost and self.player.poll() is not None:
                player_lost = True
                log('WARNING: player exited while Hyprlock was running; confidentiality is not assured')
            try:
                result = self.lock.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                pass  # Never change lock state or signal Hyprlock to recover.
        self.lock_normal = result == 0
        if not self.lock_normal:
            raise RuntimeError(f'Hyprlock exited with status {result}; lock state not established')
        if player_lost or self.player.poll() is not None:
            raise RuntimeError('Player exited before normal cleanup')
        checkpoint()

    def cleanup(self):
        if not self.marked:
            return True
        log('Cleanup: confirm xray disabled before intentional player removal')
        try:
            if self.lock is not None and self.lock.poll() is None:
                raise RuntimeError('Hyprlock still running; refusing to change lock state')
            if self.xray_attempted:
                set_xray(False)
            elif not xray(False):
                raise RuntimeError('Unexpected xray state; refusing to remove overlay')
            if self.player is not None and self.player.poll() is None:
                if self.pidfd is None:
                    raise RuntimeError('No verified player handle; refusing PID-based kill')
                try:
                    signal.pidfd_send_signal(self.pidfd, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    self.player.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    self.player.wait(timeout=2)
            if self.lock is not None and not self.lock_normal:
                raise RuntimeError('Ambiguous lock exit; workspace restoration deferred')
            single_monitor()
            current = workspace()
            if current['name'] == self.name:
                focus(str(self.previous))
                if workspace()['id'] != self.previous:
                    raise RuntimeError('Original workspace restoration not confirmed')
            elif current['id'] != self.previous:
                raise RuntimeError('Unexpected workspace; refusing to override it')
            self.marker.unlink()
            self.marked = False
            log('Cleanup verified: xray disabled, owned player exited, original workspace active')
            return True
        except Exception as exc:
            log(f'DEGRADED RECOVERY: {exc}; retain {self.marker}; recover only after safe unlock')
            return False


def main():
    os.umask(0o077)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)
    try:
        fd, marker = runtime_guard()
    except BlockingIOError:
        log('Another animated preview is running')
        return 1
    except Exception as exc:
        log(f'Runtime guard failed: {exc}')
        return 1
    preview = Preview(marker)
    status = 0
    try:
        if os.path.lexists(marker):
            log(f'DEGRADED RECOVERY: unresolved marker {marker}; refusing new preview')
            return 2
        try:
            preview.run()
        except Exception as exc:
            log(f'Preview failed: {exc}')
            status = 1
        if not preview.cleanup():
            return 2
        return 128 + interrupted if interrupted else status
    finally:
        if preview.pidfd is not None:
            os.close(preview.pidfd)
        os.close(fd)  # Never unlink the guard inode; other launchers may hold it.


sys.exit(main())
PY
