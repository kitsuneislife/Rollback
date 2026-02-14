cover-change-wallpaper
======================

Monolithic service script to update wallpaper when Spotify track changes.

Usage (test):

- Create a `.env` in this folder (or copy `.env_example`) and edit as needed.
- Test once (dry-run):
  - python script.py --once --dry-run
- Test once (apply wallpaper):
  - python script.py --once

How it works:
- Detects track changes via MPRIS (if available) or polling (POLL_INTERVAL)
- Extracts predominant color from cover image
- Selects a pattern from `patterns/` (filtered by PATTERN_TYPES)
- Recolors the pattern using selected method and caches result
- Applies wallpaper with `WALLPAPER_CMD` (replace {path})

Caching:
- Covers are cached in `CACHE_DIR/covers`
- Generated wallpapers are cached in `CACHE_DIR/wallpapers`

Service template: see `cover-change-wallpaper.service` for a systemd unit example.
