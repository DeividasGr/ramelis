#!/usr/bin/env bash
# Ramelis update. Run it on the Raspberry Pi:
#
#     ./update.sh
#
# Pulls the latest code, refreshes the systemd unit if it changed and
# restarts the service. Photos and settings in data/ are not touched.
set -euo pipefail

main() {
    local repo_dir
    repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    cd "$repo_dir"
    echo "==> git pull"
    git pull --ff-only
    # Run the (possibly just updated) installer. It only uses apt when a
    # package the new version needs is missing.
    "$repo_dir/install.sh"
}

# Inside main(): bash reads the whole function before git pull can change this file.
main "$@"
exit
