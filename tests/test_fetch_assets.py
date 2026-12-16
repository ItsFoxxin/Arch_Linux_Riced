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
        base = f'base_url = "file://{self.release}"' if state == "published" else 'base_url = ""'
        self.manifest = self.tmp / "manifest.toml"
        self.manifest.write_text(
            f'schema_version = 1\nasset_set_version = "t"\n[distribution]\nstate = "{state}"\n{base}\n'
            + "".join(blocks)
        )
        # A curl stand-in that records use, so tests can prove it was (not) called.
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.curl_log = self.tmp / "curl.log"

    def fake_curl(self, body):
        script = self.bin / "curl"
        script.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{self.curl_log}"\n{body}\n')
        script.chmod(0o755)

    def run(self, *args, env=None):
        environment = {**os.environ, "HOME": str(self.tmp / "home"), "PATH": f"{self.bin}:{os.environ['PATH']}"}
        environment.pop("FOX_DEN_ASSET_DIR", None)
        environment.update(env or {})
        return subprocess.run(
            [str(FETCH), "--manifest", str(self.manifest), "--dest", str(self.dest), *args],
            capture_output=True, text=True, env=environment,
        )

    def leftovers(self):
        if not self.dest.exists():
            return []
        return [p.name for p in self.dest.iterdir() if p.name.startswith(".fetch-assets") or p.name.endswith(".part")]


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
        (f.bin / "curl").unlink()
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
        self.assertEqual([p.name for p in f.dest.iterdir()], [])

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
                                env={**os.environ, "FOX_DEN_ASSET_DIR": str(other)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((other / "max.mp4").is_file())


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


if __name__ == "__main__":
    unittest.main()
