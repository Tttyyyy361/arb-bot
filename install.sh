#!/usr/bin/env bash
# Lighter ↔ Entropy 对冲机器人：一键安装 / 升级（重复运行是安全的，data/ 里的设置、凭据、记录都会保留）。
#
#   ./install.sh                    装好并启动。面板走 HTTPS（自签证书）+ 密码，外网能直接打开
#   ./install.sh --local            面板只监听本机，用 SSH 隧道访问（不对外开端口，最安全）
#   ./install.sh --port 9000        换端口（默认 8910）
#   ./install.sh --no-service       只装环境，不装 systemd 服务
#   ./install.sh --reset-password   重新生成面板密码
#   ./install.sh --uninstall        停掉并删除 systemd 服务（data/ 不动）
#
# 需要：Linux x86_64、Python 3.10 以上（Ubuntu 22.04+ / Debian 12+ 自带）。
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd)"
umask 077

SIGNER_VERSION="v1.0.16"
SIGNER_SHA256="94e528bfd965801de24a5feb7fd63730c120455bce0989b7c54abb62c9d6e69e"
SIGNER_URL="https://github.com/elliottech/lighter-go/releases/download/${SIGNER_VERSION}/lighter-signer-linux-amd64.so"
SIGNER_PATH="lib/lighter-signer-linux-amd64.so"
SERVICE="${HEDGEBOT_SERVICE:-hedgebot}"
UNIT="/etc/systemd/system/${SERVICE}.service"

say()  { printf '\n==> %s\n' "$*"; }
fail() { printf '\n安装没完成：%s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- 参数（上次的选择记在 data/install.env）
mkdir -p data lib
chmod 700 data
MODE=""; PORT=""; WANT_SERVICE=1; RESET_PW=0; UNINSTALL=0
[ -f data/install.env ] && . data/install.env
SAVED_MODE="${MODE:-}"; SAVED_PORT="${PORT:-}"
MODE="${SAVED_MODE:-public}"; PORT="${SAVED_PORT:-8910}"
while [ $# -gt 0 ]; do
  case "$1" in
    --local) MODE=local ;;
    --public) MODE=public ;;
    --port) shift; PORT="${1:-}" ;;
    --port=*) PORT="${1#*=}" ;;
    --no-service) WANT_SERVICE=0 ;;
    --reset-password) RESET_PW=1 ;;
    --uninstall) UNINSTALL=1 ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) fail "不认识的参数：$1（./install.sh --help 看用法）" ;;
  esac
  shift
done
case "$DIR" in *[[:space:]]*) fail "安装目录的路径里不能有空格：${DIR}" ;; esac
case "$PORT" in ''|*[!0-9]*) fail "端口要是数字" ;; esac
[ "$PORT" -ge 1024 ] && [ "$PORT" -le 65535 ] || fail "端口要在 1024 ~ 65535 之间"
HOST="${HEDGEBOT_HOST:-}"
if [ -z "$HOST" ]; then
  if [ "$MODE" = local ]; then HOST=127.0.0.1; else HOST=0.0.0.0; fi
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then SUDO="sudo"; else SUDO="none"; fi
fi
as_root() { if [ "$SUDO" = none ]; then return 1; fi; $SUDO "$@"; }
have_systemd() { command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] && [ "$SUDO" != none ]; }

if [ "$UNINSTALL" = 1 ]; then
  if have_systemd && [ -f "$UNIT" ]; then
    as_root systemctl disable --now "$SERVICE" >/dev/null 2>&1 || true
    as_root rm -f "$UNIT"
    as_root systemctl daemon-reload
    echo "已停掉并删除 systemd 服务 ${SERVICE}。"
  else
    echo "没有找到 systemd 服务 ${SERVICE}。"
  fi
  echo "data/（设置、凭据、交易记录）没有动。要彻底删除：先确认两家交易所上没有仓位，再删掉整个目录 ${DIR}"
  exit 0
fi

# ---------------------------------------------------------------- Python
apt_install() {
  command -v apt-get >/dev/null 2>&1 || return 1
  say "用 apt 安装：$*"
  as_root env DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 || return 1
  as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@" >/dev/null 2>&1 || return 1
}
find_python() {
  local candidate
  for candidate in "${PYTHON:-}" python3 python3.13 python3.12 python3.11 python3.10; do
    [ -n "$candidate" ] || continue
    command -v "$candidate" >/dev/null 2>&1 || continue
    if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}
PY="$(find_python || true)"
if [ -z "$PY" ]; then
  apt_install python3 python3-venv || true
  PY="$(find_python || true)"
fi
[ -n "$PY" ] || fail "找不到 Python 3.10 以上。建议用 Ubuntu 22.04 / 24.04 或 Debian 12 的服务器（系统自带），或者自己装好后用 PYTHON=/路径/python3 ./install.sh"

make_venv() { rm -rf .venv; "$PY" -m venv .venv >/dev/null 2>&1 && [ -x .venv/bin/python ] && .venv/bin/python -m pip --version >/dev/null 2>&1; }
venv_ok() { [ -x .venv/bin/python ] && .venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null && .venv/bin/python -m pip --version >/dev/null 2>&1; }
if ! venv_ok; then
  say "建虚拟环境 .venv（$("$PY" -V 2>&1)）"
  if ! make_venv; then
    PYVER="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
    apt_install "python${PYVER}-venv" || apt_install python3-venv || true
    make_venv || fail "建虚拟环境失败。Ubuntu / Debian 上先运行：apt install -y python3-venv，再重跑 ./install.sh"
  fi
fi

say "装依赖（版本和 SHA-256 都锁定在 requirements.txt 里，对不上就不装）"
.venv/bin/python -m pip install --disable-pip-version-check -q --require-hashes -r requirements.txt \
  || fail "依赖没装上（网络问题就重跑一次；哈希对不上说明下载到的包和锁定的不一样，不要绕过）"

# ---------------------------------------------------------------- Lighter 官方签名库
check_signer() { [ -f "$SIGNER_PATH" ] && echo "${SIGNER_SHA256}  ${SIGNER_PATH}" | sha256sum -c --status; }
if check_signer; then
  say "Lighter 官方签名库已在（${SIGNER_VERSION}，SHA-256 校验通过）"
elif [ "$(uname -s)-$(uname -m)" != "Linux-x86_64" ]; then
  say "这台机器是 $(uname -s)-$(uname -m)：Lighter 官方签名库这里只配了 Linux x86_64 版。纸面能跑，实盘跑不了。"
else
  say "下载 Lighter 官方签名库 ${SIGNER_VERSION}（elliottech/lighter-go 的 release）"
  command -v curl >/dev/null 2>&1 || apt_install curl ca-certificates || fail "需要 curl"
  curl -fL --retry 3 -sS -o "${SIGNER_PATH}.part" "$SIGNER_URL" || fail "签名库下载失败，重跑一次"
  mv "${SIGNER_PATH}.part" "$SIGNER_PATH"
  if ! check_signer; then
    rm -f "$SIGNER_PATH"
    fail "签名库的 SHA-256 和登记的官方值对不上，已删除。重跑一次；还不行就别用，来历不明的签名库能拿走你的 API 私钥"
  fi
  echo "    SHA-256 校验通过"
fi
chmod 755 lib; chmod 644 "$SIGNER_PATH" 2>/dev/null || true

# ---------------------------------------------------------------- 面板：证书、密码
PUBLIC_IP=""
if [ "$MODE" = public ]; then
  PUBLIC_IP="$(curl -fsS -m 6 https://api.ipify.org 2>/dev/null || true)"
  case "$PUBLIC_IP" in *[!0-9a-fA-F.:]*|'') PUBLIC_IP="$(hostname -I 2>/dev/null | awk '{print $1}')" ;; esac
  if [ ! -s data/tls/cert.pem ] || [ ! -s data/tls/key.pem ]; then
    say "生成面板的 HTTPS 证书（自签，10 年）"
    command -v openssl >/dev/null 2>&1 || apt_install openssl || fail "需要 openssl"
    mkdir -p data/tls; chmod 700 data/tls
    SAN="DNS:localhost,IP:127.0.0.1"
    [ -n "$PUBLIC_IP" ] && SAN="${SAN},IP:${PUBLIC_IP}"
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
      -keyout data/tls/key.pem -out data/tls/cert.pem -subj "/CN=hedgebot-panel" \
      -addext "subjectAltName=${SAN}" >/dev/null 2>&1 || fail "证书生成失败（openssl 版本太老？）"
    chmod 600 data/tls/key.pem data/tls/cert.pem
  fi
fi

NEW_PASSWORD=""
if [ ! -s data/auth.json ] || [ "$RESET_PW" = 1 ]; then
  NEW_PASSWORD="$(.venv/bin/python main.py passwd --generate | sed -n 's/^面板密码：//p')"
  [ -n "$NEW_PASSWORD" ] || fail "面板密码没生成出来"
fi

say "自测（不连网，几秒）"
SELFTEST_LOG="$(mktemp)"
if ! .venv/bin/python -m unittest discover -s tests >"$SELFTEST_LOG" 2>&1; then
  tail -30 "$SELFTEST_LOG"; rm -f "$SELFTEST_LOG"
  fail "自测没通过（上面是输出），先别用。把输出发给作者"
fi
tail -1 "$SELFTEST_LOG"; rm -f "$SELFTEST_LOG"

printf 'MODE=%s\nPORT=%s\n' "$MODE" "$PORT" > data/install.env

# ---------------------------------------------------------------- systemd 服务
SERVE_ARGS="--host ${HOST} --port ${PORT}"
[ "$MODE" = local ] && SERVE_ARGS="${SERVE_ARGS} --no-tls"
SCHEME=https; [ "$MODE" = local ] && SCHEME=http
STARTED=0
if [ "$WANT_SERVICE" = 1 ] && have_systemd; then
  say "装 systemd 服务 ${SERVICE}（开机自启、崩了自动拉起）"
  as_root tee "$UNIT" >/dev/null <<EOF
[Unit]
Description=Lighter <-> Entropy hedge bot (panel on port ${PORT})
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=20

[Service]
Type=simple
User=$(id -un)
WorkingDirectory=${DIR}
ExecStart=${DIR}/.venv/bin/python -u ${DIR}/main.py serve ${SERVE_ARGS}
Restart=on-failure
RestartSec=5
# 停的时候给在途的单子留时间出结果
TimeoutStopSec=40
KillSignal=SIGTERM
Environment=PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
UMask=0077
# 收紧权限：除了 data/ 哪里都不能写，拿不到任何特权
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=${DIR}/data
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
LockPersonality=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
CapabilityBoundingSet=
AmbientCapabilities=

[Install]
WantedBy=multi-user.target
EOF
  as_root systemctl daemon-reload
  as_root systemctl enable "$SERVICE" >/dev/null 2>&1 || true
  as_root systemctl restart "$SERVICE"
  for _ in $(seq 1 40); do
    if curl -ksf -m 3 -o /dev/null "${SCHEME}://127.0.0.1:${PORT}/" 2>/dev/null; then STARTED=1; break; fi
    sleep 0.5
  done
  if [ "$STARTED" != 1 ]; then
    as_root journalctl -u "$SERVICE" -n 25 --no-pager 2>/dev/null || true
    fail "服务装上了，但面板没起来（上面是日志）。端口 ${PORT} 被别的程序占了的话：./install.sh --port 换一个"
  fi
  if [ "$MODE" = public ] && [ -z "${HEDGEBOT_NO_FIREWALL:-}" ]; then
    if command -v ufw >/dev/null 2>&1 && as_root ufw status 2>/dev/null | grep -q "Status: active"; then
      as_root ufw allow "${PORT}/tcp" >/dev/null && echo "    防火墙（ufw）已放行 ${PORT}/tcp"
    elif command -v firewall-cmd >/dev/null 2>&1 && as_root firewall-cmd --state >/dev/null 2>&1; then
      as_root firewall-cmd --permanent --add-port="${PORT}/tcp" >/dev/null && as_root firewall-cmd --reload >/dev/null \
        && echo "    防火墙（firewalld）已放行 ${PORT}/tcp"
    fi
  fi
fi

# ---------------------------------------------------------------- 结果
echo
echo "════════════════════════════════════════════════════════════"
if [ "$STARTED" = 1 ]; then echo " 装好了，机器人已经在后台运行（纸面模式，不会下真单）。"; else echo " 环境装好了。"; fi
echo "════════════════════════════════════════════════════════════"
if [ "$MODE" = local ]; then
  echo " 面板只监听本机。在你自己的电脑上开一个终端运行（别关）："
  echo "     ssh -L ${PORT}:127.0.0.1:${PORT} $(id -un)@服务器IP"
  echo " 然后浏览器打开：  http://127.0.0.1:${PORT}/"
else
  echo " 面板地址：  https://${PUBLIC_IP:-服务器IP}:${PORT}/"
  echo " 第一次打开浏览器会提示「连接不是私密连接 / 证书不受信任」——证书是这台服务器自己签的，"
  echo " 点「高级」→「继续前往」就行。请用 Chrome / Edge / Safari，别用微信、QQ 内置的浏览器。"
  FINGERPRINT="$(openssl x509 -in data/tls/cert.pem -noout -fingerprint -sha256 2>/dev/null | sed 's/^.*=//')"
  [ -n "$FINGERPRINT" ] && echo " 想核对的话，证书的 SHA-256 指纹是：" && echo "     ${FINGERPRINT}"
  echo " 打不开：到云服务商的控制台（安全组 / 防火墙）放行 TCP ${PORT} 端口。"
fi
if [ -n "$NEW_PASSWORD" ]; then
  echo
  echo " 面板密码：  ${NEW_PASSWORD}"
  echo " （只显示这一次，记下来。忘了：./install.sh --reset-password）"
fi
echo
if [ "$STARTED" = 1 ]; then
  echo " 看日志：    journalctl -u ${SERVICE} -f"
  echo " 重启 / 停： systemctl restart ${SERVICE}    systemctl stop ${SERVICE}"
  echo " 升级：      git pull && ./install.sh"
else
  echo " 前台启动：  .venv/bin/python main.py serve ${SERVE_ARGS}"
  if [ "$WANT_SERVICE" = 1 ]; then echo " （这台机器没有 systemd 或没有 root 权限，没装成后台服务）"; fi
fi
echo " 停服务不会平仓：已有的对冲仓位留在交易所上，下次启动接着管。"
