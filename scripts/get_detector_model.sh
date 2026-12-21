#!/usr/bin/env bash
# Download the default object-detection model (YOLO11n, ONNX, about 11 MB) into models/,
# and check it against a pinned SHA-256.
#
# LICENCE: Ultralytics YOLO models are AGPL-3.0 (or a commercial Ultralytics
# licence). The file is therefore downloaded, not committed. Any other
# Ultralytics-export-compatible detection ONNX can be used instead via
# AEGIS_DETECTOR_MODEL.
#
# The pin: two downloads of this URL made weeks apart (Nov 2026, recorded in
# data/sample/incident_link_loss/session.json; and Dec 2026) gave the same digest. That
# shows the file has not changed between those downloads; it is a trust-on-first-use
# pin, not a signature from Ultralytics. If Ultralytics ever republishes the file, the
# check fails; inspect the new file and, if you accept it, run with
#   AEGIS_MODEL_SHA256=<new digest> bash scripts/get_detector_model.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
URL="https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.onnx"
SHA256="${AEGIS_MODEL_SHA256:-634279b40c07c6391472c51ad45b81ebc48706a9a1fe72dd3396322acd0c053b}"
TARGET=models/yolo11n.onnx

matches() { [ "$(sha256sum "$1" | cut -d' ' -f1)" = "$SHA256" ]; }

mkdir -p models
if [ -f "$TARGET" ]; then
  if matches "$TARGET"; then
    echo "$TARGET already present; SHA-256 matches the pin."
    exit 0
  fi
  echo "ERROR: $TARGET is present but its SHA-256 does not match the pin" >&2
  echo "       (expected $SHA256, got $(sha256sum "$TARGET" | cut -d' ' -f1))." >&2
  echo "       Delete it and run this script again to re-download." >&2
  exit 1
fi
curl -fL --progress-bar -o "$TARGET.part" "$URL"
if ! matches "$TARGET.part"; then
  echo "ERROR: the downloaded file's SHA-256 does not match the pin; it was not installed." >&2
  echo "       expected $SHA256" >&2
  echo "       got      $(sha256sum "$TARGET.part" | cut -d' ' -f1)" >&2
  rm -f "$TARGET.part"
  exit 1
fi
mv "$TARGET.part" "$TARGET"
echo "Saved $TARGET (SHA-256 matches the pin)."
