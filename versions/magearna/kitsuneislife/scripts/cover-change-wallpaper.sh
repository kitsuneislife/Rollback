#!/bin/bash
# Wrapper to start the wallpaper cover change script
# Located at ~/.config/kitsuneislife/scripts/cover-change-wallpaper.sh

SCRIPT_DIR=$(dirname "$(dirname "$(readlink -f "$0")")")/cover-change-wallpaper
cd "$SCRIPT_DIR" || exit 1

# Activate venv if it exists
if [ -d ".venv" ]; then
    source .venv/bin/activate
fi

# Run the python script in the background
# Using nohup to ensuring it stays alive if the terminal closes, though autostart handles it.
# But for autostart, we just run it.
exec python script.py
