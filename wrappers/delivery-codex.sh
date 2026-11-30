#!/bin/sh
set -eu
exec /usr/bin/python3 "$(dirname "$0")/public-bot-runtime.py" delivery "$@"
