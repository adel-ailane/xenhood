#!/usr/bin/env bash
# Build xenhood as a pacman package from this checkout and install it.
#   ./install-arch.sh            build + install (asks for sudo via pacman)
#   ./install-arch.sh --build    build only, leave the package in packaging/arch/
set -euo pipefail
cd "$(dirname "$0")/packaging/arch"

command -v makepkg >/dev/null || { echo "makepkg not found: this script is for Arch Linux" >&2; exit 1; }
[ "$(id -u)" -ne 0 ] || { echo "do not run as root; makepkg refuses to" >&2; exit 1; }

if [ "${1:-}" = "--build" ]; then
  makepkg -sf
else
  makepkg -sif
fi

if ! python -c 'import pyfuse3' 2>/dev/null; then
  echo
  echo "Optional: 'xenhood mount' needs pyfuse3:  sudo pacman -S --asdeps python-pyfuse3"
fi
