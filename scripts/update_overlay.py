#!/usr/bin/env python3
"""Auto-update selected overlay ebuilds and Manifests."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Optional

GITHUB_API = "https://api.github.com/repos/{repo}/releases/latest"
GITHUB_RELEASES_API = "https://api.github.com/repos/{repo}/releases?per_page=100"
FIREFOX_VERSIONS = "https://product-details.mozilla.org/1.0/firefox_versions.json"
FLATHUB_APPSTREAM_API = "https://flathub.org/api/v2/appstream/{app_id}"
GITHUB_CONTENTS_API = "https://api.github.com/repos/{repo}/contents/{path}"
ARCHLINUX_PACKAGING_PKGBUILD = "https://gitlab.archlinux.org/archlinux/packaging/packages/{package}/-/raw/main/PKGBUILD"
ARCHLINUX_SOURCE_ARCHIVE = "https://sources.archlinux.org/other/{package}/{package}-{pkgver}.tar.xz"
AUR_PKGBUILD = "https://aur.archlinux.org/cgit/aur.git/plain/PKGBUILD?h={package}"
GENTOO_FIREFOX_PATH = "www-client/firefox"
NBDY_OVERLAY_REPO = "https://codeberg.org/NoBodyZ/nbdy_overlay.git"
NBDY_WINE_PATH = "app-emulation/wine-cachyos"
SUBLIME_MERGE_UPDATE_CHECK = "https://www.sublimemerge.com/updates/stable_update_check"
HYTALE_LAUNCHER_MANIFEST = "https://launcher.hytale.com/version/release/launcher.json"
APPLE_FONTS_URL = "https://devimages-cdn.apple.com/design/resources/download/{name}.dmg"
APPLE_FONTS = ("SF-Pro", "SF-Compact", "SF-Mono", "NY")
NERD_FONTS_REPO = "ryanoasis/nerd-fonts"
FIREFOX_PATCH_NAME = "firefox-audio-software-volume.patch"
FIREFOX_USER_PATCH_PATH = "/etc/portage/patches/${CATEGORY}/${PN}/software-volume.patch"
FIREFOX_PATCH_BLOCK = f"""\
	if [[ ! -f \"{FIREFOX_USER_PATCH_PATH}\" ]]; then
		if ! nonfatal eapply \"${{FILESDIR}}/{FIREFOX_PATCH_NAME}\"; then
			ewarn \"Bundled software-volume patch no longer applies cleanly.\"
			ewarn \"Place an updated patch at {FIREFOX_USER_PATCH_PATH} to override.\"
		fi
	fi
"""
FIREFOX_PATCH_CONTENT = """--- a/dom/media/AudioStream.cpp
+++ b/dom/media/AudioStream.cpp
@@ -9,6 +9,7 @@
 #include <algorithm>

 #include \"AudioConverter.h\"
+#include \"AudioSampleFormat.h\"
 #include \"CubebUtils.h\"
 #include \"UnderrunHandler.h\"
 #include \"VideoUtils.h\"
@@ -297,11 +298,7 @@
      return;
    }

-  MonitorAutoLock mon(mMonitor);
-  if (InvokeCubeb(cubeb_stream_set_volume,
-                  aVolume * CubebUtils::GetVolumeScale()) != CUBEB_OK) {
-    LOGE(\"Could not change volume on cubeb stream.\");
-  }
+  mSoftwareVolume = static_cast<float>(aVolume * CubebUtils::GetVolumeScale());
 }

 void AudioStream::SetStreamName(const nsAString& aStreamName) {
@@ -663,6 +660,12 @@
                                                mAudioThreadChanged);
    }

+  float volume = mSoftwareVolume;
+  if (volume != 1.0f) {
+    AudioBufferInPlaceScale(static_cast<AudioDataValue*>(aBuffer), volume,
+                            static_cast<uint32_t>(aFrames) * mOutChannels);
+  }
+
    mDumpFile.Write(static_cast<const AudioDataValue*>(aBuffer),
                         aFrames * mOutChannels);

--- a/dom/media/AudioStream.h
+++ b/dom/media/AudioStream.h
@@ -367,6 +367,9 @@
         MOZ_GUARDED_BY(mMonitor);
    std::atomic<bool> mPlaybackComplete;
    // Both written on the MDSM thread, read on the audio thread.
+  // Volume applied in software in DataCallback instead of via
+  // cubeb_stream_set_volume, so the system mixer never sees changes.
+  std::atomic<float> mSoftwareVolume{1.0f};
    std::atomic<float> mPlaybackRate;
    std::atomic<bool> mPreservesPitch;
    // Audio thread only
"""


@dataclass(frozen=True)
class Release:
    version: str
    # (distfile name, download URL), in the order they go into the Manifest.
    distfiles: list[tuple[str, str]]
    # Variables to rewrite in the ebuild, for anything that is not part of PV.
    ebuild_vars: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class PackageConfig:
    package_name: str
    category: str
    directory: str
    repo: str = ""
    asset_pattern: str = ""
    distfile_name: Callable[[str], str] = str
    version_from_tag: bool = False
    tag_strip_prefix: str = "v"
    source: str = "github"
    source_tree_path: Optional[str] = None
    flathub_app_id: Optional[str] = None
    source_package: Optional[str] = None
    source_asset_name: Optional[Callable[[str], str]] = None
    source_download_url: Optional[Callable[[str], str]] = None
    # Distfiles besides the release asset itself.
    extra_distfiles: Optional[Callable[[str], list[tuple[str, str]]]] = None
    # For source="custom": gets the text of the current ebuild.
    resolver: Optional[Callable[[str], Release]] = None
    # Use the newest release that has the asset, prereleases included, instead of
    # the one marked as latest. For projects that also publish releases without it.
    scan_releases: bool = False
    # The newest version of the original project, for packages that are built or
    # mirrored by a third party. Used to notice when that party stops updating.
    original_version: Optional[Callable[[], str]] = None
    # Download the distfiles again even if the version did not change.
    refresh_distfiles: bool = True


UNMANAGED_PACKAGES: dict[str, str] = {
    "net-print/brother-hll2305w": "Driver for discontinued hardware; upstream has no version feed.",
}

# What Portage accepts as PV, see https://projects.gentoo.org/pms/8/pms.html#x1-250003.2
PORTAGE_VERSION = re.compile(r"[0-9]+(\.[0-9]+)*[a-z]?(_(alpha|beta|pre|rc|p)[0-9]*)*")

# Problems that do not stop an update but need somebody to look at them.
WARNINGS: list[str] = []


def warn(package_name: str, message: str) -> None:
    WARNINGS.append(f"{package_name}: {message}")
    print(f"[{package_name}] WARNING: {message}")


def version_sort_key(version: str) -> tuple[tuple[int, object], ...]:
    key: list[tuple[int, object]] = []
    for token in re.split(r"([0-9]+)", version):
        if not token:
            continue
        if token.isdigit():
            key.append((1, int(token)))
        else:
            key.append((0, token))
    return tuple(key)


def portage_version(version: str) -> str:
    """Spell prereleases the way Portage does: 0.4.0-beta.6 -> 0.4.0_beta6."""
    return re.sub(r"[-.](alpha|beta|pre|rc)[-.]?([0-9]*)", r"_\1\2", version)


def firefox_version(key: str) -> str:
    return json.loads(http_get_text(FIREFOX_VERSIONS))[key]


def latest_tag(repo: str) -> str:
    return github_request(GITHUB_API.format(repo=repo))["tag_name"].removeprefix("v")


def latest_wine_cachyos() -> str:
    # cachyos-11.0-20261204-slr -> 11.0.20261204
    tag = latest_tag("CachyOS/proton-cachyos")
    m = re.fullmatch(r"cachyos-([0-9.]+)-([0-9]+)-slr", tag)
    if not m:
        raise RuntimeError(f"Unexpected proton-cachyos tag: {tag}")
    return f"{m.group(1)}.{m.group(2)}"


def resolve_sublime_merge(_ebuild_text: str) -> Release:
    version = str(json.loads(http_get_text(SUBLIME_MERGE_UPDATE_CHECK))["latest_version"])
    return Release(
        version,
        [
            (
                f"sublime-merge-{version}-linux-x64.tar.xz",
                f"https://download.sublimetext.com/sublime_merge_build_{version}_x64.tar.xz",
            )
        ],
    )


def resolve_hytale_launcher(_ebuild_text: str) -> Release:
    data = json.loads(http_get_text(HYTALE_LAUNCHER_MANIFEST))
    full_version = data["version"]
    version, _, build = full_version.partition("-")
    if not build:
        raise RuntimeError(f"Unexpected Hytale launcher version: {full_version}")
    return Release(
        version,
        [
            (
                f"hytale-launcher-bin-{version}-{full_version}.zip",
                data["download_url"]["linux"]["amd64"]["url"],
            )
        ],
        {"MY_BUILD": build},
    )


def resolve_apple_fonts(_ebuild_text: str) -> Release:
    # The URLs never change, so the newest modification date is the version.
    modified: list[datetime] = []
    for name in APPLE_FONTS:
        req = urllib.request.Request(
            APPLE_FONTS_URL.format(name=name),
            headers={"User-Agent": "overlay-auto-updater"},
            method="HEAD",
        )
        with open_url(req, timeout=60) as resp:
            modified.append(parsedate_to_datetime(resp.headers["Last-Modified"]))
    version = max(modified).strftime("%Y.%m.%d")
    return Release(
        version,
        [(f"{name}-{version}.dmg", APPLE_FONTS_URL.format(name=name)) for name in APPLE_FONTS],
    )


def resolve_nerd_fonts(ebuild_text: str) -> Release:
    m = re.search(r"(?ms)^FONTS=\((.*?)^\)", ebuild_text)
    if not m:
        raise RuntimeError("Unable to find FONTS in nerd-fonts ebuild")
    fonts = m.group(1).split()

    release = github_request(GITHUB_API.format(repo=NERD_FONTS_REPO))
    version = release["tag_name"].removeprefix("v")
    urls = {
        asset["name"].removesuffix(".tar.xz"): asset["browser_download_url"]
        for asset in release["assets"]
        if asset["name"].endswith(".tar.xz")
    }

    removed = [font for font in fonts if font not in urls]
    if removed:
        raise RuntimeError(f"Fonts no longer released upstream: {', '.join(removed)}")
    added = [font for font in urls if font not in fonts]
    if added:
        print(f"[nerd-fonts] new upstream fonts to add to the ebuild: {', '.join(added)}")

    return Release(version, [(f"{font}-nf-{version}.tar.xz", urls[font]) for font in fonts])


CONFIGS: tuple[PackageConfig, ...] = (
    PackageConfig(
        package_name="xpipe-bin",
        category="app-admin",
        directory="app-admin/xpipe-bin",
        repo="xpipe-io/xpipe",
        asset_pattern=r"^xpipe-installer-linux-x86_64\.deb$",
        version_from_tag=True,
        tag_strip_prefix="",
        distfile_name=lambda v: f"xpipe-bin-{v}-x86_64.deb",
    ),
    PackageConfig(
        package_name="equibop",
        category="net-im",
        directory="net-im/equibop",
        repo="Equicord/Equibop",
        asset_pattern=r"^equibop_(?P<version>[0-9.]+)_amd64\.deb$",
        distfile_name=lambda v: f"equibop-{v}_amd64.deb",
    ),
    PackageConfig(
        package_name="vesktop",
        category="net-im",
        directory="net-im/vesktop",
        repo="Vencord/Vesktop",
        asset_pattern=r"^vesktop_(?P<version>[0-9.]+)_amd64\.deb$",
        distfile_name=lambda v: f"vesktop-{v}_amd64.deb",
    ),
    PackageConfig(
        package_name="floorp-bin",
        category="www-client",
        directory="www-client/floorp-bin",
        repo="AshlynOrSomethin/AudioStreamPatcher",
        asset_pattern=r"^floorp-patched-(?P<version>[0-9A-Za-z._-]+)-v(?P=version)-amd64\.deb$",
        distfile_name=lambda v: f"floorp-bin-{v}_amd64.deb",
        original_version=lambda: latest_tag("Floorp-Projects/Floorp"),
    ),
    PackageConfig(
        package_name="zen-bin",
        category="www-client",
        directory="www-client/zen-bin",
        repo="AshlynOrSomethin/AudioStreamPatcher",
        asset_pattern=r"^zen-patched-(?P<version>[0-9A-Za-z._-]+)-x86_64\.AppImage$",
        distfile_name=lambda v: f"zen-bin-{v}.AppImage",
        original_version=lambda: latest_tag("zen-browser/desktop"),
    ),
    PackageConfig(
        package_name="firefox-bin",
        category="www-client",
        directory="www-client/firefox-bin",
        repo="AshlynOrSomethin/AudioStreamPatcher",
        asset_pattern=r"^firefox-patched-(?P<version>[0-9.]+)-amd64\.deb$",
        distfile_name=lambda v: f"firefox-bin-{v}_amd64.deb",
        original_version=lambda: firefox_version("LATEST_FIREFOX_VERSION"),
    ),
    PackageConfig(
        package_name="firefox-esr-bin",
        category="www-client",
        directory="www-client/firefox-esr-bin",
        repo="AshlynOrSomethin/AudioStreamPatcher",
        asset_pattern=r"^firefox-esr-patched-(?P<version>[0-9.]+esr)-amd64\.deb$",
        distfile_name=lambda v: f"firefox-esr-bin-{v}_amd64.deb",
        original_version=lambda: firefox_version("FIREFOX_ESR"),
    ),
    PackageConfig(
        package_name="lunarclient",
        category="games-action",
        directory="games-action/lunarclient",
        repo="",
        source="aur",
        source_package="lunar-client",
        source_asset_name=lambda v: f"Lunar%20Client-{v}-ow.AppImage",
        source_download_url=lambda v: f"https://launcherupdates.lunarclientcdn.com/Lunar%20Client-{v}-ow.AppImage",
        asset_pattern=r"",
        distfile_name=lambda v: f"lunarclient-{v}.AppImage",
    ),
    PackageConfig(
        package_name="fresh-editor",
        category="app-editors",
        directory="app-editors/fresh-editor",
        repo="sinelaw/fresh",
        asset_pattern=r"^fresh-editor_(?P<version>[0-9.]+)-1_amd64\.deb$",
        distfile_name=lambda v: f"fresh-editor-{v}_amd64.deb",
    ),
    PackageConfig(
        package_name="spotatui",
        category="media-sound",
        directory="media-sound/spotatui",
        repo="LargeModGames/spotatui",
        asset_pattern=r"^spotatui_(?P<version>[0-9.]+)-1_amd64\.deb$",
        distfile_name=lambda v: f"spotatui-{v}_amd64.deb",
    ),
    PackageConfig(
        package_name="dux-files",
        category="x11-misc",
        directory="x11-misc/dux-files",
        repo="duxlabs-dev/dux-files",
        asset_pattern=r"^dfiles-(?P<version>[0-9.]+)\.tar\.gz$",
        distfile_name=lambda v: f"dux-files-{v}.tar.gz",
    ),
    PackageConfig(
        package_name="rusus",
        category="sys-block",
        directory="sys-block/rusus",
        repo="PulsarMC/Rusus",
        asset_pattern=r"^rusus-(?P<version>[0-9.]+)\.tar\.xz$",
        distfile_name=lambda v: f"rusus-{v}.tar.xz",
    ),
    PackageConfig(
        package_name="rusus-bin",
        category="sys-block",
        directory="sys-block/rusus-bin",
        repo="PulsarMC/Rusus",
        asset_pattern=r"^rusus_(?P<version>[0-9.]+)-1_amd64\.deb$",
        distfile_name=lambda v: f"rusus-bin-{v}-amd64.deb",
        extra_distfiles=lambda v: [
            (
                f"rusus-bin-{v}-x86.deb",
                f"https://github.com/PulsarMC/Rusus/releases/download/v{v}/rusus_{v}-1_i386.deb",
            )
        ],
    ),
    PackageConfig(
        package_name="localsend-bin",
        category="net-misc",
        directory="net-misc/localsend-bin",
        repo="localsend/localsend",
        asset_pattern=r"^LocalSend-(?P<version>[0-9.]+)-linux-x86-64\.deb$",
        distfile_name=lambda v: f"localsend-bin-{v}.deb",
    ),
    PackageConfig(
        package_name="fetchcord",
        category="app-misc",
        directory="app-misc/fetchcord",
        repo="fetchcord/FetchCord",
        asset_pattern=r"^fetchcord-v(?P<version>[0-9.]+)-x86_64-unknown-linux-gnu\.tar\.gz$",
        distfile_name=lambda v: f"fetchcord-{v}-amd64.tar.gz",
        extra_distfiles=lambda v: [
            (
                f"fetchcord-{v}.svg",
                f"https://raw.githubusercontent.com/fetchcord/FetchCord/v{v}/packaging/fetchcord.svg",
            )
        ],
    ),
    PackageConfig(
        package_name="thorium-bin",
        category="www-client",
        directory="www-client/thorium-bin",
        # Alex313031/thorium has no builds after M138, its releases only announce the
        # ones in this fork by a collaborator.
        repo="gz83/thorium",
        # Some are marked as prerelease, and some only hold build tools.
        scan_releases=True,
        original_version=lambda: latest_tag("Alex313031/thorium").removeprefix("M"),
        # SSE3 is the only variant that runs on every amd64 processor.
        asset_pattern=r"^thorium-browser_(?P<version>[0-9.]+)_SSE3\.deb$",
        distfile_name=lambda v: f"thorium-bin-{v}-amd64.deb",
        extra_distfiles=lambda v: [
            (
                f"thorium-bin-{v}.svg",
                f"https://raw.githubusercontent.com/gz83/thorium/M{v}/logos/NEW/thorium.svg",
            )
        ],
        refresh_distfiles=False,
    ),
    PackageConfig(
        package_name="mqtt-explorer-bin",
        category="net-misc",
        directory="net-misc/mqtt-explorer-bin",
        repo="thomasnordquist/MQTT-Explorer",
        # There are only prereleases since 2019.
        scan_releases=True,
        asset_pattern=r"^MQTT-Explorer_(?P<version>[0-9][0-9A-Za-z.-]*)_amd64\.deb$",
        distfile_name=lambda v: f"mqtt-explorer-bin-{v}.deb",
        refresh_distfiles=False,
    ),
    PackageConfig(
        package_name="nbtexplorer-bin",
        category="games-util",
        directory="games-util/nbtexplorer-bin",
        repo="jaquadro/NBTExplorer",
        asset_pattern=r"^NBTExplorer-(?P<version>[0-9.]+)\.zip$",
        distfile_name=lambda v: f"nbtexplorer-bin-{v}.zip",
        refresh_distfiles=False,
    ),
    PackageConfig(
        package_name="sublime-merge",
        category="app-editors",
        directory="app-editors/sublime-merge",
        source="custom",
        resolver=resolve_sublime_merge,
    ),
    PackageConfig(
        package_name="hytale-launcher-bin",
        category="games-action",
        directory="games-action/hytale-launcher-bin",
        source="custom",
        resolver=resolve_hytale_launcher,
    ),
    PackageConfig(
        package_name="apple-fonts",
        category="media-fonts",
        directory="media-fonts/apple-fonts",
        source="custom",
        resolver=resolve_apple_fonts,
        refresh_distfiles=False,
    ),
    PackageConfig(
        package_name="nerd-fonts",
        category="media-fonts",
        directory="media-fonts/nerd-fonts",
        source="custom",
        resolver=resolve_nerd_fonts,
        refresh_distfiles=False,
    ),
)


def sha512_file(path: Path) -> str:
    h = hashlib.sha512()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def blake2b_file(path: Path) -> str:
    h = hashlib.blake2b(digest_size=64)
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def open_url(req: urllib.request.Request, timeout: int, attempts: int = 3):
    """urlopen that retries dropped connections and server errors."""
    for attempt in range(1, attempts + 1):
        try:
            return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310
        except urllib.error.URLError as exc:
            client_error = isinstance(exc, urllib.error.HTTPError) and exc.code < 500
            if client_error or attempt == attempts:
                raise
            time.sleep(2**attempt)


def github_request(url: str) -> dict:
    token = os.getenv("GITHUB_TOKEN")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "overlay-auto-updater",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(
        url,
        headers=headers,
    )
    with open_url(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_get_bytes(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "overlay-auto-updater", "Accept": "*/*"},
    )
    with open_url(req, timeout=timeout) as resp:
        return resp.read()


def http_get_text(url: str, timeout: int = 60) -> str:
    return http_get_bytes(url, timeout=timeout).decode("utf-8")


def parse_pkgbuild_scalar(pkgbuild_text: str, var_name: str) -> str:
    prefix = f"{var_name}="
    for line in pkgbuild_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not line.startswith(prefix):
            continue

        value = line[len(prefix) :].strip()
        if value.startswith(("\"", "'")) and value.endswith(("\"", "'")) and len(value) >= 2:
            value = value[1:-1]
        return value

    raise RuntimeError(f"Unable to parse '{var_name}' from PKGBUILD")


def github_contents(repo: str, path: str) -> list[dict]:
    data = github_request(GITHUB_CONTENTS_API.format(repo=repo, path=path))
    if not isinstance(data, list):
        raise RuntimeError(f"Unexpected GitHub contents response for {repo}/{path}")
    return data


def sync_github_directory(repo: str, src_path: str, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for entry in github_contents(repo, src_path):
        entry_type = entry.get("type")
        name = entry.get("name")
        if not isinstance(name, str):
            continue
        if entry_type == "file":
            download_url = entry.get("download_url")
            if not isinstance(download_url, str) or not download_url:
                raise RuntimeError(f"Missing download_url for {src_path}/{name}")
            (dest_dir / name).write_bytes(http_get_bytes(download_url, timeout=300))
        elif entry_type == "dir":
            sync_github_directory(repo, f"{src_path}/{name}", dest_dir / name)


def detect_firefox_slot(ebuild_text: str) -> str:
    m = re.search(r"(?m)^MOZ_ESR=(.*)$", ebuild_text)
    if not m:
        raise RuntimeError("Unable to detect MOZ_ESR from firefox ebuild")
    return "esr" if m.group(1).strip() else "rapid"


def inject_firefox_patch_logic(ebuild_text: str) -> str:
    match = re.search(r"(?m)^([ \t]*)eapply_user$", ebuild_text)
    if not match:
        raise RuntimeError("Unable to find eapply_user in firefox ebuild")
    indent = match.group(1)

    injected_block = FIREFOX_PATCH_BLOCK.replace("\t", indent).rstrip("\n")
    legacy_block = (
        f'{indent}if [[ -f "{FIREFOX_USER_PATCH_PATH}" ]]; then\n'
        f'{indent}\teapply "{FIREFOX_USER_PATCH_PATH}"\n'
        f"{indent}else\n"
        f'{indent}\tif ! nonfatal eapply "${{FILESDIR}}/{FIREFOX_PATCH_NAME}"; then\n'
        f'{indent}\t\tewarn "Bundled software-volume patch no longer applies cleanly."\n'
        f'{indent}\t\tewarn "Place an updated patch at {FIREFOX_USER_PATCH_PATH} to override."\n'
        f"{indent}\tfi\n"
        f"{indent}fi"
    )

    # Remove previously injected block variants so the new block can be inserted once.
    for existing in (legacy_block, injected_block):
        ebuild_text = ebuild_text.replace(f"{existing}\n\n{indent}eapply_user", f"{indent}eapply_user")

    replacement = f"{injected_block}\n\n{indent}eapply_user"
    return re.sub(r"(?m)^([ \t]*)eapply_user$", replacement, ebuild_text, count=1)


def manifest_line(kind: str, name: str, path: Path) -> str:
    size = path.stat().st_size
    return (
        f"{kind} {name} {size} "
        f"BLAKE2B {blake2b_file(path)} "
        f"SHA512 {sha512_file(path)}\n"
    )


def upsert_manifest_line(lines: list[str], kind: str, name: str, new_line: str) -> bool:
    prefix = f"{kind} {name} "
    for i, line in enumerate(lines):
        if line.startswith(prefix):
            lines[i] = new_line
            return True
    lines.append(new_line)
    return False


def rewrite_firefox_manifest(
    package_dir: Path,
    ebuild_names: set[str],
) -> None:
    manifest_path = package_dir / "Manifest"
    lines = manifest_path.read_text(encoding="utf-8").splitlines(keepends=True)

    for ebuild_name in sorted(ebuild_names):
        upsert_manifest_line(
            lines,
            "EBUILD",
            ebuild_name,
            manifest_line("EBUILD", ebuild_name, package_dir / ebuild_name),
        )

    files_dir = package_dir / "files"
    for aux_path in sorted(files_dir.rglob("*")):
        if not aux_path.is_file():
            continue
        aux_rel = aux_path.relative_to(files_dir).as_posix()
        upsert_manifest_line(
            lines,
            "AUX",
            aux_rel,
            manifest_line("AUX", aux_rel, aux_path),
        )

    manifest_path.write_text("".join(lines), encoding="utf-8")


def rewrite_package_manifest(package_dir: Path) -> None:
    manifest_path = package_dir / "Manifest"
    lines = manifest_path.read_text(encoding="utf-8").splitlines(keepends=True)

    # Keep DIST/AUX entries from mirrored source, but always ensure local file digests exist.
    for ebuild_path in sorted(package_dir.glob("*.ebuild")):
        upsert_manifest_line(
            lines,
            "EBUILD",
            ebuild_path.name,
            manifest_line("EBUILD", ebuild_path.name, ebuild_path),
        )

    metadata_path = package_dir / "metadata.xml"
    if metadata_path.is_file():
        upsert_manifest_line(
            lines,
            "MISC",
            "metadata.xml",
            manifest_line("MISC", "metadata.xml", metadata_path),
        )

    files_dir = package_dir / "files"
    if files_dir.is_dir():
        for aux_path in sorted(files_dir.rglob("*")):
            if not aux_path.is_file():
                continue
            aux_rel = aux_path.relative_to(files_dir).as_posix()
            upsert_manifest_line(
                lines,
                "AUX",
                aux_rel,
                manifest_line("AUX", aux_rel, aux_path),
            )

    manifest_path.write_text("".join(lines), encoding="utf-8")


def directories_equal(left: Path, right: Path) -> bool:
    left_files = {
        p.relative_to(left).as_posix(): p
        for p in left.rglob("*")
        if p.is_file()
    }
    right_files = {
        p.relative_to(right).as_posix(): p
        for p in right.rglob("*")
        if p.is_file()
    }
    if set(left_files) != set(right_files):
        return False

    for rel_path, left_file in left_files.items():
        if left_file.read_bytes() != right_files[rel_path].read_bytes():
            return False
    return True


def update_wine_cachyos_mirror(root: Path, dry_run: bool) -> bool:
    package_dir = root / NBDY_WINE_PATH
    now = datetime.now(UTC).strftime("%Y-%m-%d")

    with tempfile.TemporaryDirectory() as td:
        mirror_repo = Path(td) / "nbdy_overlay"
        subprocess.run(
            ["git", "clone", "--depth", "1", NBDY_OVERLAY_REPO, str(mirror_repo)],
            check=True,
            capture_output=True,
            text=True,
        )

        source_dir = mirror_repo / NBDY_WINE_PATH
        if not source_dir.is_dir():
            raise RuntimeError(f"Missing mirrored path in source repository: {NBDY_WINE_PATH}")

        staged_dir = Path(td) / "wine-cachyos"
        shutil.copytree(source_dir, staged_dir)
        rewrite_package_manifest(staged_dir)

        source_commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=mirror_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        if package_dir.exists() and directories_equal(package_dir, staged_dir):
            print(f"[wine-cachyos] no mirror changes ({now})")
            return False

        if dry_run:
            print(f"[wine-cachyos] would update mirror ({now}) source={source_commit}")
            return True

        if package_dir.exists():
            shutil.rmtree(package_dir)
        shutil.copytree(staged_dir, package_dir)

        print(f"[wine-cachyos] mirrored nbdy_overlay source={source_commit}")
        return True


def update_firefox_source_mirror(root: Path, dry_run: bool) -> bool:
    package_dir = root / GENTOO_FIREFOX_PATH
    now = datetime.now(UTC).strftime("%Y-%m-%d")

    with tempfile.TemporaryDirectory() as td:
        tmp_package = Path(td) / "firefox"
        tmp_package.mkdir(parents=True, exist_ok=True)

        root_entries = github_contents("gentoo/gentoo", GENTOO_FIREFOX_PATH)

        ebuild_entries: list[dict] = []
        for entry in root_entries:
            name = entry.get("name")
            if not isinstance(name, str):
                continue
            if entry.get("type") == "file" and name.endswith(".ebuild"):
                ebuild_entries.append(entry)
            elif entry.get("type") == "file":
                download_url = entry.get("download_url")
                if not isinstance(download_url, str) or not download_url:
                    raise RuntimeError(f"Missing download_url for {GENTOO_FIREFOX_PATH}/{name}")
                (tmp_package / name).write_bytes(http_get_bytes(download_url, timeout=300))
            elif entry.get("type") == "dir" and name == "files":
                sync_github_directory("gentoo/gentoo", f"{GENTOO_FIREFOX_PATH}/files", tmp_package / "files")

        if not ebuild_entries:
            raise RuntimeError("No firefox ebuilds found in Gentoo tree")

        all_ebuild_names: set[str] = set()
        latest_by_slot: dict[str, tuple[str, str]] = {}
        for entry in ebuild_entries:
            name = entry["name"]
            all_ebuild_names.add(name)
            download_url = entry.get("download_url")
            if not isinstance(download_url, str) or not download_url:
                raise RuntimeError(f"Missing download_url for {GENTOO_FIREFOX_PATH}/{name}")
            ebuild_text = http_get_text(download_url, timeout=300)

            m = re.match(r"^firefox-(.+)\.ebuild$", name)
            if not m:
                continue
            version = m.group(1)
            slot = detect_firefox_slot(ebuild_text)
            current = latest_by_slot.get(slot)
            if current is None or version_sort_key(version) > version_sort_key(current[0]):
                latest_by_slot[slot] = (version, name)

            (tmp_package / name).write_text(ebuild_text, encoding="utf-8")

        for required_slot in ("esr", "rapid"):
            if required_slot not in latest_by_slot:
                raise RuntimeError(f"Unable to find firefox {required_slot} ebuild upstream")

        for slot in ("esr", "rapid"):
            ebuild_name = latest_by_slot[slot][1]
            ebuild_path = tmp_package / ebuild_name
            injected = inject_firefox_patch_logic(ebuild_path.read_text(encoding="utf-8"))
            ebuild_path.write_text(injected, encoding="utf-8")

        files_dir = tmp_package / "files"
        files_dir.mkdir(exist_ok=True)
        (files_dir / FIREFOX_PATCH_NAME).write_text(FIREFOX_PATCH_CONTENT, encoding="utf-8")

        rewrite_firefox_manifest(tmp_package, all_ebuild_names)

        if package_dir.exists() and directories_equal(package_dir, tmp_package):
            print(f"[firefox] no mirror changes ({now})")
            return False

        if dry_run:
            print(
                f"[firefox] would update mirror ({now}) "
                f"esr={latest_by_slot['esr'][1]} rapid={latest_by_slot['rapid'][1]}"
            )
            return True

        if package_dir.exists():
            shutil.rmtree(package_dir)
        shutil.copytree(tmp_package, package_dir)
        print(
            f"[firefox] mirrored Gentoo source ebuilds "
            f"esr={latest_by_slot['esr'][1]} rapid={latest_by_slot['rapid'][1]}"
        )
        return True


def flathub_appstream_request(app_id: str) -> dict:
    req = urllib.request.Request(
        FLATHUB_APPSTREAM_API.format(app_id=app_id),
        headers={"User-Agent": "overlay-auto-updater"},
    )
    with open_url(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_distfile(url: str, destination: Path) -> None:
    headers = {
        "User-Agent": "overlay-auto-updater",
        "Accept": "application/octet-stream,*/*;q=0.8",
    }
    req = urllib.request.Request(url, headers=headers)
    with open_url(req, timeout=300) as resp, destination.open("wb") as out:
        shutil.copyfileobj(resp, out)


def find_asset(release: dict, pattern: str) -> Optional[dict]:
    rx = re.compile(pattern)
    for asset in release.get("assets", []):
        if rx.match(asset.get("name", "")):
            return asset
    return None


def find_release(cfg: PackageConfig) -> tuple[dict, dict]:
    if not cfg.scan_releases:
        release = github_request(GITHUB_API.format(repo=cfg.repo))
        asset = find_asset(release, cfg.asset_pattern)
        if asset is None:
            raise RuntimeError(
                f"No asset in {release.get('tag_name')} matches {cfg.asset_pattern}"
            )
        return release, asset

    releases = github_request(GITHUB_RELEASES_API.format(repo=cfg.repo))
    skipped: list[str] = []
    for release in sorted(releases, key=lambda r: r["published_at"] or "", reverse=True):
        if release["draft"]:
            continue
        asset = find_asset(release, cfg.asset_pattern)
        if asset is None:
            skipped.append(release["tag_name"])
            continue
        if skipped:
            print(f"[{cfg.package_name}] no build in newer releases: {', '.join(skipped)}")
        return release, asset
    raise RuntimeError(f"No release has an asset matching {cfg.asset_pattern}")


def ebuild_distfiles(package_name: str, version: str, ebuild_text: str) -> dict[str, str]:
    """Let bash expand SRC_URI, and return the URL of every distfile."""
    script = (
        "inherit() { :; }; die() { exit 1; }; usev() { :; }\n"
        + ebuild_text
        + '\nprintf "%s" "${SRC_URI}"\n'
    )
    pv = re.sub(r"-r[0-9]+$", "", version)
    env = {
        "PATH": os.environ["PATH"],
        "PN": package_name,
        "PV": pv,
        "P": f"{package_name}-{pv}",
        "PVR": version,
        "PF": f"{package_name}-{version}",
        "WORKDIR": "/nonexistent",
        "DISTDIR": "/nonexistent",
    }
    proc = subprocess.run(["bash"], input=script, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Unable to evaluate the ebuild: {proc.stderr.strip()}")

    found: dict[str, str] = {}
    tokens = proc.stdout.split()
    for i, token in enumerate(tokens):
        if "://" in token:
            renamed = tokens[i + 2] if tokens[i + 1 : i + 2] == ["->"] else None
            found[renamed or token.rsplit("/", 1)[1]] = token
    return found


def ebuild_problems(
    package_name: str, version: str, ebuild_text: str, distfiles: list[tuple[str, str]]
) -> list[str]:
    """Reasons for which Portage could not install what the Manifest describes."""
    problems = []
    if not PORTAGE_VERSION.fullmatch(re.sub(r"-r[0-9]+$", "", version)):
        problems.append(f"{version} is not a valid version for Portage")
    wanted = ebuild_distfiles(package_name, version, ebuild_text)
    for name, url in distfiles:
        if name not in wanted:
            problems.append(f"the ebuild does not fetch {name}")
        elif wanted[name] != url:
            problems.append(f"the ebuild fetches {wanted[name]}, but the release is at {url}")
    for name in wanted.keys() - {name for name, _ in distfiles}:
        problems.append(f"the ebuild fetches {name}, which the updater does not know")
    return problems


def current_version(package_dir: Path, package_name: str) -> tuple[str, Path]:
    rx = re.compile(rf"^{re.escape(package_name)}-(.+)\.ebuild$")
    matches: list[tuple[str, Path]] = []
    for entry in package_dir.glob("*.ebuild"):
        m = rx.match(entry.name)
        if m:
            matches.append((m.group(1), entry))
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected exactly one ebuild in {package_dir}, found {len(matches)}"
        )
    return matches[0]


def refresh_local_digests(package_dir: Path) -> None:
    """Update everything in the Manifest except the DIST entries."""
    manifest_path = package_dir / "Manifest"
    local_dirs = {"AUX": package_dir / "files", "EBUILD": package_dir, "MISC": package_dir}
    lines = []
    for line in manifest_path.read_text(encoding="utf-8").splitlines(keepends=True):
        kind, name = line.split()[:2]
        if kind in local_dirs and not (local_dirs[kind] / name).is_file():
            continue
        lines.append(line)
    manifest_path.write_text("".join(lines), encoding="utf-8")
    rewrite_package_manifest(package_dir)


def write_manifest(package_dir: Path, dist_lines: list[str]) -> None:
    (package_dir / "Manifest").write_text("".join(dist_lines), encoding="utf-8")
    rewrite_package_manifest(package_dir)


def has_distfiles(package_dir: Path, distfiles: list[tuple[str, str]]) -> bool:
    manifest_path = package_dir / "Manifest"
    if not manifest_path.is_file():
        return False
    listed = {
        line.split()[1]
        for line in manifest_path.read_text(encoding="utf-8").splitlines()
        if line.startswith("DIST ")
    }
    return listed == {name for name, _ in distfiles}


def dist_manifest_line(name: str, url: str) -> str:
    with tempfile.TemporaryDirectory() as td:
        distfile = Path(td) / "distfile"
        download_distfile(url, distfile)
        return manifest_line("DIST", name, distfile)


def set_ebuild_vars(ebuild_text: str, ebuild_vars: dict[str, str]) -> str:
    for name, value in ebuild_vars.items():
        ebuild_text, count = re.subn(
            rf"(?m)^{re.escape(name)}=.*$", lambda _: f'{name}="{value}"', ebuild_text
        )
        if count != 1:
            raise RuntimeError(f"Expected exactly one {name}= in ebuild, found {count}")
    return ebuild_text


def version_from_release(cfg: PackageConfig, release: dict, asset: dict) -> str:
    if cfg.version_from_tag:
        tag = release.get("tag_name", "")
        if cfg.tag_strip_prefix and tag.startswith(cfg.tag_strip_prefix):
            tag = tag[len(cfg.tag_strip_prefix) :]
        if not tag:
            raise RuntimeError(f"Unable to parse version from tag for {cfg.package_name}")
        return portage_version(tag)

    rx = re.compile(cfg.asset_pattern)
    m = rx.match(asset["name"])
    if not m or "version" not in m.groupdict():
        raise RuntimeError(f"Asset pattern missing version capture for {cfg.package_name}")
    return portage_version(m.group("version"))


def update_package(root: Path, cfg: PackageConfig, dry_run: bool) -> bool:
    package_dir = root / cfg.directory

    if cfg.source == "github_tree":
        if not cfg.source_tree_path:
            raise RuntimeError(f"Missing source_tree_path for {cfg.package_name}")

        with tempfile.TemporaryDirectory() as td:
            staged_dir = Path(td) / cfg.package_name
            sync_github_directory(cfg.repo, cfg.source_tree_path, staged_dir)

            if package_dir.exists() and directories_equal(package_dir, staged_dir):
                print(f"[{cfg.package_name}] tree already mirrored")
                return False

            if dry_run:
                print(f"[{cfg.package_name}] would mirror {cfg.repo}/{cfg.source_tree_path}")
                return True

            if package_dir.exists():
                shutil.rmtree(package_dir)
            shutil.copytree(staged_dir, package_dir)

            print(f"[{cfg.package_name}] mirrored {cfg.repo}/{cfg.source_tree_path}")
            return True

    cur_ver, cur_ebuild = current_version(package_dir, cfg.package_name)
    ebuild_text = cur_ebuild.read_text(encoding="utf-8")
    ebuild_vars: dict[str, str] = {}
    distfiles: list[tuple[str, str]] = []

    if cfg.source == "github":
        release, asset = find_release(cfg)
        new_ver = version_from_release(cfg, release, asset)
        source_url = asset["browser_download_url"]
    elif cfg.source == "flathub":
        if not cfg.flathub_app_id:
            raise RuntimeError(f"Missing flathub_app_id for {cfg.package_name}")
        appstream = flathub_appstream_request(cfg.flathub_app_id)
        releases = appstream.get("releases", [])
        if not releases:
            raise RuntimeError(f"No releases found for {cfg.package_name}")

        newest = max(releases, key=lambda r: int(r.get("timestamp", 0)))
        new_ver = newest.get("version", "")
        if not new_ver:
            raise RuntimeError(f"Unable to parse Flathub version for {cfg.package_name}")
        if cfg.source_asset_name is None or cfg.source_download_url is None:
            raise RuntimeError(f"Missing source mapping for {cfg.package_name}")
        source_url = cfg.source_download_url(new_ver)
    elif cfg.source == "aur":
        aur_package = cfg.source_package or cfg.package_name
        pkgbuild_url = AUR_PKGBUILD.format(package=aur_package)
        pkgbuild_text = http_get_text(pkgbuild_url)
        new_ver = parse_pkgbuild_scalar(pkgbuild_text, "pkgver")
        if cfg.source_asset_name is None or cfg.source_download_url is None:
            raise RuntimeError(f"Missing source mapping for {cfg.package_name}")
        source_url = cfg.source_download_url(new_ver)
    elif cfg.source == "archlinux":
        pkgbuild_url = ARCHLINUX_PACKAGING_PKGBUILD.format(package=cfg.package_name)
        pkgbuild_text = http_get_text(pkgbuild_url)
        pkgver = parse_pkgbuild_scalar(pkgbuild_text, "pkgver")
        pkgrel = parse_pkgbuild_scalar(pkgbuild_text, "pkgrel")

        new_ver = f"{pkgver}.{pkgrel}"
        source_url = ARCHLINUX_SOURCE_ARCHIVE.format(
            package=cfg.package_name,
            pkgver=pkgver,
        )
    elif cfg.source == "custom":
        if cfg.resolver is None:
            raise RuntimeError(f"Missing resolver for {cfg.package_name}")
        resolved = cfg.resolver(ebuild_text)
        new_ver = resolved.version
        distfiles = resolved.distfiles
        ebuild_vars = resolved.ebuild_vars
    else:
        raise RuntimeError(f"Unsupported source '{cfg.source}' for {cfg.package_name}")

    if cfg.source != "custom":
        distfiles = [(cfg.distfile_name(new_ver), source_url)]
    if cfg.extra_distfiles is not None:
        distfiles = distfiles + cfg.extra_distfiles(new_ver)

    new_ebuild_name = f"{cfg.package_name}-{new_ver}.ebuild"
    new_ebuild = package_dir / new_ebuild_name

    new_text = set_ebuild_vars(ebuild_text, ebuild_vars)

    changed = new_ver != cur_ver or new_text != ebuild_text
    if new_ver != cur_ver:
        print(f"[{cfg.package_name}] version {cur_ver} -> {new_ver}")
    elif changed:
        print(f"[{cfg.package_name}] new build of {cur_ver}: {ebuild_vars}")
    else:
        print(f"[{cfg.package_name}] already at {cur_ver}; refreshing Manifest")

    if cfg.original_version is not None:
        warn_if_behind(cfg.package_name, [new_ver], cfg.original_version)

    problems = ebuild_problems(cfg.package_name, new_ver, new_text, distfiles)
    if problems and changed:
        # Keep a version that works over one that is known not to.
        raise RuntimeError(f"not updating to {new_ver}: {'; '.join(problems)}")
    for problem in problems:
        warn(cfg.package_name, problem)

    if dry_run:
        return changed

    if not changed and not cfg.refresh_distfiles and has_distfiles(package_dir, distfiles):
        refresh_local_digests(package_dir)
        return False

    # Always refresh Manifest to keep hashes valid if ebuild changed by hand.
    # Download everything first, so a failure leaves the package as it was.
    with ThreadPoolExecutor(max_workers=8) as pool:
        dist_lines = list(pool.map(lambda dist: dist_manifest_line(*dist), distfiles))

    if changed:
        cur_ebuild.unlink()
        new_ebuild.write_text(new_text, encoding="utf-8")
    write_manifest(package_dir, dist_lines)

    return changed


def warn_if_behind(
    package_name: str, versions: list[str], original_version: Callable[[], str]
) -> None:
    newest = max(versions, key=version_sort_key)
    try:
        original = original_version()
    except Exception as exc:
        # Only informative, so it must not hold back the update itself.
        warn(package_name, f"unable to check the original project: {exc}")
        return
    if version_sort_key(newest) < version_sort_key(original):
        warn(package_name, f"its source provides {newest}, but {original} is out upstream")


def check_mirrors(root: Path, selected: Callable[[str], bool]) -> None:
    """Notice when a mirrored package stops following the original project."""
    checks = {
        "firefox": (GENTOO_FIREFOX_PATH, lambda: firefox_version("LATEST_FIREFOX_VERSION")),
        "wine-cachyos": (NBDY_WINE_PATH, latest_wine_cachyos),
    }
    for name, (directory, original_version) in checks.items():
        if not selected(name):
            continue
        versions = [
            path.stem.removeprefix(f"{name}-") for path in (root / directory).glob("*.ebuild")
        ]
        warn_if_behind(name, versions, original_version)


def report_to_github(failures: list[tuple[str, str]]) -> None:
    """Show problems on the page of the workflow run instead of only in its log."""
    if os.getenv("GITHUB_ACTIONS") != "true":
        return
    lines = []
    for package_name, error in failures:
        print(f"::error title=Update failed::{package_name}: {error}")
        lines.append(f"- :x: **{package_name}**: {error}")
    for message in WARNINGS:
        print(f"::warning title=Needs attention::{message}")
        lines.append(f"- :warning: {message}")
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("\n".join(lines or ["Everything is up to date."]) + "\n")


def refresh_other_manifests(root: Path) -> None:
    """Fix the digests of packages without an updater rule after manual edits."""
    handled = {cfg.directory for cfg in CONFIGS} | {GENTOO_FIREFOX_PATH, NBDY_WINE_PATH}
    for manifest_path in sorted(root.glob("*/*/Manifest")):
        package_dir = manifest_path.parent
        if package_dir.relative_to(root).as_posix() in handled:
            continue
        before = manifest_path.read_bytes()
        refresh_local_digests(package_dir)
        if manifest_path.read_bytes() != before:
            print(f"[{package_dir.name}] refreshed stale Manifest")


def main() -> int:
    parser = argparse.ArgumentParser(description="Update overlay ebuilds and Manifests")
    parser.add_argument("--dry-run", action="store_true", help="Show actions only")
    parser.add_argument(
        "--only",
        action="append",
        metavar="PACKAGE",
        help="Only update this package, such as localsend-bin (can be repeated)",
    )
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    os.chdir(root)

    any_changed = False
    failures: list[tuple[str, str]] = []

    mirrors = {"firefox": update_firefox_source_mirror, "wine-cachyos": update_wine_cachyos_mirror}
    unknown = set(args.only or ()) - {cfg.package_name for cfg in CONFIGS} - set(mirrors)
    if unknown:
        parser.error(f"no updater rule for: {', '.join(sorted(unknown))}")

    def selected(package_name: str) -> bool:
        return not args.only or package_name in args.only

    for cfg in CONFIGS:
        if not selected(cfg.package_name):
            continue
        try:
            changed = update_package(root, cfg, args.dry_run)
            any_changed = any_changed or changed
        except Exception as exc:
            failures.append((cfg.package_name, str(exc)))
            print(f"[{cfg.package_name}] ERROR: {exc}")

    for mirror_name, update_mirror in mirrors.items():
        if not selected(mirror_name):
            continue
        try:
            any_changed = update_mirror(root, args.dry_run) or any_changed
        except Exception as exc:
            failures.append((mirror_name, str(exc)))
            print(f"[{mirror_name}] ERROR: {exc}")

    check_mirrors(root, selected)

    if not args.dry_run:
        refresh_other_manifests(root)

    print("\nUnmanaged package paths:")
    for path, reason in UNMANAGED_PACKAGES.items():
        print(f"- {path}: {reason}")

    if failures:
        print("\nPackage update failures:")
        for package_name, error in failures:
            print(f"- {package_name}: {error}")

    if WARNINGS:
        print("\nNeeds attention:")
        for message in WARNINGS:
            print(f"- {message}")
    report_to_github(failures)

    if args.dry_run:
        if failures:
            print("Dry-run complete with errors")
        else:
            print("Dry-run complete")
    elif any_changed:
        if failures:
            print("Updates applied with errors")
        else:
            print("Updates applied")
    else:
        if failures:
            print("No version bumps; manifests refreshed for successful packages only")
        else:
            print("No version bumps; manifests refreshed")

    # Updates that did work are still committed by the workflow.
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
