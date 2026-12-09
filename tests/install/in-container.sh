#!/usr/bin/env bash
# 由 tests/install/run.sh 在容器里调用：安装 → 前台启动 → 登录 → 看行情 → 再装一遍（应该什么都不用重装）。
set -euo pipefail
trap 'echo "没通过：测试脚本停在第 $LINENO 行"' ERR
export DEBIAN_FRONTEND=noninteractive
. /etc/os-release
if [ "${PREINSTALL:-0}" = 1 ]; then
  apt-get update -qq >/dev/null 2>&1
  apt-get install -y -qq python3 curl ca-certificates openssl >/dev/null 2>&1
fi
echo "系统：$PRETTY_NAME ｜ glibc $(getconf GNU_LIBC_VERSION | cut -d' ' -f2) ｜ 系统 python3：$(python3 -V 2>/dev/null || echo 没有)"
mkdir -p /root/arb-bot && cp -a /src/. /root/arb-bot/ && cd /root/arb-bot

START=$(date +%s)
OUT="$(./install.sh 2>&1)" || { echo "$OUT" | tail -40; echo "安装失败"; exit 1; }
echo "安装用了 $(( $(date +%s) - START )) 秒"
echo "$OUT" | grep -E "==>|^OK|SHA-256 校验通过"
PASSWORD="$(printf '%s\n' "$OUT" | sed -n 's/^ 面板密码：  //p')"
[ -n "$PASSWORD" ] || { echo "安装器没有打印面板密码"; exit 1; }
.venv/bin/python -c 'import ssl, sys, aiohttp, websockets; print("环境：Python", sys.version.split()[0], "｜", ssl.OPENSSL_VERSION, "｜ aiohttp", aiohttp.__version__, "｜ websockets", websockets.__version__)'

(.venv/bin/python main.py serve --host 0.0.0.0 --port 8910 > /tmp/serve.log 2>&1 &)
for _ in $(seq 1 40); do curl -ksf -o /dev/null https://127.0.0.1:8910/ && break; sleep 0.5; done
[ "$(curl -ks -o /dev/null -w '%{http_code}' https://127.0.0.1:8910/)" = 200 ] || { cat /tmp/serve.log; echo "面板没起来"; exit 1; }
[ "$(curl -ks -o /dev/null -w '%{http_code}' https://127.0.0.1:8910/api/status)" = 401 ] || { echo "没登录也能读状态"; exit 1; }
.venv/bin/python -c 'import json, sys; print(json.dumps({"password": sys.argv[1]}))' "$PASSWORD" > /tmp/login.json
curl -ks -c /tmp/cookies -o /dev/null -X POST -H 'X-HB: 1' -H 'Content-Type: application/json' -d @/tmp/login.json https://127.0.0.1:8910/api/login
sleep 8
curl -ks -b /tmp/cookies https://127.0.0.1:8910/api/status | .venv/bin/python -c '
import json, sys
d = json.load(sys.stdin)
feeds = {k: (v["connected"], v["messages"]) for k, v in ((d["engine"] or {}).get("feeds") or {}).items()}
print("面板：登录成功 ｜ 配上的合约", len(d["symbols"]), "个 ｜ 行情", feeds)
sys.exit(0 if d["symbols"] and feeds and all(ok and n > 0 for ok, n in feeds.values()) else 1)' \
  || { tail -20 /tmp/serve.log; echo "行情没连上"; exit 1; }

REFUSED="$(.venv/bin/python main.py serve --host 0.0.0.0 --port 8911 --no-tls 2>&1 | head -1 || true)"
case "$REFUSED" in 拒绝启动*) echo "公网 + 明文 HTTP：拒绝启动（对）" ;; *) echo "公网明文 HTTP 没被拒绝：$REFUSED"; exit 1 ;; esac

AGAIN="$(./install.sh 2>&1)" || { echo "$AGAIN" | tail -20; echo "第二次安装失败"; exit 1; }
echo "$AGAIN" | grep -q "依赖已在" || { echo "第二次安装又重装了依赖"; exit 1; }
echo "$AGAIN" | grep -q "面板密码：" && { echo "第二次安装把面板密码换掉了"; exit 1; }
if grep -qiE "error|traceback" /tmp/serve.log; then cat /tmp/serve.log; echo "运行日志里有报错"; exit 1; fi
echo "通过"
