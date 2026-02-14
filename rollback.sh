#!/bin/bash

# Rollback - Dotfiles Management & Restoration System
# Usage: ./rollback.sh <hostname>

set -e

# Colors
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

# Base Directories
ROLLBACK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERSIONS_DIR="$ROLLBACK_DIR/versions"
BACKUP_DIR="$HOME/.config.rollback_bak_$(date +%Y%m%d_%H%M%S)"

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_success() { echo -e "${GREEN}[OK]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# Check arguments
if [ -z "$1" ]; then
    log_error "Usage: $0 <hostname>"
    log_info "Available hosts:"
    ls -1 "$VERSIONS_DIR"
    exit 1
fi

HOSTNAME_TARGET="$1"
HOST_CONFIG_DIR="$VERSIONS_DIR/$HOSTNAME_TARGET"

if [ ! -d "$HOST_CONFIG_DIR" ]; then
    log_error "Configuration for host '$HOSTNAME_TARGET' not found in $VERSIONS_DIR."
    exit 1
fi

log_info "Starting rollback for: $HOSTNAME_TARGET"

# 1. Install Dependencies
install_dependencies() {
    PACKAGES_FILE="$HOST_CONFIG_DIR/packages.txt"
    if [ -f "$PACKAGES_FILE" ]; then
        log_info "Installing packages from $PACKAGES_FILE..."
        
        # Detect Package Manager (Basic detection)
        if command -v pacman &> /dev/null; then
             # Filter out comments and empty lines
            PACKAGES=$(grep -vE "^\s*#" "$PACKAGES_FILE" | grep -vE "^\s*$" | tr '\n' ' ')
            if [ -n "$PACKAGES" ]; then
                if command -v yay &> /dev/null; then
                    # Timeout after 10 minutes
                    timeout 600 yay -S --needed --noconfirm $PACKAGES
                else
                    timeout 600 sudo pacman -S --needed --noconfirm $PACKAGES
                fi
            else
                log_warn "No packages found in packages.txt"
            fi
        elif command -v apt-get &> /dev/null; then
             # Filter out comments and empty lines
            PACKAGES=$(grep -vE "^\s*#" "$PACKAGES_FILE" | grep -vE "^\s*$" | tr '\n' ' ')
            if [ -n "$PACKAGES" ]; then
                timeout 600 sudo apt-get update && timeout 600 sudo apt-get install -y $PACKAGES
            else
                log_warn "No packages found in packages.txt"
            fi
        else
            log_warn "Unsupported package manager. Please install packages manually."
            cat "$PACKAGES_FILE"
        fi
    else
        log_info "No packages.txt found. Skipping package installation."
    fi
}

# 2. Clone External Repos
install_external_repos() {
    REPOS_FILE="$HOST_CONFIG_DIR/external_repos.txt"
    REPOS_DIR="$HOME/Rollback/repos" # Central repo storage? Or inside versions? Let's use ~/Rollback/repos for now or just a temp. 
    # Actually, user might want to keep them.
    REPOS_BASE="$ROLLBACK_DIR/external_repos"
    
    if [ -f "$REPOS_FILE" ]; then
        mkdir -p "$REPOS_BASE"
        log_info "Cloning external repositories..."
        while read -r repo_url; do
            [[ -z "$repo_url" || "$repo_url" =~ ^# ]] && continue
            
            repo_name=$(basename "$repo_url" .git)
            target_path="$REPOS_BASE/$repo_name"
            
            if [ -d "$target_path" ]; then
                log_info "Repo $repo_name already exists. Pulling latest..."
                # Timeout git pull (5 min)
                timeout 300 git -C "$target_path" pull || log_warn "Failed to pull $repo_name"
            else
                log_info "Cloning $repo_name..."
                # Timeout git clone (5 min)
                timeout 300 git clone "$repo_url" "$target_path" || log_warn "Failed to clone $repo_name"
            fi
        done < "$REPOS_FILE"
    else
         log_info "No external_repos.txt found."
    fi
}

# 3. Link Configs
link_configs() {
    log_info "Linking configurations..."
    
    # Enable dotglob to match hidden files
    shopt -s dotglob nullglob

    # Iterate over items in the host config directory
    for item in "$HOST_CONFIG_DIR"/*; do
        filename=$(basename "$item")
        
        # Skip setup files
        if [[ "$filename" == "packages.txt" || "$filename" == "external_repos.txt" || "$filename" == "setup.sh" || "$filename" == "README.md" ]]; then
            continue
        fi

        # Determine target location
        if [[ "$filename" == "home" && -d "$item" ]]; then
            # Handle home directory files specially
            for home_item in "$item"/*; do
                home_filename=$(basename "$home_item")
                target="$HOME/.$home_filename" # Dotfiles in home usually start with .
                # But if the user put 'bashrc' in 'home', we want '.bashrc'. 
                # Strategy: If file in 'home' starts with dot, use as is. If not, maybe prepend dot? 
                # Safest: User puts '.bashrc' in 'home/'.
                
                # Check if it starts with dot, if not, warn? Or just link to ~/filename?
                # Let's assume exact mapping for now: versions/host/home/foo -> ~/foo
                target="$HOME/$home_filename"
                create_symlink "$home_item" "$target"
            done
        else
            # Default: Map to ~/.config/
            target="$HOME/.config/$filename"
            create_symlink "$item" "$target"
        fi
    done
}

create_symlink() {
    src="$1"
    dest="$2"
    
    # If destination exists and is a symlink to source, skip
    if [ -L "$dest" ] && [ "$(readlink -f "$dest")" == "$src" ]; then
        log_info "Skipping $dest (already linked)"
        return
    fi
    
    # If destination exists (file or dir), backup
    if [ -e "$dest" ] || [ -L "$dest" ]; then
        if [ ! -d "$BACKUP_DIR" ]; then
            mkdir -p "$BACKUP_DIR"
            log_info "Created backup directory: $BACKUP_DIR"
        fi
        log_warn "Backing up existing $dest to $BACKUP_DIR/"
        mv "$dest" "$BACKUP_DIR/"
    fi
    
    # Link
    ln -s "$src" "$dest"
    log_success "Linked $src -> $dest"
}

# 4. Run Post-Setup Script
run_setup() {
    SETUP_SCRIPT="$HOST_CONFIG_DIR/setup.sh"
    if [ -f "$SETUP_SCRIPT" ]; then
        log_info "Running post-setup script..."
        chmod +x "$SETUP_SCRIPT"
        "$SETUP_SCRIPT" "$ROLLBACK_DIR/external_repos" # Pass repos dir as arg
    fi
}

# Main Execution Flow
install_dependencies
install_external_repos
link_configs
run_setup

log_success "Rollback complete for $HOSTNAME_TARGET!"
