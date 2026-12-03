"""Source-only Linux tests. All desktop commands are mocks; no live lock."""
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import sys
from unittest.mock import patch
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'hypr/.config/hypr/scripts/foxden-lock-animated-test.sh'
MOCK = r'''#!/bin/bash
set -eu
root=$MOCK_ROOT
mode=${MOCK_MODE:-}
event() { printf '%s\n' "$1" >> "$root/events"; }
case ${0##*/} in
mpvpaper)
    event player-start
    [[ $mode != player-fail ]] || exit 4
    trap 'event player-stop; exit 0' TERM
    if [[ $mode == player-during ]]; then
        while [[ ! -e $root/player-exit ]]; do sleep .1; done
        event player-exit; exit 4
    fi
    while :; do sleep .1; done ;;
hyprlock)
    event lock-start
    [[ $mode != lock-fail ]] || exit 4
    case $mode in hold|reset-fail|player-during)
        while [[ ! -e $root/release ]]; do sleep .1; done ;; esac
    event lock-end ;;
hyprctl)
    case "$*" in
    '-j monitors') echo '[{"name":"eDP-1"}]' ;;
    '-j activeworkspace') read -r id name < "$root/ws"; printf '{"id":%s,"name":"%s"}\n' "$id" "$name" ;;
    '-j clients') echo '[]' ;;
    getoption*) read -r value < "$root/xray"; echo "bool: $value" ;;
    eval*)
        value=false; [[ $2 != *' = true'* ]] || value=true
        event "xray-$value"
        if [[ $mode != reset-fail || $value != false ]]; then echo "$value" > "$root/xray"; fi ;;
    dispatch*)
        if [[ $2 =~ name:([a-z0-9-]+) ]]; then echo "-99 ${BASH_REMATCH[1]}" > "$root/ws"
        else [[ $2 =~ workspace[[:space:]]=[[:space:]]([0-9]+) ]]; echo "${BASH_REMATCH[1]} ${BASH_REMATCH[1]}" > "$root/ws"; event restore; fi ;;
    *) exit 3 ;; esac ;;
esac
'''


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runtime = self.root/'runtime'; self.runtime.mkdir(mode=0o700)
        self.marker = self.runtime/'foxden-animated-lock.recovery'
        self.bin = self.root/'bin'; self.bin.mkdir()
        for name in ('hyprctl', 'hyprlock', 'mpvpaper'):
            path = self.bin/name; path.write_text(MOCK); path.chmod(0o700)
        for name in ('video', 'config', 'events'): (self.root/name).touch()
        (self.root/'ws').write_text('3 3\n'); (self.root/'xray').write_text('false\n')
        self.env = dict(os.environ, PATH=str(self.bin)+':'+os.environ['PATH'],
                        XDG_RUNTIME_DIR=str(self.runtime), MOCK_ROOT=str(self.root),
                        FOX_DEN_LOCK_VIDEO=str(self.root/'video'), FOX_DEN_LOCK_CONFIG=str(self.root/'config'))
        self.procs = []
        self.addCleanup(self.stop_mocks)

    def stop_mocks(self):
        (self.root/'release').touch()
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try: p.wait(timeout=8)
                except subprocess.TimeoutExpired: p.kill(); p.wait()
            if p.stdout: p.stdout.close()
        if self.marker.exists():
            for line in self.marker.read_text().splitlines():
                if line.startswith('player='):
                    pid = int(line.split('=')[1])
                    # Only terminate a process whose command line identifies our unique mock.
                    try:
                        fd = os.pidfd_open(pid)
                        try:
                            if str(self.bin/'mpvpaper').encode() in Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0'):
                                signal.pidfd_send_signal(fd, signal.SIGTERM)
                        finally: os.close(fd)
                    except (FileNotFoundError, ProcessLookupError): pass

    def launch(self, mode=''):
        path = self.root/f'log-{len(self.procs)}'
        with path.open('w') as output:
            p = subprocess.Popen(['bash', str(SCRIPT)], env=dict(self.env, MOCK_MODE=mode),
                                 stdout=output, stderr=subprocess.STDOUT, text=True)
        p.logpath = path
        self.procs.append(p); return p

    def finish(self, p):
        p.wait(timeout=20); return p.returncode, p.logpath.read_text()

    def events(self): return (self.root/'events').read_text().splitlines()

    def wait_event(self, event):
        end = time.monotonic()+8
        while time.monotonic()<end:
            if event in self.events(): return
            time.sleep(.05)
        self.fail('Missing event: '+event)

    def test_normal_and_repeat(self):
        # An unrelated mpvpaper with the same executable name must survive.
        other = subprocess.Popen([str(self.bin/'mpvpaper')], env=self.env)
        self.procs.append(other)
        for _ in range(2):
            rc, out = self.finish(self.launch()); self.assertEqual(rc, 0, out)
            self.assertFalse(self.marker.exists())
            self.assertEqual((self.root/'ws').read_text(), '3 3\n'); self.assertEqual((self.root/'xray').read_text(), 'false\n')
        self.assertIsNone(other.poll())
        events = self.events(); self.assertEqual(events.count('player-stop'), 2)
        for i, event in enumerate(events):
            if event == 'player-stop': self.assertEqual(events[i-1], 'xray-false')

    def test_cleanup_idempotent(self):
        # Load the supervisor without invoking its entry point or desktop commands.
        source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].rsplit('\nsys.exit(main())', 1)[0]
        ns = {}
        with patch.object(sys, 'argv', ['supervisor', str(SCRIPT.parent)]):
            exec(compile(source, str(SCRIPT), 'exec'), ns)
        preview = ns['Preview'](self.marker)
        preview.marked = True; preview.previous = 3; self.marker.touch()
        with patch.dict(ns, {'xray': lambda _: True, 'single_monitor': lambda: None,
                             'workspace': lambda: {'id': 3, 'name': '3'}}):
            self.assertTrue(preview.cleanup())
            self.assertTrue(preview.cleanup())
        self.assertFalse(self.marker.exists()); self.assertEqual(self.events(), [])

    def test_unexpected_workspace(self):
        p = self.launch('hold'); self.wait_event('lock-start')
        (self.root/'ws').write_text('8 8\n'); (self.root/'release').touch()
        rc, out = self.finish(p); self.assertEqual(rc, 2, out)
        self.assertNotIn('restore', self.events()); self.assertTrue(self.marker.exists())
        self.assertEqual((self.root/'ws').read_text(), '8 8\n')

    def test_missing_media(self):
        (self.root/'video').unlink()
        rc, out = self.finish(self.launch()); self.assertEqual(rc, 1, out)
        self.assertEqual(self.events(), []); self.assertFalse(self.marker.exists())

    def test_duplicate_and_signal(self):
        p = self.launch('hold'); self.wait_event('lock-start')
        rc, out = self.finish(self.launch()); self.assertEqual(rc, 1, out)
        self.assertIn('Another animated preview', out)
        p.terminate(); time.sleep(.3)
        self.assertIsNone(p.poll()); self.assertNotIn('xray-false', self.events())
        (self.root/'release').touch()
        rc, out = self.finish(p); self.assertEqual(rc, 143, out)
        self.assertFalse(self.marker.exists())

    def test_failed_reset_retains_overlay_and_blocks_retry(self):
        p = self.launch('reset-fail'); self.wait_event('lock-start'); (self.root/'release').touch()
        rc, out = self.finish(p); self.assertEqual(rc, 2, out)
        self.assertIn('DEGRADED RECOVERY', out); self.assertTrue(self.marker.exists())
        self.assertNotIn('player-stop', self.events()); self.assertNotIn('restore', self.events())
        before = self.events(); rc, out = self.finish(self.launch()); self.assertEqual(rc, 2, out)
        self.assertEqual(self.events(), before)

    def test_player_start_failure(self):
        rc, out = self.finish(self.launch('player-fail')); self.assertEqual(rc, 1, out)
        self.assertNotIn('xray-true', self.events()); self.assertIn('restore', self.events())

    def test_lock_failure(self):
        rc, out = self.finish(self.launch('lock-fail')); self.assertEqual(rc, 2, out)
        self.assertIn('xray-false', self.events()); self.assertIn('player-stop', self.events())
        self.assertNotIn('restore', self.events()); self.assertTrue(self.marker.exists())

    def test_player_exit_during_lock(self):
        p = self.launch('player-during'); self.wait_event('lock-start')
        (self.root/'player-exit').touch(); self.wait_event('player-exit'); time.sleep(.3)
        self.assertNotIn('xray-false', self.events()); (self.root/'release').touch()
        rc, out = self.finish(p); self.assertEqual(rc, 1, out)
        self.assertIn('player exited', out.lower()); self.assertFalse(self.marker.exists())


if __name__ == '__main__': unittest.main()
