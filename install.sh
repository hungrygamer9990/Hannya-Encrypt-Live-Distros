#!/bin/sh
# Adds Hannya to your app menu with its mask icon (for your user only).
# Undo with:  ./install.sh --remove
set -eu
DIR="$(dirname "$(readlink -f "$0")")"
APPS="$HOME/.local/share/applications"
ICONS="$HOME/.local/share/icons/hicolor/scalable/apps"
BIN="$HOME/.local/bin"
if [ "${1:-}" = "--remove" ]; then
  rm -f "$APPS/local.hannya.Encryptor.desktop" "$ICONS/local.hannya.Encryptor.svg" "$BIN/hannya"
  echo "removed"; exit 0
fi
mkdir -p "$APPS" "$ICONS" "$BIN"
cp "$DIR/icons/local.hannya.Encryptor.svg" "$ICONS/"
ln -sf "$DIR/hannya" "$BIN/hannya"
cat > "$APPS/local.hannya.Encryptor.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Hannya
Comment=Encrypt a btrfs partition in place with LUKS2 (AES-256)
Exec="$DIR/hannya"
Icon=local.hannya.Encryptor
Terminal=false
Categories=System;Security;
StartupWMClass=local.hannya.Encryptor
DESK
gtk-update-icon-cache -q "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
update-desktop-database -q "$APPS" 2>/dev/null || true
echo "installed: look for Hannya in your app menu"
