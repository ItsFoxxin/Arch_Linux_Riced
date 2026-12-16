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
        })
        env.update(extra)
        return env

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
        self.assertFalse((self.run_dir / "foxden-wallpaper" / "pid").exists())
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

    def test_stop_refuses_a_pid_that_is_not_the_supervisor(self):
        root = self.run_dir / "foxden-wallpaper"
        root.mkdir()
        decoy = subprocess.Popen(["flock", "-n", str(root / "lock"), "sleep", "30"])
        self.procs.append(decoy)
        time.sleep(0.3)
        (root / "pid").write_text(f"{decoy.pid}\n")
        result = self.call("stop")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not signalling", result.stderr)
        self.assertIsNone(decoy.poll(), "an unrelated process was signalled")

    # ---- failure handling ----------------------------------------------------------
    def test_repeated_fast_failures_are_bounded_and_keep_the_static_wallpaper(self):
        self.asset("foxden_max_animation_wallpaper", "foxden_static_wallpaper")
        p = self.start(FAKE_MPV_MODE="fail", FOX_DEN_WALLPAPER_MAX_FAILURES="3")
        self.assertEqual(p.wait(timeout=15), 1)
        self.assertEqual(self.count("mpvpaper-start"), 3)
        self.assertIn("giving up", p.stderr.read())
        self.assertTrue((self.state / "hyprpaper.up").exists())
        self.assertFalse((self.run_dir / "foxden-wallpaper" / "pid").exists())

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
        for forbidden in ("pkill", "killall", "kill -9", "kill -KILL", "xargs kill"):
            self.assertNotIn(forbidden, text)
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
