#!/usr/bin/env python3
"""regenerate the cydia repo indexes and depiction pages from debs/ and packages/."""

from __future__ import annotations

import argparse
import bz2
import gzip
import hashlib
import html
import io
import lzma
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cmp_to_key
from pathlib import Path
from string import Template
from typing import Any
from urllib.parse import urlsplit

# both reference repos hotlink cydia's own stylesheet, which is what gives the ios 6 grouped look.
# protocol relative so it follows the page scheme and never trips mixed content blocking.
STYLESHEET = "//cydia.saurik.com/cytyle/style-3163da6b7950852a03d31ea77735f4e1d2ba6699.css"
CRYSTAL = "//cache.saurik.com/crystal/256x256"

PACKAGE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]+$")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._+~-]+$")
SCREENSHOT_EXTS = {".png", ".jpg", ".jpeg", ".gif"}
ALLOWED_URL_SCHEMES = {"", "http", "https", "mailto", "cydia"}
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# keeps a mistaken Icon path from publishing something huge as the list icon
ICON_MAX_BYTES = 1 << 20

# fields this script owns; any copy inside a deb's control file is replaced so a deb cannot
# point clients at the wrong file or hash.
GENERATED_FIELDS = ("Filename", "Size", "MD5sum", "SHA1", "SHA256", "Depiction")

REQUIRED_CONFIG_KEYS = (
    "base_url",
    "origin",
    "label",
    "description",
    "maintainer",
    "suite",
    "codename",
    "version",
    "architectures",
    "components",
)


class BuildError(Exception):
    """a problem that should stop the build with a readable message."""


@dataclass(frozen=True)
class RepoConfig:
    base_url: str
    origin: str
    label: str
    description: str
    maintainer: str
    suite: str
    codename: str
    version: str
    architectures: str
    components: str


@dataclass
class PackageEntry:
    fields: dict[str, str]
    deb_path: Path
    warnings: list[str] = field(default_factory=list)

    @property
    def package(self) -> str:
        return self.fields["Package"]

    @property
    def version(self) -> str:
        return self.fields["Version"]

    @property
    def name(self) -> str:
        return self.fields.get("Name", self.package)


def load_config(path: Path) -> RepoConfig:
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise BuildError(f"missing config file {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise BuildError(f"{path}: {exc}") from exc

    missing = [key for key in REQUIRED_CONFIG_KEYS if not isinstance(raw.get(key), str) or not raw[key].strip()]
    if missing:
        raise BuildError(f"{path}: missing or empty string keys: {', '.join(missing)}")

    for key in REQUIRED_CONFIG_KEYS:
        if "\n" in raw[key]:
            raise BuildError(f"{path}: {key} must be a single line")

    base_url = raw["base_url"]
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise BuildError(f"{path}: base_url must be an absolute http or https url")
    if not base_url.endswith("/"):
        base_url += "/"

    values = {key: raw[key] for key in REQUIRED_CONFIG_KEYS}
    values["base_url"] = base_url
    return RepoConfig(**values)


def parse_control(text: str) -> dict[str, str]:
    """parse one deb822 stanza, keeping field order and multi line values intact."""
    fields: dict[str, str] = {}
    current: str | None = None
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            if fields:
                break
            continue
        if line[0] in " \t":
            if current is None:
                raise BuildError(f"control line {lineno} continues a field that does not exist")
            fields[current] += "\n" + line
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or not key or any(c.isspace() for c in key):
            raise BuildError(f"control line {lineno} is not a 'Field: value' line: {line!r}")
        current = key
        fields[key] = value.strip()
    return fields


def format_control(fields: dict[str, str]) -> str:
    return "".join(f"{key}: {value}\n" for key, value in fields.items())


def ar_members(data: bytes) -> list[str]:
    """list member names of an ar archive, the container format of every .deb."""
    if not data.startswith(b"!<arch>\n"):
        raise BuildError("not an ar archive")
    names: list[str] = []
    offset = 8
    while offset + 60 <= len(data):
        header = data[offset : offset + 60]
        name = header[0:16].decode("ascii", "replace").strip().rstrip("/")
        try:
            size = int(header[48:58].decode("ascii").strip())
        except ValueError as exc:
            raise BuildError("corrupt ar member header") from exc
        names.append(name)
        # members are padded to an even offset
        offset += 60 + size + (size % 2)
    return names


def data_compression_warning(members: list[str]) -> str | None:
    """old dpkg on ios 5 and 6 only understands gzip, bzip2 and lzma payloads."""
    for member in members:
        if member.startswith("data.tar") and member not in ("data.tar.gz", "data.tar.bz2", "data.tar.lzma", "data.tar"):
            return f"uses {member}, which old dpkg on legacy iOS cannot unpack; rebuild with dpkg-deb -Zgzip"
    return None


def read_deb_control(path: Path) -> str:
    try:
        result = subprocess.run(["dpkg-deb", "-f", str(path)], capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise BuildError("dpkg-deb is required but was not found on PATH") from exc
    if result.returncode != 0:
        raise BuildError(f"{path.name}: dpkg-deb failed: {result.stderr.strip()}")
    return result.stdout


def _order(char: str) -> int:
    if char == "":
        return 0
    if char.isdigit():
        return 0
    if char.isalpha():
        return ord(char)
    if char == "~":
        return -1
    return ord(char) + 256


def _compare_fragment(a: str, b: str) -> int:
    """port of dpkg's verrevcmp so sorting matches what cydia considers newest."""
    i = j = 0

    def at(s: str, k: int) -> str:
        return s[k] if k < len(s) else ""

    while i < len(a) or j < len(b):
        while (at(a, i) and not at(a, i).isdigit()) or (at(b, j) and not at(b, j).isdigit()):
            ac, bc = _order(at(a, i)), _order(at(b, j))
            if ac != bc:
                return ac - bc
            i += 1
            j += 1
        while at(a, i) == "0":
            i += 1
        while at(b, j) == "0":
            j += 1
        first_diff = 0
        while at(a, i).isdigit() and at(b, j).isdigit():
            if not first_diff:
                first_diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if at(a, i).isdigit():
            return 1
        if at(b, j).isdigit():
            return -1
        if first_diff:
            return first_diff
    return 0


def _split_version(version: str) -> tuple[int, str, str]:
    epoch = 0
    if ":" in version:
        head, version = version.split(":", 1)
        try:
            epoch = int(head)
        except ValueError as exc:
            raise BuildError(f"bad epoch in version {head}:{version}") from exc
    upstream, _, revision = version.rpartition("-")
    if not upstream:
        upstream, revision = revision, ""
    return epoch, upstream, revision


def compare_versions(a: str, b: str) -> int:
    ea, ua, ra = _split_version(a)
    eb, ub, rb = _split_version(b)
    if ea != eb:
        return ea - eb
    result = _compare_fragment(ua, ub)
    if result:
        return result
    return _compare_fragment(ra, rb)


def file_digests(path: Path) -> dict[str, str]:
    md5, sha1, sha256 = hashlib.md5(), hashlib.sha1(), hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            md5.update(chunk)
            sha1.update(chunk)
            sha256.update(chunk)
    return {"MD5sum": md5.hexdigest(), "SHA1": sha1.hexdigest(), "SHA256": sha256.hexdigest()}


def extract_deb_file(deb: Path, member: str) -> bytes | None:
    """read one regular file out of a deb's payload in memory, never writing the archive to disk."""
    try:
        result = subprocess.run(["dpkg-deb", "--fsys-tarfile", str(deb)], capture_output=True, check=False)
    except FileNotFoundError as exc:
        raise BuildError("dpkg-deb is required but was not found on PATH") from exc
    if result.returncode != 0:
        raise BuildError(f"{deb.name}: dpkg-deb failed: {result.stderr.decode(errors='replace').strip()}")
    wanted = member.lstrip("/")
    try:
        with tarfile.open(fileobj=io.BytesIO(result.stdout)) as tar:
            for item in tar:
                name = item.name[2:] if item.name.startswith("./") else item.name
                if name != wanted:
                    continue
                if not item.isfile() or item.size > ICON_MAX_BYTES:
                    return None
                handle = tar.extractfile(item)
                return handle.read() if handle else None
    except tarfile.TarError as exc:
        raise BuildError(f"{deb.name}: unreadable payload: {exc}") from exc
    return None


def find_icon(entry: PackageEntry, info_dir: Path) -> tuple[bytes | None, str | None]:
    """returns png bytes for the package list icon and an optional warning.

    packages/<id>/icon.png wins; otherwise the file the deb's Icon field points at is pulled out of
    the deb, since cydia can only show that path once the package is installed.
    """
    override = info_dir / "icon.png"
    if override.is_file():
        data = override.read_bytes()
        source = f"packages/{entry.package}/icon.png"
    else:
        icon_field = entry.fields.get("Icon", "")
        if not icon_field.startswith("file://"):
            return None, None
        data = extract_deb_file(entry.deb_path, icon_field[len("file://") :])
        source = f"{entry.deb_path.name} ({icon_field})"
        if data is None:
            return None, f"{source}: icon file not found in the deb or too large, so the list shows no icon"
    if len(data) > ICON_MAX_BYTES or not data.startswith(PNG_MAGIC):
        return None, f"{source}: icon is not a PNG under 1 MB, so the list shows no icon"
    return data, None


def depiction_url(config: RepoConfig, package: str) -> str:
    return f"{config.base_url}depictions/{package}/"


def build_entry(deb: Path, root: Path, config: RepoConfig, control_text: str | None = None) -> PackageEntry:
    if not SAFE_FILENAME_RE.match(deb.name):
        raise BuildError(f"{deb.name}: rename it to use only letters, digits and . _ + ~ -")
    if control_text is None:
        control_text = read_deb_control(deb)
    fields = parse_control(control_text)
    for required in ("Package", "Version", "Architecture"):
        if not fields.get(required):
            raise BuildError(f"{deb.name}: control file has no {required} field")
    if not PACKAGE_ID_RE.match(fields["Package"]):
        raise BuildError(f"{deb.name}: package id {fields['Package']!r} is not a valid debian package name")

    lowered = {name.lower() for name in GENERATED_FIELDS}
    fields = {key: value for key, value in fields.items() if key.lower() not in lowered}
    fields["Filename"] = deb.relative_to(root).as_posix()
    fields["Size"] = str(deb.stat().st_size)
    fields.update(file_digests(deb))
    fields["Depiction"] = depiction_url(config, fields["Package"])

    entry = PackageEntry(fields=fields, deb_path=deb)
    warning = data_compression_warning(ar_members(deb.read_bytes()))
    if warning:
        entry.warnings.append(f"{deb.name}: {warning}")
    return entry


def sort_entries(entries: list[PackageEntry]) -> list[PackageEntry]:
    def cmp(a: PackageEntry, b: PackageEntry) -> int:
        if a.package != b.package:
            return -1 if a.package < b.package else 1
        return compare_versions(a.version, b.version)

    ordered = sorted(entries, key=cmp_to_key(cmp))
    for prev, cur in zip(ordered, ordered[1:]):
        if prev.package == cur.package and compare_versions(prev.version, cur.version) == 0:
            raise BuildError(
                f"{prev.deb_path.name} and {cur.deb_path.name} are both {cur.package} {cur.version}; remove one"
            )
    return ordered


def latest_by_package(entries: list[PackageEntry]) -> dict[str, PackageEntry]:
    """expects sorted input, so the last entry seen for an id is its newest version."""
    latest: dict[str, PackageEntry] = {}
    for entry in entries:
        latest[entry.package] = entry
    return latest


def render_packages(entries: list[PackageEntry]) -> str:
    return "\n".join(format_control(entry.fields) for entry in entries)


def compress_packages(data: bytes, zstd_available: bool) -> dict[str, bytes]:
    outputs = {
        "Packages": data,
        # fixed mtime keeps the gzip output identical between builds of the same input
        "Packages.gz": gzip.compress(data, compresslevel=9, mtime=0),
        "Packages.bz2": bz2.compress(data, compresslevel=9),
        "Packages.xz": lzma.compress(data, format=lzma.FORMAT_XZ),
    }
    if zstd_available:
        result = subprocess.run(["zstd", "-q", "-19", "-c"], input=data, capture_output=True, check=False)
        if result.returncode != 0:
            raise BuildError(f"zstd failed: {result.stderr.decode(errors='replace').strip()}")
        outputs["Packages.zst"] = result.stdout
    return outputs


def render_release(config: RepoConfig, files: dict[str, bytes], when: datetime) -> str:
    lines = [
        f"Origin: {config.origin}",
        f"Label: {config.label}",
        f"Suite: {config.suite}",
        f"Version: {config.version}",
        f"Codename: {config.codename}",
        f"Date: {when.strftime('%a, %d %b %Y %H:%M:%S UTC')}",
        f"Architectures: {config.architectures}",
        f"Components: {config.components}",
        f"Description: {config.description}",
    ]
    for title, algo in (("MD5Sum", hashlib.md5), ("SHA1", hashlib.sha1), ("SHA256", hashlib.sha256)):
        lines.append(f"{title}:")
        for name, content in files.items():
            lines.append(f" {algo(content).hexdigest()} {len(content):>16} {name}")
    return "\n".join(lines) + "\n"


def safe_url(url: str) -> str | None:
    """returns the url escaped for an attribute, or none if it could run script or is malformed."""
    if not url or any(ord(c) < 0x21 or ord(c) == 0x7F for c in url):
        return None
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        return None
    if scheme not in ALLOWED_URL_SCHEMES:
        return None
    return html.escape(url, quote=True)


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def load_info(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as handle:
            info = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    validate_info(info, path)
    return info


def _expect(cond: bool, path: Path, message: str) -> None:
    if not cond:
        raise BuildError(f"{path}: {message}")


def validate_info(info: dict[str, Any], path: Path) -> None:
    for key in ("min_ios", "max_ios"):
        if key in info:
            _expect(isinstance(info[key], int) and 1 <= info[key] <= 99, path, f"{key} must be an integer ios major version")
    _expect(("min_ios" in info) == ("max_ios" in info), path, "set both min_ios and max_ios, or neither")
    if "min_ios" in info:
        _expect(info["min_ios"] <= info["max_ios"], path, "min_ios is greater than max_ios")
    if "description" in info:
        desc = info["description"]
        _expect(isinstance(desc, list) and all(isinstance(p, str) for p in desc), path, "description must be a list of strings")
    for item in info.get("changelog", []):
        _expect(isinstance(item, dict) and isinstance(item.get("version"), str), path, "each changelog entry needs a version string")
        changes = item.get("changes", [])
        _expect(isinstance(changes, list) and all(isinstance(c, str) for c in changes), path, "changelog changes must be a list of strings")
    for item in info.get("links", []):
        _expect(isinstance(item, dict) and isinstance(item.get("title"), str) and isinstance(item.get("url"), str), path, "each link needs title and url strings")
        _expect(isinstance(item.get("icon", ""), str), path, "link icon must be a string url")
    for item in info.get("credits", []):
        _expect(isinstance(item, dict) and isinstance(item.get("name"), str), path, "each credit needs a name string")
        _expect(isinstance(item.get("role", ""), str), path, "credit role must be a string")


def control_description(fields: dict[str, str]) -> list[str]:
    """turn a debian Description field into paragraphs; a lone '.' marks a blank line."""
    raw = fields.get("Description", "")
    if not raw:
        return []
    lines = raw.split("\n")
    paragraphs = [lines[0].strip()]
    current: list[str] = []
    for line in lines[1:]:
        stripped = line.strip()
        if stripped == ".":
            if current:
                paragraphs.append(" ".join(current))
                current = []
        else:
            current.append(stripped)
    if current:
        paragraphs.append(" ".join(current))
    return [p for p in paragraphs if p]


def _row(label: str, detail: str | None = None, href: str | None = None, icon: str | None = None) -> str:
    attrs = f' href="{href}"' if href else ""
    img = f'<img class="icon" style="border-radius:5px" src="{icon}">' if icon else ""
    detail_html = f'<label class="detail">{detail}</label>' if detail is not None else ""
    return f"\t\t\t<a{attrs}>{img}<div><div><label>{label}</label>{detail_html}</div></div></a>"


def render_compatibility(info: dict[str, Any]) -> str:
    if "min_ios" not in info:
        return ""
    low, high = info["min_ios"], info["max_ios"]
    range_text = f"{low}" if low == high else f"{low} to {high}"
    return f"""\t\t<fieldset class="compatible">
\t\t\t<a style="background-color: #eefff0"><img class="icon" src="{CRYSTAL}/actions/agt_action_success.png"><div><div><label>Your device is compatible!</label></div></div></a>
\t\t</fieldset>
\t\t<fieldset class="incompatible">
\t\t\t<a style="background-color: #ffeef0"><img class="icon" src="{CRYSTAL}/actions/agt_action_fail.png"><div><div><label>Requires iOS {range_text}.</label></div></div></a>
\t\t</fieldset>
\t\t<script>
\t\t\t// cydia and mobile safari both report the ios major version in the user agent
\t\t\t(function () {{
\t\t\t\tvar match = navigator.userAgent.match(/CPU (?:iPhone )?OS (\\d+)_/);
\t\t\t\tvar major = match ? parseInt(match[1], 10) : 0;
\t\t\t\tvar ok = major >= {low} && major <= {high};
\t\t\t\tdocument.querySelector(ok ? '.compatible' : '.incompatible').style.display = 'block';
\t\t\t}})();
\t\t</script>"""


def render_changelog_entry(item: dict[str, Any]) -> str:
    changes = "".join(f"<li>{esc(c)}</li>" for c in item.get("changes", []))
    return (
        "\t\t<fieldset>\n\t\t\t<div>\n"
        f"\t\t\t\t<p><strong>Version {esc(item['version'])}</strong></p>\n"
        "\t\t\t\t<hr>\n"
        f"\t\t\t\t<ul>{changes}</ul>\n"
        "\t\t\t</div>\n\t\t</fieldset>"
    )


def render_depiction(
    entry: PackageEntry,
    info: dict[str, Any],
    screenshots: list[str],
    template: Template,
    changelog_template: Template,
    site: str,
) -> tuple[str, str | None]:
    # site is the repo base url, used for absolute links to shared files such as the favicon
    paragraphs = info.get("description") or control_description(entry.fields)
    description = "\n".join(f"\t\t\t<p>{esc(p)}</p>" for p in paragraphs) or "\t\t\t<p>No description.</p>"

    shots = ""
    if screenshots:
        imgs = "".join(f'<img src="screenshots/{esc(name)}">' for name in screenshots)
        shots = f'\t\t<label>Screenshots</label>\n\t\t<div class="shots">{imgs}</div>'

    changelog = info.get("changelog", [])
    latest_changelog = ""
    changelog_page: str | None = None
    if changelog:
        latest_changelog = (
            "\t\t<label>Changelog</label>\n"
            + render_changelog_entry(changelog[0])
            + "\n\t\t<fieldset>\n"
            + _row("View full changelog", href="changelog.html", icon=f"{CRYSTAL}/apps/clock.png")
            + "\n\t\t</fieldset>"
        )
        changelog_page = changelog_template.substitute(
            name=esc(entry.name),
            stylesheet=STYLESHEET,
            site=esc(site),
            entries="\n".join(render_changelog_entry(item) for item in changelog),
        )

    link_rows = []
    for link in info.get("links", []):
        href = safe_url(link["url"])
        if href is None:
            raise BuildError(f"{entry.package}: link {link['title']!r} has a disallowed url")
        icon = safe_url(link["icon"]) if link.get("icon") else None
        if link.get("icon") and icon is None:
            raise BuildError(f"{entry.package}: link {link['title']!r} has a disallowed icon url")
        link_rows.append(_row(esc(link["title"]), href=href, icon=icon))
    links = "\t\t<label>Links</label>\n\t\t<fieldset>\n" + "\n".join(link_rows) + "\n\t\t</fieldset>" if link_rows else ""

    credit_rows = [
        _row(esc(c["name"]), esc(c["role"]) if c.get("role") else None) for c in info.get("credits", [])
    ]
    credits = "\t\t<label>Credits</label>\n\t\t<fieldset>\n" + "\n".join(credit_rows) + "\n\t\t</fieldset>" if credit_rows else ""

    detail_rows = [_row("Version", esc(entry.version)), _row("Package", esc(entry.package))]
    for key in ("Section", "Author", "Maintainer", "Depends", "Conflicts"):
        if entry.fields.get(key):
            # drop any email part so addresses are not scraped off the public page
            value = re.sub(r"\s*<[^>]*>", "", entry.fields[key]) if key in ("Author", "Maintainer") else entry.fields[key]
            detail_rows.append(_row(key, esc(" ".join(value.split()))))
    details = "\n".join(detail_rows)

    page = template.substitute(
        name=esc(entry.name),
        stylesheet=STYLESHEET,
        site=esc(site),
        compatibility=render_compatibility(info),
        description=description,
        screenshots=shots,
        latest_changelog=latest_changelog,
        links=links,
        credits=credits,
        details=details,
    )
    return page, changelog_page


def render_index(
    config: RepoConfig, latest: dict[str, PackageEntry], template: Template, with_icons: set[str]
) -> str:
    rows = [
        _row(
            esc(entry.name),
            esc(entry.version),
            href=f"depictions/{esc(entry.package)}/",
            icon=f"depictions/{esc(entry.package)}/icon.png" if entry.package in with_icons else None,
        )
        for entry in sorted(latest.values(), key=lambda e: e.name.lower())
    ]
    packages = "\n".join(rows) if rows else "\t\t\t<div><div>No packages yet.</div></div>"
    cydia_link = f"cydia://url/https://cydia.saurik.com/api/share#?source={config.base_url}"
    return template.substitute(
        label=esc(config.label),
        description=esc(config.description),
        stylesheet=STYLESHEET,
        site=esc(config.base_url),
        cydia_link=esc(cydia_link),
        base_url=esc(config.base_url),
        packages=packages,
    )


def find_screenshots(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    shots = []
    for path in sorted(folder.iterdir()):
        if path.is_file() and path.suffix.lower() in SCREENSHOT_EXTS:
            if not SAFE_FILENAME_RE.match(path.name):
                raise BuildError(f"{path}: rename it to use only letters, digits and . _ + ~ -")
            shots.append(path)
    return shots


def load_template(root: Path, name: str) -> Template:
    path = root / "templates" / name
    try:
        return Template(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BuildError(f"missing template {path}") from exc


def build_time() -> datetime:
    # honour the reproducible builds convention when it is set
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    if epoch:
        try:
            return datetime.fromtimestamp(int(epoch), tz=timezone.utc)
        except ValueError as exc:
            raise BuildError("SOURCE_DATE_EPOCH must be an integer") from exc
    return datetime.now(timezone.utc)


def build(root: Path) -> list[str]:
    """run the whole build and return warnings to show the user."""
    config = load_config(root / "repo.toml")
    depiction_template = load_template(root, "depiction.html")
    changelog_template = load_template(root, "changelog.html")
    index_template = load_template(root, "index.html")

    debs_dir = root / "debs"
    debs_dir.mkdir(exist_ok=True)
    entries = sort_entries([build_entry(deb, root, config) for deb in sorted(debs_dir.glob("*.deb"))])
    warnings = [w for entry in entries for w in entry.warnings]
    latest = latest_by_package(entries)

    for folder in sorted((root / "packages").glob("*/")) if (root / "packages").is_dir() else []:
        if folder.name not in latest:
            warnings.append(f"packages/{folder.name} has no matching deb in debs/, so it is not published")

    # render everything before touching disk so a bad info.toml leaves the old site intact
    pages: dict[str, tuple[str, str | None, list[Path], bytes | None]] = {}
    for package, entry in latest.items():
        info_dir = root / "packages" / package
        info = load_info(info_dir / "info.toml")
        shots = find_screenshots(info_dir / "screenshots")
        page, changelog = render_depiction(entry, info, [s.name for s in shots], depiction_template, changelog_template, config.base_url)
        icon, icon_warning = find_icon(entry, info_dir)
        if icon_warning:
            warnings.append(icon_warning)
        pages[package] = (page, changelog, shots, icon)
    with_icons = {package for package, page in pages.items() if page[3] is not None}
    # a file:// icon only resolves after install, so point package managers at the hosted copy instead
    for entry in entries:
        if entry.package in with_icons:
            entry.fields["Icon"] = f"{config.base_url}depictions/{entry.package}/icon.png"
    index_html = render_index(config, latest, index_template, with_icons)

    zstd_available = shutil.which("zstd") is not None
    if not zstd_available:
        warnings.append("zstd not found, skipping Packages.zst")
    files = compress_packages(render_packages(entries).encode("utf-8"), zstd_available)
    release = render_release(config, files, build_time())

    stale_zst = root / "Packages.zst"
    if not zstd_available and stale_zst.exists():
        stale_zst.unlink()
    for name, content in files.items():
        (root / name).write_bytes(content)
    (root / "Release").write_text(release, encoding="utf-8")
    (root / "index.html").write_text(index_html, encoding="utf-8")

    # depictions/ is fully generated, so rebuilding it from scratch drops removed packages
    depictions = root / "depictions"
    if depictions.exists():
        shutil.rmtree(depictions)
    for package, (page, changelog, shots, icon) in pages.items():
        out = depictions / package
        out.mkdir(parents=True)
        (out / "index.html").write_text(page, encoding="utf-8")
        if changelog is not None:
            (out / "changelog.html").write_text(changelog, encoding="utf-8")
        if icon is not None:
            (out / "icon.png").write_bytes(icon)
        if shots:
            (out / "screenshots").mkdir()
            for shot in shots:
                shutil.copyfile(shot, out / "screenshots" / shot.name)

    return warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent, help="repo root (default: this folder)")
    args = parser.parse_args(argv)
    try:
        warnings = build(args.root.resolve())
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    print("build complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
