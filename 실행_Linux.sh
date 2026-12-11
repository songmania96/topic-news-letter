#!/bin/sh
cd "$(dirname "$0")" || exit 1
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  echo 'Python 3.10 이상이 필요합니다.' >&2
  exit 1
fi
exec python3 app.py "$@"
