#!/bin/sh
# 微信聊天记录导出工具入口：./wxarchive.sh scan | export --all | export --pick 1,3 | web | config | app
cd "$(dirname "$0")" || exit 1
if [ -x ./venv/bin/python ]; then
  PY=./venv/bin/python
else
  PY=python3
fi
exec env -u PYTHONPATH -u PYTHONSTARTUP "$PY" -m wxarchive "$@"
