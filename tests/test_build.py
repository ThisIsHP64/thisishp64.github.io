"""unit and end to end tests for build.py; run with python3 -m unittest discover tests."""

from __future__ import annotations

import bz2
import gzip
import hashlib
import lzma
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import build  # noqa: E402

CONFIG = build.RepoConfig(
    base_url="https://example.github.io/",
    origin="o",
    label="l",
    description="d",
    maintainer="m",
    suite="stable",
    codename="ios",
    version="1.0",
    architectures="iphoneos-arm",
    components="main",
)


def make_deb(
    dest: Path,
    package: str,
    version: str,
    compression: str = "gzip",
    extra: str = "",
    files: dict[str, bytes] | None = None,
) -> Path:
    """build a minimal deb with dpkg-deb so tests exercise the real container format."""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "pkg"
        (src / "DEBIAN").mkdir(parents=True)
        (src / "DEBIAN" / "control").write_text(
            f"Package: {package}\nVersion: {version}\nArchitecture: iphoneos-arm\n"
            f"Description: test package\nMaintainer: Someone <a@b.c>\n{extra}"
        )
        (src / "file.txt").write_text("x")
        for rel, content in (files or {}).items():
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            (src / rel).write_bytes(content)
        out = dest / f"{package}_{version}.deb"
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", f"-Z{compression}", "-b", str(src), str(out)],
            check=True,
            capture_output=True,
        )
        return out


class ControlTests(unittest.TestCase):
    def test_parse_keeps_continuation_lines(self) -> None:
        fields = build.parse_control("Package: a\nDescription: short\n long one\n .\n more\n")
        self.assertEqual(fields["Package"], "a")
        self.assertEqual(fields["Description"], "short\n long one\n .\n more")
        self.assertEqual(build.control_description(fields), ["short", "long one", "more"])

    def test_parse_rejects_garbage(self) -> None:
        with self.assertRaises(build.BuildError):
            build.parse_control("not a field line\n")
        with self.assertRaises(build.BuildError):
            build.parse_control(" leading continuation\n")

    def test_round_trip(self) -> None:
        text = "Package: a\nVersion: 1\n"
        self.assertEqual(build.format_control(build.parse_control(text)), text)


class VersionTests(unittest.TestCase):
    def test_ordering_matches_dpkg(self) -> None:
        pairs = [
            ("1.0", "1.0.1"),
            ("1.0~beta", "1.0"),
            ("1.9", "1.10"),
            ("1.0-1", "1.0-2"),
            ("2.0", "1:0.1"),
            ("1.0a", "1.0b"),
            ("1.0", "1.0+1"),
        ]
        for low, high in pairs:
            with self.subTest(low=low, high=high):
                self.assertLess(build.compare_versions(low, high), 0)
                self.assertGreater(build.compare_versions(high, low), 0)
                dpkg = subprocess.run(["dpkg", "--compare-versions", low, "lt", high])
                self.assertEqual(dpkg.returncode, 0, "test pair disagrees with dpkg itself")
        self.assertEqual(build.compare_versions("1.0", "1.00"), 0)


class UrlTests(unittest.TestCase):
    def test_allows_normal_schemes(self) -> None:
        for url in ("https://x.y/a?b=1&c=2", "http://x", "mailto:a@b.c", "cydia://package/x", "changelog.html"):
            self.assertIsNotNone(build.safe_url(url), url)
        self.assertEqual(build.safe_url("https://x/?a=1&b=2"), "https://x/?a=1&amp;b=2")

    def test_blocks_script_and_tricks(self) -> None:
        for url in ("javascript:alert(1)", "JavaScript:alert(1)", "java\tscript:alert(1)", "data:text/html,x", "vbscript:x", " javascript:x", ""):
            self.assertIsNone(build.safe_url(url), url)


class EntryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "debs").mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def test_generated_fields_override_control(self) -> None:
        deb = make_deb(self.tmp / "debs", "com.t.a", "1.0", extra="Filename: evil.deb\nDepiction: https://evil/\n")
        entry = build.build_entry(deb, self.tmp, CONFIG)
        data = deb.read_bytes()
        self.assertEqual(entry.fields["Filename"], f"debs/{deb.name}")
        self.assertEqual(entry.fields["Size"], str(len(data)))
        self.assertEqual(entry.fields["SHA256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(entry.fields["MD5sum"], hashlib.md5(data).hexdigest())
        self.assertEqual(entry.fields["Depiction"], "https://example.github.io/depictions/com.t.a/")
        self.assertEqual(entry.warnings, [])

    def test_xz_payload_warns(self) -> None:
        deb = make_deb(self.tmp / "debs", "com.t.a", "1.0", compression="xz")
        entry = build.build_entry(deb, self.tmp, CONFIG)
        self.assertEqual(len(entry.warnings), 1)
        self.assertIn("data.tar.xz", entry.warnings[0])

    def test_duplicate_versions_rejected(self) -> None:
        first = build.build_entry(make_deb(self.tmp / "debs", "com.t.a", "1.0"), self.tmp, CONFIG)
        copy = self.tmp / "debs" / "copy.deb"
        shutil.copyfile(first.deb_path, copy)
        second = build.build_entry(copy, self.tmp, CONFIG)
        with self.assertRaises(build.BuildError):
            build.sort_entries([first, second])

    def test_bad_package_id_rejected(self) -> None:
        deb = make_deb(self.tmp / "debs", "com.t.a", "1.0")
        with self.assertRaises(build.BuildError):
            build.build_entry(deb, self.tmp, CONFIG, control_text="Package: ../evil\nVersion: 1\nArchitecture: iphoneos-arm\n")


PNG = build.PNG_MAGIC + b"rest of a png"


class IconTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "debs").mkdir()
        self.info_dir = self.tmp / "packages" / "com.t.a"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def entry(self, extra: str = "", files: dict[str, bytes] | None = None) -> build.PackageEntry:
        deb = make_deb(self.tmp / "debs", "com.t.a", "1.0", extra=extra, files=files)
        return build.build_entry(deb, self.tmp, CONFIG)

    def test_extracts_icon_named_by_control(self) -> None:
        entry = self.entry("Icon: file:///Library/A.bundle/icon.png\n", {"Library/A.bundle/icon.png": PNG})
        self.assertEqual(build.find_icon(entry, self.info_dir), (PNG, None))

    def test_override_wins(self) -> None:
        entry = self.entry("Icon: file:///Library/A.bundle/icon.png\n", {"Library/A.bundle/icon.png": PNG})
        self.info_dir.mkdir(parents=True)
        (self.info_dir / "icon.png").write_bytes(PNG + b"override")
        self.assertEqual(build.find_icon(entry, self.info_dir), (PNG + b"override", None))

    def test_missing_or_bad_icon_warns(self) -> None:
        missing = self.entry("Icon: file:///Library/nope.png\n")
        icon, warning = build.find_icon(missing, self.info_dir)
        self.assertIsNone(icon)
        self.assertIn("not found", warning or "")
        self.info_dir.mkdir(parents=True)
        (self.info_dir / "icon.png").write_bytes(b"<svg></svg>")
        icon, warning = build.find_icon(missing, self.info_dir)
        self.assertIsNone(icon)
        self.assertIn("not a PNG", warning or "")

    def test_no_icon_field_is_silent(self) -> None:
        self.assertEqual(build.find_icon(self.entry(), self.info_dir), (None, None))


class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.template = build.load_template(ROOT, "depiction.html")
        self.changelog = build.load_template(ROOT, "changelog.html")
        fields = {"Package": "com.t.a", "Version": "1.0", "Name": "<b>Evil</b>", "Maintainer": "Me <me@x.y>"}
        self.entry = build.PackageEntry(fields=fields, deb_path=Path("x.deb"))

    def test_escapes_user_text(self) -> None:
        info = {"description": ["<script>alert(1)</script>"], "credits": [{"name": "<i>x</i>", "role": "a & b"}]}
        page, _ = build.render_depiction(self.entry, info, [], self.template, self.changelog, "https://example.github.io/")
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertIn("&lt;b&gt;Evil&lt;/b&gt;", page)
        self.assertIn("a &amp; b", page)
        self.assertNotIn("me@x.y", page)

    def test_rejects_script_link(self) -> None:
        info = {"links": [{"title": "x", "url": "javascript:alert(1)"}]}
        with self.assertRaises(build.BuildError):
            build.render_depiction(self.entry, info, [], self.template, self.changelog, "https://example.github.io/")

    def test_compatibility_and_changelog(self) -> None:
        info = {"min_ios": 5, "max_ios": 9, "changelog": [{"version": "1.0", "changes": ["newest-change"]}, {"version": "0.9", "changes": ["older-change"]}]}
        page, changelog = build.render_depiction(self.entry, info, ["a.png"], self.template, self.changelog, "https://example.github.io/")
        self.assertIn("major >= 5 && major <= 9", page)
        self.assertIn("Requires iOS 5 to 9.", page)
        self.assertIn('src="screenshots/a.png"', page)
        self.assertIn("newest-change", page)
        self.assertNotIn("older-change", page)
        assert changelog is not None
        self.assertIn("older-change", changelog)

    def test_no_compat_without_bounds(self) -> None:
        page, changelog = build.render_depiction(self.entry, {}, [], self.template, self.changelog, "https://example.github.io/")
        self.assertNotIn("incompatible\"", page)
        self.assertIsNone(changelog)

    def test_info_validation(self) -> None:
        with self.assertRaises(build.BuildError):
            build.validate_info({"min_ios": 9, "max_ios": 5}, Path("x"))
        with self.assertRaises(build.BuildError):
            build.validate_info({"min_ios": 5}, Path("x"))
        with self.assertRaises(build.BuildError):
            build.validate_info({"description": "not a list"}, Path("x"))


class EndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(ROOT / "templates", self.tmp / "templates")
        shutil.copyfile(ROOT / "repo.toml", self.tmp / "repo.toml")
        (self.tmp / "debs").mkdir()
        os.environ["SOURCE_DATE_EPOCH"] = "0"

    def tearDown(self) -> None:
        os.environ.pop("SOURCE_DATE_EPOCH", None)
        shutil.rmtree(self.tmp)

    def test_full_build(self) -> None:
        make_deb(self.tmp / "debs", "com.t.a", "1.0")
        # the list icon must come from the newest version, so only 1.10 carries one
        make_deb(
            self.tmp / "debs", "com.t.a", "1.10", extra="Icon: file:///icon.png\n", files={"icon.png": PNG}
        )
        make_deb(self.tmp / "debs", "com.t.a", "1.9")
        (self.tmp / "depictions" / "com.t.gone").mkdir(parents=True)
        warnings = build.build(self.tmp)
        self.assertTrue(all("zstd" in w for w in warnings), warnings)

        packages = (self.tmp / "Packages").read_bytes()
        stanzas = packages.decode().strip().split("\n\n")
        self.assertEqual([build.parse_control(s)["Version"] for s in stanzas], ["1.0", "1.9", "1.10"])
        site = build.load_config(self.tmp / "repo.toml").base_url
        for stanza in stanzas:
            self.assertEqual(build.parse_control(stanza)["Icon"], f"{site}depictions/com.t.a/icon.png")
        self.assertEqual(gzip.decompress((self.tmp / "Packages.gz").read_bytes()), packages)
        self.assertEqual(bz2.decompress((self.tmp / "Packages.bz2").read_bytes()), packages)
        self.assertEqual(lzma.decompress((self.tmp / "Packages.xz").read_bytes()), packages)

        # every file listed in Release must match its size and sha256 on disk
        release = (self.tmp / "Release").read_text()
        self.assertIn("Date: Thu, 01 Jan 1970 00:00:00 UTC", release)
        sha_block = release.split("SHA256:\n", 1)[1].splitlines()
        self.assertTrue(sha_block)
        for line in sha_block:
            digest, size, name = line.split()
            content = (self.tmp / name).read_bytes()
            self.assertEqual(int(size), len(content), name)
            self.assertEqual(digest, hashlib.sha256(content).hexdigest(), name)

        self.assertFalse((self.tmp / "depictions" / "com.t.gone").exists())
        self.assertTrue((self.tmp / "depictions" / "com.t.a" / "index.html").exists())
        index = (self.tmp / "index.html").read_text()
        self.assertIn('href="depictions/com.t.a/"', index)
        self.assertIn("1.10", index)
        site = build.load_config(self.tmp / "repo.toml").base_url
        self.assertIn(f'href="{site}favicon.ico"', index)
        self.assertIn('src="depictions/com.t.a/icon.png"', index)
        self.assertEqual((self.tmp / "depictions" / "com.t.a" / "icon.png").read_bytes(), PNG)
        page = (self.tmp / "depictions" / "com.t.a" / "index.html").read_text()
        self.assertIn(f'rel="apple-touch-icon" href="{site}apple-touch-icon.png"', page)

    def test_bad_config_fails_cleanly(self) -> None:
        (self.tmp / "repo.toml").write_text('base_url = "ftp://nope"\n')
        self.assertEqual(build.main(["--root", str(self.tmp)]), 1)


if __name__ == "__main__":
    unittest.main()
