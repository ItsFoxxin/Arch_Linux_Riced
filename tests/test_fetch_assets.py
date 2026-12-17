"""Fixture tests for assets/fetch-assets.sh, the manifest and the encoder.

Everything runs against throwaway fixtures in a temporary directory. No real
media, network access or system path is used.
"""
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import textwrap
import time
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
FETCH = ROOT / "assets" / "fetch-assets.sh"
ENCODE = ROOT / "assets" / "encode-desktop.sh"
REAL_MANIFEST = ROOT / "assets" / "manifest.toml"
MEDIA_SUFFIXES = {".mp4", ".webm", ".mkv", ".mov", ".gif"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Fixture:
    """A fixture manifest, a fake 'release' directory and a destination."""

    CONTENT = {
        "desktop-max": b"max-video-" * 50,
        "desktop-static": b"static-image-" * 40,
        "desktop-medium": b"medium-video-" * 30,
    }

    def __init__(self, test, state="published", filenames=None):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxden-assets-"))
        test.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.release = self.tmp / "release"
        self.dest = self.tmp / "dest"
        self.release.mkdir()
        names = {
            "desktop-max": ("max.mp4", "legacy_max", True),
            "desktop-static": ("static.png", "legacy_static", True),
            "desktop-medium": ("medium.mp4", "legacy_medium", False),
        }
        if filenames:
            names.update(filenames)
        blocks = []
        for ident, (name, legacy, default) in names.items():
            data = self.CONTENT[ident]
            (self.release / name.replace("/", "_")).write_bytes(data)
            blocks.append(textwrap.dedent(f'''
                [[asset]]
                id = "{ident}"
                role = "desktop"
                variant = "{ident.split('-')[1]}"
                default = {str(default).lower()}
                filename = "{name}"
                legacy_filename = "{legacy}"
                release_asset = "{name.replace('/', '_')}"
                kind = "video"
                size = {len(data)}
                sha256 = "{sha(data)}"
            '''))
        base = 'base_url = "https://fixture.invalid/release"' if state == "published" else 'base_url = ""'
        self.manifest = self.tmp / "manifest.toml"
        self.manifest.write_text(
            f'schema_version = 1\nasset_set_version = "t"\n[distribution]\nstate = "{state}"\n{base}\n'
            + "".join(blocks)
        )
        # A curl stand-in that records use, so tests can prove it was (not) called.
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.curl_log = self.tmp / "curl.log"
        self.default_curl()

    def default_curl(self, hook=None, hook_for="max.mp4"):
        """Stand-in for curl: serves self.release for https://fixture.invalid/release/<name>.

        It records its arguments, whether the installer lock (fd 9) leaked into it
        and whether it would have read a curl configuration file (it is only safe
        when -q is the first argument). Nothing else is reachable, so no test
        touches the network or file:// transport. `hook` is bash that runs while
        the asset named `hook_for` is being fetched, i.e. while the installer is
        staging it, to mutate the destination deterministically.
        """
        run_hook = f'case "$url" in */{hook_for}) {hook} ;; esac\n' if hook else ""
        self.fake_curl(
            f'[[ -e /proc/$$/fd/9 ]] && echo LOCK-FD-LEAKED >> "{self.curl_log}"\n'
            f'[[ "$1" != -q && -e "$HOME/.curlrc" ]] && echo CURLRC-LOADED >> "{self.curl_log}"\n'
            'args=("$@"); url="${args[-1]}"; out=""\n'
            'for ((i = 0; i < ${#args[@]}; i++)); do [[ "${args[i]}" == --output ]] && out="${args[i+1]}"; done\n'
            + run_hook +
            f'case "$url" in https://fixture.invalid/release/*) src="{self.release}/${{url##*/}}" ;; *) exit 7 ;; esac\n'
            '[[ -f "$src" ]] || exit 22\n'
            'cp -- "$src" "$out"'
        )

    def fake_curl(self, body):
        script = self.bin / "curl"
        script.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{self.curl_log}"\n{body}\n')
        script.chmod(0o755)

    def run(self, *args, env=None, cwd=None):
        environment = {**os.environ, "HOME": str(self.tmp / "home"), "PATH": f"{self.bin}:{os.environ['PATH']}"}
        environment.pop("FOX_DEN_ASSET_DIR", None)
        environment.update(env or {})
        return subprocess.run(
            [str(FETCH), "--manifest", str(self.manifest), "--dest", str(self.dest), *args],
            capture_output=True, text=True, env=environment, cwd=cwd,
        )

    def leftovers(self):
        if not self.dest.exists():
            return []
        return [p.name for p in self.dest.iterdir() if (p.name.startswith(".fetch-assets") and p.name != ".fetch-assets.lock") or p.name.endswith(".part")]


class FetchAssetsTests(unittest.TestCase):
    def test_install_verifies_and_sets_permissions(self):
        f = Fixture(self)
        result = f.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), Fixture.CONTENT["desktop-max"])
        self.assertEqual(stat.S_IMODE((f.dest / "max.mp4").stat().st_mode), 0o644)
        self.assertFalse((f.dest / "medium.mp4").exists(), "optional variant installed by default")
        self.assertEqual(f.leftovers(), [])

    def test_all_installs_optional_variants_and_legacy_links(self):
        f = Fixture(self)
        self.assertEqual(f.run("--all").returncode, 0)
        self.assertTrue((f.dest / "medium.mp4").is_file())
        link = f.dest / "legacy_max"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), "max.mp4")

    def test_no_legacy_flag(self):
        f = Fixture(self)
        self.assertEqual(f.run("--no-legacy").returncode, 0)
        self.assertFalse((f.dest / "legacy_max").exists())

    def test_repeated_install_is_idempotent(self):
        f = Fixture(self)
        f.run()
        before = {p.name: p.stat().st_ino for p in f.dest.iterdir()}
        result = f.run()
        self.assertEqual(result.returncode, 0)
        self.assertIn("UNCHANGED", result.stdout)
        self.assertNotIn("INSTALLED", result.stdout)
        self.assertEqual(before, {p.name: p.stat().st_ino for p in f.dest.iterdir()})

    def test_check_only_never_writes(self):
        f = Fixture(self)
        f.fake_curl("exit 99")
        result = f.run("--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING", result.stdout)
        self.assertFalse(f.dest.exists(), "check mode created the destination")
        self.assertFalse(f.curl_log.exists(), "check mode used the network")
        f.default_curl()
        self.assertEqual(f.run().returncode, 0)
        self.assertEqual(f.run("--check").returncode, 0)
        before = {p.name: p.stat().st_mtime_ns for p in f.dest.iterdir()}
        f.run("--check")
        self.assertEqual(before, {p.name: p.stat().st_mtime_ns for p in f.dest.iterdir()})

    def test_check_detects_corruption_and_legacy_only(self):
        f = Fixture(self)
        f.run()
        (f.dest / "max.mp4").write_bytes(b"corrupt")
        result = f.run("--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("DIFFERS", result.stdout)
        # Legacy-only layout passes normally and fails with --strict.
        (f.dest / "max.mp4").unlink()
        (f.dest / "legacy_max").unlink()
        (f.dest / "legacy_max").write_bytes(Fixture.CONTENT["desktop-max"])
        self.assertEqual(f.run("--check").returncode, 0)
        self.assertEqual(f.run("--check", "--strict").returncode, 1)

    def test_missing_remote_asset_is_reported_without_partial_files(self):
        f = Fixture(self)
        (f.release / "max.mp4").unlink()
        result = f.run()
        self.assertEqual(result.returncode, 1)
        self.assertFalse((f.dest / "max.mp4").exists())
        self.assertTrue((f.dest / "static.png").is_file(), "other assets should still install")
        self.assertEqual(f.leftovers(), [])

    def test_checksum_mismatch_is_rejected(self):
        f = Fixture(self)
        (f.release / "max.mp4").write_bytes(b"x" * len(Fixture.CONTENT["desktop-max"]))
        result = f.run("--only", "desktop-max")
        self.assertEqual(result.returncode, 1)
        self.assertIn("checksum mismatch", result.stderr)
        self.assertFalse((f.dest / "max.mp4").exists())
        self.assertEqual(f.leftovers(), [])

    def test_truncated_download_is_rejected(self):
        f = Fixture(self)
        (f.release / "max.mp4").write_bytes(Fixture.CONTENT["desktop-max"][:10])
        result = f.run("--only", "desktop-max")
        self.assertEqual(result.returncode, 1)
        self.assertFalse((f.dest / "max.mp4").exists())
        self.assertEqual(f.leftovers(), [])

    def test_interrupted_download_leaves_nothing_and_keeps_existing_file(self):
        f = Fixture(self)
        f.dest.mkdir()
        existing = f.dest / "max.mp4"
        existing.write_bytes(b"user's existing file")
        inode = existing.stat().st_ino
        f.fake_curl('while (($#)); do [[ "$1" == --output ]] && { out="$2"; break; }; shift; done\n'
                    'printf partial > "$out"; exit 18')
        # The destination really exists and a forced replacement was requested:
        # the failed download must not touch it, back it up or leave debris.
        self.assertTrue(existing.is_file())
        result = f.run("--only", "desktop-max", "--force", "--base-url", "https://example.invalid/none")
        self.assertEqual(result.returncode, 1)
        self.assertIn("interrupted", result.stderr)
        self.assertTrue(f.curl_log.exists(), "the download must actually have been attempted")
        self.assertEqual(existing.read_bytes(), b"user's existing file")
        self.assertEqual(existing.stat().st_ino, inode)
        self.assertEqual(list(f.dest.glob("*.replaced-*")), [])
        self.assertEqual(f.leftovers(), [])
        # And with no existing file, nothing is created either.
        existing.unlink()
        self.assertEqual(f.run("--only", "desktop-max", "--base-url", "https://example.invalid/none").returncode, 1)
        self.assertFalse(existing.exists())
        self.assertEqual(f.leftovers(), [])

    def test_unsafe_manifest_filenames_are_rejected(self):
        for bad in ("../escape.mp4", "/abs.mp4", "sub/dir.mp4", ".hidden", "a b.mp4", "x..y"):
            with self.subTest(name=bad):
                f = Fixture(self, filenames={"desktop-max": (bad, "legacy_max", True)})
                result = f.run()
                self.assertEqual(result.returncode, 2, bad)
                self.assertIn("unsafe", result.stderr)
                self.assertFalse((f.tmp / "escape.mp4").exists())
                self.assertFalse(f.dest.exists())

    def test_duplicate_filenames_and_bad_checksum_fields_rejected(self):
        f = Fixture(self, filenames={"desktop-static": ("max.mp4", "legacy_static", True)})
        self.assertEqual(f.run().returncode, 2)
        f = Fixture(self)
        f.manifest.write_text(f.manifest.read_text().replace(sha(Fixture.CONTENT["desktop-max"]), "abc", 1))
        self.assertEqual(f.run().returncode, 2)

    def test_existing_differing_file_is_preserved_unless_forced(self):
        f = Fixture(self)
        f.dest.mkdir()
        (f.dest / "max.mp4").write_bytes(b"user's own file")
        result = f.run("--only", "desktop-max")
        self.assertEqual(result.returncode, 1)
        self.assertIn("REFUSED", result.stderr)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), b"user's own file")
        result = f.run("--only", "desktop-max", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), Fixture.CONTENT["desktop-max"])
        backups = list(f.dest.glob("max.mp4.replaced-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"user's own file")

    def test_existing_legacy_original_is_never_replaced_by_a_link(self):
        f = Fixture(self)
        f.dest.mkdir()
        (f.dest / "legacy_max").write_bytes(Fixture.CONTENT["desktop-max"])
        result = f.run("--only", "desktop-max")
        self.assertEqual(result.returncode, 0)
        self.assertFalse((f.dest / "legacy_max").is_symlink())
        self.assertIn("original preserved", result.stdout)

    def test_unpublished_manifest_reports_unavailable_without_network(self):
        f = Fixture(self, state="unpublished")
        f.fake_curl("exit 99")
        result = f.run()
        self.assertEqual(result.returncode, 3)
        self.assertIn("unpublished", result.stderr)
        self.assertFalse(f.curl_log.exists())
        self.assertEqual([p.name for p in f.dest.iterdir() if p.name != ".fetch-assets.lock"], [])

    def test_local_import_reads_legacy_names_and_preserves_sources(self):
        f = Fixture(self, state="unpublished")
        source = f.tmp / "local"
        source.mkdir()
        (source / "legacy_max").write_bytes(Fixture.CONTENT["desktop-max"])
        (source / "static.png").write_bytes(Fixture.CONTENT["desktop-static"])
        snapshot = {p.name: p.read_bytes() for p in source.iterdir()}
        result = f.run("--from", str(source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), Fixture.CONTENT["desktop-max"])
        self.assertEqual(snapshot, {p.name: p.read_bytes() for p in source.iterdir()})

    def test_local_import_into_same_directory_keeps_originals(self):
        f = Fixture(self, state="unpublished")
        f.dest.mkdir()
        (f.dest / "legacy_max").write_bytes(Fixture.CONTENT["desktop-max"])
        (f.dest / "legacy_static").write_bytes(Fixture.CONTENT["desktop-static"])
        result = f.run("--from", str(f.dest))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((f.dest / "max.mp4").is_file())
        self.assertFalse((f.dest / "legacy_max").is_symlink())
        self.assertEqual((f.dest / "legacy_max").read_bytes(), Fixture.CONTENT["desktop-max"])

    def test_local_import_rejects_wrong_content(self):
        f = Fixture(self, state="unpublished")
        source = f.tmp / "local"
        source.mkdir()
        (source / "max.mp4").write_bytes(b"y" * len(Fixture.CONTENT["desktop-max"]))
        result = f.run("--from", str(source), "--only", "desktop-max")
        self.assertEqual(result.returncode, 1)
        self.assertFalse((f.dest / "max.mp4").exists())

    def test_system_destinations_and_root_are_refused(self):
        f = Fixture(self)
        for path in ("/usr/share/backgrounds/foxden", "/etc/foxden", "/var/lib/foxden", "/"):
            result = subprocess.run([str(FETCH), "--manifest", str(f.manifest), "--dest", path],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, path)
            self.assertIn("refusing", result.stderr)

    def test_print_path_prefers_role_name_then_legacy(self):
        f = Fixture(self)
        self.assertEqual(f.run("--print-path", "desktop-max").returncode, 1)
        f.dest.mkdir()
        (f.dest / "legacy_max").write_bytes(Fixture.CONTENT["desktop-max"])
        self.assertEqual(f.run("--print-path", "desktop-max").stdout.strip(), str(f.dest / "legacy_max"))
        f.run("--only", "desktop-max")
        self.assertEqual(f.run("--print-path", "desktop-max").stdout.strip(), str(f.dest / "max.mp4"))
        self.assertEqual(f.run("--print-path", "desktop-max", "--verify").returncode, 0)
        (f.dest / "max.mp4").write_bytes(b"bad")
        self.assertEqual(f.run("--print-path", "desktop-max", "--verify").returncode, 1)
        self.assertEqual(f.run("--print-path", "nope").returncode, 2)

    def test_environment_destination_override(self):
        f = Fixture(self)
        other = f.tmp / "elsewhere"
        result = subprocess.run([str(FETCH), "--manifest", str(f.manifest), "--only", "desktop-max"],
                                capture_output=True, text=True,
                                env={**os.environ, "FOX_DEN_ASSET_DIR": str(other), "PATH": f"{f.bin}:{os.environ['PATH']}"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((other / "max.mp4").is_file())


    # ---- review corrections: backups, locking, nonregular targets, parsing ----
    def fake_tool(self, f, name, body):
        script = f.bin / name
        script.write_text(f"#!/usr/bin/env bash\n{body}\n")
        script.chmod(0o755)

    def test_same_second_forced_replacements_keep_every_backup(self):
        f = Fixture(self)
        f.dest.mkdir()
        self.fake_tool(f, "date", 'echo 20260101T000000Z')
        target = f.dest / "max.mp4"
        target.write_bytes(b"first original")
        self.assertEqual(f.run("--only", "desktop-max", "--force").returncode, 0)
        target.write_bytes(b"second original")
        self.assertEqual(f.run("--only", "desktop-max", "--force").returncode, 0)
        backups = sorted(p.read_bytes() for p in f.dest.glob("max.mp4.replaced-*"))
        self.assertEqual(backups, [b"first original", b"second original"])
        self.assertEqual(target.read_bytes(), Fixture.CONTENT["desktop-max"])

    def test_backup_name_collision_never_overwrites(self):
        # Deterministic: the date is pinned and the installer's own pid is known
        # up front because the wrapper shell exec()s into it, so the first three
        # backup names are occupied before it starts.
        f = Fixture(self)
        f.dest.mkdir()
        self.fake_tool(f, "date", 'echo 20260101T000000Z')
        target = f.dest / "max.mp4"
        target.write_bytes(b"the original")
        prelude = ('for s in "" -1 -2; do printf "foreign$s" > "$FOXDEST/max.mp4.replaced-20260101T000000Z-$$$s"; done')
        result = self.run_wrapped(f, prelude, "--only", "desktop-max", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        backups = {p.name: p.read_bytes() for p in f.dest.glob("max.mp4.replaced-*")}
        self.assertEqual(sorted(backups.values()), [b"foreign", b"foreign-1", b"foreign-2", b"the original"])
        self.assertEqual(target.read_bytes(), Fixture.CONTENT["desktop-max"])
        self.assertEqual(f.leftovers(), [])

    def run_wrapped(self, f, prelude, *args):
        """Run the installer after `prelude`, in the same process (exec keeps $$)."""
        return subprocess.run(
            ["bash", "-c", prelude + '\nexec "$0" "$@"', str(FETCH), "--manifest", str(f.manifest), "--dest", str(f.dest), *args],
            capture_output=True, text=True,
            env={**os.environ, "HOME": str(f.tmp / "home"), "PATH": f"{f.bin}:{os.environ['PATH']}", "FOXDEST": str(f.dest)})

    def test_backup_name_lost_in_a_race_is_never_deleted(self):
        # The ln stand-in creates a foreign file at the exact name the installer is
        # about to claim, then runs the real ln, which must fail with EEXIST. The
        # installer must move on to another name and must not delete the foreign one.
        f = Fixture(self)
        f.dest.mkdir()
        self.fake_tool(f, "date", 'echo 20260101T000000Z')
        (f.dest / "max.mp4").write_bytes(b"the original")
        real_ln = shutil.which("ln")
        once = f.tmp / "raced-once"
        self.fake_tool(f, "ln", f'if [[ "$1" != -s && ! -e "{once}" ]]; then : > "{once}"; printf foreign-raced > "${{@: -1}}"; fi\nexec "{real_ln}" "$@"')
        result = f.run("--only", "desktop-max", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        contents = sorted(p.read_bytes() for p in f.dest.glob("max.mp4.replaced-*"))
        self.assertIn(b"foreign-raced", contents)
        self.assertIn(b"the original", contents)
        self.assertEqual(f.leftovers(), [])

    def test_copy_fallback_reserves_its_name_and_removes_only_its_own_file(self):
        # No hard links: the installer reserves the name with an exclusive create.
        # A failing copy must remove that reservation and nothing else.
        f = Fixture(self)
        f.dest.mkdir()
        self.fake_tool(f, "date", 'echo 20260101T000000Z')
        (f.dest / "max.mp4").write_bytes(b"precious")
        self.fake_tool(f, "ln", '[[ "$1" == -s ]] && exec "$(type -P -a ln | sed -n 2p)" "$@"; exit 1')
        self.fake_tool(f, "cp", 'for a in "$@"; do [[ "$a" == *.replaced-* ]] && exit 1; done; exec "$(type -P -a cp | sed -n 2p)" "$@"')
        prelude = 'printf foreign > "$FOXDEST/max.mp4.replaced-20260101T000000Z-$$"'
        result = self.run_wrapped(f, prelude, "--only", "desktop-max", "--force")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not preserve", result.stderr)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), b"precious")
        remaining = {p.read_bytes() for p in f.dest.glob("max.mp4.replaced-*")}
        self.assertEqual(remaining, {b"foreign"}, "only the foreign file may remain")
        # Working copy fallback: succeeds into a reserved name with identical bytes.
        self.fake_tool(f, "cp", 'exec "$(type -P -a cp | sed -n 2p)" "$@"')
        for p in f.dest.glob("max.mp4.replaced-*"):
            p.unlink()
        result = self.run_wrapped(f, prelude, "--only", "desktop-max", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(p.read_bytes() for p in f.dest.glob("max.mp4.replaced-*")), [b"foreign", b"precious"])

    def test_concurrent_installs_are_serialized_without_spurious_backups(self):
        f = Fixture(self)
        procs = [subprocess.Popen([str(FETCH), "--manifest", str(f.manifest), "--dest", str(f.dest), "--all"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  env={**os.environ, "HOME": str(f.tmp), "PATH": f"{f.bin}:{os.environ['PATH']}"})
                 for _ in range(6)]
        results = [(p.returncode, *out) for p in procs for out in [p.communicate()]]
        for code, _out, err in results:
            self.assertEqual(code, 0, err)
        self.assertEqual(sum(out.count("INSTALLED") for _c, out, _e in results), 3, "each asset installed once")
        self.assertEqual(list(f.dest.glob("*.replaced-*")), [])
        self.assertEqual(f.leftovers(), [])
        self.assertEqual(f.run("--check", "--all").returncode, 0)

    def test_failed_backup_does_not_replace_and_other_assets_continue(self):
        f = Fixture(self)
        f.dest.mkdir()
        (f.dest / "max.mp4").write_bytes(b"precious")
        self.fake_tool(f, "ln", f'[[ "$1" == -s ]] && exec "$(type -P -a ln | sed -n 2p)" "$@"; exit 1')
        self.fake_tool(f, "cp", f'for a in "$@"; do [[ "$a" == *.replaced-* ]] && exit 1; done; exec "$(type -P -a cp | sed -n 2p)" "$@"')
        result = f.run("--force")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not preserve", result.stderr)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), b"precious")
        self.assertTrue((f.dest / "static.png").is_file(), "remaining assets must still install")
        self.assertEqual(f.leftovers(), [])
        self.assertEqual(list(f.dest.glob("*.replaced-*")), [], "a failed backup must leave no reserved name behind")

    def test_directory_target_is_refused_cleanly_even_with_force(self):
        f = Fixture(self)
        (f.dest / "max.mp4").mkdir(parents=True)
        for extra in ((), ("--force",)):
            result = f.run(*extra)
            self.assertEqual(result.returncode, 1, extra)
            self.assertIn("not a regular file", result.stderr)
            self.assertTrue((f.dest / "max.mp4").is_dir())
            self.assertEqual(list((f.dest / "max.mp4").iterdir()), [], "nothing moved into the directory")
            self.assertTrue((f.dest / "static.png").is_file(), "remaining assets must still install")
        self.assertEqual(f.leftovers(), [])

    def test_symlink_target_is_refused_and_never_written_through(self):
        f = Fixture(self)
        f.dest.mkdir()
        victim = f.tmp / "victim"
        victim.write_bytes(b"not ours")
        (f.dest / "max.mp4").symlink_to(victim)
        (f.dest / "static.png").symlink_to(f.tmp / "dangling")
        for extra in ((), ("--force",)):
            result = f.run(*extra)
            self.assertEqual(result.returncode, 1, extra)
            self.assertIn("not a regular file", result.stderr)
            self.assertEqual(victim.read_bytes(), b"not ours")
            self.assertTrue((f.dest / "max.mp4").is_symlink())
        self.assertEqual(list(f.dest.glob("*.replaced-*")), [])

    def test_only_ids_are_literal_and_never_glob_expanded(self):
        f = Fixture(self)
        cwd = f.tmp / "cwd"
        cwd.mkdir()
        (cwd / "desktop-max").touch()
        for value in ("*", "desktop-max,*", "desktop-*", "", "desktop-max,,desktop-static", "../x", "desktop max"):
            with self.subTest(value=value):
                result = f.run("--only", value, cwd=cwd)
                self.assertEqual(result.returncode, 2, value)
                self.assertFalse(f.dest.exists() and any(f.dest.iterdir()))
        self.assertEqual(f.run("--only", "desktop-max,desktop-static", cwd=cwd).returncode, 0)

    def test_published_release_urls_must_be_https_and_no_environment_changes_that(self):
        for env in ({}, {"FOX_DEN_ALLOW_FILE_URLS": "1"}, {"FOX_DEN_ALLOW_FILE_URLS": "true"}):
            for bad in (f"file://{Path(tempfile.gettempdir())}", "http://fixture.invalid/release", "ftp://x/y"):
                with self.subTest(env=env, url=bad):
                    f = Fixture(self)
                    result = f.run("--base-url", bad, env=env)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("https", result.stderr)
                    self.assertFalse(f.dest.exists())
                    self.assertFalse(f.curl_log.exists(), "curl must not be reached")
                    f.manifest.write_text(f.manifest.read_text().replace("https://fixture.invalid/release", bad))
                    result = f.run(env=env)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("https", result.stderr)
                    self.assertFalse(f.curl_log.exists())

    def test_curl_is_restricted_to_https_including_redirects(self):
        f = Fixture(self)
        self.assertEqual(f.run("--only", "desktop-max", env={"FOX_DEN_ALLOW_FILE_URLS": "1"}).returncode, 0)
        log = f.curl_log.read_text()
        self.assertIn("--proto =https ", log)
        self.assertIn("--proto-redir =https", log)
        self.assertNotIn("--insecure", log)
        self.assertNotIn(" -k", log)
        self.assertNotIn("--cacert", log)
        self.assertNotIn("file://", log)
        self.assertNotIn("LOCK-FD-LEAKED", log, "curl must not inherit the installer lock")
        sources = "".join(p.read_text() for p in (ROOT / "assets").glob("*") if p.suffix in {".sh", ".py"})
        self.assertNotIn("ALLOW_FILE_URLS", sources)

    def test_duplicate_release_asset_is_rejected(self):
        f = Fixture(self)
        text = f.manifest.read_text().replace('release_asset = "static.png"', 'release_asset = "max.mp4"', 1)
        f.manifest.write_text(text)
        result = f.run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("duplicate release_asset", result.stderr)

    def test_run_and_srv_are_refused_for_installs_but_reads_are_unrestricted(self):
        f = Fixture(self)
        for path in ("/run/foxden-test", "/srv/foxden-test"):
            result = subprocess.run([str(FETCH), "--manifest", str(f.manifest), "--dest", path],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, path)
            self.assertFalse(Path(path).exists())
            read = subprocess.run([str(FETCH), "--manifest", str(f.manifest), "--dest", path, "--check"],
                                  capture_output=True, text=True)
            self.assertEqual(read.returncode, 1, "read-only inspection is not restricted")
            self.assertFalse(Path(path).exists())

    def test_missing_import_directory_is_a_usage_error(self):
        f = Fixture(self, state="unpublished")
        result = f.run("--from", str(f.tmp / "nope"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("not found", result.stderr)

    def test_print_path_contract_is_read_only(self):
        f = Fixture(self)
        f.fake_curl("exit 99")
        result = f.run("--print-path", "desktop-max")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertFalse(f.dest.exists())
        self.assertFalse(f.curl_log.exists())


    # ---- lock hardening, --only newline, symlink diagnostics ----
    def test_symlinked_lock_path_is_refused_and_creates_nothing(self):
        f = Fixture(self)
        f.dest.mkdir()
        victim = f.tmp / "victim"
        victim.write_text("keep")
        created = f.tmp / "created-through-link"
        for target in (victim, created):
            lock = f.dest / ".fetch-assets.lock"
            lock.symlink_to(target)
            result = f.run()
            self.assertEqual(result.returncode, 2, target)
            self.assertIn("symlinked lock path", result.stderr)
            self.assertEqual(victim.read_text(), "keep")
            self.assertFalse(created.exists(), "dangling lock symlink must not create its target")
            self.assertFalse((f.dest / "max.mp4").exists())
            lock.unlink()

    def test_nonregular_lock_path_is_refused_with_a_clear_message(self):
        f = Fixture(self)
        (f.dest / ".fetch-assets.lock").mkdir(parents=True)
        result = f.run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("non-regular lock path", result.stderr)
        self.assertFalse((f.dest / "max.mp4").exists())

    def test_lock_serializes_and_times_out_cleanly_while_held(self):
        f = Fixture(self)
        f.dest.mkdir()
        lock = f.dest / ".fetch-assets.lock"
        holder = subprocess.Popen(["flock", str(lock), "sleep", "5"])
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        for _ in range(50):  # wait until the holder owns the lock
            if lock.exists() and subprocess.run(["flock", "-n", str(lock), "true"]).returncode != 0:
                break
            subprocess.run(["sleep", "0.1"])
        result = f.run(env={"FOX_DEN_LOCK_TIMEOUT": "1"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("holds", result.stderr)
        self.assertFalse((f.dest / "max.mp4").exists())
        self.assertEqual(f.leftovers(), [])

    def test_lock_replaced_while_waiting_is_followed_to_the_new_file(self):
        # An outside holder owns the old lock inode. While the installer waits for
        # it, the lock file is replaced by a new inode and the old holder exits.
        # The installer must end up holding the lock on the file now at the path.
        f = Fixture(self)
        f.dest.mkdir()
        lock = f.dest / ".fetch-assets.lock"
        holder = subprocess.Popen(["flock", str(lock), "sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (os.killpg(holder.pid, 9) if holder.poll() is None else None))
        for _ in range(100):
            if lock.exists() and subprocess.run(["flock", "-n", str(lock), "true"]).returncode != 0:
                break
            time.sleep(0.05)
        proc = subprocess.Popen([str(FETCH), "--manifest", str(f.manifest), "--dest", str(f.dest), "--only", "desktop-max"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env={**os.environ, "HOME": str(f.tmp), "PATH": f"{f.bin}:{os.environ['PATH']}"})
        time.sleep(0.6)  # the installer is now polling the old inode
        old_inode = lock.stat().st_ino
        lock.unlink()
        lock.write_text("")
        os.killpg(holder.pid, 9)  # flock forks the command: end the whole group
        holder.wait()
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        self.assertNotEqual(lock.stat().st_ino, old_inode)
        self.assertTrue((f.dest / "max.mp4").is_file())

    def test_fifo_at_the_lock_path_is_refused_without_blocking(self):
        f = Fixture(self)
        f.dest.mkdir()
        os.mkfifo(f.dest / ".fetch-assets.lock")
        result = subprocess.run([str(FETCH), "--manifest", str(f.manifest), "--dest", str(f.dest)],
                                capture_output=True, text=True, timeout=20,
                                env={**os.environ, "HOME": str(f.tmp), "PATH": f"{f.bin}:{os.environ['PATH']}",
                                     "FOX_DEN_LOCK_TIMEOUT": "300"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("non-regular lock path", result.stderr)
        self.assertFalse((f.dest / "max.mp4").exists())

    def test_lock_path_is_never_followed_even_to_a_readable_regular_file(self):
        f = Fixture(self)
        f.dest.mkdir()
        other = f.tmp / "other-file"
        other.write_text("x")
        (f.dest / ".fetch-assets.lock").symlink_to(other)
        result = f.run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("symlinked lock path", result.stderr)
        self.assertEqual(other.read_text(), "x")

    def test_lock_descriptor_is_held_by_a_helper_that_exits_with_the_installer(self):
        f = Fixture(self)
        self.assertEqual(f.run("--only", "desktop-max").returncode, 0)
        lock = f.dest / ".fetch-assets.lock"
        self.assertEqual(subprocess.run(["flock", "-n", str(lock), "true"]).returncode, 0,
                         "the lock must be released when the installer exits")

    def test_curl_never_reads_a_configuration_file(self):
        f = Fixture(self)
        (f.tmp / "home").mkdir()
        (f.tmp / "home" / ".curlrc").write_text("insecure\nproxy = http://evil.invalid\n")
        result = f.run("--only", "desktop-max", env={"CURL_HOME": str(f.tmp / "home")})
        self.assertEqual(result.returncode, 0, result.stderr)
        log = f.curl_log.read_text()
        self.assertNotIn("CURLRC-LOADED", log, "curl must be told -q before any other argument")
        for line in log.splitlines():
            if line.startswith(("-q ", "--")):
                self.assertTrue(line.startswith("-q --fail"), line)
        self.assertIn("--proto =https", log)
        self.assertIn("--proto-redir =https", log)

    def test_curl_invocation_puts_q_first(self):
        f = Fixture(self)
        f.fake_curl('printf "%s\\n" "$1" >> "$HOME/first-arg"\nexit 22')
        (f.tmp / "home").mkdir()
        f.run("--only", "desktop-max")
        self.assertEqual((f.tmp / "home" / "first-arg").read_text().split(), ["-q"])
        source = FETCH.read_text()
        self.assertRegex(source, r"curl -q --fail")

    def test_only_rejects_newlines_instead_of_truncating(self):
        f = Fixture(self)
        for value in ("desktop-max\n*", "desktop-max\ndesktop-static", "\n"):
            with self.subTest(value=value):
                result = f.run("--only", value)
                self.assertEqual(result.returncode, 2)
                self.assertIn("newline", result.stderr)
                self.assertFalse(f.dest.exists())

    def test_check_reports_symlinks_and_special_files_accurately(self):
        f = Fixture(self)
        f.dest.mkdir()
        (f.dest / "max.mp4").write_bytes(Fixture.CONTENT["desktop-max"])
        target = f.tmp / "mine.mp4"
        target.write_bytes(Fixture.CONTENT["desktop-max"])
        (f.dest / "max.mp4").unlink()
        (f.dest / "max.mp4").symlink_to(target)
        (f.dest / "static.png").mkdir()
        result = f.run("--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("SYMLINK   max.mp4", result.stdout)
        self.assertIn("SPECIAL   static.png", result.stdout)
        self.assertNotIn("DIFFERS", result.stdout)
        self.assertNotIn("checksum do not match", result.stdout)

    def test_lock_file_is_not_inherited_by_download_or_copy_children(self):
        f = Fixture(self)
        self.assertEqual(f.run("--only", "desktop-max").returncode, 0)
        self.assertNotIn("LOCK-FD-LEAKED", f.curl_log.read_text())

    # ---- PR #23 review R-02: exact-target link creation -----------------------
    def raced_ln(self, f, kind, which):
        """An ln stand-in that, once, makes the link's destination name a directory
        (kind 'dir') or a symlink to one ('symlink') immediately before the real ln
        runs. `which` is 'hard' for the backup link or 'soft' for the legacy symlink."""
        elsewhere = f.tmp / "elsewhere"
        elsewhere.mkdir(exist_ok=True)
        make = f'mkdir -- "$last"' if kind == "dir" else f'ln -s -- "{elsewhere}" "$last"'
        real_ln = shutil.which("ln")
        once = f.tmp / "raced-once"
        guard = '[[ "$1" != -s ]]' if which == "hard" else '[[ "$1" == -s ]]'
        make = make.replace('ln -s -- ', f'"{real_ln}" -s -- ')
        self.fake_tool(f, "ln", f'last="${{@: -1}}"\nif {guard} && [[ ! -e "{once}" ]]; then : > "{once}"; {make}; fi\nexec "{real_ln}" "$@"')
        return elsewhere

    def test_backup_link_never_nests_inside_a_directory_that_appears_at_its_name(self):
        for kind in ("dir", "symlink"):
            with self.subTest(kind=kind):
                f = Fixture(self)
                f.dest.mkdir()
                self.fake_tool(f, "date", "echo 20260101T000000Z")
                (f.dest / "max.mp4").write_bytes(b"the original")
                elsewhere = self.raced_ln(f, kind, "hard")
                result = f.run("--only", "desktop-max", "--force")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(list(elsewhere.iterdir()), [], "a link was created inside the directory")
                raced = [p for p in f.dest.glob("max.mp4.replaced-*") if p.is_dir() or p.is_symlink()]
                self.assertEqual(len(raced), 1, "the raced directory or symlink must be preserved")
                if kind == "dir":
                    self.assertEqual(list(raced[0].iterdir()), [], "nothing may be nested in the raced directory")
                backups = [p for p in f.dest.glob("max.mp4.replaced-*") if p.is_file() and not p.is_symlink()]
                self.assertEqual([p.read_bytes() for p in backups], [b"the original"])
                self.assertTrue(backups[0].name.endswith("-1"), "the collision is retried under a new name")
                self.assertEqual((f.dest / "max.mp4").read_bytes(), Fixture.CONTENT["desktop-max"])
                self.assertEqual(f.leftovers(), [])

    def test_legacy_symlink_never_nests_inside_a_directory_that_appears_at_its_name(self):
        for kind in ("dir", "symlink"):
            with self.subTest(kind=kind):
                f = Fixture(self)
                f.dest.mkdir()
                elsewhere = self.raced_ln(f, kind, "soft")
                result = f.run("--only", "desktop-max")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("appeared during installation; left unchanged", result.stdout)
                self.assertEqual(list(elsewhere.iterdir()), [], "a symlink was created inside the directory")
                legacy = f.dest / "legacy_max"
                if kind == "dir":
                    self.assertTrue(legacy.is_dir() and not legacy.is_symlink())
                    self.assertEqual(list(legacy.iterdir()), [])
                else:
                    self.assertTrue(legacy.is_symlink())
                    self.assertEqual(os.readlink(legacy), str(elsewhere))
                self.assertEqual((f.dest / "max.mp4").read_bytes(), Fixture.CONTENT["desktop-max"])

    # ---- PR #23 review R-01: a failed rollback must never delete recovery files ---
    def raced_force_install(self, seam):
        f = Fixture(self)
        f.dest.mkdir()
        (f.dest / "max.mp4").write_bytes(b"the original")
        result = f.run("--only", "desktop-max", "--force", env={"FOX_DEN_FSOP_TEST_SEAM": seam})
        return f, result

    def test_successful_rollback_is_a_refusal_that_leaves_the_raced_file_and_cleans_up(self):
        f, result = self.raced_force_install("race")
        self.assertEqual(result.returncode, 1)
        self.assertIn("REFUSED   max.mp4 was created or changed by something else", result.stderr)
        self.assertNotIn("RECOVERY", result.stderr)
        self.assertNotIn("INSTALLED", result.stdout)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), b"file that appeared during the swap")
        self.assertEqual(list(f.dest.glob("max.mp4.replaced-*")), [], "our own now-unneeded backup link is removed")
        self.assertEqual(f.leftovers(), [])

    def test_failed_rollback_keeps_every_recovery_artifact_and_reports_it_accurately(self):
        f, result = self.raced_force_install("race,fail-exchange:2")
        self.assertEqual(result.returncode, 1)
        self.assertIn("RECOVERY FAILED", result.stderr)
        self.assertNotIn("INSTALLED", result.stdout)
        self.assertNotIn("BACKUP", result.stdout, "must not claim a successful preservation")
        self.assertNotIn("REFUSED", result.stderr, "a failed recovery is not a clean refusal")
        work = [p for p in f.dest.iterdir() if p.name.startswith(".fetch-assets.") and p.name != ".fetch-assets.lock"]
        self.assertEqual(len(work), 1, "the work directory is kept")
        displaced = work[0] / "max.mp4.part"
        self.assertEqual(displaced.read_bytes(), b"file that appeared during the swap")
        backups = list(f.dest.glob("max.mp4.replaced-*"))
        self.assertEqual([b.read_bytes() for b in backups], [b"the original"])
        self.assertEqual((f.dest / "max.mp4").read_bytes(), Fixture.CONTENT["desktop-max"])
        self.assertIn(str(displaced), result.stderr)
        self.assertIn(str(backups[0]), result.stderr)
        self.assertIn(str(work[0]), result.stderr)
        # The lock was released: another run is not blocked.
        self.assertEqual(f.run("--only", "desktop-static", env={"FOX_DEN_LOCK_TIMEOUT": "1"}).returncode, 0)

    def test_backup_children_do_not_inherit_the_lock_descriptor(self):
        f = Fixture(self)
        f.dest.mkdir()
        (f.dest / "max.mp4").write_bytes(b"the original")
        log = f.tmp / "children.log"
        real = {n: shutil.which(n) for n in ("ln", "cp", "cmp", "sha256sum", "stat")}
        for name in ("cp", "cmp", "sha256sum", "stat"):
            self.fake_tool(f, name, f'[[ -e /proc/$$/fd/9 ]] && echo "LEAK-{name}" >> "{log}"\nexec "{real[name]}" "$@"')
        # No hard links here, so the backup is made by the cp/cmp fallback.
        self.fake_tool(f, "ln", f'[[ -e /proc/$$/fd/9 ]] && echo "LEAK-ln" >> "{log}"\n[[ "$1" == -s ]] && exec "{real["ln"]}" "$@"\nexit 1')
        result = f.run("--only", "desktop-max", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([p.read_bytes() for p in f.dest.glob("max.mp4.replaced-*")], [b"the original"])
        self.assertFalse(log.exists() and log.read_text(), log.read_text() if log.exists() else "")


class DestinationMutationTests(unittest.TestCase):
    """The destination changes while an asset is being staged (the fake curl does it)."""

    def mutate(self, hook, *, existing=None, args=("--only", "desktop-max")):
        f = Fixture(self)
        f.dest.mkdir()
        if existing is not None:
            (f.dest / "max.mp4").write_bytes(existing)
        f.default_curl(hook=hook.format(dest=f.dest, tmp=f.tmp))
        return f, f.run(*args)

    def test_file_created_during_staging_is_preserved(self):
        for extra in ((), ("--force",)):
            with self.subTest(extra=extra):
                f, result = self.mutate('printf "made by someone else" > "{dest}/max.mp4"',
                                        args=("--only", "desktop-max", *extra))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("REFUSED", result.stderr)
                self.assertNotIn("INSTALLED", result.stdout)
                self.assertEqual((f.dest / "max.mp4").read_bytes(), b"made by someone else")
                self.assertEqual(list(f.dest.glob("*.replaced-*")), [])
                self.assertEqual(f.leftovers(), [])

    def test_symlink_created_during_staging_is_not_written_through(self):
        f, result = self.mutate('ln -s "{tmp}/victim" "{dest}/max.mp4"', args=("--only", "desktop-max", "--force"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue((f.dest / "max.mp4").is_symlink())
        self.assertFalse((f.tmp / "victim").exists(), "the dangling link target must not be created")
        self.assertEqual(f.leftovers(), [])

    def test_other_assets_still_install_when_one_destination_changed(self):
        f, result = self.mutate('printf mine > "{dest}/max.mp4"', args=())
        self.assertEqual(result.returncode, 1)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), b"mine")
        self.assertEqual((f.dest / "static.png").read_bytes(), Fixture.CONTENT["desktop-static"])

    def test_forced_replacement_aborts_when_the_file_was_swapped_for_another(self):
        f, result = self.mutate('rm -f "{dest}/max.mp4"; printf "a newer file" > "{dest}/max.mp4"',
                                existing=b"the file that was inspected", args=("--only", "desktop-max", "--force"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("changed while", result.stderr)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), b"a newer file")
        self.assertEqual(list(f.dest.glob("*.replaced-*")), [], "no backup of a file that was not replaced")
        self.assertEqual(f.leftovers(), [])

    def test_forced_replacement_aborts_when_the_file_was_edited_in_place(self):
        f, result = self.mutate('printf " and more" >> "{dest}/max.mp4"',
                                existing=b"the file that was inspected", args=("--only", "desktop-max", "--force"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), b"the file that was inspected and more")
        self.assertEqual(list(f.dest.glob("*.replaced-*")), [])

    def test_forced_replacement_aborts_when_the_file_disappeared_or_became_a_symlink(self):
        for hook in ('rm -f "{dest}/max.mp4"', 'rm -f "{dest}/max.mp4"; ln -s "{tmp}/elsewhere" "{dest}/max.mp4"'):
            with self.subTest(hook=hook):
                f, result = self.mutate(hook, existing=b"inspected", args=("--only", "desktop-max", "--force"))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse((f.dest / "max.mp4").is_file())
                self.assertFalse((f.tmp / "elsewhere").exists())
                self.assertEqual(list(f.dest.glob("*.replaced-*")), [])

    def test_forced_backup_is_exactly_the_file_that_was_replaced(self):
        f, result = self.mutate("true", existing=b"inspected original", args=("--only", "desktop-max", "--force"))
        self.assertEqual(result.returncode, 0, result.stderr)
        (backup,) = f.dest.glob("max.mp4.replaced-*")
        self.assertEqual(backup.read_bytes(), b"inspected original")
        self.assertEqual((f.dest / "max.mp4").read_bytes(), Fixture.CONTENT["desktop-max"])
        self.assertEqual(stat.S_IMODE((f.dest / "max.mp4").stat().st_mode), 0o644)

    def test_size_and_checksum_are_still_enforced_before_installing(self):
        f = Fixture(self)
        (f.release / "max.mp4").write_bytes(b"z" * len(Fixture.CONTENT["desktop-max"]))
        self.assertEqual(f.run("--only", "desktop-max").returncode, 1)
        (f.release / "max.mp4").write_bytes(Fixture.CONTENT["desktop-max"][:-1])
        self.assertEqual(f.run("--only", "desktop-max").returncode, 1)
        self.assertFalse((f.dest / "max.mp4").exists())


class FsopHelperTests(unittest.TestCase):
    """assets/fsop.py exercised directly: the atomic primitives themselves."""

    FSOP = ROOT / "assets" / "fsop.py"

    def run_fsop(self, *args):
        return subprocess.run(["python3", "-I", str(self.FSOP), *args], capture_output=True, text=True)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxden-fsop-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_noclobber_installs_when_absent_and_never_replaces(self):
        src, dst = self.tmp / "src", self.tmp / "dst"
        src.write_text("new")
        self.assertEqual(self.run_fsop("noclobber", str(src), str(dst)).returncode, 0)
        self.assertEqual(dst.read_text(), "new")
        self.assertFalse(src.exists(), "the staged file is consumed")
        src.write_text("newer")
        self.assertEqual(self.run_fsop("noclobber", str(src), str(dst)).returncode, 17)
        self.assertEqual(dst.read_text(), "new")
        self.assertTrue(src.exists())

    def test_noclobber_refuses_even_a_dangling_symlink(self):
        src, dst = self.tmp / "src", self.tmp / "dst"
        src.write_text("new")
        dst.symlink_to(self.tmp / "nowhere")
        self.assertEqual(self.run_fsop("noclobber", str(src), str(dst)).returncode, 17)
        self.assertTrue(dst.is_symlink())
        self.assertFalse((self.tmp / "nowhere").exists())

    def test_swap_replaces_only_the_expected_file(self):
        src, dst = self.tmp / "src", self.tmp / "dst"
        dst.write_text("old")
        ident = self.run_fsop("ident", str(dst)).stdout.strip()
        src.write_text("new")
        # A different file now sits at dst: the identity no longer matches.
        other = self.tmp / "other"
        other.write_text("someone else's file")
        os.replace(other, dst)
        self.assertEqual(self.run_fsop("swap", str(src), str(dst), ident).returncode, 4)
        self.assertEqual(dst.read_text(), "someone else's file")
        self.assertEqual(src.read_text(), "new")
        # With the right identity the swap happens and the old file is returned at src.
        ident = self.run_fsop("ident", str(dst)).stdout.strip()
        self.assertEqual(self.run_fsop("swap", str(src), str(dst), ident).returncode, 0)
        self.assertEqual(dst.read_text(), "new")
        self.assertEqual(src.read_text(), "someone else's file")

    def test_swap_refuses_symlinks_directories_and_missing_destinations(self):
        src = self.tmp / "src"
        src.write_text("new")
        victim = self.tmp / "victim"
        victim.write_text("v")
        ident = self.run_fsop("ident", str(victim)).stdout.strip()
        link = self.tmp / "link"
        link.symlink_to(victim)
        directory = self.tmp / "dir"
        directory.mkdir()
        for target in (link, directory, self.tmp / "missing"):
            self.assertEqual(self.run_fsop("swap", str(src), str(target), ident).returncode, 4, target)
        self.assertEqual(victim.read_text(), "v")
        self.assertEqual(src.read_text(), "new")

    def test_swap_detects_in_place_modification(self):
        src, dst = self.tmp / "src", self.tmp / "dst"
        dst.write_text("old")
        ident = self.run_fsop("ident", str(dst)).stdout.strip()
        with open(dst, "a") as handle:
            handle.write(" edited")
        src.write_text("new")
        self.assertEqual(self.run_fsop("swap", str(src), str(dst), ident).returncode, 4)
        self.assertEqual(dst.read_text(), "old edited")

    def test_swap_undoes_itself_and_reports_a_refusal_when_a_raced_file_is_displaced(self):
        src, dst = self.tmp / "src", self.tmp / "dst"
        dst.write_text("old")
        ident = self.run_fsop("ident", str(dst)).stdout.strip()
        src.write_text("new")
        result = self.run_seamed("race", "swap", str(src), str(dst), ident)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(dst.read_text(), "file that appeared during the swap")
        self.assertEqual(src.read_text(), "new")

    def test_swap_reports_a_distinct_status_when_the_rollback_itself_fails(self):
        src, dst = self.tmp / "src", self.tmp / "dst"
        dst.write_text("old")
        ident = self.run_fsop("ident", str(dst)).stdout.strip()
        src.write_text("new")
        result = self.run_seamed("race,fail-exchange:2", "swap", str(src), str(dst), ident)
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertIn("RECOVERY FAILED", result.stderr)
        self.assertIn(str(src), result.stderr)
        self.assertIn(str(dst), result.stderr)
        # The swap stood and nothing was deleted: the unexpected file is still at src.
        self.assertEqual(dst.read_text(), "new")
        self.assertEqual(src.read_text(), "file that appeared during the swap")

    def test_a_failed_first_exchange_is_a_plain_error_that_changes_nothing(self):
        src, dst = self.tmp / "src", self.tmp / "dst"
        dst.write_text("old")
        ident = self.run_fsop("ident", str(dst)).stdout.strip()
        src.write_text("new")
        result = self.run_seamed("fail-exchange:1", "swap", str(src), str(dst), ident)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual((dst.read_text(), src.read_text()), ("old", "new"))

    def run_seamed(self, seam, *args):
        return subprocess.run(["python3", "-I", str(self.FSOP), *args], capture_output=True, text=True,
                              env={**os.environ, "FOX_DEN_FSOP_TEST_SEAM": seam})

    def test_lock_helper_refuses_symlink_and_fifo_quickly_and_releases_on_exit(self):
        link = self.tmp / "link.lock"
        link.symlink_to(self.tmp / "target")
        self.assertEqual(subprocess.run(["python3", "-I", str(self.FSOP), "lock", str(link), "60"],
                                        capture_output=True, text=True, timeout=10, input="").stdout.strip(), "SYMLINK")
        self.assertFalse((self.tmp / "target").exists())
        fifo = self.tmp / "fifo.lock"
        os.mkfifo(fifo)
        self.assertEqual(subprocess.run(["python3", "-I", str(self.FSOP), "lock", str(fifo), "60"],
                                        capture_output=True, text=True, timeout=10, input="").stdout.strip(), "SPECIAL")
        (self.tmp / "d.lock").mkdir()
        self.assertEqual(subprocess.run(["python3", "-I", str(self.FSOP), "lock", str(self.tmp / "d.lock"), "60"],
                                        capture_output=True, text=True, timeout=10, input="").stdout.strip(), "SPECIAL")
        plain = self.tmp / "plain.lock"
        out = subprocess.run(["python3", "-I", str(self.FSOP), "lock", str(plain), "5"],
                             capture_output=True, text=True, timeout=10, input="")
        self.assertEqual(out.stdout.strip(), "LOCKED")
        self.assertEqual(subprocess.run(["flock", "-n", str(plain), "true"]).returncode, 0)


class RepositoryManifestTests(unittest.TestCase):
    def setUp(self):
        self.data = tomllib.loads(REAL_MANIFEST.read_text())

    def test_manifest_passes_the_validator(self):
        result = subprocess.run(["python3", "-I", str(ROOT / "assets" / "manifest_tool.py"),
                                 "validate", str(REAL_MANIFEST)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unpublished_state_has_no_download_location(self):
        self.assertEqual(self.data["distribution"]["state"], "unpublished")
        self.assertEqual(self.data["distribution"]["base_url"], "")
        self.assertNotIn("http", REAL_MANIFEST.read_text().replace("https://...", ""))

    def test_max_is_the_default_desktop_video_and_variants_are_optional(self):
        by_id = {a["id"]: a for a in self.data["asset"]}
        self.assertTrue(by_id["desktop-max"]["default"])
        self.assertFalse(by_id["desktop-medium"]["default"])
        self.assertFalse(by_id["desktop-minimal"]["default"])
        self.assertTrue(by_id["desktop-static"]["default"], "Hyprpaper fallback must stay available")

    def test_legacy_names_match_what_the_repository_actually_reads(self):
        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
        corpus = "".join((ROOT / n).read_text(errors="ignore") for n in tracked
                         if n and (n.startswith(("hypr/", "greetd/")) and not n.endswith(".png")))
        for asset in self.data["asset"]:
            if asset["default"]:  # optional variants are not read by any config
                self.assertIn(asset["legacy_filename"], corpus, asset["id"])

    def test_no_media_binaries_are_tracked(self):
        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
        offenders = [n for n in tracked if n and Path(n).suffix.lower() in MEDIA_SUFFIXES]
        self.assertEqual(offenders, [])


HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
# Hosted CI sets this so a missing FFmpeg is a failure, never a silent skip.
REQUIRE_ENCODER_TESTS = os.environ.get("FOX_DEN_REQUIRE_ENCODER_TESTS") == "1"


@unittest.skipUnless(HAVE_FFMPEG or REQUIRE_ENCODER_TESTS, "ffmpeg not installed")
class EncodeDesktopTests(unittest.TestCase):
    def setUp(self):
        if REQUIRE_ENCODER_TESTS and not HAVE_FFMPEG:
            self.fail("FOX_DEN_REQUIRE_ENCODER_TESTS=1 but ffmpeg/ffprobe are not installed")
        self.tmp = Path(tempfile.mkdtemp(prefix="foxden-encode-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.source = self.tmp / "src.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc=size=640x360:rate=24:duration=1", "-f", "lavfi", "-i",
                        "sine=duration=1", "-c:v", "libx264", "-c:a", "aac", "-shortest",
                        str(self.source)], check=True)

    def encode(self, *args, hook=None, extra_env=None):
        """Run the encoder. `hook` is bash run by a stand-in ffmpeg while it is
        encoding, so the destination can be mutated at a deterministic moment."""
        env = {**os.environ, **(extra_env or {})}
        if hook:
            shim = self.tmp / "bin"
            shim.mkdir(exist_ok=True)
            script = shim / "ffmpeg"
            script.write_text(f'#!/usr/bin/env bash\n{hook}\nexec "{shutil.which("ffmpeg")}" "$@"\n')
            script.chmod(0o755)
            env["PATH"] = f"{shim}:{env['PATH']}"
        return subprocess.run([str(ENCODE), "--input", str(self.source), *args], capture_output=True, text=True, env=env)

    def debris(self):
        return [p.name for p in self.tmp.iterdir() if p.name.startswith(".encode")]

    def test_output_created_during_encoding_is_preserved(self):
        out = self.tmp / "out.mp4"
        result = self.encode("--output", str(out), "--size", "320x180", hook=f'printf "made by another process" > "{out}"')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("Wrote", result.stdout)
        self.assertIn("appeared while encoding", result.stderr)
        self.assertEqual(out.read_bytes(), b"made by another process")
        self.assertEqual(self.debris(), [])

    def test_symlink_created_during_encoding_is_never_written_through(self):
        out, victim = self.tmp / "out.mp4", self.tmp / "victim.mp4"
        victim.write_bytes(b"original media")
        for force in ((), ("--force",)):
            with self.subTest(force=force):
                out.unlink(missing_ok=True)
                result = self.encode("--output", str(out), "--size", "320x180", *force, hook=f'ln -s "{victim}" "{out}"')
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertNotIn("Wrote", result.stdout)
                self.assertTrue(out.is_symlink())
                self.assertEqual(victim.read_bytes(), b"original media")
                self.assertEqual(self.debris(), [])

    def test_forced_output_replaced_by_a_protected_asset_alias_is_refused(self):
        assets = self.tmp / "assets"
        assets.mkdir()
        original = assets / "foxden-desktop-medium.mp4"
        original.write_bytes(b"original media")
        out = assets / "derived.mp4"
        out.write_bytes(b"old derived output")
        result = self.encode("--output", str(out), "--size", "320x180", "--force",
                             hook=f'rm -f "{out}"; ln "{original}" "{out}"')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("Wrote", result.stdout)
        self.assertEqual(original.read_bytes(), b"original media")
        self.assertEqual(out.read_bytes(), b"original media")
        self.assertEqual([p.name for p in assets.iterdir() if p.name.startswith(".encode")], [])

    def test_forced_output_replaced_by_a_directory_or_the_input_is_refused(self):
        out = self.tmp / "out.mp4"
        out.write_bytes(b"old derived output")
        result = self.encode("--output", str(out), "--size", "320x180", "--force",
                             hook=f'rm -f "{out}"; mkdir "{out}"')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertTrue(out.is_dir())
        self.assertEqual(list(out.iterdir()), [])
        out.rmdir()
        original = self.source.read_bytes()
        out.write_bytes(b"old derived output")
        result = self.encode("--output", str(out), "--size", "320x180", "--force",
                             hook=f'rm -f "{out}"; ln "{self.source}" "{out}"')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.debris(), [])

    def test_forced_replacement_still_works_when_the_new_file_is_a_valid_derived_output(self):
        out = self.tmp / "out.mp4"
        out.write_bytes(b"old derived output")
        result = self.encode("--output", str(out), "--size", "320x180", "--force",
                             hook=f'printf "rewritten during encode" > "{out}"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Wrote", result.stdout)
        self.assertNotEqual(out.read_bytes(), b"rewritten during encode")
        self.assertEqual(self.debris(), [])

    def test_successful_rollback_is_reported_as_a_refusal_and_leaves_no_debris(self):
        out = self.tmp / "out.mp4"
        out.write_bytes(b"old derived output")
        result = self.encode("--output", str(out), "--size", "320x180", "--force",
                             extra_env={"FOX_DEN_FSOP_TEST_SEAM": "race"})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("changed while it was being replaced", result.stderr)
        self.assertNotIn("RECOVERY", result.stderr)
        self.assertNotIn("Wrote", result.stdout)
        self.assertEqual(out.read_bytes(), b"file that appeared during the swap")
        self.assertEqual(self.debris(), [])

    def test_failed_rollback_keeps_the_displaced_file_and_says_where_it_is(self):
        out = self.tmp / "out.mp4"
        out.write_bytes(b"old derived output")
        result = self.encode("--output", str(out), "--size", "320x180", "--force",
                             extra_env={"FOX_DEN_FSOP_TEST_SEAM": "race,fail-exchange:2"})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("RECOVERY FAILED", result.stderr)
        self.assertNotIn("Wrote", result.stdout)
        kept = [self.tmp / name for name in self.debris()]
        self.assertEqual(len(kept), 1, "the temporary file holding the displaced file is kept")
        self.assertEqual(kept[0].read_bytes(), b"file that appeared during the swap")
        self.assertIn(str(kept[0]), result.stderr)
        self.assertNotEqual(out.read_bytes(), b"file that appeared during the swap")
        self.assertGreater(out.stat().st_size, 1000, "the output holds the new encode")

    def test_ffprobe_and_encoder_ran_for_real(self):
        # Guards T-04: a green run must mean FFmpeg actually encoded something.
        out = self.tmp / "real.mp4"
        self.assertEqual(self.encode("--output", str(out), "--size", "320x180").returncode, 0)
        probe = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                         "stream=codec_name,width,height", "-of", "csv=p=0", str(out)], text=True).strip()
        self.assertEqual(probe, "h264,320,180")

    def test_encode_is_silent_sized_and_leaves_the_original_untouched(self):
        original = self.source.read_bytes()
        out = self.tmp / "out.mp4"
        result = self.encode("--output", str(out), "--size", "320x180")
        self.assertEqual(result.returncode, 0, result.stderr)
        probe = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height",
                                         "-of", "csv=p=0", str(out)], text=True).split()
        self.assertEqual(probe, ["video,320,180"])
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith(".encode")], [])

    def test_refuses_same_path_and_existing_output(self):
        self.assertEqual(self.encode("--output", str(self.source)).returncode, 2)
        out = self.tmp / "out.mp4"
        out.write_bytes(b"keep")
        self.assertEqual(self.encode("--output", str(out), "--size", "320x180").returncode, 2)
        self.assertEqual(out.read_bytes(), b"keep")
        self.assertEqual(self.encode("--output", str(out), "--size", "320x180", "--force").returncode, 0)


    def test_symlink_output_is_refused_even_with_force(self):
        victim = self.tmp / "victim.mp4"
        victim.write_bytes(b"original media")
        link = self.tmp / "link.mp4"
        link.symlink_to(victim)
        result = self.encode("--output", str(link), "--size", "320x180", "--force")
        self.assertEqual(result.returncode, 2)
        self.assertIn("symlink", result.stderr)
        self.assertEqual(victim.read_bytes(), b"original media")
        self.assertTrue(link.is_symlink())

    def test_manifest_asset_and_legacy_names_are_protected_even_with_force(self):
        out_dir = self.tmp / "assets"
        out_dir.mkdir()
        for name in ("foxden-desktop-medium.mp4", "foxden_medium_animation_wallpaper", "foxden_static_wallpaper"):
            with self.subTest(name=name):
                target = out_dir / name
                target.write_bytes(b"original media")
                result = self.encode("--output", str(target), "--size", "320x180", "--force")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(target.read_bytes(), b"original media")
        fresh = self.tmp / "elsewhere" / "foxden_max_animation_wallpaper"
        self.assertEqual(self.encode("--output", str(fresh), "--size", "320x180").returncode, 2)
        self.assertFalse(fresh.exists())

    def test_hardlink_alias_of_an_asset_is_protected(self):
        out_dir = self.tmp / "assets"
        out_dir.mkdir()
        original = out_dir / "foxden-desktop-medium.mp4"
        original.write_bytes(b"original media")
        alias = out_dir / "my-copy.mp4"
        os.link(original, alias)
        result = self.encode("--output", str(alias), "--size", "320x180", "--force")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(original.read_bytes(), b"original media")

    def test_directory_output_is_refused_and_nothing_is_moved_inside(self):
        out_dir = self.tmp / "dir.mp4"
        out_dir.mkdir()
        for target in (str(out_dir), str(out_dir) + "/"):
            result = self.encode("--output", target, "--size", "320x180", "--force")
            self.assertEqual(result.returncode, 2, target)
        self.assertEqual(list(out_dir.iterdir()), [])
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith(".encode")], [])

    def test_valid_derived_output_can_be_replaced_with_force(self):
        out = self.tmp / "derived-1080p.mp4"
        out.write_bytes(b"old derived output")
        self.assertEqual(self.encode("--output", str(out), "--size", "320x180", "--force").returncode, 0)
        self.assertNotEqual(out.read_bytes(), b"old derived output")
        self.assertFalse(out.is_symlink())

    def test_system_output_directory_and_odd_sizes_are_refused(self):
        self.assertEqual(self.encode("--output", "/run/foxden-test/out.mp4", "--size", "320x180").returncode, 2)
        self.assertFalse(Path("/run/foxden-test").exists())
        result = self.encode("--output", str(self.tmp / "odd.mp4"), "--size", "321x181")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.tmp / "odd.mp4").exists())

    def test_bad_input_fails_without_output_or_temporary_files(self):
        bad = self.tmp / "bad.mp4"
        bad.write_bytes(b"not a video")
        result = subprocess.run([str(ENCODE), "--input", str(bad), "--output", str(self.tmp / "o.mp4"),
                                 "--size", "320x180"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.tmp / "o.mp4").exists())
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith(".encode")], [])


if __name__ == "__main__":
    unittest.main()
