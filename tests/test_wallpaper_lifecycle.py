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
found=1
while read -r p; do
    if [[ -d "/proc/$p" ]]; then echo "$p"; found=0; fi
done < "$FAKE_STATE/hyprpaper.pids" 2>/dev/null
exit $found
''',
    "hyprpaper": '''#!/usr/bin/env bash
[[ "$2" == /dev/null ]] || echo "hyprpaper-start $*" >> "$FAKE_STATE/events"
echo $$ >> "$FAKE_STATE/pids"
echo $$ >> "$FAKE_STATE/hyprpaper.pids"
touch "$FAKE_STATE/hyprpaper.up"
cp "$2" "$FAKE_STATE/hyprpaper.conf" 2>/dev/null
trap 'sed -i "/^$$\\$/d" "$FAKE_STATE/hyprpaper.pids"; rm -f "$FAKE_STATE/hyprpaper.up"; exit 0' TERM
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

    def spawn_hyprpaper(self, sig="test"):
        """A fake hyprpaper that already exists, belonging to session `sig` (None: no session variable)."""
        env = self.env()
        if sig is None:
            env.pop("HYPRLAND_INSTANCE_SIGNATURE")
        else:
            env["HYPRLAND_INSTANCE_SIGNATURE"] = sig
        proc = subprocess.Popen([str(self.bin / "hyprpaper"), "--config", "/dev/null"], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        self.assertTrue(self.wait_for(lambda: str(proc.pid) in (self.state / "hyprpaper.pids").read_text().split()
                                      if (self.state / "hyprpaper.pids").exists() else False))
        return proc

    def worker_pids(self, supervisor):
        return [c for c in self.children_of(supervisor)
                if (Path(f"/proc/{c}/comm").read_text().strip() == "bash")]

    def lock_holders(self, root):
        holders = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    for fd in (entry / "fd").iterdir():
                        if os.readlink(fd) == str(root / "lock"):
                            holders.append((int(entry.name), (entry / "comm").read_text().strip()))
                except OSError:
                    pass
        return holders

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
        self.spawn_hyprpaper("test")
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
        workers = self.worker_pids(first.pid)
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
        p = self.start(FOX_DEN_WALLPAPER_MAX_WORKER_RESTARTS="0")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        player = int((self.rt() / "players" / "eDP-1").read_text().split()[0])
        for w in self.worker_pids(p.pid):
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
        (self.bin / "hyprpaper").write_text(FAKES["hyprpaper"])
        self.spawn_hyprpaper("test")
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 2, 10))
        self.assertEqual((self.rt() / "static.state").read_text().strip(), "existing-session-process-unverified")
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
        base = self.run_dir / "foxden-wallpaper"
        stale = base / "dead-session"
        (stale / "players").mkdir(parents=True)
        (stale / "lock").write_text("")
        (stale / "pid").write_text("1 1\n")
        (stale / ".foxden-session").write_text("foxden-wallpaper-session-v1 dead-session\n")
        (base / ".foxden-wallpaper-runtime").write_text("foxden-wallpaper-runtime-v1\n")
        os.utime(stale / "lock", (1, 1))
        held = self.run_dir / "foxden-wallpaper" / "held-session"
        held.mkdir(parents=True)
        (held / ".foxden-session").write_text("foxden-wallpaper-session-v1 held-session\n")
        os.utime(held / "lock", (1, 1)) if (held / "lock").exists() else None
        holder = subprocess.Popen(["flock", "-n", str(held / "lock"), "sleep", "30"])
        self.procs.append(holder)
        time.sleep(0.3)
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        self.assertFalse(stale.exists(), "a finished session's files were left behind")
        self.assertTrue(held.exists(), "a session that still holds its lock was touched")
        self.terminate(p)

    # ---- final corrections A-E ------------------------------------------------------------
    def kill_supervisor_and_replace(self, **extra):
        """SIGKILL the running supervisor, immediately start a replacement, return (replacement, seconds)."""
        first = self.procs[-1]
        first.kill()
        first.wait()
        began = time.time()
        second = self.start(**extra)
        return second, began

    def assert_orphan_gone_and_replaced(self, workers, second, began, window):
        self.assertTrue(self.wait_for(lambda: not any(self.alive(w) for w in workers), window),
                        "orphan worker outlived the acquisition window")
        self.assertTrue(self.wait_for(lambda: second.poll() is None and (self.rt() / "pid").exists()
                                      and (self.rt() / "pid").read_text().split()[0] == str(second.pid), window),
                        "replacement supervisor did not take over")
        self.assertLess(time.time() - began, window)

    def test_orphan_in_short_retry_delay_stops_and_is_replaced(self):
        self.basic()
        first = self.start(FAKE_MPV_MODE="fail", FOX_DEN_WALLPAPER_RETRY_DELAY="1", FOX_DEN_WALLPAPER_RETRY_CAP="1")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") >= 1))
        workers = self.worker_pids(first.pid)
        second, began = self.kill_supervisor_and_replace(FAKE_MPV_MODE="sleep")
        self.assert_orphan_gone_and_replaced(workers, second, began, 8)
        self.terminate(second)

    def test_orphan_in_maximum_retry_delay_stops_within_the_polling_bound(self):
        self.basic()
        first = self.start(FAKE_MPV_MODE="fail", FOX_DEN_WALLPAPER_RETRY_DELAY="30", FOX_DEN_WALLPAPER_RETRY_CAP="30")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        time.sleep(0.4)   # the worker is now inside its 30 s delay
        workers = self.worker_pids(first.pid)
        starts_before = self.count("mpvpaper-start")
        second, began = self.kill_supervisor_and_replace(FAKE_MPV_MODE="sleep")
        self.assert_orphan_gone_and_replaced(workers, second, began, 8)
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == starts_before + 1, 8), self.events())
        time.sleep(0.5)
        self.assertEqual(self.count("mpvpaper-start"), starts_before + 1,
                         "the orphan launched a player after its supervisor died")
        self.terminate(second)

    def test_orphan_with_immediately_failing_players_cannot_bypass_ownership(self):
        self.basic()
        first = self.start(FAKE_MPV_MODE="fail", FOX_DEN_WALLPAPER_RETRY_DELAY="0", FOX_DEN_WALLPAPER_RETRY_CAP="0",
                           FOX_DEN_WALLPAPER_MAX_FAILURES="100000")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") >= 3))
        workers = self.worker_pids(first.pid)
        first.kill()
        first.wait()
        self.assertTrue(self.wait_for(lambda: not any(self.alive(w) for w in workers), 5),
                        "an orphan with instantly failing players never checked its supervisor")
        settled = self.count("mpvpaper-start")
        time.sleep(0.5)
        self.assertEqual(self.count("mpvpaper-start"), settled, "an orphan kept launching players")

    def test_sleeps_never_hold_the_session_lock(self):
        self.basic()
        p = self.start(FAKE_MPV_MODE="fail", FOX_DEN_WALLPAPER_RETRY_DELAY="30", FOX_DEN_WALLPAPER_RETRY_CAP="30")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        time.sleep(0.4)
        for _ in range(8):
            names = {c for _, c in self.lock_holders(self.rt())}
            self.assertFalse(names & {"sleep", "awk", "timeout", "hyprctl", "jq"}, names)
            time.sleep(0.1)
        self.terminate(p)
        # and while a long-lived player is polled
        self.basic()
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") >= 1))
        for _ in range(8):
            names = {c for _, c in self.lock_holders(self.rt())}
            self.assertFalse(names & {"sleep", "awk", "timeout", "hyprctl", "jq", "mpvpaper"}, names)
            time.sleep(0.1)
        players = [int(x) for x in (self.state / "pids").read_text().split()]
        self.assertFalse(any(pid in {h for h, _ in self.lock_holders(self.rt())} for pid in players))
        self.terminate(p)

    def test_worker_crash_is_recovered_a_bounded_number_of_times(self):
        self.basic()
        p = self.start(FOX_DEN_WALLPAPER_MAX_WORKER_RESTARTS="2")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        for round_ in (1, 2):
            for w in self.worker_pids(p.pid):
                os.kill(w, signal.SIGKILL)
            self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == round_ + 1, 10), self.events())
            self.assertEqual(self.count("mpvpaper-term"), round_, "previous player not cleaned before replacement")
            live = self.count("mpvpaper-start") - self.count("mpvpaper-term")
            self.assertEqual(live, 1, "duplicate players after worker recovery")
        log = (self.rt() / "wallpaper.log").read_text()
        self.assertIn("exited unexpectedly", log)
        self.assertIn("restarting the worker for eDP-1 (2/2)", log)
        for w in self.worker_pids(p.pid):          # third crash: recovery is exhausted
            os.kill(w, signal.SIGKILL)
        self.assertEqual(p.wait(timeout=10), 1)
        self.assertEqual(self.count("mpvpaper-start"), 3)
        self.assertEqual(self.count("mpvpaper-term"), 3, "an owned player outlived the exhausted worker")
        self.assertTrue((self.state / "hyprpaper.up").exists(), "static fallback must remain")

    def test_player_failures_and_worker_restarts_are_counted_separately(self):
        self.basic()
        p = self.start(FAKE_MPV_MODE="fail", FOX_DEN_WALLPAPER_MAX_FAILURES="3", FOX_DEN_WALLPAPER_MAX_WORKER_RESTARTS="3")
        self.assertEqual(p.wait(timeout=15), 1)
        self.assertEqual(self.count("mpvpaper-start"), 3, "a worker that gave up must not be restarted")
        self.assertIn("gave up", (self.rt() / "wallpaper.log").read_text())

    def decoy_mpvpaper(self, sig):
        """A process that looks like mpvpaper (script named mpvpaper) belonging to session `sig`."""
        script = self.tmp / "decoys" / "mpvpaper"
        script.parent.mkdir(exist_ok=True)
        script.write_text("#!/usr/bin/env bash\ntrap 'exit 0' TERM\nsleep 300 & wait $!\n")
        script.chmod(0o755)
        env = self.env(HYPRLAND_INSTANCE_SIGNATURE=sig)
        proc = subprocess.Popen([str(script)], env=env, start_new_session=True)
        self.procs.append(proc)
        self.groups = getattr(self, "groups", []) + [proc.pid]
        time.sleep(0.3)
        return proc

    @staticmethod
    def start_ticks(pid):
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]

    def test_planted_records_never_terminate_unrelated_processes(self):
        self.basic()
        unrelated = subprocess.Popen(["sleep", "120"])
        other_session = self.decoy_mpvpaper("another-session")
        self.procs.append(unrelated)
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        players = self.rt() / "players"
        (players / "planted-unrelated").write_text(f"{unrelated.pid} {self.start_ticks(unrelated.pid)}\n")
        (players / "planted-other-session").write_text(f"{other_session.pid} {self.start_ticks(other_session.pid)}\n")
        (players / "planted-stale").write_text(f"{unrelated.pid} 1\n")
        (players / "planted-garbage").write_text("not a record\n")
        # shutdown path
        self.terminate(p)
        self.assertIsNone(unrelated.poll(), "shutdown killed an unrelated process")
        self.assertIsNone(other_session.poll(), "shutdown killed another session's mpvpaper")
        # next-start path
        players.mkdir(parents=True, exist_ok=True)
        (players / "planted-unrelated").write_text(f"{unrelated.pid} {self.start_ticks(unrelated.pid)}\n")
        (players / "planted-other-session").write_text(f"{other_session.pid} {self.start_ticks(other_session.pid)}\n")
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 2))
        self.assertIsNone(unrelated.poll(), "startup reaping killed an unrelated process")
        self.assertIsNone(other_session.poll(), "startup reaping killed another session's mpvpaper")
        self.assertFalse((players / "planted-unrelated").exists(), "a refused record should be dropped")
        # abnormal-worker path: record planted under the live output's name
        for w in self.worker_pids(p.pid):
            os.kill(w, signal.SIGKILL)
        time.sleep(0.01)
        (players / "eDP-1").write_text(f"{unrelated.pid} {self.start_ticks(unrelated.pid)}\n")
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 3, 10), self.events())
        self.assertIsNone(unrelated.poll(), "worker recovery killed an unrelated process")
        self.terminate(p)

    # ---- D: runtime directory safety ------------------------------------------------------
    def start_with_base(self, base, expect_ok):
        result = subprocess.run([str(SCRIPT)], env=self.env(FOX_DEN_WALLPAPER_RUNTIME_DIR=str(base)),
                                capture_output=True, text=True, timeout=20) if not expect_ok else None
        return result

    def test_unsafe_runtime_overrides_are_refused_and_nothing_is_touched(self):
        self.basic()
        victim = self.tmp / "unrelated"
        (victim / "work").mkdir(parents=True)
        (victim / "work" / "lock").write_text("mine")
        (victim / "work" / "pid").write_text("keep")
        (victim / ".foxden-session").write_text("foxden-wallpaper-session-v1 work\n")   # looks marked, base is not
        for bad in (victim, Path(os.environ["HOME"]), Path("/"), Path("relative/dir"),
                    self.tmp / "a" / ".." / "b", self.tmp / "dot" / "." / "x"):
            with self.subTest(base=str(bad)):
                result = subprocess.run([str(SCRIPT)], env=self.env(FOX_DEN_WALLPAPER_RUNTIME_DIR=str(bad)),
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual((victim / "work" / "lock").read_text(), "mine")
        self.assertEqual((victim / "work" / "pid").read_text(), "keep")
        self.assertEqual(self.events(), [])
        # symlinked base and symlinked parent component
        real = self.tmp / "real"
        real.mkdir()
        (self.tmp / "linkbase").symlink_to(real)
        (self.tmp / "linkparent").symlink_to(real)
        for bad in (self.tmp / "linkbase", self.tmp / "linkparent" / "sub"):
            with self.subTest(base=str(bad)):
                result = subprocess.run([str(SCRIPT)], env=self.env(FOX_DEN_WALLPAPER_RUNTIME_DIR=str(bad)),
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(list(real.iterdir()), [])

    def test_supported_runtime_overrides_get_markers_and_work(self):
        self.basic()
        for name, prepare in (("absent", None), ("empty", lambda d: d.mkdir())):
            with self.subTest(base=name):
                base = self.tmp / f"base-{name}"
                if prepare:
                    prepare(base)
                p = self.start(FOX_DEN_WALLPAPER_RUNTIME_DIR=str(base))
                self.assertTrue(self.wait_for(lambda: (base / "test" / "pid").exists()))
                self.assertEqual((base / ".foxden-wallpaper-runtime").read_text().strip(), "foxden-wallpaper-runtime-v1")
                self.assertEqual((base / "test" / ".foxden-session").read_text().strip(),
                                 "foxden-wallpaper-session-v1 test")
                self.terminate(p)
                again = self.start(FOX_DEN_WALLPAPER_RUNTIME_DIR=str(base))   # a marked base is reusable
                self.assertTrue(self.wait_for(lambda: (base / "test" / "pid").exists()
                                              and (base / "test" / "pid").read_text().split()[0] == str(again.pid)))
                self.terminate(again)

    def test_tidy_only_removes_marked_session_directories_and_never_follows_symlinks(self):
        self.basic()
        base = self.run_dir / "foxden-wallpaper"
        base.mkdir()
        (base / ".foxden-wallpaper-runtime").write_text("foxden-wallpaper-runtime-v1\n")

        def session(name, marker=True, old=True):
            d = base / name
            (d / "players").mkdir(parents=True)
            (d / "lock").write_text("")
            (d / "pid").write_text("1 1\n")
            if marker:
                (d / ".foxden-session").write_text(f"foxden-wallpaper-session-v1 {name}\n")
            if old:
                os.utime(d / "lock", (1, 1))
            return d
        marked_old = session("marked-old")
        unmarked = session("unmarked", marker=False)
        wrong_marker = session("wrong-name", marker=False)
        (wrong_marker / ".foxden-session").write_text("foxden-wallpaper-session-v1 some-other-name\n")
        fresh = session("marked-fresh", old=False)
        target = self.tmp / "symlink-target"
        target.mkdir()
        (target / "lock").write_text("precious")
        (target / "pid").write_text("precious")
        (base / "linked").symlink_to(target)
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        self.assertFalse(marked_old.exists(), "a finished, marked session should be tidied")
        for kept in (unmarked, wrong_marker, fresh):
            self.assertTrue((kept / "lock").exists(), f"{kept.name} must be left alone")
        self.assertEqual((target / "lock").read_text(), "precious")
        self.assertEqual((target / "pid").read_text(), "precious")
        self.terminate(p)

    # ---- E: session-aware hyprpaper detection ------------------------------------------------
    def test_hyprpaper_of_another_session_is_neither_adopted_nor_touched(self):
        self.basic()
        other = self.spawn_hyprpaper("other-session")
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        self.assertEqual(self.count("hyprpaper-start"), 1, "this session needs its own static fallback")
        self.assertEqual((self.rt() / "static.state").read_text().strip(), "started-unverified")
        self.assertIsNone(other.poll(), "another session's hyprpaper was touched")
        self.terminate(p)
        self.assertIsNone(other.poll())

    def test_hyprpaper_with_unknown_session_is_reported_as_uncertain(self):
        self.basic()
        unknown = self.spawn_hyprpaper(None)
        p = self.start()
        self.assertTrue(self.wait_for(lambda: self.count("mpvpaper-start") == 1))
        self.assertEqual(self.count("hyprpaper-start"), 0)
        self.assertEqual((self.rt() / "static.state").read_text().strip(), "existing-process-session-unknown")
        self.assertIn("existing-process-session-unknown", self.call("status").stdout)
        self.assertIsNone(unknown.poll())
        self.terminate(p)

    def test_concurrent_sessions_each_get_their_own_hyprpaper(self):
        self.basic()
        a = self.start(HYPRLAND_INSTANCE_SIGNATURE="sess-A")
        self.assertTrue(self.wait_for(lambda: self.count("hyprpaper-start") == 1 and self.count("mpvpaper-start") == 1))
        b = self.start(HYPRLAND_INSTANCE_SIGNATURE="sess-B")
        self.assertTrue(self.wait_for(lambda: self.count("hyprpaper-start") == 2 and self.count("mpvpaper-start") == 2), self.events())
        for sig in ("sess-A", "sess-B"):
            self.assertEqual((self.rt(sig) / "static.state").read_text().strip(), "started-unverified")
        self.terminate(a)
        self.terminate(b)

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
