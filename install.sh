#!/usr/bin/env bash
# Ramelis installer. Run it on the Raspberry Pi from the cloned repo:
#
#     ./install.sh
#
# Safe to run again (idempotent). Works wherever the repo was cloned.
# Packages are only installed when some are missing; --skip-apt never installs.
set -euo pipefail

main() {
    local repo_dir run_user run_group skip_apt=0 unit_tmp unit=/etc/systemd/system/ramelis.service
    repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

    for arg in "$@"; do
        case "$arg" in
            --skip-apt) skip_apt=1 ;;
            *) echo "Nezinomas parametras: $arg" >&2; exit 2 ;;
        esac
    done

    # The service runs as the user who owns the clone, even if called with sudo.
    run_user="${SUDO_USER:-$(id -un)}"
    if [ "$run_user" = "root" ]; then
        echo "Paleiskite kaip iprastas vartotojas (ne root): ./install.sh" >&2
        exit 1
    fi
    run_group="$(id -gn "$run_user")"
    local sudo=sudo
    [ "$(id -u)" -eq 0 ] && sudo=""

    # libgbm1, libegl1, libegl-mesa0, libgles2, libgl1-mesa-dri: the Mesa EGL/GLES
    # stack for the optional SDL KMS/DRM output (RAMELIS_OUTPUT=kms). The default
    # output, /dev/fb0, does not need it. uhubctl: real screen off via USB power.
    local packages=(python3-pygame python3-flask python3-pil uhubctl
                    libgbm1 libegl1 libegl-mesa0 libgles2 libgl1-mesa-dri)
    local missing=() pkg
    for pkg in "${packages[@]}"; do
        dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q "install ok installed" \
            || missing+=("$pkg")
    done
    if [ "$skip_apt" -eq 0 ] && [ "${#missing[@]}" -gt 0 ]; then
        echo "==> Diegiami paketai: ${missing[*]}"
        $sudo apt-get update
        $sudo apt-get install -y "${missing[@]}"
    elif [ "${#missing[@]}" -gt 0 ]; then
        echo "==> Truksta paketu (praleidziama, --skip-apt): ${missing[*]}"
    else
        echo "==> Paketai jau idiegti"
    fi

    echo "==> Duomenu aplankai: $repo_dir/data"
    $sudo install -d -o "$run_user" -g "$run_group" -m 755 \
        "$repo_dir/data" "$repo_dir/data/photos" "$repo_dir/data/thumbs" "$repo_dir/data/tmp"

    echo "==> Vartotojo $run_user grupes (ekranas)"
    local group
    for group in video render tty; do
        if getent group "$group" >/dev/null && ! id -nG "$run_user" | grep -qw "$group"; then
            $sudo usermod -aG "$group" "$run_user"
        fi
    done

    echo "==> Leidimas valdyti USB maitinima (sudo uhubctl be slaptazodzio)"
    # Only this one command. A name with a dot is ignored by sudo, so the file
    # is checked there first and only then moved into place.
    local sudoers=/etc/sudoers.d/ramelis-uhubctl rule
    rule="$run_user ALL=(root) NOPASSWD: /usr/sbin/uhubctl"
    if [ "$($sudo cat "$sudoers" 2>/dev/null)" != "$rule" ]; then
        echo "$rule" | $sudo tee "$sudoers.new" >/dev/null
        $sudo chmod 440 "$sudoers.new"
        if $sudo visudo -cqf "$sudoers.new"; then
            $sudo mv "$sudoers.new" "$sudoers"
        else
            $sudo rm -f "$sudoers.new"
            echo "    sudoers taisykle netinkama, praleidziama" >&2
        fi
    fi

    echo "==> systemd paslauga"
    unit_tmp="$(mktemp)"
    sed -e "s|^User=.*|User=$run_user|" \
        -e "s|^WorkingDirectory=.*|WorkingDirectory=$repo_dir|" \
        -e "s|^ExecStart=.*|ExecStart=/usr/bin/python3 \"$repo_dir/app.py\"|" \
        "$repo_dir/ramelis.service" > "$unit_tmp"
    if ! cmp -s "$unit_tmp" "$unit"; then
        $sudo install -m 644 "$unit_tmp" "$unit"
        $sudo systemctl daemon-reload
        echo "    $unit atnaujintas"
    fi
    rm -f "$unit_tmp"
    $sudo systemctl enable ramelis.service >/dev/null
    $sudo systemctl restart ramelis.service

    sleep 3
    if systemctl is-active --quiet ramelis.service; then
        echo "==> Ramelis veikia."
    else
        echo "==> Ramelis nepasileido. Ziurekite: journalctl -u ramelis -n 50" >&2
        systemctl --no-pager status ramelis.service || true
        exit 1
    fi
    local ip
    ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    echo "    Valdymo puslapis: http://${ip:-$(hostname).local}:8080"
}

# Everything is inside main(), so bash has read the whole script before it
# runs: safe even if `git pull` replaces this file while it is running.
main "$@"
exit
