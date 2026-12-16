"""Tests for hypr/.config/hypr/scripts/foxden-wallpaper.sh.

Every external program (hyprctl, mpvpaper, hyprpaper, pgrep) is a fake in a
temporary PATH directory, so no real wallpaper, compositor or process is
touched. Fakes log to an events file and record their pids for teardown.
"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "hypr" / ".config" / "hypr" / "scripts" / "foxden-wallpaper.sh"
AUTOSTART = ROOT / "hypr" / ".config" / "hypr" / "foxden" / "autostart.lua"

FAKES = {
    "hyprctl": '''#!/usr/bin/env bash
[[ "$*" == "-j monitors" ]] || exit 1
[[ -e "$FAKE_STATE/down.${HYPRLAND_INSTANCE_SIGNATURE:-}" ]] && exit 1
if [[ -f "$FAKE_STATE/hyprctl.failures" ]]; then
    n=$(cat "$FAKE_STATE/hyprctl.failures")
    if (( n > 0 )); then echo $(( n - 1 )) > "$FAKE_STATE/hyprctl.failures"; exit 1; fi
fi
cat "$FAKE_STATE/monitors.json"
''',
    "pgrep": '''#!/usr/bin/env bash
[[ -e "$FAKE_STATE/hyprpaper.up" ]]
''',
    "hyprpaper": '''#!/usr/bin/env bash
echo "hyprpaper-start $*" >> "$FAKE_STATE/events"
echo $$ >> "$FAKE_STATE/pids"
touch "$FAKE_STATE/hyprpaper.up"
cp "$2" "$FAKE_STATE/hyprpaper.conf" 2>/dev/null
trap 'rm -f "$FAKE_STATE/hyprpaper.up"; exit 0' TERM
sleep 300 & wait $!
''',
    "mpvpaper": '''#!/usr/bin/env bash
args=("$@")
out="${args[$((${#args[@]}-2))]}"
video="${args[$((${#args[@]}-1))]}"
echo "mpvpaper-args $*" >> "$FAKE_STATE/args"
echo "mpvpaper-start $out $video" >> "$FAKE_STATE/events"
echo $$ >> "$FAKE_STATE/pids"
n=$(( $(cat "$FAKE_STATE/count.$out" 2>/dev/null || echo 0) + 1 )); echo $n > "$FAKE_STATE/count.$out"
if [[ "${FAKE_MPV_MODE:-sleep}" == fail ]] || (( n <= ${FAKE_MPV_FAIL_FIRST:-0} )); then exit 1; fi
trap 'echo "mpvpaper-term $out" >> "$FAKE_STATE/events"; kill $sl 2>/dev/null; exit 0' TERM
sleep 300 & sl=$!; wait $sl
''',
}


def monitors(*specs):
    return json.dumps([{"name": n, "disabled": d} for n, d in specs])


@unittest.skipUnless(shutil.which("jq") and shutil.which("flock") and shutil.which("setsid"),
                     "jq, flock and setsid are required")
class WallpaperLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxden-wp-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(self.kill_fakes)
        self.state = self.tmp / "state"
        self.assets = self.tmp / "assets"
        self.run_dir = self.tmp / "run"
        self.bin = self.tmp / "bin"
        for d in (self.state, self.assets, self.run_dir, self.bin):
            d.mkdir()
        self.run_dir.chmod(0o700)
        for name, body in FAKES.items():
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        (self.state / "events").touch()
        (self.state / "monitors.json").write_text(monitors(("eDP-1", False)))
        self.procs = []

    def kill_fakes(self):
        for group in getattr(self, "groups", []):
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait()
        pids = self.state / "pids"
        if pids.exists():
            for line in pids.read_text().split():
                try:
                    os.kill(int(line), signal.SIGKILL)
                except (ProcessLookupError, ValueError):
                    pass

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("FOX_DEN_")}
        env.update({
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.tmp / "home"),
            "XDG_RUNTIME_DIR": str(self.run_dir),
            "HYPRLAND_INSTANCE_SIGNATURE": "test",
            "WAYLAND_DISPLAY": "wayland-test",
            "FAKE_STATE": str(self.state),
            "FOX_DEN_ASSET_DIR": str(self.assets),
            "FOX_DEN_WALLPAPER_RETRY_DELAY": "0",
            "FOX_DEN_WALLPAPER_RETRY_CAP": "0",
            "FOX_DEN_WALLPAPER_WATCH_INTERVAL": "0.15",
            "FOX_DEN_WALLPAPER_STATIC_SETTLE": "0.1",
            "FOX_DEN_WALLPAPER_DETECT_DELAY": "0.05",
            "FOX_DEN_WALLPAPER_ORPHAN_WAIT": "6",
            "FOX_DEN_WALLPAPER_TERM_GRACE": "1",
        })
        env.update(extra)
        return env

    def basic(self):
        self.asset("foxden_max_animation_wallpaper", "foxden_static_wallpaper")

    def rt(self, sig="test"):
        return self.run_dir / "foxden-wallpaper" / sig

    @staticmethod
    def children_of(pid):
        found = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    rest = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                except OSError:
                    continue
                if int(rest[1]) == pid:
                    found.append(int(entry.name))
        return found

    @staticmethod
    def alive(pid):
        try:
            return (Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in "ZX")
        except OSError:
            return False

    def asset(self, *names):
        for n in names:
            (self.assets / n).write_bytes(b"x")

    def start(self, *args, **extra):
        p = subprocess.Popen([str(SCRIPT), *args], env=self.env(**extra),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        return p

    def call(self, *args, **extra):
        return subprocess.run([str(SCRIPT), *args], env=self.env(**extra),
                              capture_output=True, text=True, timeout=30)

    def events(self):
        return (self.state / "events").read_text().splitlines()

    def wait_for(self, predicate, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def count(self, prefix):
        return sum(1 for e in self.events() if e.startswith(prefix))

    def terminate(self, p):
        p.send_signal(signal.SIGTERM)
        return p.wait(timeout=10)

    # ---- ordering and detection -------------------------------------------------
    def test_static_fallback_starts_before_video_on_each_enabled_output(self):
        self.asset("foxden_max_animation_wallpaper", "foxden_static_wallpaper")
        (self.state / "monitors.json").write_text(
            monitors(("eDP-1", False), ("HDMI-A-1", False), ("DP-9", True)))
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 2), self.events())
        events = self.events()
        self.assertTrue(events[0].startswith("hyprpaper-start"), events)
        self.assertEqual(sorted(e.split()[1] for e in events if e.startswith("mpvpaper-start")),
                         ["HDMI-A-1", "eDP-1"])
        conf = (self.state / "hyprpaper.conf").read_text()
        self.assertIn(str(self.assets / "foxden_static_wallpaper"), conf)
        self.assertNotIn("/home/foxxin", conf)
        self.assertEqual(self.terminate(p), 0)

    def test_monitor_detection_and_overrides(self):
        self.asset("foxden_max_animation_wallpaper")
        (self.state / "monitors.json").write_text(monitors(("DP-1", False), ("DP-2", True)))
        out = self.call("resolve").stdout
        self.assertIn("outputs=DP-1\n", out)
        out = self.call("resolve", FOX_DEN_WALLPAPER_OUTPUTS="A-1 B-2").stdout
        self.assertIn("outputs=A-1 B-2", out)
        bad = self.call("resolve", FOX_DEN_WALLPAPER_OUTPUTS="ok;rm -rf")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("unsafe output", bad.stderr)
        (self.state / "monitors.json").write_text(monitors(("DP-2", True)))
        self.assertEqual(self.call("resolve").returncode, 1)
        (self.state / "monitors.json").write_text("not json")
        self.assertEqual(self.call("resolve").returncode, 1)

    def test_existing_hyprpaper_is_left_untouched(self):
        self.asset("foxden_max_animation_wallpaper", "foxden_static_wallpaper")
        (self.state / "hyprpaper.up").touch()
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        self.assertEqual(self.count("hyprpaper-start"), 0)
        self.terminate(p)

    # ---- single instance, stop, cleanup ------------------------------------------
    def test_duplicate_starts_run_one_supervisor_and_one_player(self):
        self.asset("foxden_max_animation_wallpaper", "foxden_static_wallpaper")
        first = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        for _ in range(3):
            again = self.call()
            self.assertEqual(again.returncode, 0)
            self.assertIn("already running", again.stderr)
        time.sleep(0.3)
        self.assertEqual(self.count("mpvpaper-start"), 1)
        self.assertEqual(self.count("hyprpaper-start"), 1)
        self.assertEqual(self.call("status").returncode, 0)
        self.terminate(first)

    def test_sigterm_stops_players_releases_lock_and_keeps_static_wallpaper(self):
        self.asset("foxden_max_animation_wallpaper", "foxden_static_wallpaper")
        (self.state / "monitors.json").write_text(monitors(("A-1", False), ("B-2", False)))
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 2))
        self.assertEqual(self.terminate(p), 0)
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-term") == 2), self.events())
        self.assertFalse((self.rt() / "pid").exists())
        self.assertTrue((self.state / "hyprpaper.up").exists(), "static fallback must survive")
        self.assertEqual(self.call("status").returncode, 3)
        again = self.start()  # lock was released, a new supervisor can start
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 4))
        self.terminate(again)

    def test_stop_subcommand_signals_only_the_supervisor(self):
        self.asset("foxden_max_animation_wallpaper")
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        result = self.call("stop")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(p.wait(timeout=10), 0)


    # ---- failure handling ----------------------------------------------------------
    def test_repeated_fast_failures_are_bounded_and_keep_the_static_wallpaper(self):
        self.asset("foxden_max_animation_wallpaper", "foxden_static_wallpaper")
        p = self.start(FAKE_MPV_MODE="fail", FOX_DEN_WALLPAPER_MAX_FAILURES="3")
        self.assertEqual(p.wait(timeout=15), 1)
        self.assertEqual(self.count("mpvpaper-start"), 3)
        self.assertIn("giving up", p.stderr.read())
        self.assertTrue((self.state / "hyprpaper.up").exists())
        self.assertFalse((self.rt() / "pid").exists())

    def test_crashed_player_is_restarted_and_then_stays_up(self):
        self.asset("foxden_max_animation_wallpaper")
        p = self.start(FAKE_MPV_FAIL_FIRST="2")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 3), self.events())
        time.sleep(0.4)
        self.assertEqual(self.count("mpvpaper-start"), 3)
        self.assertIsNone(p.poll())
        self.terminate(p)

    # ---- assets and resolver --------------------------------------------------------
    def test_missing_video_leaves_static_wallpaper_only(self):
        self.asset("foxden_static_wallpaper")
        result = self.call()
        self.assertEqual(result.returncode, 0)
        self.assertIn("static wallpaper only", result.stderr)
        self.assertEqual(self.count("mpvpaper-start"), 0)
        self.assertEqual(self.count("hyprpaper-start"), 1)

    def test_no_assets_starts_nothing_and_succeeds(self):
        result = self.call()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.events(), [])

    def test_role_name_is_preferred_over_legacy_and_variants_resolve(self):
        self.asset("foxden_max_animation_wallpaper", "foxden-desktop-max.mp4",
                   "foxden_medium_animation_wallpaper")
        out = self.call("resolve").stdout
        self.assertIn(f"video={self.assets}/foxden-desktop-max.mp4", out)
        out = self.call("resolve", FOX_DEN_WALLPAPER_VARIANT="medium").stdout
        self.assertIn(f"video={self.assets}/foxden_medium_animation_wallpaper", out)
        out = self.call("resolve", FOX_DEN_WALLPAPER_VARIANT="minimal").stdout
        self.assertIn("video=-", out)
        self.assertEqual(self.call("resolve", FOX_DEN_WALLPAPER_VARIANT="../x").returncode, 2)

    def resolver(self, body):
        path = self.tmp / "resolver.sh"
        path.write_text("#!/usr/bin/env bash\n" + body + "\n")
        path.chmod(0o755)
        return str(path)

    def test_resolver_output_is_used_when_valid(self):
        self.asset("foxden_max_animation_wallpaper")
        other = self.tmp / "elsewhere.mp4"
        other.write_bytes(b"x")
        resolver = self.resolver(f'[[ "$1" == --print-path ]] && echo "{other}"')
        out = self.call("resolve", FOX_DEN_ASSET_RESOLVER=resolver).stdout
        self.assertIn(f"video={other}", out)

    def test_unusable_resolver_falls_back_to_legacy_names(self):
        self.asset("foxden_max_animation_wallpaper")
        for body in ("exit 1", "echo relative/path.mp4", f"echo {self.tmp}/missing.mp4", "sleep 0; echo"):
            with self.subTest(body=body):
                out = self.call("resolve", FOX_DEN_ASSET_RESOLVER=self.resolver(body)).stdout
                self.assertIn(f"video={self.assets}/foxden_max_animation_wallpaper", out)
        out = self.call("resolve", FOX_DEN_ASSET_RESOLVER=str(self.tmp / "absent.sh")).stdout
        self.assertIn(f"video={self.assets}/foxden_max_animation_wallpaper", out)

    def test_explicit_video_override(self):
        other = self.tmp / "mine.mp4"
        other.write_bytes(b"x")
        out = self.call("resolve", FOX_DEN_WALLPAPER_VIDEO=str(other)).stdout
        self.assertIn(f"video={other}", out)

    # ---- corrections: ownership, sessions, fallback ordering, validation --------------
    def test_sigkill_supervisor_orphan_stops_and_restart_never_duplicates(self):
        self.basic()
        first = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        first.kill()
        first.wait()
        second = self.start()  # immediately: the orphan still holds the session lock
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 2, 15), self.events())
        events = [e for e in self.events() if e.startswith("mpvpaper-")]
        self.assertEqual(events[:3], ["mpvpaper-start eDP-1 " + str(self.assets / "foxden_max_animation_wallpaper"),
                                      "mpvpaper-term eDP-1",
                                      "mpvpaper-start eDP-1 " + str(self.assets / "foxden_max_animation_wallpaper")],
                         "a second player started before the orphan's player stopped")
        self.assertIsNone(second.poll())
        self.assertEqual(self.terminate(second), 0)

    def test_player_left_after_supervisor_and_worker_sigkill_is_reaped_by_identity(self):
        self.basic()
        first = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        workers = self.children_of(first.pid)
        player = int((self.rt() / "players" / "eDP-1").read_text().split()[0])
        self.assertTrue(self.alive(player))
        os.kill(first.pid, signal.SIGKILL)
        for w in workers:
            os.kill(w, signal.SIGKILL)
        first.wait()
        time.sleep(0.2)
        self.assertTrue(self.alive(player), "test setup: the player should be orphaned")
        second = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 2, 15), self.events())
        self.assertFalse(self.alive(player), "orphaned player survived the new supervisor")
        events = [e for e in self.events() if e.startswith("mpvpaper-")]
        self.assertEqual([e.split()[0] for e in events[:3]], ["mpvpaper-start", "mpvpaper-term", "mpvpaper-start"])
        self.terminate(second)

    def test_worker_sigkill_leaves_no_orphan_player(self):
        self.basic()
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        player = int((self.rt() / "players" / "eDP-1").read_text().split()[0])
        for w in self.children_of(p.pid):
            os.kill(w, signal.SIGKILL)
        self.assertTrue(self.wait_for(lambda: not self.alive(player), 10), "supervisor left the player running")
        self.assertEqual(p.wait(timeout=10), 1)

    def test_two_sessions_do_not_block_or_stop_each_other(self):
        self.basic()
        a = self.start(HYPRLAND_INSTANCE_SIGNATURE="sess-A")
        b = self.start(HYPRLAND_INSTANCE_SIGNATURE="sess-B")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 2), self.events())
        self.assertTrue((self.rt("sess-A") / "pid").exists() and (self.rt("sess-B") / "pid").exists())
        self.assertEqual(self.call("stop", HYPRLAND_INSTANCE_SIGNATURE="sess-A").returncode, 0)
        self.assertEqual(a.wait(timeout=10), 0)
        self.assertIsNone(b.poll(), "stopping session A stopped session B")
        self.assertEqual(self.call("status", HYPRLAND_INSTANCE_SIGNATURE="sess-B").returncode, 0)
        self.assertEqual(self.call("status", HYPRLAND_INSTANCE_SIGNATURE="sess-A").returncode, 3)
        self.terminate(b)

    def test_rapid_logout_login_new_session_starts_while_old_one_winds_down(self):
        self.basic()
        old = self.start(HYPRLAND_INSTANCE_SIGNATURE="old-session")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        (self.state / "down.old-session").touch()          # the old compositor is gone
        new = self.start(HYPRLAND_INSTANCE_SIGNATURE="new-session")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 2, 10), self.events())
        self.assertEqual(old.wait(timeout=10), 0)
        self.assertEqual(self.count("mpvpaper-term"), 1)
        self.assertIsNone(new.poll())
        self.terminate(new)

    def test_compositor_disappearance_stops_players_within_bounds(self):
        self.basic()
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        began = time.time()
        (self.state / "down.test").touch()
        self.assertEqual(p.wait(timeout=10), 0)
        self.assertLess(time.time() - began, 5)
        self.assertEqual(self.count("mpvpaper-term"), 1)
        self.assertFalse((self.rt() / "pid").exists())
        self.assertTrue((self.state / "hyprpaper.up").exists())

    def test_transient_monitor_failure_is_retried_after_static_fallback_started(self):
        self.basic()
        (self.state / "hyprctl.failures").write_text("3")
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1, 10), self.events())
        events = self.events()
        self.assertTrue(events[0].startswith("hyprpaper-start"), events)
        self.terminate(p)

    def test_monitor_detection_gives_up_after_bounded_attempts_but_keeps_static(self):
        self.basic()
        (self.state / "hyprctl.failures").write_text("999")
        p = self.start(FOX_DEN_WALLPAPER_DETECT_ATTEMPTS="3")
        self.assertEqual(p.wait(timeout=10), 1)
        self.assertEqual(self.count("hyprpaper-start"), 1)
        self.assertEqual(self.count("mpvpaper-start"), 0)
        self.assertTrue((self.state / "hyprpaper.up").exists())

    def test_static_fallback_state_is_never_reported_as_ready(self):
        self.basic()
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        self.assertEqual((self.rt() / "static.state").read_text().strip(), "started-unverified")
        status = self.call("status").stdout
        self.assertIn("started-unverified", status)
        self.assertNotIn("ready", status.lower())
        self.terminate(p)

    def test_failed_hyprpaper_and_existing_hyprpaper_are_reported_honestly(self):
        self.basic()
        (self.bin / "hyprpaper").write_text("#!/usr/bin/env bash\nexit 1\n")
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1, 10))
        self.assertEqual((self.rt() / "static.state").read_text().strip(), "failed")
        self.terminate(p)
        (self.state / "hyprpaper.up").touch()
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 2, 10))
        self.assertEqual((self.rt() / "static.state").read_text().strip(), "existing-process-unverified")
        self.terminate(p)

    def test_hanging_resolver_is_bounded_and_not_retried_per_asset(self):
        self.basic()
        hang = self.resolver("sleep 60; echo /never")
        began = time.time()
        result = self.call("resolve", FOX_DEN_ASSET_RESOLVER=hang, FOX_DEN_WALLPAPER_RESOLVER_TIMEOUT="1")
        elapsed = time.time() - began
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 3.5, "resolver delayed startup once per asset")
        self.assertIn(f"video={self.assets}/foxden_max_animation_wallpaper", result.stdout)
        self.assertIn("timed out", result.stderr)

    def test_invalid_output_arguments_are_rejected_and_never_reach_mpvpaper(self):
        self.basic()
        for bad in ("-p", "--layer", "a;b", "$(id)", "-", "x" * 70):
            with self.subTest(output=bad):
                result = self.call("run", FOX_DEN_WALLPAPER_OUTPUTS=bad)
                self.assertEqual(result.returncode, 2, bad)
        self.assertEqual(self.events(), [])
        (self.state / "monitors.json").write_text(monitors(("-evil", False), ("DP-1", False)))
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        self.assertEqual([e.split()[1] for e in self.events() if e.startswith("mpvpaper-start")], ["DP-1"])
        args = (self.state / "args").read_text()
        self.assertIn("-- DP-1 ", args)
        self.terminate(p)

    def test_relative_video_and_static_overrides_are_ignored(self):
        self.basic()
        out = self.call("resolve", FOX_DEN_WALLPAPER_VIDEO="-x", FOX_DEN_WALLPAPER_STATIC="rel.png").stdout
        self.assertIn("video=-\n", out)
        self.assertIn("static=-\n", out)

    def test_config_metacharacters_are_rejected_and_spaces_are_kept(self):
        for name in ("has#hash", "has$dollar", "has\\backslash", 'has"quote', "has\nnewline", "has{brace}"):
            with self.subTest(name=name):
                bad = self.tmp / ("dir-" + str(abs(hash(name))))
                bad.mkdir()
                (bad / "foxden_static_wallpaper").write_bytes(b"x")
                (bad / "foxden_max_animation_wallpaper").write_bytes(b"x")
                self.addCleanup(lambda: [os.remove(f) for f in (self.state / "events",) if False])
                (self.state / "events").write_text("")
                (self.state / "hyprpaper.up").unlink(missing_ok=True)
                static = bad / name
                (bad / "foxden_static_wallpaper").rename(static)
                p = self.start(FOX_DEN_WALLPAPER_STATIC=str(static), FOX_DEN_ASSET_DIR=str(bad))
                self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1, 10), name)
                self.assertEqual(self.count("hyprpaper-start"), 0, name)
                self.assertEqual((self.rt() / "static.state").read_text().strip(), "rejected-unsafe-path")
                self.terminate(p)
                (self.state / "count.eDP-1").unlink(missing_ok=True)
        spaced = self.tmp / "dir with space"
        spaced.mkdir()
        (spaced / "foxden_static_wallpaper").write_bytes(b"x")
        (spaced / "foxden_max_animation_wallpaper").write_bytes(b"x")
        (self.state / "events").write_text("")
        (self.state / "hyprpaper.up").unlink(missing_ok=True)
        p = self.start(FOX_DEN_ASSET_DIR=str(spaced))
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1, 10))
        self.assertIn(f"path = {spaced}/foxden_static_wallpaper\n", (self.state / "hyprpaper.conf").read_text())
        self.terminate(p)

    def test_unsafe_session_identifiers_are_rejected_before_any_path_is_built(self):
        self.basic()
        for bad in ("..", "../x", "a/b", ".hidden", "x y", "", "a" * 200):
            with self.subTest(sig=repr(bad)[:20]):
                env = self.env(HYPRLAND_INSTANCE_SIGNATURE=bad)
                result = subprocess.run([str(SCRIPT)], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
        self.assertFalse((self.run_dir / "foxden-wallpaper").exists())
        self.assertFalse((self.run_dir.parent / "x").exists())

    def record_pid(self, pid, start=None):
        stat = Path(f"/proc/{pid}/stat").read_text()
        start = start if start is not None else stat.rsplit(")", 1)[1].split()[19]
        self.rt().mkdir(parents=True, exist_ok=True)
        (self.rt() / "pid").write_text(f"{pid} {start}\n")

    def hold_lock(self, *cmd):
        self.rt().mkdir(parents=True, exist_ok=True)
        decoy = subprocess.Popen(["flock", "-n", str(self.rt() / "lock"), *cmd], start_new_session=True)
        self.procs.append(decoy)
        self.groups = getattr(self, "groups", []) + [decoy.pid]
        time.sleep(0.3)
        return decoy

    def drop_decoy(self, decoy):
        os.killpg(decoy.pid, signal.SIGKILL)
        decoy.wait()
        time.sleep(0.1)

    def test_stop_never_signals_decoys_or_stale_records(self):
        # a decoy that merely carries the script's name as an argument
        decoy = self.hold_lock("bash", "-c", "sleep 30", "/x/foxden-wallpaper.sh")
        self.record_pid(decoy.pid)
        result = self.call("stop")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not signalling", result.stderr)
        self.assertIsNone(decoy.poll())
        # a decoy that runs a different copy of the script name, correct start time
        other = self.tmp / "foxden-wallpaper.sh"
        other.write_text("#!/usr/bin/env bash\nsleep 30\n")
        other.chmod(0o755)
        self.drop_decoy(decoy)
        decoy = self.hold_lock(str(other))
        self.record_pid(decoy.pid)
        self.assertEqual(self.call("stop").returncode, 1)
        self.assertIsNone(decoy.poll())
        # pid reuse: right pid, wrong start time
        self.record_pid(decoy.pid, start="1")
        self.assertEqual(self.call("stop").returncode, 1)
        self.assertIsNone(decoy.poll())
        # garbage record
        (self.rt() / "pid").write_text("not a record\n")
        self.assertEqual(self.call("stop").returncode, 1)
        self.assertIsNone(decoy.poll())

    def test_stop_with_stale_record_and_free_lock_reports_not_running(self):
        self.rt().mkdir(parents=True)
        (self.rt() / "pid").write_text(f"{os.getpid()} 1\n")   # a live pid that is not ours to touch
        result = self.call("stop")
        self.assertEqual(result.returncode, 0)
        self.assertIn("not running", result.stdout)

    def test_real_supervisor_is_not_stopped_with_a_wrong_start_time_record(self):
        self.basic()
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        good = (self.rt() / "pid").read_text()
        (self.rt() / "pid").write_text(f"{p.pid} 1\n")
        self.assertEqual(self.call("stop").returncode, 1)
        self.assertIsNone(p.poll())
        (self.rt() / "pid").write_text(good)
        self.assertEqual(self.call("stop").returncode, 0)
        self.assertEqual(p.wait(timeout=10), 0)

    def test_stale_session_directories_are_tidied_but_held_ones_kept(self):
        self.basic()
        stale = self.run_dir / "foxden-wallpaper" / "dead-session"
        (stale / "players").mkdir(parents=True)
        (stale / "lock").write_text("")
        (stale / "pid").write_text("1 1\n")
        held = self.run_dir / "foxden-wallpaper" / "held-session"
        held.mkdir(parents=True)
        holder = subprocess.Popen(["flock", "-n", str(held / "lock"), "sleep", "30"])
        self.procs.append(holder)
        time.sleep(0.3)
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        self.assertFalse(stale.exists(), "a finished session's files were left behind")
        self.assertTrue(held.exists(), "a session that still holds its lock was touched")
        self.terminate(p)

    # ---- session environment and static guarantees ------------------------------------
    def test_outside_a_hyprland_session_nothing_starts(self):
        self.asset("foxden_max_animation_wallpaper", "foxden_static_wallpaper")
        for missing in ("HYPRLAND_INSTANCE_SIGNATURE", "WAYLAND_DISPLAY"):
            with self.subTest(missing=missing):
                env = self.env()
                env.pop(missing)
                result = subprocess.run([str(SCRIPT)], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
        self.assertEqual(self.events(), [])

    def test_script_never_uses_broad_process_killing(self):
        text = SCRIPT.read_text()
        code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
        for forbidden in ("pkill", "killall", "kill -9", "xargs kill"):
            self.assertNotIn(forbidden, code)
        self.assertNotIn("/home/foxxin", text)
        self.assertNotIn("eDP-1", text)

    def test_autostart_uses_the_supervisor_instead_of_two_racing_launchers(self):
        text = AUTOSTART.read_text()
        self.assertIn("foxden-wallpaper.sh", text)
        self.assertNotIn("mpvpaper", text.replace("one mpvpaper per output", ""))
        self.assertNotIn('exec_cmd("hyprpaper")', text)
        self.assertTrue(os.access(SCRIPT, os.X_OK))


if __name__ == "__main__":
    unittest.main()
