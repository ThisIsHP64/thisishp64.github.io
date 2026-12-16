# hp's repo

An APT repository for legacy iOS tweaks, served by GitHub Pages at
https://thisishp64.github.io/. Depictions use Cydia's own stylesheet, so they get the iOS 6 grouped look in Cydia
and Mobile Safari.

## Layout

| Path | What it is |
| --- | --- |
| `repo.toml` | Repo name, description, maintainer and `base_url` (must match where Pages serves the site) |
| `debs/` | Your `.deb` files. Every deb here is published |
| `packages/<id>/info.toml` | Optional depiction content for package `<id>` |
| `packages/<id>/screenshots/` | Optional `.png`/`.jpg`/`.gif` screenshots, shown in file name order |
| `templates/` | HTML templates for depictions, changelogs and the root page |
| `build.py` | Regenerates everything below |
| `Packages*`, `Release`, `index.html`, `depictions/` | Generated. Commit them, never edit them by hand |
| `sample/` | Source for the placeholder package |

## Adding a tweak

1. Build the deb with gzip data compression. dpkg on iOS 5 and 6 can't unpack xz or zstd payloads:
   ```bash
   dpkg-deb --root-owner-group -Zgzip -b path/to/layout debs/
   ```
   With Theos, add `THEOS_PLATFORM_DEB_COMPRESSION_TYPE = gzip` to the Makefile and leave
   `THEOS_PACKAGE_SCHEME` unset (rootless packages don't apply to legacy iOS). `build.py` warns about any deb
   that uses another compression.
2. Copy `packages/dev.thisishp64.sample/info.toml` to `packages/dev.thisishp64.<name>/info.toml` and edit it. Package ids follow the form `dev.thisishp64.<name>` (lowercase letters, digits, `.`, `+`, `-`).
   Every field is optional. Without the file, the depiction uses the deb's `Description`. Changelog entries go
   newest first.
3. Run the build and the tests:
   ```bash
   python3 build.py
   ```
   ```bash
   python3 -m unittest discover tests
   ```
4. Commit and push. Pages serves the new files within a minute or two.

To publish a new version, add the new deb next to the old one. Cydia offers the newest version and keeps older
ones available for downgrades. Remove a deb from `debs/` to unpublish it.

Delete `debs/dev.thisishp64.sample_1.0.0_iphoneos-arm.deb` and `packages/dev.thisishp64.sample/` once you have a
real tweak in the repo.

## Publishing

The site is the GitHub repo `ThisIsHP64/thisishp64.github.io`, served by Pages from the root of `main`
(Settings, Pages, Deploy from a branch). After any change:

```bash
python3 build.py && git add . && git commit -m "describe the change" && git push
```

Users add `https://thisishp64.github.io/` as a source in Cydia, or open the root page on the device and tap
"Add to Cydia".

If you host it somewhere else, change `base_url` in `repo.toml` and rerun `build.py`. Depiction URLs are baked
into `Packages`.

`.nojekyll` must stay in the repo, or GitHub runs Jekyll and may skip files.

## Legacy device caveat

github.io is HTTPS only and redirects plain HTTP. Devices on roughly iOS 9 and older ship root certificates
too old to trust GitHub's current certificate chain, so Cydia on those devices may fail to refresh the source.
Users can fix this by installing an updated root CA bundle (for example the one at tlsroot.litten.ca). The
only way to serve plain HTTP from GitHub Pages is a custom domain with "Enforce HTTPS" turned off.

Depictions load their stylesheet and icons from cydia.saurik.com and cache.saurik.com, the same as most Cydia
repos. If those servers go away, the pages still work but lose their styling.

## Repo icon

Cydia shows `CydiaIcon.png` from the repo root next to the source name. Drop a 60x60 (or larger, square) PNG
there and commit it. It is not generated.
