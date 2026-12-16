"""Validate assets/manifest.toml and emit it for fetch-assets.sh.

Reads the manifest only. No network, no writes. Any invalid or unsafe value
exits with status 2 so the shell fetcher never acts on a doubtful manifest.
"""
import os
import re
import sys
import tomllib

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
KINDS = {"video", "image"}


def fail(message):
    print(f"manifest error: {message}", file=sys.stderr)
    raise SystemExit(2)


def safe_name(value, label):
    if not isinstance(value, str) or not SAFE_NAME.fullmatch(value) or ".." in value:
        fail(f"unsafe {label}: {value!r}")
    return value


def load(path):
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        fail(f"cannot read {path}: {error}")
    if data.get("schema_version") != 1:
        fail("unsupported schema_version")
    dist = data.get("distribution")
    if not isinstance(dist, dict) or dist.get("state") not in {"unpublished", "published"}:
        fail("distribution.state must be 'unpublished' or 'published'")
    base_url = dist.get("base_url", "")
    # file:// release locations exist only for isolated test fixtures.
    schemes = ("https://", "file://") if os.environ.get("FOX_DEN_ALLOW_FILE_URLS") == "1" else ("https://",)
    if dist["state"] == "published":
        if not isinstance(base_url, str) or not base_url.startswith(schemes):
            fail("a published manifest needs an https:// base_url")
    elif base_url:
        fail("an unpublished manifest must not record a base_url")
    if re.search(r"[\s\t]", str(base_url)):
        fail("base_url must not contain whitespace")
    assets = data.get("asset")
    if not isinstance(assets, list) or not assets:
        fail("no [[asset]] entries")
    seen_ids, seen_names, seen_releases = set(), set(), set()
    for asset in assets:
        ident = asset.get("id")
        if not isinstance(ident, str) or not SAFE_ID.fullmatch(ident):
            fail(f"unsafe id: {ident!r}")
        if ident in seen_ids:
            fail(f"duplicate id: {ident}")
        seen_ids.add(ident)
        names = [safe_name(asset.get("filename"), f"{ident} filename"),
                 safe_name(asset.get("release_asset"), f"{ident} release_asset")]
        if asset["release_asset"] in seen_releases:
            fail(f"duplicate release_asset: {asset['release_asset']}")
        seen_releases.add(asset["release_asset"])
        legacy = asset.get("legacy_filename", "")
        if legacy:
            names.append(safe_name(legacy, f"{ident} legacy_filename"))
        for name in {asset["filename"], legacy} - {""}:
            if name in seen_names:
                fail(f"duplicate filename: {name}")
            seen_names.add(name)
        if asset.get("kind") not in KINDS:
            fail(f"{ident}: kind must be one of {sorted(KINDS)}")
        if not isinstance(asset.get("sha256"), str) or not SHA256.fullmatch(asset["sha256"]):
            fail(f"{ident}: sha256 must be 64 lowercase hex characters")
        size = asset.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            fail(f"{ident}: size must be a positive integer")
        if not isinstance(asset.get("default"), bool):
            fail(f"{ident}: default must be a boolean")
        for key in ("role", "variant"):
            if not isinstance(asset.get(key), str) or not SAFE_ID.fullmatch(asset[key]):
                fail(f"{ident}: unsafe {key}")
    return data


def main(argv):
    if len(argv) != 3 or argv[1] not in {"validate", "tsv", "names"}:
        print("usage: manifest_tool.py validate|tsv|names MANIFEST", file=sys.stderr)
        return 2
    data = load(argv[2])
    if argv[1] == "names":  # every filename the tooling must never overwrite
        protected = set()
        for a in data["asset"]:
            protected.update({a["filename"], a["release_asset"], a.get("legacy_filename", "")} - {""})
        print("\n".join(sorted(protected)))
    if argv[1] == "tsv":
        dist = data["distribution"]
        print("\t".join(["D", dist["state"], dist.get("base_url", "")]))
        for a in data["asset"]:
            print("\t".join(["A", a["id"], a["filename"], a.get("legacy_filename", "") or "-",
                             str(a["size"]), a["sha256"], a["release_asset"],
                             "1" if a["default"] else "0"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
