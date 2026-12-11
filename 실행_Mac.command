#!/bin/sh
cd "$(dirname "$0")" || exit 1
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  printf '\nPython 3.10 이상이 필요합니다. python.org에서 설치한 뒤 이 파일을 다시 여세요. Enter 키로 닫습니다.\n'
  read -r _answer
  exit 1
fi
python3 app.py
status=$?
if [ "$status" -ne 0 ]; then
  printf '\nPython 3.10 이상 설치 여부와 위 오류를 확인하세요. Enter 키로 닫습니다.\n'
  read -r _answer
fi
exit "$status"
