#!/bin/zsh
set -e

unset XPC_SERVICE_NAME

PROJECT_DIR="/Users/lukai/portrait-gallery"
PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3)"
fi
NAS_MOUNT="/Volumes/sata11-177XXXX1736"
NAS_URL="smb://17706171736@Z4Pro-2OOK._smb._tcp.local/sata11-177XXXX1736"

if ! /sbin/mount | /usr/bin/grep -Fq " on $NAS_MOUNT "; then
  /usr/bin/osascript -e "mount volume \"$NAS_URL\"" >/dev/null 2>&1 || /usr/bin/open -g "$NAS_URL" >/dev/null 2>&1 || true
  for _attempt in {1..20}; do
    if /sbin/mount | /usr/bin/grep -Fq " on $NAS_MOUNT "; then
      break
    fi
    /bin/sleep 1
  done
fi

# 设置环境变量（与 run_launch.sh 保持一致，并传递 NAS 自动重挂参数）
export GALLERY_NAS_MOUNT="$NAS_MOUNT"
export GALLERY_NAS_URL="$NAS_URL"
export HERMES_PORTRAIT_GALLERY_HOME="$PROJECT_DIR"
export CONFIG_PATH="$PROJECT_DIR/config/config.yaml"
export GALLERY_DATA_DIR="$PROJECT_DIR/data"
export ZHUZHU_DATA_DIR="$PROJECT_DIR/data"
export ZHUZHU_PROJECT_DIR="$PROJECT_DIR"
export PYTHONPATH="$PROJECT_DIR/app${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1

cd "$PROJECT_DIR"
exec "$PYTHON_BIN" -u app/main.py
