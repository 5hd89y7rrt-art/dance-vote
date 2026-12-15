#!/bin/bash
# 一键启动：本地网站 + 公网隧道（观众不用连同一个 Wi-Fi，手机流量也能投）
cd "$(dirname "$0")"

if ! python3 -c "import qrcode" 2>/dev/null; then
  echo "首次运行，正在安装依赖 qrcode / pillow ..."
  pip3 install --quiet qrcode pillow
fi

# cloudflared 未随仓库分发，缺失时自动下载
if [ ! -x ./bin/cloudflared ]; then
  echo "▶ 下载 cloudflared（仅首次）..."
  mkdir -p bin
  CF_ARCH=$([ "$(uname -m)" = "arm64" ] && echo arm64 || echo amd64)
  curl -sL --max-time 120 -o /tmp/cf.tgz \
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-$CF_ARCH.tgz"
  tar -xzf /tmp/cf.tgz -C bin && chmod +x bin/cloudflared && rm -f /tmp/cf.tgz
fi

# ---------- 1. 网站服务 ----------
if lsof -nP -iTCP:8000 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "✔ 网站已在运行: http://localhost:8000/"
else
  echo "▶ 启动网站服务 ..."
  nohup python3 -u server.py --port 8000 > server.log 2>&1 &
  sleep 2
fi

# ---------- 2. 公网隧道 ----------
if pgrep -f "cloudflared tunnel --url http://localhost:8000" >/dev/null 2>&1; then
  echo "✔ 公网隧道已在运行"
else
  echo "▶ 正在建立公网隧道（首次约 5~10 秒）..."
  rm -f cf.log
  nohup ./bin/cloudflared tunnel --url http://localhost:8000 --no-autoupdate > cf.log 2>&1 &
  URL=""
  for i in $(seq 1 40); do
    URL=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' cf.log 2>/dev/null | head -1)
    [ -n "$URL" ] && break
    if grep -q "provisioning failed" cf.log 2>/dev/null; then
      echo "  隧道限流，10 秒后重试 ..."
      sleep 10
      nohup ./bin/cloudflared tunnel --url http://localhost:8000 --no-autoupdate > cf.log 2>&1 &
    fi
    sleep 1
  done
  if [ -n "$URL" ]; then
    echo "$URL" > public_url.txt
  else
    echo "✘ 公网隧道建立失败（可稍后重试本脚本），本次仅限局域网访问"
  fi
fi

sleep 1
PUB=$(cat public_url.txt 2>/dev/null)

echo ""
echo "----------------------------------------------"
echo "  投票页(本机)  http://localhost:8000/"
if [ -n "$PUB" ]; then
  echo "  投票页(公网)  $PUB/"
  echo "  ↑ 观众扫这个，手机流量也能投"
fi
echo "  实时排行榜    http://localhost:8000/results"
echo "  管理后台      http://localhost:8000/admin   密码 admin123"
echo "----------------------------------------------"

if [ -n "$PUB" ]; then
  curl -s --max-time 20 "$PUB/qr?data=$(python3 -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$PUB/")&size=600" -o 二维码-投票.png
  echo "已生成二维码图片: $(pwd)/二维码-投票.png"
  echo "（后台「二维码」页也能下载 / 打印海报）"
fi

echo ""
echo "窗口保持打开 = 服务保持在线。按 Ctrl+C 停止。"
wait
