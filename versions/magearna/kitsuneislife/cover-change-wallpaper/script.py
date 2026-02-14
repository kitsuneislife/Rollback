#!/usr/bin/env python3
"""Monolithic script to watch Spotify track changes and apply recolored wallpapers.

Behavior:
- Prefer MPRIS event subscription (if dbus-next available). Otherwise, poll every POLL_INTERVAL seconds.
- On track change: get cover -> extract dominant color -> select pattern -> recolor -> cache -> apply via WALLPAPER_CMD
"""
from __future__ import annotations

import argparse
import logging
import os
import random
import shlex
import subprocess
import sys
import time
import threading
from pathlib import Path
from typing import Callable, List, Optional, Tuple

# ensure project root on path so we can import our modules
PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

# load .env
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / '.env')
except Exception:
    pass

# ---- Inlined fetch_cover functionality (so this script is monolithic) ----
import json
import hashlib
import shutil
from urllib.parse import urlparse
import requests
import asyncio
import concurrent.futures
from PIL import Image, ImageOps
import colorsys

# small config for in-module fetch
TIMEOUT = int(os.environ.get('TIMEOUT', '10'))
# index file path is derived from CACHE_DIR at runtime


def ensure_cache_dir():
    for d in (CACHE_DIR, COVERS_DIR, WALLPAPERS_DIR):
        d.mkdir(parents=True, exist_ok=True)
    idx_path = CACHE_DIR / 'index.json'
    if not idx_path.exists():
        idx_path.write_text(json.dumps({}))


def load_index():
    try:
        idx_path = CACHE_DIR / 'index.json'
        return json.loads(idx_path.read_text())
    except Exception:
        return {}


def save_index(idx):
    idx_path = CACHE_DIR / 'index.json'
    idx_path.write_text(json.dumps(idx, indent=2))


def track_hash(metadata: dict) -> str:
    title = metadata.get('xesam:title', '')
    artist = ','.join(metadata.get('xesam:artist', [])) if metadata.get('xesam:artist') else ''
    album = metadata.get('xesam:album', '')
    s = f"{title}|{artist}|{album}"
    return hashlib.sha1(s.encode('utf-8')).hexdigest()


async def get_metadata_mpris() -> Optional[dict]:
    try:
        from dbus_next.aio import MessageBus
        from dbus_next import BusType
    except Exception as e:
        logger.debug('dbus-next not available: %s', e)
        return None
    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
        service = 'org.mpris.MediaPlayer2.spotify'
        try:
            introspect = await bus.introspect(service, '/org/mpris/MediaPlayer2')
            proxy = bus.get_proxy_object(service, '/org/mpris/MediaPlayer2', introspect)
            props = proxy.get_interface('org.freedesktop.DBus.Properties')
            metadata = await props.get_async('org.mpris.MediaPlayer2.Player', 'Metadata')
            return {k: v for k, v in metadata.items()}
        except Exception:
            logger.debug('Direct MPRIS spotify service not available, trying player list')
            introspect = await bus.introspect('org.freedesktop.DBus', '/org/freedesktop/DBus')
            proxy = bus.get_proxy_object('org.freedesktop.DBus', '/org/freedesktop/DBus', introspect)
            dbus_iface = proxy.get_interface('org.freedesktop.DBus')
            names = await dbus_iface.ListNames()
            candidates = [n for n in names if n.startswith('org.mpris.MediaPlayer2.')]
            for c in candidates:
                try:
                    introspect = await bus.introspect(c, '/org/mpris/MediaPlayer2')
                    proxy = bus.get_proxy_object(c, '/org/mpris/MediaPlayer2', introspect)
                    props = proxy.get_interface('org.freedesktop.DBus.Properties')
                    identity = await props.GetAsync('org.mpris.MediaPlayer2', 'Identity')
                    if 'Spotify' in str(identity):
                        m = await props.GetAsync('org.mpris.MediaPlayer2.Player', 'Metadata')
                        return {k: v for k, v in m.items()}
                except Exception:
                    continue
    except Exception as e:
        logger.debug('MPRIS error: %s', e)
    return None


def get_metadata_playerctl() -> Optional[dict]:
    try:
        out = subprocess.check_output(['playerctl', '-p', 'spotify', 'metadata', '--format', '{{mpris:artUrl}}'], stderr=subprocess.DEVNULL)
        art = out.decode().strip()
        if art:
            def pc(fmt):
                try:
                    return subprocess.check_output(['playerctl', '-p', 'spotify', 'metadata', '--format', fmt], stderr=subprocess.DEVNULL).decode().strip()
                except Exception:
                    return ''
            title = pc('{{xesam:title}}')
            artist = pc('{{xesam:artist}}')
            album = pc('{{xesam:album}}')
            return {'mpris:artUrl': art, 'xesam:title': title, 'xesam:artist': [artist] if artist else [], 'xesam:album': album}
    except Exception:
        return None


def download_image(url: str, dest: Path) -> Optional[Path]:
    logger.info('Downloading %s -> %s', url, dest)
    parsed = urlparse(url)
    try:
        if parsed.scheme == 'file':
            src = Path(parsed.path)
            if src.exists():
                shutil.copy(src, dest)
                return dest
            return None
        elif parsed.scheme in ('http', 'https'):
            r = requests.get(url, timeout=TIMEOUT)
            r.raise_for_status()
            dest.write_bytes(r.content)
            try:
                img = Image.open(dest)
                rgb = img.convert('RGB')
                jpg = dest.with_suffix('.jpg')
                rgb.save(jpg, format='JPEG', quality=85)
                try:
                    dest.unlink()
                except Exception:
                    pass
                return jpg
            except Exception:
                return dest
    except Exception as e:
        logger.debug('download error: %s', e)
    return None


def save_to_cache(metadata: dict, src_path: Path) -> Path:
    ensure_cache_dir()
    idx = load_index()
    key = track_hash(metadata)
    dst = COVERS_DIR / f"{key}{src_path.suffix or '.jpg'}"
    shutil.copy(src_path, dst)
    idx[key] = {'path': str(dst), 'timestamp': time.time(), 'title': metadata.get('xesam:title'), 'artist': metadata.get('xesam:artist'), 'album': metadata.get('xesam:album')}
    prune_cache(idx)
    save_index(idx)
    return dst


def prune_cache(idx: dict):
    now = time.time()
    removed = 0
    for k, v in list(idx.items()):
        if now - v.get('timestamp', 0) > EXPIRE_DAYS * 86400:
            p = Path(v.get('path'))
            if p.exists():
                p.unlink()
            idx.pop(k, None)
            removed += 1
    if removed:
        logger.info('Pruned %d expired cache entries', removed)


def get_last_cached() -> Optional[Path]:
    ensure_cache_dir()
    idx = load_index()
    if not idx:
        return None
    k, v = max(idx.items(), key=lambda it: it[1].get('timestamp', 0))
    p = Path(v.get('path'))
    return p if p.exists() else None


def get_cover_for_current_track(force: bool = False, cache_dir: Optional[str] = None) -> Optional[Path]:
    global COVERS_DIR, INDEX_FILE
    if cache_dir:
        COVERS_DIR = Path(cache_dir).expanduser()
        # index remains under CACHE_DIR

    metadata = None
    try:
        metadata = asyncio.run(get_metadata_mpris())
    except Exception:
        metadata = None
    if not metadata:
        metadata = get_metadata_playerctl()
    if not metadata:
        return get_last_cached()
    art = metadata.get('mpris:artUrl') or metadata.get('mpris:arturl') or metadata.get('xesam:artUrl')
    if not art:
        return get_last_cached()
    key = track_hash(metadata)
    ensure_cache_dir()
    idx = load_index()
    entry = idx.get(key)
    if entry and not force:
        p = Path(entry['path'])
        if p.exists():
            entry['timestamp'] = time.time()
            save_index(idx)
            return p
    tmp = COVERS_DIR / f'tmp_{key}'
    saved = download_image(art, tmp)
    if saved:
        dst = save_to_cache(metadata, saved)
        return dst
    return get_last_cached()


# ---- Inlined recolor & color utilities (monolithic) ----

def hex_to_rgb(hexcode: str) -> Tuple[int, int, int]:
    h = hexcode.lstrip('#')
    if len(h) == 3:
        h = ''.join(ch*2 for ch in h)
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))


def rgb_to_h_degrees(rgb: Tuple[int, int, int]) -> float:
    r, g, b = [c / 255.0 for c in rgb]
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    return h * 360.0


def mean_hue_from_channel(h_channel) -> int:
    hist = h_channel.histogram()
    total = sum(hist)
    if total == 0:
        return 0
    import math
    sx = 0.0
    sy = 0.0
    for i, count in enumerate(hist):
        angle = (i / 256.0) * 2 * math.pi
        sx += math.cos(angle) * count
        sy += math.sin(angle) * count
    mean_angle = math.atan2(sy, sx)
    if mean_angle < 0:
        mean_angle += 2 * math.pi
    mean_h = mean_angle / (2 * math.pi) * 256.0
    return int(mean_h)


def hue_shift_image(im: Image.Image, target_rgb: Tuple[int, int, int], saturation_scale: float | None = None, strength: float = 1.0) -> Image.Image:
    alpha = None
    if im.mode == 'RGBA':
        r, g, b, a = im.split()
        alpha = a
        base = Image.merge('RGB', (r, g, b))
    else:
        base = im.convert('RGB')
    hsv = base.convert('HSV')
    h, s, v = hsv.split()

    source_mean = mean_hue_from_channel(h)
    target_h = int(round((rgb_to_h_degrees(target_rgb) / 360.0) * 255.0))
    delta = (target_h - source_mean) % 256

    def shift_func(p):
        return (p + delta) % 256

    h2 = h.point(shift_func)

    if saturation_scale is None:
        hist_s = s.histogram()
        total = sum(hist_s) or 1
        mean_s = sum(i * cnt for i, cnt in enumerate(hist_s)) / total
        tr, tg, tb = [c / 255.0 for c in target_rgb]
        _, ts, _ = colorsys.rgb_to_hsv(tr, tg, tb)
        target_s = ts * 255.0
        if mean_s > 0:
            scale = min(4.0, max(0.25, (target_s / mean_s)))
        else:
            scale = 1.0
    else:
        scale = float(saturation_scale)

    def sat_func(p):
        val = int(p * scale)
        return 255 if val > 255 else val

    s2 = s.point(sat_func)

    merged = Image.merge('HSV', (h2, s2, v)).convert('RGB')
    if 0.0 < strength < 1.0:
        merged = Image.blend(base, merged, strength)

    if alpha is not None:
        merged.putalpha(alpha)
    return merged


def tint_image(im: Image.Image, target_rgb: Tuple[int, int, int], strength: float = 1.0) -> Image.Image:
    alpha = None
    if im.mode == 'RGBA':
        r, g, b, a = im.split()
        alpha = a
        base = Image.merge('RGB', (r, g, b))
    else:
        base = im.convert('RGB')
    L = base.convert('L')
    target_hex = '#%02x%02x%02x' % target_rgb
    colored = ImageOps.colorize(L, black="#000000", white=target_hex).convert('RGB')
    if 0.0 < strength < 1.0:
        out = Image.blend(base, colored, strength)
    else:
        out = colored
    if alpha is not None:
        out.putalpha(alpha)
    return out


def recolor_save(pattern_path: str, target_hex: str, method: str, saturation_scale: float | None, strength: float, out_path: str) -> str:
    inp = Path(pattern_path)
    im = Image.open(inp).convert('RGBA')
    target_rgb = hex_to_rgb(target_hex)

    # Optionally brighten very dark target colors (useful for `tint`)
    if method == 'tint' and BRIGHTEN_DARK_COLORS:
        target_rgb = brighten_dark_color(target_rgb)

    if method == 'hue_shift':
        out_img = hue_shift_image(im, target_rgb, saturation_scale=saturation_scale, strength=strength)
    else:
        out_img = tint_image(im, target_rgb, strength=strength)
    outp = Path(out_path)
    outp.parent.mkdir(parents=True, exist_ok=True)
    out_img.save(outp)
    return str(outp)


def rgb_to_hex(rgb: Tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb)


def perceived_luminance(rgb: Tuple[int, int, int]) -> float:
    """Perceived luminance (0..1) using Rec. 709 coefficients."""
    r, g, b = [c / 255.0 for c in rgb]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def brighten_dark_color(rgb: Tuple[int, int, int]) -> Tuple[int, int, int]:
    """Brighten a color if its perceived luminance is below the configured minimum.

    Two modes are supported:
      - 'blend' (default): blend the color with white until perceived luminance >= min (capped by BRIGHTEN_MAX_BLEND).
      - 'scale' (legacy): scale channels multiplicatively up to BRIGHTEN_MAX_SCALE.
    Blending preserves hue and saturation more naturally and avoids clipping artifacts.
    """
    if not BRIGHTEN_DARK_COLORS:
        return rgb
    y = perceived_luminance(rgb)
    if y >= BRIGHTEN_MIN_LUMINANCE or y <= 0:
        return rgb

    if BRIGHTEN_MODE == 'blend':
        # Solve for blend t in new = (1-t)*rgb + t*white such that perceived_luminance(new) >= target
        # luminance(white) == 1, so luminance(new) = (1-t)*y + t*1 => t >= (min - y) / (1 - y)
        denom = (1.0 - y)
        if denom <= 1e-9:
            return rgb
        t_req = (BRIGHTEN_MIN_LUMINANCE - y) / denom
        t = max(0.0, min(t_req, BRIGHTEN_MAX_BLEND))
        if t <= 1e-6:
            return rgb
        r = min(255, int(round((1 - t) * rgb[0] + t * 255)))
        g = min(255, int(round((1 - t) * rgb[1] + t * 255)))
        b = min(255, int(round((1 - t) * rgb[2] + t * 255)))
        try:
            logger.debug('Brightened color %s -> %s (lum %.3f -> %.3f, blend %.3f)', rgb_to_hex(rgb), rgb_to_hex((r, g, b)), y, perceived_luminance((r, g, b)), t)
        except Exception:
            pass
        return (r, g, b)

    # fallback to legacy scale behaviour
    scale = min(BRIGHTEN_MAX_SCALE, BRIGHTEN_MIN_LUMINANCE / (y if y > 1e-6 else 1e-6))
    r = min(255, int(round(rgb[0] * scale)))
    g = min(255, int(round(rgb[1] * scale)))
    b = min(255, int(round(rgb[2] * scale)))
    try:
        logger.debug('Brightened color %s -> %s (lum %.3f -> %.3f, scale %.3f)', rgb_to_hex(rgb), rgb_to_hex((r, g, b)), y, perceived_luminance((r, g, b)), scale)
    except Exception:
        pass
    return (r, g, b)


def dominant_color(img: Image.Image, palette_size: int = 6, sample_size: int = 64) -> Tuple[int, int, int]:
    s = max(4, int(sample_size))
    small = img.convert('RGBA').resize((s, s), resample=Image.BILINEAR)
    bg = Image.new('RGBA', small.size, (255, 255, 255, 255))
    composed = Image.alpha_composite(bg, small).convert('RGB')
    paletted = composed.convert('P', palette=Image.ADAPTIVE, colors=palette_size)
    colors = paletted.getcolors(s * s)
    if not colors:
        return (255, 255, 255)
    palette = paletted.getpalette()

    # Build a list of candidate colors with counts and computed saturation/luminance
    candidates = []  # tuples: (count, idx, (r,g,b), sat, lum)
    for count, idx in colors:
        r = palette[idx * 3]
        g = palette[idx * 3 + 1]
        b = palette[idx * 3 + 2]
        rr, gg, bb = r / 255.0, g / 255.0, b / 255.0
        try:
            _, sat, val = colorsys.rgb_to_hsv(rr, gg, bb)
            lum = perceived_luminance((r, g, b))
        except Exception:
            sat = 0.0
            lum = 0.0
        candidates.append((int(count), int(idx), (r, g, b), float(sat), float(lum)))

    # Default behavior: pick highest count unless prefer_saturated is active
    if not PREFER_SATURATED:
        best = max(candidates, key=lambda t: t[0])
        try:
            logger.debug('dominant_color chosen %s by count', rgb_to_hex(best[2]))
        except Exception:
            pass
        return best[2]

    # When preferring saturated colors, there are several modes
    mode = PREFER_SATURATED_MODE.lower()
    if mode == 'topk':
        # choose the most saturated color among the top-K frequent colors
        k = max(1, min(len(candidates), SATURATION_TOPK))
        topk = sorted(candidates, key=lambda t: t[0], reverse=True)[:k]
        best = max(topk, key=lambda t: t[3])  # highest saturation
        reason = f'topk (k={k})'
    elif mode == 'min_sat':
        # choose the most frequent color whose saturation >= SATURATION_MIN
        filtered = [c for c in candidates if c[3] >= SATURATION_MIN]
        if filtered:
            best = max(filtered, key=lambda t: t[0])
            reason = f'min_sat (>= {SATURATION_MIN:.2f})'
        else:
            best = max(candidates, key=lambda t: t[0])
            reason = 'fallback-count'
    else:
        # 'score' mode (or unknown): score = count * (1 + SATURATION_WEIGHT * sat**power)
        best_score = -1.0
        best = None
        for count, idx, rgb, sat, lum in candidates:
            score = float(count) * (1.0 + SATURATION_WEIGHT * (sat ** SATURATION_POWER))
            if score > best_score:
                best_score = score
                best = (count, idx, rgb, sat, lum)
        reason = f'score (weight={SATURATION_WEIGHT}, power={SATURATION_POWER})'
        if best is None:
            best = max(candidates, key=lambda t: t[0])
            reason = 'fallback-count'

    try:
        logger.debug('dominant_color chosen %s by %s', rgb_to_hex(best[2] if len(best) > 2 else best[2]), reason)
    except Exception:
        pass
    return best[2] if len(best) > 2 else best[2]


# EXECUTOR will be created after config variables are loaded (below)


# Config from env (resolve paths relative to this script dir when not absolute)
BASE_DIR = Path(__file__).resolve().parent
raw_pattern_dir = os.environ.get('PATTERN_DIR', './patterns')
PATTERN_DIR = Path(raw_pattern_dir) if Path(raw_pattern_dir).is_absolute() else (BASE_DIR / raw_pattern_dir)
PATTERN_DIR = PATTERN_DIR.expanduser()
PATTERN_TYPES = [p.strip() for p in os.environ.get('PATTERN_TYPES', 'semi,full').split(',') if p.strip()]
PATTERN_SELECTION_MODE = os.environ.get('PATTERN_SELECTION_MODE', 'random')
USE_MPRIS = os.environ.get('USE_MPRIS', '1') == '1'
POLL_INTERVAL = float(os.environ.get('POLL_INTERVAL', '2'))
DEBOUNCE_SECONDS = float(os.environ.get('DEBOUNCE_SECONDS', '3'))
raw_cache_dir = os.environ.get('CACHE_DIR', './.cache')
CACHE_DIR = Path(raw_cache_dir) if Path(raw_cache_dir).is_absolute() else (BASE_DIR / raw_cache_dir)
CACHE_DIR = CACHE_DIR.expanduser()
# OUT_DIR removed; copies are no longer saved to a separate 'out/' directory.
MAX_WALLPAPER_ITEMS = int(os.environ.get('MAX_WALLPAPER_ITEMS', '200'))
EXPIRE_DAYS = int(os.environ.get('EXPIRE_DAYS', '60'))
RECOLOR_METHOD = os.environ.get('RECOLOR_METHOD', 'hue_shift')
SATURATION_SCALE = float(os.environ.get('SATURATION_SCALE', '1.0')) if os.environ.get('SATURATION_SCALE') else None
STRENGTH = float(os.environ.get('STRENGTH', '1.0'))

# Brighten very dark target colors before recoloring (helps `tint` mode)
BRIGHTEN_DARK_COLORS = os.environ.get('BRIGHTEN_DARK_COLORS', '1') == '1'
BRIGHTEN_MIN_LUMINANCE = float(os.environ.get('BRIGHTEN_MIN_LUMINANCE', '0.25'))
# two modes: 'blend' (preferred) blends toward white to raise perceived luminance;
# 'scale' preserves legacy multiplicative scaling.
BRIGHTEN_MODE = os.environ.get('BRIGHTEN_MODE', 'blend')
BRIGHTEN_MAX_BLEND = float(os.environ.get('BRIGHTEN_MAX_BLEND', '0.6'))
BRIGHTEN_MAX_SCALE = float(os.environ.get('BRIGHTEN_MAX_SCALE', '2.0'))

# Fallback pattern used when dominant color is exactly #000000
FALLBACK_PATTERN_NAME = os.environ.get('FALLBACK_PATTERN_NAME', 'fallblack')

WALLPAPER_CMD = os.environ.get('WALLPAPER_CMD', 'qs ipc call wallpapers apply {path}')
# Retry/backoff when applying wallpaper (handles services that may start after login)
WALLPAPER_RETRIES = int(os.environ.get('WALLPAPER_RETRIES', '3'))
WALLPAPER_RETRY_INITIAL = float(os.environ.get('WALLPAPER_RETRY_INITIAL', '1.0'))
WALLPAPER_RETRY_BACKOFF = float(os.environ.get('WALLPAPER_RETRY_BACKOFF', '2.0'))
# If enabled, wait up to WALLPAPER_CMD_WAIT_TIMEOUT seconds for the wallpaper command executable to appear on startup
WALLPAPER_CMD_WAIT_ON_START = os.environ.get('WALLPAPER_CMD_WAIT_ON_START', '0') == '1'
WALLPAPER_CMD_WAIT_TIMEOUT = float(os.environ.get('WALLPAPER_CMD_WAIT_TIMEOUT', '30'))

# If enabled, exit the process so systemd can restart it after repeated wallpaper failures
WALLPAPER_EXIT_ON_FAILURE = os.environ.get('WALLPAPER_EXIT_ON_FAILURE', '0') == '1'
WALLPAPER_FAILURE_THRESHOLD = int(os.environ.get('WALLPAPER_FAILURE_THRESHOLD', '3'))

LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO')
WORKERS = int(os.environ.get('WORKERS', '2'))
COLOR_SAMPLE_SIZE = int(os.environ.get('COLOR_SAMPLE_SIZE', '32'))

# Prefer more saturated colors when extracting the dominant color (disabled by default)
PREFER_SATURATED = os.environ.get('PREFER_SATURATED', '0') == '1'
# Mode used when preferring saturated colors: 'topk' | 'score' | 'min_sat'
# - topk: choose the most saturated color among the top-N most frequent colors (default)
# - score: score = count * (1 + SATURATION_WEIGHT * sat**SATURATION_POWER)
# - min_sat: pick the most frequent color whose saturation >= SATURATION_MIN
PREFER_SATURATED_MODE = os.environ.get('PREFER_SATURATED_MODE', 'topk')
# Parameters for the modes
SATURATION_WEIGHT = float(os.environ.get('SATURATION_WEIGHT', '1.5'))
SATURATION_POWER = float(os.environ.get('SATURATION_POWER', '1.0'))
SATURATION_TOPK = int(os.environ.get('SATURATION_TOPK', '3'))
SATURATION_MIN = float(os.environ.get('SATURATION_MIN', '0.15'))

# subdirs
COVERS_DIR = CACHE_DIR / 'covers'
WALLPAPERS_DIR = CACHE_DIR / 'wallpapers'

# prepare dirs
for d in (CACHE_DIR, COVERS_DIR, WALLPAPERS_DIR):
    d.mkdir(parents=True, exist_ok=True)

import concurrent.futures
# create executor now that WORKERS is defined
EXECUTOR = concurrent.futures.ProcessPoolExecutor(max_workers=int(os.environ.get('WORKERS', '2')))
# logging
logging.basicConfig(level=getattr(logging, LOG_LEVEL.upper(), logging.INFO), format='%(asctime)s %(levelname)s: %(message)s')
logger = logging.getLogger('cover-change')

# Runtime counter for wallpaper application failures (protected by lock)
_wallpaper_failures = 0
_wallpaper_failures_lock = threading.Lock()


def list_patterns(types: List[str]) -> List[Path]:
    patterns = []
    base = Path(PATTERN_DIR)
    if not base.exists():
        logger.error('Pattern directory does not exist: %s', base)
        return []
    # patterns are files with prefix type- or in subdirs named by type
    for t in types:
        # check subdir
        sub = base / t
        if sub.exists() and sub.is_dir():
            for p in sorted(sub.iterdir()):
                if p.is_file():
                    patterns.append(p)
        # check files prefixed with type- at root
        for p in base.iterdir():
            if p.is_file() and p.name.startswith(f'{t}-'):
                patterns.append(p)
    return patterns


class PatternSelector:
    def __init__(self, patterns: List[Path], mode: str = 'random'):
        self.patterns = patterns
        self.mode = mode
        self._idx = 0
        random.seed()  # system seed

    def choose(self) -> Optional[Path]:
        if not self.patterns:
            return None
        if self.mode == 'random':
            return random.choice(self.patterns)
        # round robin
        p = self.patterns[self._idx % len(self.patterns)]
        self._idx += 1
        return p


def wallpaper_cache_path(pattern: Path, hexcode: str) -> Path:
    safe_pattern = pattern.stem.replace(' ', '_')
    hex_no = hexcode.lstrip('#').lower()
    return WALLPAPERS_DIR / f'{safe_pattern}-{hex_no}.png'


def _extract_cmd_executable(cmd_str: str) -> str | None:
    try:
        parts = shlex.split(cmd_str)
        if parts:
            return parts[0]
    except Exception:
        return None


def wait_for_wallpaper_command(timeout: float) -> bool:
    exe = _extract_cmd_executable(WALLPAPER_CMD.replace('{path}', ''))
    if not exe:
        return False
    import shutil
    start = time.time()
    while time.time() - start < timeout:
        if shutil.which(exe):
            logger.info('Wallpaper command executable found: %s', exe)
            return True
        logger.debug('Waiting for wallpaper command executable: %s', exe)
        time.sleep(1.0)
    logger.warning('Wallpaper command executable %s not found within %.1f seconds', exe, timeout)
    return False


def apply_wallpaper(path: Path, dry_run: bool = False) -> bool:
    cmd = WALLPAPER_CMD.replace('{path}', shlex.quote(str(path)))
    logger.info('Applying wallpaper with: %s', cmd)
    if dry_run:
        logger.info('[dry-run] would run: %s', cmd)
        return True

    # Optionally wait on startup for the wallpaper command to appear
    if WALLPAPER_CMD_WAIT_ON_START:
        wait_for_wallpaper_command(WALLPAPER_CMD_WAIT_TIMEOUT)

    delay = float(WALLPAPER_RETRY_INITIAL)
    for attempt in range(1, int(WALLPAPER_RETRIES) + 1):
        try:
            # capture output to log helpful details on failure
            res = subprocess.run(cmd, shell=True, capture_output=True, text=True)
            if res.returncode == 0:
                return True
            logger.error('wallpaper command failed (attempt %d/%d): rc=%s stdout=%s stderr=%s', attempt, WALLPAPER_RETRIES, res.returncode, (res.stdout or '').strip(), (res.stderr or '').strip())
        except Exception as e:
            logger.exception('Exception running wallpaper command (attempt %d/%d): %s', attempt, WALLPAPER_RETRIES, e)

        if attempt < WALLPAPER_RETRIES:
            logger.info('Retrying in %.1f seconds...', delay)
            time.sleep(delay)
            delay *= float(WALLPAPER_RETRY_BACKOFF)

    return False


def _handle_wallpaper_result(ok: bool):
    """Increment failure counter and exit the process when threshold reached (so systemd restarts it).

    This is intentionally abrupt (os._exit) to ensure the whole process stops even if called from a worker thread.
    """
    global _wallpaper_failures
    if not WALLPAPER_EXIT_ON_FAILURE:
        return
    with _wallpaper_failures_lock:
        if ok:
            if _wallpaper_failures:
                logger.info('Wallpaper applied successfully; resetting failure counter')
            _wallpaper_failures = 0
            return
        _wallpaper_failures += 1
        logger.warning('Wallpaper application failed (%d/%d)', _wallpaper_failures, WALLPAPER_FAILURE_THRESHOLD)
        if _wallpaper_failures >= WALLPAPER_FAILURE_THRESHOLD:
            logger.error('Wallpaper failed %d times — exiting to allow systemd to restart service', _wallpaper_failures)
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(1)


def recolor_pattern(pattern: Path, target_rgb: Tuple[int, int, int], method: str, saturation_scale: Optional[float], strength: float) -> Path:
    """Synchronous wrapper (legacy) — use local recolor_save."""
    outp = wallpaper_cache_path(pattern, rgb_to_hex(target_rgb))
    outp_str = str(outp)
    recolor_save(str(pattern), rgb_to_hex(target_rgb), method, saturation_scale, strength, outp_str)
    # do not save copies to an 'out/' dir; wallpapers are stored in the cache under WALLPAPERS_DIR
    return outp


def prune_wallpapers(max_items: int = MAX_WALLPAPER_ITEMS, expire_days: int = EXPIRE_DAYS):
    files = sorted(WALLPAPERS_DIR.glob('*.png'), key=lambda p: p.stat().st_mtime)
    # expire by days
    cutoff = time.time() - expire_days * 86400
    removed = 0
    for f in list(files):
        if f.stat().st_mtime < cutoff:
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass
    if len(files) - removed > max_items:
        # remove oldest
        to_remove = len(files) - removed - max_items
        for f in files[:to_remove]:
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass
    if removed:
        logger.info('Pruned %d wallpaper cache files', removed)


def process_track(track_key: str, dry_run: bool, selector: PatternSelector) -> bool:
    """Synchronous wrapper for compatibility: runs recolor in a worker process."""
    import concurrent.futures
    # ensure cover cached
    cover = get_cover_for_current_track(force=False)
    if cover is None:
        cover = get_last_cached()
    if cover is None:
        logger.warning('No cover available; skipping')
        return False
    logger.info('Using cover: %s', cover)

    # extract color (use smaller sample)
    img = Image.open(cover)
    rgb = dominant_color(img, sample_size=COLOR_SAMPLE_SIZE)
    hexcode = rgb_to_hex(rgb)
    logger.info('Dominant color: %s', hexcode)

    # choose pattern. If the dominant color is pure black, prefer a fallback pattern (e.g. 'fallblack')
    pattern = None
    if hexcode.lower() == '#000000':
        fallback_name = FALLBACK_PATTERN_NAME.lower()
        # first check the already-loaded list of patterns
        for p in selector.patterns:
            # match by stem or filename, case-insensitive, allow substring
            if p.stem.lower() == fallback_name or p.name.lower() == fallback_name or fallback_name in p.stem.lower() or fallback_name in p.name.lower():
                pattern = p
                logger.info('Dominant color is %s; using fallback pattern from selector: %s', hexcode, pattern)
                break
        # if not found, search the entire PATTERN_DIR recursively for a matching filename
        if pattern is None:
            try:
                for p in PATTERN_DIR.rglob('*'):
                    if not p.is_file():
                        continue
                    name_l = p.name.lower()
                    stem_l = p.stem.lower()
                    if stem_l == fallback_name or name_l == fallback_name or fallback_name in stem_l or fallback_name in name_l:
                        pattern = p
                        logger.info('Dominant color is %s; using fallback pattern from PATTERN_DIR: %s', hexcode, pattern)
                        break
            except Exception:
                logger.exception('Error searching PATTERN_DIR for fallback pattern')
        if pattern is None:
            logger.warning('Dominant color is %s but fallback pattern %s not found; falling back to normal selection', hexcode, FALLBACK_PATTERN_NAME)

    if pattern is None:
        pattern = selector.choose()
    if pattern is None:
        logger.error('No patterns available to choose from')
        return False
    logger.info('Selected pattern: %s', pattern)

    # check cache
    wpath = wallpaper_cache_path(pattern, hexcode)
    if wpath.exists():
        logger.info('Using cached wallpaper: %s', wpath)
        ok = apply_wallpaper(wpath, dry_run=dry_run)
        _handle_wallpaper_result(ok)
        return ok

    # otherwise recolor in a worker (blocking but offloads CPU)
    outp = None
    try:
        future = EXECUTOR.submit(recolor_save, str(pattern), hexcode, RECOLOR_METHOD, SATURATION_SCALE, STRENGTH, str(wpath))
        outp_str = future.result()
        outp = Path(outp_str)
    except Exception as e:
        logger.exception('Recolor failed: %s', e)
        return False

    prune_wallpapers()
    ok = apply_wallpaper(outp, dry_run=dry_run)
    _handle_wallpaper_result(ok)
    return ok


# --- MPRIS listener fallback/polling ---

async def poll_loop_async(dry_run: bool, once: bool, selector: PatternSelector):
    last_key = None
    last_time = 0.0
    while True:
        try:
            import asyncio
            loop = asyncio.get_running_loop()
            cover_path = await loop.run_in_executor(None, get_cover_for_current_track, False)
            if cover_path is None:
                key = None
            else:
                try:
                    st = cover_path.stat()
                    key = f"{cover_path.name}-{st.st_mtime_ns}-{st.st_size}"
                except Exception:
                    key = cover_path.name

            now = time.time()
            if key != last_key and (now - last_time) > DEBOUNCE_SECONDS:
                logger.info('Detected new track (key=%s)', key)
                # run processing in executor to offload CPU-bound work
                await loop.run_in_executor(None, process_track, key, dry_run, selector)
                last_key = key
                last_time = now
            if once:
                break
            await asyncio.sleep(POLL_INTERVAL)
        except KeyboardInterrupt:
            break
        except Exception as e:
            logger.exception('Error in poll loop: %s', e)
            await asyncio.sleep(POLL_INTERVAL)


async def mpris_loop_async(dry_run: bool, once: bool):
    """Listen to MPRIS PropertiesChanged signals for supported players and react to Metadata changes."""
    try:
        from dbus_next.aio import MessageBus
        from dbus_next.constants import BusType
    except Exception as e:
        raise ImportError('dbus-next not available') from e

    bus = await MessageBus(bus_type=BusType.SESSION).connect()

    # helper to find players whose Identity contains 'Spotify' (or take any MPRIS player)
    introspect = await bus.introspect('org.freedesktop.DBus', '/org/freedesktop/DBus')
    proxy = bus.get_proxy_object('org.freedesktop.DBus', '/org/freedesktop/DBus', introspect)
    dbus_iface = proxy.get_interface('org.freedesktop.DBus')
    names = await dbus_iface.ListNames()
    candidates = [n for n in names if n.startswith('org.mpris.MediaPlayer2.')]

    players = []
    for c in candidates:
        try:
            introspect = await bus.introspect(c, '/org/mpris/MediaPlayer2')
            proxy = bus.get_proxy_object(c, '/org/mpris/MediaPlayer2', introspect)
            props = proxy.get_interface('org.freedesktop.DBus.Properties')
            identity = await props.GetAsync('org.mpris.MediaPlayer2', 'Identity')
            identity_str = str(identity)
            if 'spotify' in identity_str.lower() or 'spotify' in c.lower():
                players.append((c, proxy))
        except Exception:
            continue

    if not players:
        raise ImportError('No Spotify MPRIS player found')

    logger.info('Found players: %s', [p[0] for p in players])

    # attach signal handlers
    import asyncio
    last_key = None
    last_time = 0.0

    def make_props_handler(proxy_obj):
        def on_props_changed(iface_name, changed, invalidated):
            try:
                if iface_name != 'org.mpris.MediaPlayer2.Player':
                    return
                # Metadata changed; schedule processing
                # debounce
                nonlocal last_key, last_time
                now = time.time()
                if (now - last_time) < DEBOUNCE_SECONDS:
                    logger.debug('Ignoring rapid metadata change')
                    return
                last_time = now
                # schedule async task
                asyncio.create_task(_process_from_mpris(proxy_obj))
            except Exception:
                logger.exception('Error in props handler')
        return on_props_changed

    async def _process_from_mpris(proxy_obj):
        # try to get Metadata property and extract art url
        try:
            props = proxy_obj.get_interface('org.freedesktop.DBus.Properties')
            metadata = await props.GetAsync('org.mpris.MediaPlayer2.Player', 'Metadata')
            # metadata might be variants; try to fetch art URL
            art = None
            for k, v in dict(metadata).items():
                if k.lower().endswith('arturl'):
                    art = v
                    break
            # Ensure cover downloaded via existing helper
            # Trigger processing via the shared selector
            patterns = list_patterns(PATTERN_TYPES)
            selector = PatternSelector(patterns, PATTERN_SELECTION_MODE)
            # process (async) using executor
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, process_track, str(art) if art else '', False, selector)
        except Exception:
            logger.exception('Error processing MPRIS event')

    # attach
    for name, proxy in players:
        props_iface = proxy.get_interface('org.freedesktop.DBus.Properties')
        props_iface.on_properties_changed(make_props_handler(proxy))

    # keep running until cancelled
    try:
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        logger.info('MPRIS listener cancelled')
        return


def main():
    parser = argparse.ArgumentParser(description='Cover Change Wallpaper Service')
    parser.add_argument('--once', action='store_true', help='run once and exit')
    parser.add_argument('--dry-run', action='store_true', help='do not apply wallpaper, just show what would be done')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()

    if args.verbose:
        logger.setLevel(logging.DEBUG)

    patterns = list_patterns(PATTERN_TYPES)
    if not patterns:
        logger.error('No patterns found matching types: %s', PATTERN_TYPES)
        return 2

    # create selector once and reuse
    selector = PatternSelector(patterns, PATTERN_SELECTION_MODE)

    # try MPRIS first (async) and fall back to polling
    if USE_MPRIS:
        try:
            import asyncio
            asyncio.run(mpris_loop_async(args.dry_run, args.once))
            return 0
        except Exception:
            logger.debug('MPRIS listener unavailable; falling back to polling')
    # run polling inside an executor-friendly async loop
    try:
        import asyncio
        asyncio.run(poll_loop_async(args.dry_run, args.once, selector))
    except KeyboardInterrupt:
        logger.info('Interrupted')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
