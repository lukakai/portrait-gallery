#!/bin/zsh
set -e

unset XPC_SERVICE_NAME

PROJECT_DIR="/Users/lukai/portrait-gallery"
PYTHON_BIN="/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
NAS_MOUNT="/Volumes/sata11-177XXXX1736"
NAS_URL="smb://17706171736@Z4Pro-2OOK._smb._tcp.local/sata11-177XXXX1736"

if ! /sbin/mount | /usr/bin/grep -Fq " on $NAS_MOUNT "; then
  /usr/bin/open -g "$NAS_URL" >/dev/null 2>&1 || true
  for _attempt in {1..20}; do
    if /sbin/mount | /usr/bin/grep -Fq " on $NAS_MOUNT "; then
      break
    fi
    /bin/sleep 1
  done
fi

cd "$PROJECT_DIR"
exec "$PYTHON_BIN" app/main.py
