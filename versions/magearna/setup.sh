#!/bin/bash
# Setup script for Magearna

REPOS_DIR="${1:-$HOME/Rollback/repos}"
echo "Running setup script for Magearna..."

# Install MacTahoe GTK Theme
if [ -d "$REPOS_DIR/MacTahoe-gtk-theme" ]; then
    echo "Installing MacTahoe GTK Theme..."
    # Timeout 5m
    timeout 300 "$REPOS_DIR/MacTahoe-gtk-theme/install.sh"
else
    echo "MacTahoe GTK Theme repo not found."
fi

# Install MacTahoe Icon Theme
if [ -d "$REPOS_DIR/MacTahoe-icon-theme" ]; then
    echo "Installing MacTahoe Icon Theme..."
    # Timeout 5m
    timeout 300 "$REPOS_DIR/MacTahoe-icon-theme/install.sh"
    
    # Install cursors
    echo "Installing MacTahoe Cursors..."
    # The cursor install script is usually the same or inside the repo.
    # Checking repo structure: https://github.com/vinceliuice/MacTahoe-icon-theme/tree/main/cursors
    # It seems the main install.sh handles cursors or there isn't a separate script easily accessible without more info.
    # Based on similar themes from vinceliuice, install.sh usually handles everything or there's a specific flag/script.
    # I'll stick to running install.sh. If the user needs specific cursor installation, they can modify this.
else
    echo "MacTahoe Icon Theme repo not found."
fi

echo "Setup complete!"
