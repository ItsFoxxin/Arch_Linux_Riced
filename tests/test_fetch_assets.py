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

    def default_curl(self):
        """Stand-in for curl: serves self.release for https://fixture.invalid/release/<name>.

        It records its arguments and whether the installer lock (fd 9) leaked into it.
        Nothing else is reachable, so no test touches the network or file:// transport.
        """
        self.fake_curl(
            f'[[ -e /proc/$$/fd/9 ]] && echo LOCK-FD-LEAKED >> "{self.curl_log}"\n'
            'args=("$@"); url="${args[-1]}"; out=""\n'
            'for ((i = 0; i < ${#args[@]}; i++)); do [[ "${args[i]}" == --output ]] && out="${args[i+1]}"; done\n'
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
        f.fake_curl('while (($#)); do [[ "$1" == --output ]] && { out="$2"; break; }; shift; done\n'
                    'printf partial > "$out"; exit 18')
        result = f.run("--only", "desktop-max", "--base-url", "https://example.invalid/none")
        self.assertEqual(result.returncode, 1)
        self.assertIn("interrupted", result.stderr)
        self.assertFalse((f.dest / "max.mp4").exists())
        self.assertEqual(f.leftovers(), [])
        self.assertTrue(f.curl_log.exists())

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
        f = Fixture(self)
        f.dest.mkdir()
        self.fake_tool(f, "date", 'echo 20260101T000000Z')
        # A shell that always reports the same pid makes the whole name collide.
        target = f.dest / "max.mp4"
        for n in range(3):
            target.write_bytes(f"original {n}".encode())
            result = f.run("--only", "desktop-max", "--force")
            self.assertEqual(result.returncode, 0, result.stderr)
        contents = sorted(p.read_bytes() for p in f.dest.glob("max.mp4.replaced-*"))
        self.assertEqual(contents, [b"original 0", b"original 1", b"original 2"])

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
        self.fake_tool(f, "cp", f'for a in "$@"; do [[ "$a" == --no-clobber ]] && exit 1; done; exec "$(type -P -a cp | sed -n 2p)" "$@"')
        result = f.run("--force")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not preserve", result.stderr)
        self.assertEqual((f.dest / "max.mp4").read_bytes(), b"precious")
        self.assertTrue((f.dest / "static.png").is_file(), "remaining assets must still install")
        self.assertEqual(f.leftovers(), [])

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

    def test_lock_replaced_during_acquisition_is_detected(self):
        f = Fixture(self)
        f.dest.mkdir()
        lock = f.dest / ".fetch-assets.lock"
        lock.write_text("")
        # A flock shim that swaps the lock file for a new inode right after the
        # first acquisition, as a concurrent cleaner would.
        real = shutil.which("flock")
        marker = f.tmp / "swapped"
        calls = f.tmp / "flock.calls"
        self.fake_tool(f, "flock", f'echo call >> "{calls}"\nif [[ ! -e "{marker}" ]]; then touch "{marker}"; "{real}" "$@"; rc=$?; rm -f "{lock}"; : > "{lock}"; exit $rc; fi\nexec "{real}" "$@"')
        result = f.run("--only", "desktop-max")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists(), "the swap must have happened")
        self.assertEqual(calls.read_text().count("call"), 2, "the replaced lock must be re-acquired")
        self.assertTrue((f.dest / "max.mp4").is_file())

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


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg not installed")
class EncodeDesktopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foxden-encode-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.source = self.tmp / "src.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc=size=640x360:rate=24:duration=1", "-f", "lavfi", "-i",
                        "sine=duration=1", "-c:v", "libx264", "-c:a", "aac", "-shortest",
                        str(self.source)], check=True)

    def encode(self, *args):
        return subprocess.run([str(ENCODE), "--input", str(self.source), *args], capture_output=True, text=True)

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
