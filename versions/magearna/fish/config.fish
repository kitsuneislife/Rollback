# source /usr/share/cachyos-fish-config/cachyos-config.fish

# Inicia o Starship
pokemon-colorscripts --no-title -s -r 1,3,5,6,7
starship init fish | source

# Remove a mensagem de saudação chata ao abrir o terminal
set -g fish_greeting ""

# Aliases úteis (Unificando o que conversamos)
alias micro="nvim"
alias vim="nvim"
alias vi="nvim"
alias ls="ls --color=auto"
alias grep="grep --color=auto"

# Configura o Editor padrão
set -gx EDITOR nvim
set -gx VISUAL nvim

# Priorizar binários do usuário para wrappers como ~/.local/bin
set -gx PATH $HOME/.local/bin $PATH

# overwrite greeting
# potentially disabling fastfetch
#function fish_greeting
#    # smth smth
#end

# Flatpak etc
set -x XDG_DATA_DIRS /var/lib/flatpak/exports/share \
                    $HOME/.local/share/flatpak/exports/share \
                    $XDG_DATA_DIRS
fnm env --use-on-cd | source
