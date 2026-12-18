#!/usr/bin/env python3
"""Generate an AltStore/SideStore/LiveContainer source from apps.yaml."""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import os
import plistlib
import re
import struct
import sys
import tempfile
import time
import zipfile
import zlib
from pathlib import Path
from typing import Any

import requests
import yaml

API = "https://api.github.com"
ROOT = Path(__file__).resolve().parent.parent
APPS_FILE = ROOT / "apps.yaml"
SOURCE_FILE = ROOT / "source.json"
CHECKSUMS_FILE = ROOT / "checksums.json"
ICONS_DIR = ROOT / "icons"

REPO_SLUG = os.environ.get("SOURCE_REPOSITORY", "sleepingzhao/sideload-sources")
BRANCH = os.environ.get("SOURCE_BRANCH", "main")
RAW_BASE = f"https://raw.githubusercontent.com/{REPO_SLUG}/{BRANCH}"
USER_AGENT = f"{REPO_SLUG} source generator"

MAX_VERSIONS = 5
EXEMPT_ENTITLEMENTS = {"application-identifier", "com.apple.developer.team-identifier"}

UNSTABLE_RE = re.compile(
    r"(?i)(^|[^a-z])(alpha|beta|nightly|rc|preview|canary|snapshot|insider|experimental)([^a-z]|$)"
)
BLOCKED_RE = re.compile(r"(?i)\bdo not use\b")

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8"

DOWNLOADER = requests.Session()
DOWNLOADER.headers["User-Agent"] = USER_AGENT


class SkipApp(Exception):
    """The app cannot be included from official sources right now."""


class NoAsset(SkipApp):
    """The release has no IPA matching the configured pattern."""


class AmbiguousAsset(SkipApp):
    """The release has more than one IPA matching the configured pattern."""


class IntegrityError(Exception):
    """The same version was published with a different SHA-256."""


class GitHub:
    def __init__(self, token: str | None):
        self.token = token
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": USER_AGENT,
            }
        )
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def get(self, path: str, params: dict[str, Any] | None = None, *, allow_404: bool = False) -> Any:
        url = f"{API}{path}"
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                response = self.session.get(url, params=params, timeout=(15, 60))
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(2**attempt)
                    continue
                raise

            if response.status_code == 404 and allow_404:
                return None
            if response.status_code in (403, 429) and attempt < 2:
                try:
                    delay = int(response.headers.get("Retry-After", "5"))
                except ValueError:
                    delay = 5
                delay = min(max(delay, 1), 30)
                print(f"  GitHub rate limit hit, retrying in {delay}s")
                time.sleep(delay)
                continue
            if response.status_code >= 500 and attempt < 2:
                time.sleep(2**attempt)
                continue
            if response.status_code >= 400:
                raise RuntimeError(
                    f"GitHub API {response.status_code} for {path}: {response.text[:200]}"
                )
            return response.json()
        raise RuntimeError(f"GitHub API request failed for {path}: {last_error}")

    def download_asset(self, asset: dict[str, Any], destination: Path) -> tuple[str, int]:
        candidates: list[tuple[str, dict[str, str]]] = []
        if self.token and asset.get("url"):
            candidates.append(
                (
                    asset["url"],
                    {
                        "Accept": "application/octet-stream",
                        "Authorization": f"Bearer {self.token}",
                    },
                )
            )
        candidates.append(
            (asset["browser_download_url"], {"Accept": "application/octet-stream"})
        )

        last_error: requests.RequestException | None = None
        for index, (url, headers) in enumerate(candidates):
            try:
                return download_file(url, destination, headers)
            except requests.RequestException as exc:
                last_error = exc
                if index + 1 < len(candidates):
                    print(f"  download source failed ({exc}); trying fallback URL")
        assert last_error is not None
        raise last_error


def retry_delay(response: requests.Response | None, attempt: int) -> int:
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(max(int(retry_after), 1), 60)
            except ValueError:
                pass
        reset = response.headers.get("x-ratelimit-reset")
        if reset:
            try:
                wait = int(reset) - int(time.time())
                if 0 < wait <= 60:
                    return wait
            except ValueError:
                pass
    return min(2 ** (attempt + 1), 30)


def download_file(
    url: str,
    destination: Path,
    headers: dict[str, str] | None = None,
    attempts: int = 4,
) -> tuple[str, int]:
    for attempt in range(attempts):
        try:
            hasher = hashlib.sha256()
            size = 0
            with DOWNLOADER.get(
                url, headers=headers or {}, stream=True, timeout=(30, 300)
            ) as response:
                response.raise_for_status()
                with destination.open("wb") as handle:
                    for chunk in response.iter_content(1024 * 1024):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        hasher.update(chunk)
                        size += len(chunk)
            return hasher.hexdigest(), size
        except requests.RequestException as exc:
            response = getattr(exc, "response", None)
            retryable = (
                response is None
                or response.status_code in (403, 429)
                or response.status_code >= 500
            )
            if not retryable or attempt == attempts - 1:
                raise
            delay = retry_delay(response, attempt)
            print(f"  download failed ({exc}); retrying in {delay}s")
            time.sleep(delay)
    raise RuntimeError(f"download failed for {url}")


def download_bytes(url: str) -> bytes | None:
    try:
        response = DOWNLOADER.get(url, timeout=(15, 60))
        if response.ok and response.content:
            return response.content
    except requests.RequestException:
        pass
    return None


def release_allowed(release: dict[str, Any]) -> bool:
    if release.get("draft") or release.get("prerelease"):
        return False
    text = f"{release.get('tag_name', '')} {release.get('name', '')}"
    if UNSTABLE_RE.search(text) or BLOCKED_RE.search(text):
        return False
    return True


def pick_asset(release: dict[str, Any], pattern: str | None) -> dict[str, Any]:
    ipas = [
        asset
        for asset in (release.get("assets") or [])
        if (asset.get("name") or "").lower().endswith(".ipa")
    ]
    tag = release.get("tag_name", "?")
    if not ipas:
        raise NoAsset(f"release {tag} has no .ipa asset")

    if pattern:
        wanted = pattern.lower()
        matches = [asset for asset in ipas if fnmatch.fnmatchcase(asset["name"].lower(), wanted)]
        if not matches:
            raise NoAsset(
                f"release {tag} has no asset matching {pattern!r} "
                f"(found: {', '.join(a['name'] for a in ipas)})"
            )
    else:
        matches = ipas

    if len(matches) > 1:
        raise AmbiguousAsset(
            f"release {tag} has multiple matching IPA assets: "
            f"{', '.join(a['name'] for a in matches)}; set 'asset' in apps.yaml"
        )
    return matches[0]


def find_release(
    github: GitHub, repo: str, pattern: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    pool: list[dict[str, Any]] = []
    tried: set[Any] = set()

    def next_candidate() -> tuple[dict[str, Any], dict[str, Any]] | None:
        releases = []
        seen: set[Any] = set()
        for release in pool:
            key = release.get("id") or (release.get("tag_name"), release.get("published_at"))
            if key in seen:
                continue
            seen.add(key)
            if release_allowed(release):
                releases.append(release)
        releases.sort(key=lambda item: item.get("published_at") or "", reverse=True)
        for release in releases:
            key = release.get("id") or (release.get("tag_name"), release.get("published_at"))
            if key in tried:
                continue
            tried.add(key)
            try:
                return release, pick_asset(release, pattern)
            except NoAsset:
                continue
        return None

    latest = github.get(f"/repos/{repo}/releases/latest", allow_404=True)
    if latest:
        pool.append(latest)
    result = next_candidate()
    if result:
        return result

    for page in (1, 2, 3):
        batch = github.get(
            f"/repos/{repo}/releases", params={"per_page": 100, "page": page}
        )
        if not batch:
            break
        pool.extend(batch)
        result = next_candidate()
        if result:
            return result
        if len(batch) < 100:
            break

    raise SkipApp("no stable release with a matching IPA asset")


def macho_entitlements(data: bytes) -> dict[str, Any]:
    try:
        return _macho_entitlements(data) or {}
    except Exception:
        return {}


def _macho_entitlements(data: bytes) -> dict[str, Any]:
    if len(data) < 12:
        return {}

    if data[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
        count = struct.unpack(">I", data[4:8])[0]
        if count > 16:
            return {}
        slices = []
        for index in range(count):
            offset = 8 + index * 20
            if offset + 20 > len(data):
                return {}
            cpu_type, _, slice_offset, slice_size, _ = struct.unpack(
                ">IIIII", data[offset : offset + 20]
            )
            if slice_offset + slice_size <= len(data):
                slices.append((cpu_type, slice_offset, slice_size))
        for cpu_type, slice_offset, slice_size in slices:
            if cpu_type == 0x0100000C:
                return _macho_entitlements(data[slice_offset : slice_offset + slice_size])
        if slices:
            _, slice_offset, slice_size = slices[0]
            return _macho_entitlements(data[slice_offset : slice_offset + slice_size])
        return {}

    big_endian = False
    if data[:4] == b"\xcf\xfa\xed\xfe":
        is_64 = True
    elif data[:4] == b"\xce\xfa\xed\xfe":
        is_64 = False
    elif data[:4] == b"\xfe\xed\xfa\xcf":
        is_64, big_endian = True, True
    elif data[:4] == b"\xfe\xed\xfa\xce":
        is_64, big_endian = False, True
    else:
        return {}

    endian = ">" if big_endian else "<"
    command_count = struct.unpack(endian + "I", data[16:20])[0]
    offset = 32 if is_64 else 28
    for _ in range(min(command_count, 4096)):
        if offset + 8 > len(data):
            break
        command, command_size = struct.unpack(endian + "II", data[offset : offset + 8])
        if command == 0x1D and offset + 16 <= len(data):  # LC_CODE_SIGNATURE
            signature_offset, signature_size = struct.unpack(
                endian + "II", data[offset + 8 : offset + 16]
            )
            signature = data[signature_offset : signature_offset + signature_size]
            if len(signature) < 12:
                return {}
            magic, _, count = struct.unpack(">III", signature[:12])
            if magic != 0xFADE0CC0:
                return {}
            for index in range(count):
                entry_offset = 12 + index * 8
                if entry_offset + 8 > len(signature):
                    return {}
                blob_type, blob_offset = struct.unpack(
                    ">II", signature[entry_offset : entry_offset + 8]
                )
                if blob_type != 5:  # CSSLOT_ENTITLEMENTS
                    continue
                if blob_offset + 8 > len(signature):
                    return {}
                _, blob_length = struct.unpack(
                    ">II", signature[blob_offset : blob_offset + 8]
                )
                payload = signature[blob_offset + 8 : blob_offset + blob_length]
                try:
                    plist = plistlib.loads(payload)
                except Exception:
                    return {}
                return plist if isinstance(plist, dict) else {}
            return {}
        if command_size < 8:
            break
        offset += command_size
    return {}


def png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) >= 24 and data[:8] == PNG_SIGNATURE and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        return width, height
    return None


def decode_cgbi_png(data: bytes) -> bytes | None:
    """Convert an Apple CgBI (crushed) PNG to a standard RGBA PNG."""
    if len(data) < 20 or data[:8] != PNG_SIGNATURE:
        return None

    offset = 8
    header: bytes | None = None
    compressed = bytearray()
    crushed = False
    while offset + 8 <= len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        kind = data[offset + 4 : offset + 8]
        payload = data[offset + 8 : offset + 8 + length]
        offset += 12 + length
        if kind == b"CgBI":
            crushed = True
        elif kind == b"IHDR":
            header = payload
        elif kind == b"IDAT":
            compressed.extend(payload)
        elif kind == b"IEND":
            break

    if not crushed or header is None or not compressed or len(compressed) > 10 * 1024 * 1024:
        return None

    width, height, depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", header)
    if depth != 8 or color_type != 6 or interlace != 0:
        return None
    if width <= 0 or height <= 0 or width > 4096 or height > 4096:
        return None

    try:
        raw = zlib.decompressobj(-15).decompress(bytes(compressed))
    except zlib.error:
        return None

    stride = width * 4
    if len(raw) < height * (stride + 1):
        return None

    pixels = bytearray(height * stride)
    previous = bytearray(stride)
    position = 0
    for row in range(height):
        filter_type = raw[position]
        position += 1
        line = bytearray(raw[position : position + stride])
        position += stride
        if filter_type == 1:
            for index in range(4, stride):
                line[index] = (line[index] + line[index - 4]) & 0xFF
        elif filter_type == 2:
            for index in range(stride):
                line[index] = (line[index] + previous[index]) & 0xFF
        elif filter_type == 3:
            for index in range(stride):
                left = line[index - 4] if index >= 4 else 0
                line[index] = (line[index] + ((left + previous[index]) >> 1)) & 0xFF
        elif filter_type == 4:
            for index in range(stride):
                left = line[index - 4] if index >= 4 else 0
                up = previous[index]
                up_left = previous[index - 4] if index >= 4 else 0
                estimate = left + up - up_left
                pa, pb, pc = abs(estimate - left), abs(estimate - up), abs(estimate - up_left)
                predictor = left if (pa <= pb and pa <= pc) else (up if pb <= pc else up_left)
                line[index] = (line[index] + predictor) & 0xFF
        elif filter_type != 0:
            return None
        pixels[row * stride : (row + 1) * stride] = line
        previous = line

    rgba = bytearray(len(pixels))
    for index in range(0, len(pixels), 4):
        blue, green, red, alpha = pixels[index : index + 4]
        if 0 < alpha < 255:
            red = min(255, red * 255 // alpha)
            green = min(255, green * 255 // alpha)
            blue = min(255, blue * 255 // alpha)
        rgba[index] = red
        rgba[index + 1] = green
        rgba[index + 2] = blue
        rgba[index + 3] = alpha

    rows = bytearray()
    for row in range(height):
        rows.append(0)
        rows.extend(rgba[row * stride : (row + 1) * stride])
    png_header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        PNG_SIGNATURE
        + png_chunk(b"IHDR", png_header)
        + png_chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + png_chunk(b"IEND", b"")
    )


def normalize_png(data: bytes) -> tuple[bytes | None, int]:
    if not data.startswith(PNG_SIGNATURE):
        return None, 0
    if data[12:16] == b"IHDR":
        size = png_size(data)
        return (data, size[0] * size[1]) if size else (None, 0)
    converted = decode_cgbi_png(data)
    if not converted:
        return None, 0
    size = png_size(converted)
    return (converted, size[0] * size[1]) if size else (None, 0)


def extract_icon(
    archive: zipfile.ZipFile, prefix: str, info: dict[str, Any], names: set[str]
) -> bytes | None:
    bases: list[str] = []
    for key in ("CFBundleIcons", "CFBundleIcons~ipad"):
        icons = info.get(key) or {}
        primary = icons.get("CFBundlePrimaryIcon") or {}
        bases.extend(primary.get("CFBundleIconFiles") or [])

    candidates: list[str] = []
    for base in dict.fromkeys(bases):
        for suffix in ("@3x.png", "@2x.png", "@2x~ipad.png", "~ipad.png", ".png"):
            name = prefix + base + suffix
            if name in names:
                candidates.append(name)

    if not candidates:
        standard_name = re.compile(r"appicon\d+x\d+", re.IGNORECASE)
        for name in names:
            base_name = name.rsplit("/", 1)[-1]
            if (
                name.startswith(prefix)
                and "/" not in name[len(prefix) :]
                and base_name.lower().endswith(".png")
                and standard_name.search(base_name)
            ):
                candidates.append(name)

    if not candidates:
        for name in names:
            base_name = name.rsplit("/", 1)[-1].lower()
            if (
                name.startswith(prefix)
                and "/" not in name[len(prefix) :]
                and base_name in {"appicon.png", "appicon@2x.png", "appicon@3x.png"}
            ):
                candidates.append(name)

    best: tuple[int, bytes] | None = None
    for name in set(candidates):
        png, pixels = normalize_png(archive.read(name))
        if png and (best is None or pixels > best[0]):
            best = (pixels, png)
    return best[1] if best else None


def inspect_ipa(path: Path) -> tuple[dict[str, Any], dict[str, Any], bytes | None]:
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        app_dirs = sorted(
            {
                name.split("/")[1]
                for name in names
                if name.startswith("Payload/")
                and name.count("/") >= 2
                and name.split("/")[1].lower().endswith(".app")
            }
        )
        if not app_dirs:
            raise SkipApp("IPA does not contain a Payload/*.app bundle")

        prefix = f"Payload/{app_dirs[0]}/"
        try:
            info = plistlib.loads(archive.read(prefix + "Info.plist"))
        except (KeyError, plistlib.InvalidFileException) as exc:
            raise SkipApp(f"cannot read IPA Info.plist: {exc}") from None

        executable = info.get("CFBundleExecutable") or ""
        entitlements: dict[str, Any] = {}
        if executable and prefix + executable in names:
            entitlements = macho_entitlements(archive.read(prefix + executable))

        icon = extract_icon(archive, prefix, info, names)
        return info, entitlements, icon


def permission_block(info: dict[str, Any], entitlements: dict[str, Any]) -> dict[str, Any]:
    names = sorted({str(key) for key in entitlements} - EXEMPT_ENTITLEMENTS)
    privacy = {
        key: str(value).strip()
        for key, value in info.items()
        if key.endswith("UsageDescription") and isinstance(value, str) and value.strip()
    }
    return {"entitlements": names, "privacy": dict(sorted(privacy.items()))}


def appstore_icon(bundle_id: str) -> bytes | None:
    try:
        response = DOWNLOADER.get(
            "https://itunes.apple.com/lookup",
            params={"bundleId": bundle_id, "country": "us"},
            timeout=(10, 30),
        )
        if not response.ok:
            return None
        for item in response.json().get("results", []):
            if str(item.get("bundleId", "")).lower() != bundle_id.lower():
                continue
            artwork = item.get("artworkUrl512") or item.get("artworkUrl100")
            if artwork:
                return download_bytes(artwork)
    except (requests.RequestException, ValueError):
        pass
    return None


def save_icon(slug: str, data: bytes) -> str:
    if data.startswith(PNG_SIGNATURE):
        extension = ".png"
    elif data.startswith(JPEG_SIGNATURE):
        extension = ".jpg"
    else:
        raise ValueError("icon is neither PNG nor JPEG")

    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    destination = ICONS_DIR / f"{slug}{extension}"
    if not destination.exists() or destination.read_bytes() != data:
        destination.write_bytes(data)
    for other in ICONS_DIR.glob(f"{slug}.*"):
        if other != destination:
            other.unlink()
    return f"{RAW_BASE}/icons/{destination.name}"


def existing_icon_url(slug: str) -> str | None:
    for extension in (".png", ".jpg"):
        path = ICONS_DIR / f"{slug}{extension}"
        if path.exists():
            return f"{RAW_BASE}/icons/{path.name}"
    return None


def resolve_icon(
    slug: str, cfg: dict[str, Any], icon_bytes: bytes | None, bundle_id: str, owner: str
) -> str | None:
    if cfg.get("icon"):
        data = download_bytes(cfg["icon"])
        if data:
            return save_icon(slug, data)
    if icon_bytes:
        return save_icon(slug, icon_bytes)
    data = appstore_icon(bundle_id)
    if data:
        return save_icon(slug, data)
    return avatar_icon(slug, owner)


def resolve_icon_without_ipa(
    slug: str, cfg: dict[str, Any], bundle_id: str, owner: str
) -> str | None:
    if cfg.get("icon"):
        data = download_bytes(cfg["icon"])
        if data:
            return save_icon(slug, data)
    existing = existing_icon_url(slug)
    if existing:
        return existing
    data = appstore_icon(bundle_id) if bundle_id else None
    if data:
        return save_icon(slug, data)
    return avatar_icon(slug, owner)


def avatar_icon(slug: str, owner: str) -> str | None:
    data = download_bytes(f"https://github.com/{owner}.png?size=460")
    if not data:
        return None
    try:
        return save_icon(slug, data)
    except ValueError:
        return None


def build_entry_from_existing(
    existing: dict[str, Any],
    cfg: dict[str, Any],
    owner: str,
    description: str,
    icon_url: str | None,
) -> dict[str, Any]:
    entry = copy.deepcopy(existing)
    entry["name"] = cfg.get("name") or entry.get("name") or cfg["repo"].split("/")[1]
    entry["developerName"] = cfg.get("developer") or owner
    if cfg.get("subtitle"):
        entry["subtitle"] = cfg["subtitle"]
    if description:
        entry["localizedDescription"] = description
    entry["category"] = cfg.get("category") or entry.get("category") or "utilities"
    if icon_url:
        entry["iconURL"] = icon_url
    entry.setdefault("screenshots", [])
    entry.setdefault("appPermissions", {"entitlements": [], "privacy": {}})
    entry.setdefault("versions", [])
    return entry


def asset_unchanged(
    previous_checksum: dict[str, Any], asset: dict[str, Any], digest: str
) -> bool:
    if previous_checksum.get("assetName") != asset["name"]:
        return False
    previous_sha = (previous_checksum.get("sha256") or "").lower()
    if digest:
        return digest == f"sha256:{previous_sha}"
    return (
        previous_checksum.get("assetId") == asset.get("id")
        and previous_checksum.get("assetUpdatedAt") == (asset.get("updated_at") or "")
        and previous_checksum.get("size") == asset.get("size")
    )


def process_app(
    github: GitHub,
    cfg: dict[str, Any],
    previous_checksum: dict[str, Any] | None,
    existing_by_bundle: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    repo = cfg["repo"]
    slug = cfg["slug"]
    print(f"- {repo}")

    meta = github.get(f"/repos/{repo}")
    owner = meta["owner"]["login"]
    description = (meta.get("description") or "").strip()
    release, asset = find_release(github, repo, cfg.get("asset"))
    print(f"  release {release.get('tag_name')} / asset {asset['name']}")

    digest = (asset.get("digest") or "").lower()
    previous_sha = ((previous_checksum or {}).get("sha256") or "").lower()
    existing = None
    if previous_checksum:
        existing = existing_by_bundle.get(previous_checksum.get("bundleIdentifier", ""))

    if previous_checksum and existing and asset_unchanged(previous_checksum, asset, digest):
        icon_url = resolve_icon_without_ipa(
            slug, cfg, previous_checksum.get("bundleIdentifier", ""), owner
        )
        entry = build_entry_from_existing(existing, cfg, owner, description, icon_url)
        for old_version in entry.get("versions", []):
            if old_version.get("version") == previous_checksum.get("version"):
                old_version["downloadURL"] = asset["browser_download_url"]
        checksum = dict(previous_checksum)
        checksum["downloadURL"] = asset["browser_download_url"]
        checksum["releaseTag"] = release.get("tag_name") or ""
        checksum["releaseDate"] = release.get("published_at") or ""
        checksum["assetId"] = asset.get("id")
        checksum["assetUpdatedAt"] = asset.get("updated_at") or ""
        print("  unchanged (sha256 matches)" if digest else "  unchanged (asset metadata matches)")
        return entry, checksum, False

    url = asset["browser_download_url"]
    temporary = tempfile.NamedTemporaryFile(prefix=f"{slug}-", suffix=".ipa", delete=False)
    temporary.close()
    temporary_path = Path(temporary.name)
    try:
        print(f"  downloading {url}")
        sha256, size = github.download_asset(asset, temporary_path)
        if digest and digest != f"sha256:{sha256}":
            raise IntegrityError(
                f"GitHub reports {digest} but the downloaded file is sha256:{sha256}"
            )

        info, entitlements, icon_bytes = inspect_ipa(temporary_path)
    finally:
        temporary_path.unlink(missing_ok=True)

    bundle_id = str(info.get("CFBundleIdentifier") or "").strip()
    version = str(info.get("CFBundleShortVersionString") or "").strip()
    build_version = str(info.get("CFBundleVersion") or version).strip()
    if not bundle_id or not version:
        raise SkipApp("IPA is missing CFBundleIdentifier or CFBundleShortVersionString")

    existing = existing_by_bundle.get(bundle_id)
    release_tag = release.get("tag_name") or ""
    same_version = (
        previous_checksum is not None
        and previous_checksum.get("version") == version
        and previous_checksum.get("buildVersion") == build_version
    )
    if same_version and previous_sha and previous_sha != sha256:
        if previous_checksum.get("releaseTag") == release_tag:
            raise IntegrityError(
                f"version {version} (build {build_version}) in release {release_tag} "
                f"was previously published as sha256:{previous_sha}, "
                f"but now has sha256:{sha256}"
            )
        print(
            f"  release {release_tag} keeps version {version} (build {build_version}) "
            f"but has new content; updating"
        )

    icon_url = resolve_icon(slug, cfg, icon_bytes, bundle_id, owner)
    if not icon_url:
        raise SkipApp("could not resolve an app icon")

    version_entry: dict[str, Any] = {
        "version": version,
        "buildVersion": build_version,
        "date": release.get("published_at") or "",
        "localizedDescription": (release.get("body") or "").strip()
        or "No release notes provided.",
        "downloadURL": url,
        "size": size,
        "sha256": sha256,
    }
    min_os = info.get("MinimumOSVersion")
    if min_os:
        version_entry["minOSVersion"] = str(min_os)

    versions = [version_entry]
    if existing:
        versions.extend(
            old for old in existing.get("versions", []) if old.get("version") != version
        )
    versions = versions[:MAX_VERSIONS]

    name = (
        cfg.get("name")
        or info.get("CFBundleDisplayName")
        or info.get("CFBundleName")
        or repo.split("/")[1]
    )
    entry: dict[str, Any] = {
        "name": str(name),
        "bundleIdentifier": bundle_id,
        "developerName": cfg.get("developer") or owner,
    }
    subtitle = (cfg.get("subtitle") or "").strip()
    if subtitle:
        entry["subtitle"] = subtitle
    entry.update(
        {
            "localizedDescription": description or f"Official releases from {repo}.",
            "iconURL": icon_url,
            "category": cfg.get("category", "utilities"),
            "screenshots": [],
            "versions": versions,
            "appPermissions": permission_block(info, entitlements),
        }
    )

    checksum = {
        "bundleIdentifier": bundle_id,
        "version": version,
        "buildVersion": build_version,
        "sha256": sha256,
        "size": size,
        "assetName": asset["name"],
        "assetId": asset.get("id"),
        "assetUpdatedAt": asset.get("updated_at") or "",
        "downloadURL": url,
        "releaseTag": release.get("tag_name") or "",
        "releaseDate": release.get("published_at") or "",
    }
    return entry, checksum, True


def load_json(path: Path) -> Any:
    if not path.exists():
        return None
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path: Path, value: Any) -> bool:
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def validate_config(app_configs: list[dict[str, Any]]) -> None:
    repos: set[str] = set()
    slugs: set[str] = set()
    for cfg in app_configs:
        repo = cfg.get("repo") or ""
        slug = cfg.get("slug") or ""
        if "/" not in repo:
            raise SystemExit(f"invalid repo in apps.yaml: {repo!r}")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
            raise SystemExit(f"invalid slug in apps.yaml: {slug!r}")
        if slug == "source":
            raise SystemExit("slug 'source' is reserved for the source icon")
        if repo in repos:
            raise SystemExit(f"duplicate repo in apps.yaml: {repo}")
        if slug in slugs:
            raise SystemExit(f"duplicate slug in apps.yaml: {slug}")
        repos.add(repo)
        slugs.add(slug)


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        return (37, 99, 235)
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))  # type: ignore[return-value]


def png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def make_gradient_png(top: tuple[int, int, int], size: int = 512) -> bytes:
    bottom = (15, 23, 42)
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            ratio = (x + y) / (2 * (size - 1))
            rows.extend(
                (
                    int(top[0] + (bottom[0] - top[0]) * ratio),
                    int(top[1] + (bottom[1] - top[1]) * ratio),
                    int(top[2] + (bottom[2] - top[2]) * ratio),
                )
            )
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        PNG_SIGNATURE
        + png_chunk(b"IHDR", header)
        + png_chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + png_chunk(b"IEND", b"")
    )


def ensure_source_icon(tint: str) -> None:
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    path = ICONS_DIR / "source.png"
    if path.exists():
        return
    path.write_bytes(make_gradient_png(hex_to_rgb(tint)))


def main() -> int:
    config = yaml.safe_load(APPS_FILE.read_text(encoding="utf-8"))
    source_config = config["source"]
    app_configs = config["apps"]
    validate_config(app_configs)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        print("warning: no GITHUB_TOKEN/GH_TOKEN, using unauthenticated API limits")

    github = GitHub(token)
    existing_source = load_json(SOURCE_FILE) or {}
    existing_by_bundle = {
        app["bundleIdentifier"]: app
        for app in existing_source.get("apps", [])
        if app.get("bundleIdentifier")
    }
    previous = load_json(CHECKSUMS_FILE) or {}
    previous_apps = previous.get("apps", {})

    checksums: dict[str, Any] = {"apps": {}, "skipped": {}}
    apps: list[dict[str, Any]] = []
    alerts: list[str] = []
    errors: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    skipped: list[str] = []

    for cfg in app_configs:
        repo = cfg["repo"]
        previous_checksum = previous_apps.get(repo)
        existing = None
        if previous_checksum:
            existing = existing_by_bundle.get(previous_checksum.get("bundleIdentifier", ""))
        try:
            entry, checksum, changed = process_app(
                github, cfg, previous_checksum, existing_by_bundle
            )
        except IntegrityError as exc:
            message = f"{repo}: {exc}"
            alerts.append(message)
            print(f"  INTEGRITY ALERT: {exc}")
            if previous_checksum:
                checksums["apps"][repo] = previous_checksum
            if previous_checksum and existing:
                apps.append(existing)
                print("  keeping last known good entry")
            continue
        except SkipApp as exc:
            reason = str(exc)
            skipped.append(f"{repo}: {reason}")
            checksums["skipped"][repo] = {
                "reason": reason,
                "keptPrevious": bool(previous_checksum and existing),
            }
            print(f"  skipped: {reason}")
            if previous_checksum:
                checksums["apps"][repo] = previous_checksum
            if previous_checksum and existing:
                apps.append(existing)
                print("  keeping last known good entry")
            continue
        except Exception as exc:
            message = f"{repo}: {type(exc).__name__}: {exc}"
            errors.append(message)
            print(f"  ERROR: {type(exc).__name__}: {exc}")
            if previous_checksum:
                checksums["apps"][repo] = previous_checksum
            if previous_checksum and existing:
                apps.append(existing)
                print("  keeping last known good entry")
            continue

        apps.append(entry)
        checksums["apps"][repo] = checksum
        previous_entry = existing_by_bundle.get(entry["bundleIdentifier"])
        changed = (
            previous_entry is None
            or entry != previous_entry
            or checksum != previous_checksum
        )
        (updated if changed else unchanged).append(f"{entry['name']} {checksum['version']}")
        existing_by_bundle[entry["bundleIdentifier"]] = entry

    bundle_ids = [app["bundleIdentifier"] for app in apps]
    if len(bundle_ids) != len(set(bundle_ids)):
        duplicate = next(item for item in bundle_ids if bundle_ids.count(item) > 1)
        errors.append(f"duplicate bundleIdentifier in generated source: {duplicate}")

    ensure_source_icon(source_config.get("tintColor", "#2563EB"))

    used_icons = {"source.png"}
    for app in apps:
        icon_url = app.get("iconURL") or ""
        if icon_url:
            used_icons.add(icon_url.rsplit("/", 1)[-1])

    for path in ICONS_DIR.iterdir():
        if path.is_file() and path.name not in used_icons:
            path.unlink()

    source = {
        "name": source_config["name"],
        "identifier": source_config["identifier"],
        "subtitle": source_config.get("subtitle", ""),
        "description": source_config.get("description", "").strip(),
        "iconURL": f"{RAW_BASE}/icons/source.png",
        "website": source_config.get("website", ""),
        "tintColor": source_config.get("tintColor", "#2563EB"),
        "apps": apps,
        "news": [],
    }

    source_changed = write_json(SOURCE_FILE, source)
    checksums_changed = write_json(CHECKSUMS_FILE, checksums)

    print()
    print(f"updated:   {', '.join(updated) if updated else '-'}")
    print(f"unchanged: {', '.join(unchanged) if unchanged else '-'}")
    if skipped:
        print(f"skipped:   {'; '.join(skipped)}")
    print(
        f"files: source.json {'changed' if source_changed else 'unchanged'}, "
        f"checksums.json {'changed' if checksums_changed else 'unchanged'}, "
        f"{len(apps)} app(s)"
    )

    for message in alerts:
        print(f"::error title=Integrity alert::{message}")
    for message in errors:
        print(f"::error title=Update error::{message}")

    if alerts or errors:
        print(f"FAILED: {len(alerts)} integrity alert(s), {len(errors)} error(s)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
