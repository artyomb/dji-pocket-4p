#!/bin/sh
set -eu
cd "$(dirname "$0")"
exec .venv/bin/python -Bu src/pocket_webcam.py "$@"
