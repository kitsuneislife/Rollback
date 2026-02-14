#!/usr/bin/env python3
# Continuous Spotify cover watcher: download cover, extract dominant color, map to best wallpaper, apply via qs.
# IMPROVED VERSION with better color extraction and matching

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

try:
    from PIL import Image
    import numpy as np
except ImportError as exc:
    print("ERROR: Pillow and numpy are required (python3-pillow python3-numpy)", file=sys.stderr)
    raise SystemExit(2) from exc


HOME = os.path.expanduser("~")
COVERS_DIR = os.path.join(HOME, ".config", "kitsuneislife", "covers")
WALLPAPERS_DIR = os.path.join(HOME, "Imagens", "Wallpapers", "Sequoia Colors")
CACHE_PATH = os.path.join(COVERS_DIR, ".wallpapers_cache.json")
LOCK_PATH = os.path.join(COVERS_DIR, "cover-change-wallpaper.lock")

# Configuration
VERBOSE = False
MIN_SATURATION = 0.15  # Ignore very desaturated colors
MIN_LIGHTNESS = 15     # Ignore very dark colors
MAX_LIGHTNESS = 95     # Ignore very light colors
THUMBNAIL_SIZE = 256   # Better quality than 128
NUM_PALETTE_COLORS = 24  # More colors for better extraction
TOP_COLORS_TO_CONSIDER = 5  # Consider top N colors from cover
CROP_BORDER_PERCENT = 0.1  # Crop 10% border to avoid black/white edges
DELTA_E_THRESHOLD = 50  # If best match is worse than this, use fallback


def log(level: str, msg: str) -> None:
    """Enhanced logging with timestamp."""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} [{level}] {msg}")


def log_verbose(msg: str) -> None:
    """Verbose logging."""
    if VERBOSE:
        log("DEBUG", msg)


def run_cmd(args: List[str]) -> Tuple[int, str]:
    """Run command and return exit code and output."""
    try:
        out = subprocess.check_output(args, stderr=subprocess.DEVNULL)
        return 0, out.decode("utf-8", errors="ignore").strip()
    except subprocess.CalledProcessError as exc:
        return exc.returncode, ""
    except FileNotFoundError:
        return 127, ""


def have_cmd(cmd: str) -> bool:
    """Check if command exists."""
    return subprocess.call(
        ["/usr/bin/env", "bash", "-lc", f"command -v {cmd}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    ) == 0


def normalize_hex(h: str) -> Optional[str]:
    """Normalize hex color string."""
    h = h.strip().lstrip("#").upper()
    if re.fullmatch(r"[0-9A-F]{6}", h):
        return h
    return None


def srgb_to_linear(c: float) -> float:
    """Convert sRGB to linear RGB."""
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def rgb_to_lab(r: int, g: int, b: int) -> Tuple[float, float, float]:
    """Convert RGB to LAB color space."""
    r_lin = srgb_to_linear(r / 255.0)
    g_lin = srgb_to_linear(g / 255.0)
    b_lin = srgb_to_linear(b / 255.0)

    x = 0.4124 * r_lin + 0.3576 * g_lin + 0.1805 * b_lin
    y = 0.2126 * r_lin + 0.7152 * g_lin + 0.0722 * b_lin
    z = 0.0193 * r_lin + 0.1192 * g_lin + 0.9505 * b_lin

    xn, yn, zn = 0.95047, 1.00000, 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else (7.787 * t + 16 / 116)

    fx, fy, fz = f(x / xn), f(y / yn), f(z / zn)
    l = 116 * fy - 16
    a = 500 * (fx - fy)
    b_val = 200 * (fy - fz)
    return l, a, b_val


def hex_to_lab(hex_color: str) -> Tuple[float, float, float]:
    """Convert hex color to LAB."""
    h = normalize_hex(hex_color)
    if not h:
        raise ValueError("invalid hex")
    r = int(h[0:2], 16)
    g = int(h[2:4], 16)
    b = int(h[4:6], 16)
    return rgb_to_lab(r, g, b)


def rgb_to_hsv(r: int, g: int, b: int) -> Tuple[float, float, float]:
    """Convert RGB to HSV for saturation filtering."""
    r_norm, g_norm, b_norm = r / 255.0, g / 255.0, b / 255.0
    max_c = max(r_norm, g_norm, b_norm)
    min_c = min(r_norm, g_norm, b_norm)
    diff = max_c - min_c
    
    if max_c == min_c:
        h = 0
    elif max_c == r_norm:
        h = (60 * ((g_norm - b_norm) / diff) + 360) % 360
    elif max_c == g_norm:
        h = (60 * ((b_norm - r_norm) / diff) + 120) % 360
    else:
        h = (60 * ((r_norm - g_norm) / diff) + 240) % 360
    
    s = 0 if max_c == 0 else (diff / max_c)
    v = max_c
    
    return h, s, v


def delta_e_ciede2000(
    lab1: Tuple[float, float, float],
    lab2: Tuple[float, float, float],
    kL: float = 1.0,
    kC: float = 1.0,
    kH: float = 1.0
) -> float:
    """
    Calculate CIEDE2000 color difference.
    kL, kC, kH allow weighting different components.
    """
    l1, a1, b1 = lab1
    l2, a2, b2 = lab2

    c1 = (a1 * a1 + b1 * b1) ** 0.5
    c2 = (a2 * a2 + b2 * b2) ** 0.5
    cbar = (c1 + c2) / 2.0
    g = 0.5 * (1 - (cbar**7 / (cbar**7 + 25**7)) ** 0.5)

    a1p = (1 + g) * a1
    a2p = (1 + g) * a2
    c1p = (a1p * a1p + b1 * b1) ** 0.5
    c2p = (a2p * a2p + b2 * b2) ** 0.5

    h1p = math.degrees(0 if (a1p == 0 and b1 == 0) else math.atan2(b1, a1p))
    h2p = math.degrees(0 if (a2p == 0 and b2 == 0) else math.atan2(b2, a2p))
    h1p = (h1p + 360) % 360
    h2p = (h2p + 360) % 360

    dlp = l2 - l1
    dcp = c2p - c1p
    dhp = h2p - h1p
    if c1p * c2p == 0:
        dhp = 0
    elif dhp > 180:
        dhp -= 360
    elif dhp < -180:
        dhp += 360
    dhp_rad = math.radians(dhp / 2)
    dhp_val = 2 * (c1p * c2p) ** 0.5 * math.sin(dhp_rad)

    lbar = (l1 + l2) / 2.0
    cbarp = (c1p + c2p) / 2.0
    if c1p * c2p == 0:
        hbar = h1p + h2p
    else:
        if abs(h1p - h2p) > 180:
            hbar = (h1p + h2p + 360) / 2 if (h1p + h2p) < 360 else (h1p + h2p - 360) / 2
        else:
            hbar = (h1p + h2p) / 2

    t = 1 - 0.17 * math.cos(math.radians(hbar - 30))
    t += 0.24 * math.cos(math.radians(2 * hbar))
    t += 0.32 * math.cos(math.radians(3 * hbar + 6))
    t -= 0.20 * math.cos(math.radians(4 * hbar - 63))

    dtheta = 30 * math.exp(-((hbar - 275) / 25) ** 2)
    rc = 2 * (cbarp**7 / (cbarp**7 + 25**7)) ** 0.5
    sl = 1 + (0.015 * ((lbar - 50) ** 2)) / (20 + (lbar - 50) ** 2) ** 0.5
    sc = 1 + 0.045 * cbarp
    sh = 1 + 0.015 * cbarp * t
    rt = -math.sin(math.radians(2 * dtheta)) * rc

    return ((dlp / (kL * sl)) ** 2 + (dcp / (kC * sc)) ** 2 + 
            (dhp_val / (kH * sh)) ** 2 + rt * (dcp / (kC * sc)) * (dhp_val / (kH * sh))) ** 0.5


def is_color_valid(r: int, g: int, b: int) -> bool:
    """Check if color is valid (not too dark, light, or desaturated)."""
    l, a, b_val = rgb_to_lab(r, g, b)
    _, s, _ = rgb_to_hsv(r, g, b)
    
    if l < MIN_LIGHTNESS or l > MAX_LIGHTNESS:
        return False
    if s < MIN_SATURATION:
        return False
    return True


def extract_palette_colors(img: Image.Image, num_colors: int = NUM_PALETTE_COLORS) -> List[Tuple[int, int, int, int]]:
    """
    Extract color palette from image with improved quality.
    Returns list of (r, g, b, count) tuples sorted by count.
    """
    # Crop borders to avoid black/white edges
    width, height = img.size
    crop_x = int(width * CROP_BORDER_PERCENT)
    crop_y = int(height * CROP_BORDER_PERCENT)
    if crop_x > 0 and crop_y > 0:
        img = img.crop((crop_x, crop_y, width - crop_x, height - crop_y))
    
    # Resize for performance
    small = img.copy()
    small.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE), Image.Resampling.LANCZOS)
    
    # Convert to RGB and quantize
    rgb_img = small.convert("RGB")
    quant = rgb_img.quantize(colors=num_colors, method=Image.MEDIANCUT)
    palette = quant.getpalette()
    counts = quant.getcolors() or []
    
    if not counts:
        return []
    
    # Extract colors with counts
    colors = []
    for count, idx in counts:
        base = idx * 3
        r, g, b = palette[base], palette[base + 1], palette[base + 2]
        if is_color_valid(r, g, b):
            colors.append((r, g, b, count))
    
    # Sort by count descending
    colors.sort(key=lambda x: x[3], reverse=True)
    return colors


def dominant_color(img: Image.Image) -> Tuple[int, int, int]:
    """
    Extract dominant color from image using improved algorithm.
    Returns the most common valid color.
    """
    colors = extract_palette_colors(img)
    
    if not colors:
        # Fallback to middle gray
        log_verbose("No valid colors found, using fallback gray")
        return 127, 127, 127
    
    # Return the most common valid color
    r, g, b, count = colors[0]
    log_verbose(f"Dominant color: RGB({r}, {g}, {b}) with {count} pixels")
    return r, g, b


def get_top_colors(img: Image.Image, top_n: int = TOP_COLORS_TO_CONSIDER) -> List[Tuple[int, int, int]]:
    """Get top N most prominent colors from image."""
    colors = extract_palette_colors(img)
    return [(r, g, b) for r, g, b, _ in colors[:top_n]]


@dataclass
class CacheEntry:
    hex: str
    lab: Tuple[float, float, float]
    path: str
    mtime: float  # Track modification time


def get_dir_mtime(directory: str) -> float:
    """Get the latest modification time in directory."""
    try:
        mtimes = [os.path.getmtime(os.path.join(directory, f)) 
                  for f in os.listdir(directory) 
                  if os.path.isfile(os.path.join(directory, f))]
        return max(mtimes) if mtimes else 0.0
    except (OSError, ValueError):
        return 0.0


def build_cache() -> Dict[str, CacheEntry]:
    """Build cache of wallpaper colors."""
    log("INFO", "Building wallpaper color cache...")
    entries: Dict[str, CacheEntry] = {}
    
    if not os.path.isdir(WALLPAPERS_DIR):
        log("WARN", f"Wallpaper directory not found: {WALLPAPERS_DIR}")
        return entries
    
    processed = 0
    for name in os.listdir(WALLPAPERS_DIR):
        path = os.path.join(WALLPAPERS_DIR, name)
        if not os.path.isfile(path):
            continue
        
        # Skip non-image files
        if not name.lower().endswith(('.png', '.jpg', '.jpeg', '.webp', '.bmp')):
            continue
        
        try:
            mtime = os.path.getmtime(path)
            with Image.open(path) as im:
                r, g, b = dominant_color(im)
            hx = f"{r:02X}{g:02X}{b:02X}"
            lab = rgb_to_lab(r, g, b)
            entries[path] = CacheEntry(hx, lab, path, mtime)
            processed += 1
            log_verbose(f"Cached: {name} -> #{hx}")
        except Exception as e:
            log_verbose(f"Failed to process {name}: {e}")
            continue
    
    log("INFO", f"Cached {processed} wallpapers")
    
    # Save cache with metadata
    cache_data = {
        "dir_mtime": get_dir_mtime(WALLPAPERS_DIR),
        "entries": {
            p: {"hex": e.hex, "lab": e.lab, "mtime": e.mtime} 
            for p, e in entries.items()
        }
    }
    
    try:
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache_data, f, indent=2)
    except OSError as e:
        log("WARN", f"Failed to save cache: {e}")
    
    return entries


def load_cache(refresh: bool) -> Dict[str, CacheEntry]:
    """Load cache with auto-refresh if directory changed."""
    if refresh:
        return build_cache()
    
    if not os.path.exists(CACHE_PATH):
        return build_cache()
    
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            cache_data = json.load(f)
        
        # Check if directory was modified
        current_mtime = get_dir_mtime(WALLPAPERS_DIR)
        cached_mtime = cache_data.get("dir_mtime", 0)
        
        if current_mtime > cached_mtime:
            log("INFO", "Wallpaper directory changed, rebuilding cache")
            return build_cache()
        
        # Load entries
        entries: Dict[str, CacheEntry] = {}
        raw_entries = cache_data.get("entries", {})
        
        for path, val in raw_entries.items():
            if not os.path.isfile(path):
                continue
            
            hx = normalize_hex(val.get("hex", ""))
            lab = val.get("lab", None)
            mtime = val.get("mtime", 0)
            
            if not hx or not isinstance(lab, list) or len(lab) != 3:
                continue
            
            entries[path] = CacheEntry(
                hx,
                (float(lab[0]), float(lab[1]), float(lab[2])),
                path,
                mtime
            )
        
        if not entries:
            log("INFO", "Empty cache, rebuilding")
            return build_cache()
        
        log_verbose(f"Loaded {len(entries)} wallpapers from cache")
        return entries
        
    except (json.JSONDecodeError, OSError, KeyError) as e:
        log("WARN", f"Cache corrupted ({e}), rebuilding")
        return build_cache()


def pick_wallpaper_single_color(
    entries: Dict[str, CacheEntry],
    hex_color: str
) -> Tuple[Optional[str], float]:
    """
    Pick best wallpaper for a single color.
    Returns (path, delta_e) tuple.
    """
    if not entries:
        return None, float('inf')
    
    try:
        lab = hex_to_lab(hex_color)
    except ValueError:
        return None, float('inf')
    
    best_path = None
    best_dist = float('inf')
    
    for entry in entries.values():
        d = delta_e_ciede2000(lab, entry.lab)
        if d < best_dist:
            best_dist = d
            best_path = entry.path
    
    return best_path, best_dist


def pick_wallpaper(
    entries: Dict[str, CacheEntry],
    cover_path: str
) -> Tuple[Optional[str], str, float]:
    """
    Pick best wallpaper using multiple colors from cover.
    Returns (wallpaper_path, matched_hex, delta_e).
    """
    if not entries:
        return None, "", float('inf')
    
    try:
        with Image.open(cover_path) as img:
            top_colors = get_top_colors(img)
    except Exception as e:
        log("ERROR", f"Failed to extract colors from cover: {e}")
        return None, "", float('inf')
    
    if not top_colors:
        log_verbose("No valid colors in cover")
        return None, "", float('inf')
    
    # Try each color and pick the best overall match
    best_overall_path = None
    best_overall_delta = float('inf')
    best_overall_hex = ""
    
    for r, g, b in top_colors:
        hx = f"{r:02X}{g:02X}{b:02X}"
        path, delta = pick_wallpaper_single_color(entries, hx)
        
        log_verbose(f"Color #{hx}: delta_e={delta:.2f}, wallpaper={os.path.basename(path) if path else 'None'}")
        
        if delta < best_overall_delta:
            best_overall_delta = delta
            best_overall_path = path
            best_overall_hex = hx
    
    return best_overall_path, best_overall_hex, best_overall_delta


def rotate_variants(path: str, disable_rotation: bool = False) -> str:
    """Rotate between wallpaper variants with same color prefix."""
    if disable_rotation:
        return path
    
    base = os.path.basename(path)
    prefix = re.split(r"[-_ ]", base, maxsplit=1)[0].lower()
    
    try:
        candidates = [
            os.path.join(WALLPAPERS_DIR, f) 
            for f in os.listdir(WALLPAPERS_DIR) 
            if os.path.isfile(os.path.join(WALLPAPERS_DIR, f))
        ]
    except OSError:
        return path
    
    variants = [p for p in candidates if os.path.basename(p).lower().startswith(prefix)]
    
    if len(variants) <= 1:
        return path
    
    variants.sort()  # Consistent ordering
    idx_file = os.path.join(COVERS_DIR, f".variant_index_{prefix}")
    idx = 0
    
    if os.path.exists(idx_file):
        try:
            with open(idx_file, "r", encoding="utf-8") as f:
                idx = int(f.read().strip())
        except (OSError, ValueError):
            idx = 0
    
    idx = (idx + 1) % len(variants)
    
    try:
        with open(idx_file, "w", encoding="utf-8") as f:
            f.write(str(idx))
    except OSError:
        pass
    
    log_verbose(f"Rotated to variant {idx + 1}/{len(variants)}: {os.path.basename(variants[idx])}")
    return variants[idx]


def apply_wallpaper(path: str) -> bool:
    """Apply wallpaper using qs command."""
    if not have_cmd("qs"):
        log("WARN", "Command 'qs' not found, cannot apply wallpaper")
        return False
    
    try:
        subprocess.check_call(
            ["qs", "ipc", "call", "wallpapers", "apply", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10
        )
        return True
    except subprocess.TimeoutExpired:
        log("ERROR", "Timeout applying wallpaper")
        return False
    except subprocess.CalledProcessError as e:
        log("ERROR", f"Failed to apply wallpaper: {e}")
        return False
    except Exception as e:
        log("ERROR", f"Unexpected error applying wallpaper: {e}")
        return False


def download_with_retry(url: str, retries: int = 3, timeout: int = 10) -> bytes:
    """Download URL with retry logic."""
    for attempt in range(retries):
        try:
            return urllib.request.urlopen(url, timeout=timeout).read()
        except urllib.error.URLError as e:
            if attempt == retries - 1:
                raise
            log_verbose(f"Download failed (attempt {attempt + 1}/{retries}): {e}")
            time.sleep(1)
    raise RuntimeError("Download failed after retries")


def cover_to_cache(cover_url: str, covers_dir: str) -> Tuple[str, str]:
    """
    Download and cache cover image.
    Returns (hash, path) tuple.
    """
    if cover_url.startswith("file://"):
        path = cover_url[7:]
        if not os.path.exists(path):
            raise FileNotFoundError(f"File not found: {path}")
        with open(path, "rb") as f:
            data = f.read()
    else:
        data = download_with_retry(cover_url)
    
    h = hashlib.sha1(data).hexdigest()
    
    try:
        img = Image.open(io.BytesIO(data))
        ext = (img.format or "jpg").lower()
        if ext == "jpeg":
            ext = "jpg"
        if ext not in {"jpg", "png", "webp"}:
            ext = "jpg"
    except Exception:
        ext = "jpg"
    
    dest = os.path.join(covers_dir, f"{h}.{ext}")
    
    if not os.path.exists(dest):
        try:
            with open(dest, "wb") as f:
                f.write(data)
        except OSError as e:
            raise OSError(f"Failed to write cover: {e}") from e
    
    return h, dest


def set_symlink(target: str, link: str) -> None:
    """Create or update symlink."""
    try:
        if os.path.islink(link):
            os.remove(link)
        elif os.path.exists(link):
            os.remove(link)
        os.symlink(target, link)
    except OSError as e:
        log_verbose(f"Failed to create symlink: {e}")


def process_cover(
    cover_url: str,
    entries: Dict[str, CacheEntry],
    apply: bool,
    disable_rotation: bool = False
) -> None:
    """Process cover art and apply matching wallpaper."""
    try:
        h, path = cover_to_cache(cover_url, COVERS_DIR)
    except Exception as e:
        log("ERROR", f"Failed to download cover: {e}")
        return
    
    color_path = os.path.join(COVERS_DIR, f"{h}.color")
    wall_path = os.path.join(COVERS_DIR, f"{h}.wallpaper")
    
    # Check cache
    if os.path.exists(color_path) and os.path.exists(wall_path):
        try:
            with open(wall_path, "r", encoding="utf-8") as f:
                wall = f.read().strip()
            with open(color_path, "r", encoding="utf-8") as f:
                cached_color = f.read().strip()
            
            if wall and os.path.isfile(wall):
                set_symlink(color_path, os.path.join(COVERS_DIR, "current.color"))
                set_symlink(wall, os.path.join(COVERS_DIR, "current_wallpaper"))
                set_symlink(path, os.path.join(COVERS_DIR, "current" + os.path.splitext(path)[1]))
                
                if apply:
                    if apply_wallpaper(wall):
                        log("INFO", f"Applied cached wallpaper: {os.path.basename(wall)} (color: {cached_color})")
                    else:
                        log("WARN", "Failed to apply cached wallpaper")
                else:
                    log("INFO", f"Would apply cached: {os.path.basename(wall)} (color: {cached_color})")
                
                return
        except OSError as e:
            log_verbose(f"Cache read failed: {e}")
    
    # Extract colors and find best wallpaper
    chosen, matched_hex, delta_e = pick_wallpaper(entries, path)
    
    if not chosen:
        log("WARN", "No wallpaper found for color matching")
        return
    
    # Save matched color
    try:
        with open(color_path, "w", encoding="utf-8") as f:
            f.write("#" + matched_hex)
    except OSError as e:
        log_verbose(f"Failed to write color cache: {e}")
    
    # Check if match quality is acceptable
    if delta_e > DELTA_E_THRESHOLD:
        log("WARN", f"Best match has high delta_e ({delta_e:.2f}), but using anyway: {os.path.basename(chosen)}")
    
    # Rotate variants if applicable
    chosen = rotate_variants(chosen, disable_rotation)
    
    # Save wallpaper choice
    try:
        with open(wall_path, "w", encoding="utf-8") as f:
            f.write(chosen)
    except OSError as e:
        log_verbose(f"Failed to write wallpaper cache: {e}")
    
    # Update symlinks
    set_symlink(color_path, os.path.join(COVERS_DIR, "current.color"))
    set_symlink(chosen, os.path.join(COVERS_DIR, "current_wallpaper"))
    set_symlink(path, os.path.join(COVERS_DIR, "current" + os.path.splitext(path)[1]))
    
    # Apply wallpaper
    if apply:
        if apply_wallpaper(chosen):
            log("INFO", f"Applied wallpaper: {os.path.basename(chosen)} (color: #{matched_hex}, Δe: {delta_e:.2f})")
        else:
            log("ERROR", "Failed to apply wallpaper")
    else:
        log("INFO", f"Would apply: {os.path.basename(chosen)} (color: #{matched_hex}, Δe: {delta_e:.2f})")


def follow_metadata(player: str) -> Iterable[Tuple[str, str, str]]:
    """Follow player metadata in real-time."""
    cmd = [
        "playerctl", "-p", player, "metadata",
        "--format", "{{mpris:artUrl}}||{{title}}||{{artist}}",
        "--follow"
    ]
    
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True
        )
    except FileNotFoundError:
        raise RuntimeError("playerctl not found")
    
    assert proc.stdout is not None
    
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            parts = line.split("||")
            art = parts[0] if len(parts) > 0 else ""
            title = parts[1] if len(parts) > 1 else ""
            artist = parts[2] if len(parts) > 2 else ""
            yield art, title, artist
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def poll_metadata(player: str, interval: int = 5) -> Iterable[Tuple[str, str, str]]:
    """Poll player metadata periodically."""
    last = ""
    while True:
        _, art = run_cmd(["playerctl", "-p", player, "metadata", "mpris:artUrl"])
        _, title = run_cmd(["playerctl", "-p", player, "metadata", "title"])
        _, artist = run_cmd(["playerctl", "-p", player, "metadata", "artist"])
        
        cur = f"{art}||{title}||{artist}"
        if cur != last:
            last = cur
            yield art, title, artist
        
        time.sleep(interval)


def test_image(image_path: str, entries: Dict[str, CacheEntry]) -> None:
    """Test color extraction and matching on a specific image."""
    log("INFO", f"Testing image: {image_path}")
    
    if not os.path.exists(image_path):
        log("ERROR", f"Image not found: {image_path}")
        return
    
    try:
        with Image.open(image_path) as img:
            # Show dominant color
            r, g, b = dominant_color(img)
            log("INFO", f"Dominant color: RGB({r}, {g}, {b}) = #{r:02X}{g:02X}{b:02X}")
            
            l, a, b_val = rgb_to_lab(r, g, b)
            log("INFO", f"LAB values: L={l:.1f}, a={a:.1f}, b={b_val:.1f}")
            
            # Show top colors
            top_colors = get_top_colors(img)
            log("INFO", f"Top {len(top_colors)} colors:")
            for i, (r, g, b) in enumerate(top_colors, 1):
                log("INFO", f"  {i}. RGB({r}, {g}, {b}) = #{r:02X}{g:02X}{b:02X}")
            
            # Find best match
            chosen, matched_hex, delta_e = pick_wallpaper(entries, image_path)
            if chosen:
                log("INFO", f"Best match: {os.path.basename(chosen)}")
                log("INFO", f"Matched color: #{matched_hex}")
                log("INFO", f"Delta E: {delta_e:.2f}")
            else:
                log("WARN", "No matching wallpaper found")
                
    except Exception as e:
        log("ERROR", f"Failed to test image: {e}")


def main() -> int:
    """Main entry point."""
    global VERBOSE
    
    parser = argparse.ArgumentParser(
        description="Spotify cover -> wallpaper matcher (IMPROVED)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s                        # Run continuously
  %(prog)s --once                 # Process current track only
  %(prog)s --refresh              # Rebuild wallpaper cache
  %(prog)s --test cover.jpg       # Test color matching on image
  %(prog)s --verbose              # Show detailed logs
        """
    )
    
    parser.add_argument("--no-apply", action="store_true",
                       help="don't apply wallpaper (dry run)")
    parser.add_argument("--refresh", action="store_true",
                       help="rebuild wallpaper cache")
    parser.add_argument("--once", action="store_true",
                       help="process only one update then exit")
    parser.add_argument("--verbose", "-v", action="store_true",
                       help="enable verbose logging")
    parser.add_argument("--test", metavar="IMAGE",
                       help="test color extraction on specific image")
    parser.add_argument("--no-rotate", action="store_true",
                       help="disable variant rotation")
    
    args = parser.parse_args()
    
    VERBOSE = args.verbose
    
    # Create covers directory
    try:
        os.makedirs(COVERS_DIR, exist_ok=True)
    except OSError as e:
        log("ERROR", f"Failed to create covers directory: {e}")
        return 1
    
    # Load wallpaper cache
    entries = load_cache(args.refresh)
    if not entries:
        log("ERROR", "No wallpapers found in directory")
        return 1
    
    # Test mode
    if args.test:
        test_image(args.test, entries)
        return 0
    
    # Acquire lock to prevent multiple instances
    try:
        lock_fd = open(LOCK_PATH, "w", encoding="utf-8")
    except OSError as e:
        log("ERROR", f"Failed to create lock file: {e}")
        return 1
    
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, IOError):
        log("INFO", "Another instance is already running. Exiting.")
        lock_fd.close()
        return 0
    
    try:
        # Check for playerctl
        if not have_cmd("playerctl"):
            log("ERROR", "playerctl is not installed")
            return 1
        
        # Check for Spotify
        code, players = run_cmd(["playerctl", "-l"])
        if code != 0 or "spotify" not in players.lower():
            log("ERROR", "Spotify not found via MPRIS")
            return 1
        
        log("INFO", "Monitoring Spotify for cover changes...")
        
        # Main loop
        try:
            stream = follow_metadata("spotify")
            for art, title, artist in stream:
                if not art:
                    continue
                
                log_verbose(f"Track: {title} - {artist}")
                
                try:
                    process_cover(art, entries, not args.no_apply, args.no_rotate)
                except Exception as e:
                    log("ERROR", f"Error processing cover: {e}")
                    if VERBOSE:
                        import traceback
                        traceback.print_exc()
                
                if args.once:
                    break
                    
        except (KeyboardInterrupt, RuntimeError):
            # Fallback to polling
            log("INFO", "Falling back to polling mode")
            for art, title, artist in poll_metadata("spotify"):
                if not art:
                    continue
                
                log_verbose(f"Track: {title} - {artist}")
                
                try:
                    process_cover(art, entries, not args.no_apply, args.no_rotate)
                except Exception as e:
                    log("ERROR", f"Error processing cover: {e}")
                    if VERBOSE:
                        import traceback
                        traceback.print_exc()
                
                if args.once:
                    break
    
    finally:
        # Release lock
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            lock_fd.close()
        except Exception:
            pass
    
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("INFO", "Interrupted by user")
        sys.exit(0)
    except Exception as e:
        log("ERROR", f"Unexpected error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)