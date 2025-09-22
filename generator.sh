#!/usr/bin/env bash
set -euo pipefail

# Detect a usable font file for ffmpeg drawtext.
if [[ -z "${FONTFILE:-}" ]]; then
  uname_s="$(uname -s 2>/dev/null || echo '')"
  case "$uname_s" in
    CYGWIN*|MINGW*|MSYS*|Windows_NT)
      FONTFILE="c\\:/Windows/Fonts/yumin.ttf"
      ;;
    *)
      if [[ -f "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" ]]; then
        FONTFILE="/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
      else
        FONTFILE="$(fc-match -f '%{file}' 2>/dev/null || true)"
        if [[ -z "$FONTFILE" ]]; then
          echo "FONTFILE を自動検出できませんでした。環境変数 FONTFILE を指定してください。" >&2
          exit 1
        fi
      fi
      ;;
  esac
fi

DURATION="${DURATION:-3600}"
SIZE="${SIZE:-320x180}"
FRAMERATE="${FRAMERATE:-30}"
OUTPUT="${OUTPUT:-out.mp4}"

ffmpeg -f lavfi -i "testsrc=duration=${DURATION}:size=${SIZE}:rate=${FRAMERATE}" \
  -vf "drawtext=fontfile=${FONTFILE}:text='%{n}':x=10:y=10:fontsize=96:fontcolor=white:box=1:boxcolor=0x00000099" \
  -c:v libx264 -pix_fmt yuv420p -preset veryfast -crf 23 "${OUTPUT}"
