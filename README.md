# Rollback

A robust system to manage and restore my dotfiles, system packages, and external repositories (themes, fonts, etc.) across different hosts (versions).

## Structure

```
Rollback/
|-- rollback.sh            # Main script to restore configurations
|-- .gitignore             # Git ignore rules
|-- versions/
    |-- magearna/          # Hostname: Magearna
        |-- packages.txt   # System packages list
        |-- external_repos.txt # Git repositories to clone
        |-- setup.sh       # Post-restore setup script
        |-- home/          # Files to link to $HOME (e.g., .bashrc)
        |-- fish/          # Linked to ~/.config/fish
        |-- hypr/          # Linked to ~/.config/hypr
        |-- ...
```

## Usage

### 1. Restoration / Rollback
To restore configurations for a specific host (e.g., `magearna`):

```bash
./rollback.sh magearna
```

This will:
1.  **Install Packages**: Reads `versions/magearna/packages.txt` and installs missing packages (Arch/Debian detection).
2.  **Clone Repos**: Reads `versions/magearna/external_repos.txt` and clones them to `~/Rollback/repos/`.
3.  **Link Configs**:
    *   Links folders/files from `versions/magearna/*` to `~/.config/*`.
    *   Links contents of `versions/magearna/home/*` to `~/`.
    *   Backs up existing files to `~/.config.rollback_bak_<timestamp>/`.
4.  **Run Setup**: Executes `versions/magearna/setup.sh` for any post-configuration tasks (like installing themes).

### 2. Adding a New Host
1.  Create `versions/<new_host>/`.
2.  Add your config folders (e.g., `kitty`, `fish`).
3.  (Optional) Create `packages.txt` and `external_repos.txt`.
4.  (Optional) Create `setup.sh` (make it executable).

## System Requirements
-   Bash
-   Git
-   PACMAN/YAY (Arch) or APT (Debian/Ubuntu)
