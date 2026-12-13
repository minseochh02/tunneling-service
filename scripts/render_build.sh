#!/usr/bin/env bash
# Render native build: install deps (PyAV wheels on Python 3.12; FFmpeg dev libs if source build).
set -euo pipefail

if [[ -f /etc/debian_version ]] && command -v apt-get >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  if [[ "${EGDESK_SKIP_APT_FFMPEG:-}" != "1" ]]; then
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends \
      pkg-config \
      libavformat-dev libavcodec-dev libavdevice-dev \
      libavutil-dev libavfilter-dev libswscale-dev libswresample-dev
  fi
fi

python -m pip install --upgrade pip
pip install -r requirements.txt