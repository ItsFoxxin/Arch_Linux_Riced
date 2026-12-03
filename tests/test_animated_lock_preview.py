"""Source-only Linux regression suite. No real Hyprland, PAM, mpvpaper or lock."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'hypr/.config/hypr/scripts/foxden-lock-animated-test.sh'
MOCK = r'''#!/bin/bash
set -eu
root=$MOCK_ROOT
mode=${MOCK_MODE:-}
event() { printf '%s\n' "$1" >> "$root/events"; }
case ${0##*/} in
mpvpaper)
    event player-start
    echo "$$" >> "$root/players"
    [[ $mode != player-fail ]] || exit 4
    trap 'event player-stop; exit 0' TERM
    if [[ $mode == player-during ]]; then
        while [[ ! -e $root/player-exit ]]; do sleep .1; done
        event player-exit; exit 4
    fi
    while :; do sleep .1; done ;;
hyprlock)
    event lock-start
    echo true > "$root/locked"
    if [[ $mode == lock-crash-locked ]]; then
        event lock-crash; exit 4
    fi
    if [[ $mode == lock-fail ]]; then
        echo false > "$root/locked"; event lock-crash; exit 4
    fi
    if [[ $mode != hold && $mode != reset-fail && $mode != player-during && $mode != workspace-race ]]; then
        sleep .35
    else
        while [[ ! -e $root/release ]]; do sleep .1; done
    fi
    echo false > "$root/locked"
    event lock-end ;;
hyprctl)
    case "$*" in
    '-j monitors') echo '[{"name":"eDP-1"}]' ;;
    '-j activeworkspace')
        if [[ $mode == workspace-race && -e $root/xray-off ]]; then
            n=0; [[ ! -e $root/post-count ]] || read -r n < "$root/post-count"
            n=$((n+1)); echo "$n" > "$root/post-count"
            if ((n >= 2)); then echo '8 8' > "$root/ws"; fi
        fi
        read -r id name < "$root/ws"
        printf '{"id":%s,"name":"%s"}\n' "$id" "$name" ;;
    '-j clients') echo '[]' ;;
    'locked')
        [[ $mode != locked-unknown ]] || { echo UNKNOWN; exit 0; }
        cat "$root/locked" ;;
    getoption*) read -r value < "$root/xray"; echo "bool: $value" ;;
    eval*)
        value=false; [[ $2 != *' = true'* ]] || value=true
        event "xray-$value"
        if [[ $value == false ]]; then touch "$root/xray-off"; fi
        if [[ $mode != reset-fail || $value != false ]]; then echo "$value" > "$root/xray"; fi ;;
    dispatch*)
        if [[ $2 =~ name:([a-z0-9-]+) ]]; then echo "-99 ${BASH_REMATCH[1]}" > "$root/ws"
        else [[ $2 =~ workspace[[:space:]]=[[:space:]]([0-9]+) ]]; echo "${BASH_REMATCH[1]} ${BASH_REMATCH[1]}" > "$root/ws"; event restore; fi ;;
    *) echo "Unknown hyprctl: $*" >&2; exit 3 ;; esac ;;
esac
'''

SITE = '''import os, signal
if os.environ.get('MOCK_PIDFD_FAIL') == '1':
    original = os.pidfd_open
    def fail_child(pid, flags=0):
        if pid != os.getpid():
            raise OSError(22, 'mock pidfd acquisition failure')
        return original(pid, flags)
    os.pidfd_open = fail_child
if os.environ.get('MOCK_BAD_API') == '1':
    if hasattr(signal, 'pidfd_send_signal'):
        del signal.pidfd_send_signal
'''


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runtime = self.root / 'runtime'; self.runtime.mkdir(mode=0o700)
        self.marker = self.runtime / 'foxden-animated-lock.recovery'
        self.bin = self.root / 'bin'; self.bin.mkdir()
        for name in ('hyprctl', 'hyprlock', 'mpvpaper'):
            file = self.bin / name; file.write_text(MOCK); file.chmod(0o700)
        # Intercept only this test's launched Python interpreter; the container's
        # environment already has a global sitecustomize module.
        wrapper = ('#!/bin/bash\n'
                   'if [[ ${MOCK_PIDFD_FAIL:-} == 1 || ${MOCK_BAD_API:-} == 1 ]]; then\n'
                   '  tmp=$(mktemp "$MOCK_ROOT/inject.XXXXXX.py")\n'
                   '  cat > "$tmp" <<\'PYINJECT\'\n' + SITE + "\nPYINJECT\n"
                   '  cat >> "$tmp"\n'
                   f'  exec "{sys.executable}" "$tmp" "${{@:2}}"\n'
                   'fi\n'
                   f'exec "{sys.executable}" "$@"\n')
        (self.bin / 'python3').write_text(wrapper)
        (self.bin / 'python3').chmod(0o700)
        for name in ('video', 'config', 'events'): (self.root / name).touch()
        (self.root / 'ws').write_text('3 3\n')
        (self.root / 'xray').write_text('false\n')
        (self.root / 'locked').write_text('false\n')
        self.env = dict(os.environ, PATH=str(self.bin) + ':' + os.environ['PATH'],
                        PYTHONPATH=str(self.bin), XDG_RUNTIME_DIR=str(self.runtime),
                        MOCK_ROOT=str(self.root), FOX_DEN_LOCK_VIDEO=str(self.root / 'video'),
                        FOX_DEN_LOCK_CONFIG=str(self.root / 'config'))
        self.procs = []
        self.addCleanup(self.stop_mocks)

    def stop_mocks(self):
        (self.root / 'release').touch()
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    p.kill(); p.wait()
            if hasattr(p, 'logpath'):
                continue
            if p.stdout: p.stdout.close()
        # Test-only recovery of mock processes whose command line matches our
        # unique temporary executable, even if the production marker was swapped.
        players = self.root / 'players'
        if players.exists():
            for value in players.read_text().splitlines():
                try:
                    fd = os.pidfd_open(int(value))
                    try:
                        cmdline = Path(f'/proc/{value}/cmdline').read_bytes().split(b'\0')
                        if str(self.bin / 'mpvpaper').encode() in cmdline:
                            signal.pidfd_send_signal(fd, signal.SIGTERM)
                    finally:
                        os.close(fd)
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    pass

    def launch(self, mode='', **overrides):
        path = self.root / f'log-{len(self.procs)}'
        with path.open('w') as output:
            p = subprocess.Popen(['bash', str(SCRIPT)], env=dict(self.env, MOCK_MODE=mode, **overrides),
                                 stdout=output, stderr=subprocess.STDOUT)
        p.logpath = path
        self.procs.append(p)
        return p

    def finish(self, p):
        p.wait(timeout=20)
        return p.returncode, p.logpath.read_text()

    def events(self):
        return (self.root / 'events').read_text().splitlines()

    def wait_event(self, event):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if event in self.events():
                return
            time.sleep(.04)
        self.fail('Missing event: ' + event)

    def test_normal_and_repeat_owned_player_only(self):
        other = subprocess.Popen([str(self.bin/'mpvpaper')], env=self.env)
        self.procs.append(other)
        for _ in range(2):
            rc, out = self.finish(self.launch())
            self.assertEqual(rc, 0, out)
            self.assertFalse(self.marker.exists())
            self.assertEqual((self.root/'ws').read_text(), '3 3\n')
            self.assertEqual((self.root/'xray').read_text(), 'false\n')
            self.assertIn('NOT verified', out)
            self.assertNotIn('visual restoration verified', out.lower())
        self.assertIsNone(other.poll())
        events = self.events()
        self.assertEqual(events.count('player-stop'), 2)
        for idx, event in enumerate(events):
            if event == 'player-stop':
                self.assertEqual(events[idx-1], 'xray-false')

    def test_missing_media_preflight(self):
        (self.root / 'video').unlink()
        rc, out = self.finish(self.launch())
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.events(), [])
        self.assertFalse(self.marker.exists())

    def test_bad_pidfd_api_preflight(self):
        rc, out = self.finish(self.launch(MOCK_BAD_API='1'))
        self.assertEqual(rc, 1, out)
        self.assertIn('pidfd_send_signal', out)
        self.assertEqual(self.events(), [])

    def test_unrecognized_locked_preflight(self):
        rc, out = self.finish(self.launch('locked-unknown'))
        self.assertEqual(rc, 1, out)
        self.assertIn('Unrecognized compositor', out)
        self.assertEqual(self.events(), [])

    def test_duplicate_and_deferred_signal(self):
        p = self.launch('hold')
        self.wait_event('lock-start')
        rc, out = self.finish(self.launch())
        self.assertEqual(rc, 1, out)
        self.assertIn('Another animated preview', out)
        p.terminate()
        time.sleep(.25)
        self.assertIsNone(p.poll())
        self.assertNotIn('xray-false', self.events())
        (self.root / 'release').touch()
        rc, out = self.finish(p)
        self.assertEqual(rc, 143, out)
        self.assertFalse(self.marker.exists())

    def test_xray_reset_failure_keeps_player_marker(self):
        p = self.launch('reset-fail')
        self.wait_event('lock-start')
        (self.root / 'release').touch()
        rc, out = self.finish(p)
        self.assertEqual(rc, 2, out)
        self.assertTrue(self.marker.exists())
        self.assertNotIn('player-stop', self.events())
        self.assertNotIn('restore', self.events())
        before = self.events()
        rc, out = self.finish(self.launch())
        self.assertEqual(rc, 2, out)
        self.assertEqual(before, self.events())

    def test_player_start_failure_recovers(self):
        rc, out = self.finish(self.launch('player-fail'))
        self.assertEqual(rc, 1, out)
        self.assertNotIn('xray-true', self.events())
        self.assertIn('restore', self.events())
        self.assertFalse(self.marker.exists())

    def test_pidfd_acquisition_failure_stops_owned_child(self):
        rc, out = self.finish(self.launch(MOCK_PIDFD_FAIL='1'))
        self.assertEqual(rc, 1, out)
        self.assertIn('pidfd', out)
        self.assertIn('player-stop', self.events())
        self.assertNotIn('xray-true', self.events())
        self.assertFalse(self.marker.exists())

    def test_abnormal_lock_exit_unlocked_retains_overlay(self):
        rc, out = self.finish(self.launch('lock-fail'))
        self.assertEqual(rc, 2, out)
        self.assertIn('DEGRADED RECOVERY', out)
        self.assertNotIn('xray-false', self.events())
        self.assertNotIn('player-stop', self.events())
        self.assertNotIn('restore', self.events())
        self.assertTrue(self.marker.exists())

    def test_abnormal_lock_exit_locked_retains_overlay(self):
        rc, out = self.finish(self.launch('lock-crash-locked'))
        self.assertEqual(rc, 2, out)
        self.assertNotIn('xray-false', self.events())
        self.assertNotIn('player-stop', self.events())
        self.assertTrue(self.marker.exists())

    def test_unexpected_workspace_blocks_restoration(self):
        p = self.launch('hold')
        self.wait_event('lock-start')
        (self.root / 'ws').write_text('8 8\n')
        (self.root / 'release').touch()
        rc, out = self.finish(p)
        self.assertEqual(rc, 2, out)
        self.assertNotIn('restore', self.events())
        self.assertTrue(self.marker.exists())

    def test_workspace_change_during_restoration_preflight(self):
        p = self.launch('workspace-race')
        self.wait_event('lock-start')
        (self.root / 'release').touch()
        rc, out = self.finish(p)
        self.assertEqual(rc, 2, out)
        self.assertNotIn('restore', self.events())
        self.assertTrue(self.marker.exists())

    def test_marker_symlink_preflight(self):
        outside = self.root / 'outside'; outside.write_text('do-not-touch')
        self.marker.symlink_to(outside)
        rc, out = self.finish(self.launch())
        self.assertEqual(rc, 2, out)
        self.assertEqual(outside.read_text(), 'do-not-touch')
        self.assertEqual(self.events(), [])

    def test_marker_swapped_during_lock(self):
        outside = self.root / 'outside'; outside.write_text('do-not-touch')
        p = self.launch('hold')
        self.wait_event('lock-start')
        self.marker.unlink()
        self.marker.symlink_to(outside)
        (self.root / 'release').touch()
        rc, out = self.finish(p)
        self.assertEqual(rc, 2, out)
        self.assertIn('marker', out.lower())
        self.assertNotIn('xray-false', self.events())
        self.assertEqual(outside.read_text(), 'do-not-touch')

    def test_marker_permissions_changed_during_lock(self):
        p = self.launch('hold')
        self.wait_event('lock-start')
        self.marker.chmod(0o644)
        (self.root / 'release').touch()
        rc, out = self.finish(p)
        self.assertEqual(rc, 2, out)
        self.assertNotIn('xray-false', self.events())
        self.assertTrue(self.marker.exists())

    def test_player_exit_during_lock_is_not_fixed_by_watchdog(self):
        p = self.launch('player-during')
        self.wait_event('lock-start')
        (self.root / 'player-exit').touch()
        self.wait_event('player-exit')
        self.assertNotIn('xray-false', self.events())
        (self.root / 'release').touch()
        rc, out = self.finish(p)
        self.assertEqual(rc, 1, out)
        self.assertIn('player exited', out.lower())
        self.assertFalse(self.marker.exists())

    def test_cleanup_idempotent_without_mutation(self):
        source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].rsplit('\nsys.exit(main())', 1)[0]
        ns = {}
        with patch.object(sys, 'argv', ['supervisor', str(SCRIPT.parent)]):
            exec(compile(source, str(SCRIPT), 'exec'), ns)
        fd = os.open(self.runtime, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        preview = ns['Preview'](self.marker, fd)
        preview.previous = 3
        preview.mark()
        self.addCleanup(lambda: os.close(preview.marker_fd) if preview.marker_fd is not None else None)
        with patch.dict(ns, {'xray': lambda _: True, 'locked': lambda: False,
                             'single_monitor': lambda: None,
                             'workspace': lambda: {'id': 3, 'name': '3'}}):
            self.assertTrue(preview.cleanup())
            self.assertTrue(preview.cleanup())
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.events(), [])


if __name__ == '__main__':
    unittest.main()
