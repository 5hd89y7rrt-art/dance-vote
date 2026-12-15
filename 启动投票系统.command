#!/bin/bash
# 双击即可启动 Dance King & Dance Queen 投票系统
cd "$(dirname "$0")"

if ! python3 -c "import qrcode" 2>/dev/null; then
  echo "首次运行，正在安装依赖 qrcode / pillow ..."
  pip3 install --quiet qrcode pillow
fi

python3 server.py
