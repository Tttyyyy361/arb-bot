#!/usr/bin/env bash
# 一键安装：建虚拟环境、装依赖、下载并校验 Lighter 官方签名库、生成 config.yaml（纸面模式）。
# 用法：./install.sh            需要 Linux x86_64、Python 3.9+
#       PYTHON=/path/to/python3.11 ./install.sh     指定用哪个 Python
set -euo pipefail
cd "$(dirname "$0")"

SIGNER_VERSION="v1.0.16"
SIGNER_SHA256="94e528bfd965801de24a5feb7fd63730c120455bce0989b7c54abb62c9d6e69e"
SIGNER_URL="https://github.com/elliottech/lighter-go/releases/download/${SIGNER_VERSION}/lighter-signer-linux-amd64.so"
SIGNER_PATH="lib/lighter-signer-linux-amd64.so"

PYTHON="${PYTHON:-python3}"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "找不到 $PYTHON。先装 Python 3.9 以上（Ubuntu：sudo apt install -y python3 python3-venv）。" >&2
  exit 1
fi
"$PYTHON" - <<'EOF'
import sys
if sys.version_info < (3, 9):
    sys.exit(f"Python 版本太低：{sys.version.split()[0]}，需要 3.9 以上")
EOF

# 虚拟环境：里面要有 pip 才算建好了（系统没装 python3-venv 时 `python -m venv` 会留下一个没有 pip 的半成品）。
make_venv() {
  if "$PYTHON" -m venv .venv >/dev/null 2>&1 && [ -x .venv/bin/pip ]; then
    return 0
  fi
  rm -rf .venv
  if command -v uv >/dev/null 2>&1; then
    if uv venv --seed .venv >/dev/null 2>&1 && [ -x .venv/bin/pip ]; then
      return 0
    fi
    rm -rf .venv
  fi
  return 1
}
if [ ! -x .venv/bin/python ] || [ ! -x .venv/bin/pip ]; then
  echo "==> 建虚拟环境 .venv"
  rm -rf .venv
  if ! make_venv; then
    echo "建虚拟环境失败。Ubuntu / Debian 上先：sudo apt install -y python3-venv，然后重跑 ./install.sh" >&2
    exit 1
  fi
fi
echo "==> 装依赖"
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt

mkdir -p lib data
check_signer() {
  [ -f "$SIGNER_PATH" ] && echo "${SIGNER_SHA256}  ${SIGNER_PATH}" | sha256sum -c --status
}
if check_signer; then
  echo "==> Lighter 签名库已在（${SIGNER_VERSION}，SHA-256 校验通过）"
elif [ "$(uname -s)-$(uname -m)" != "Linux-x86_64" ]; then
  echo "==> 这台机器是 $(uname -s)-$(uname -m)：官方签名库这里只配了 Linux x86_64 版，实盘跑不了（纸面不受影响）。"
else
  echo "==> 下载 Lighter 官方签名库 ${SIGNER_VERSION}"
  curl -fL --retry 3 -o "${SIGNER_PATH}.part" "$SIGNER_URL"
  mv "${SIGNER_PATH}.part" "$SIGNER_PATH"
  if ! check_signer; then
    echo "签名库 SHA-256 对不上，已删除。别用来历不明的文件，重跑一次 ./install.sh。" >&2
    rm -f "$SIGNER_PATH"
    exit 1
  fi
  echo "    校验通过"
fi

if [ ! -f config.yaml ]; then
  cp config.example.yaml config.yaml
  chmod 600 config.yaml
  echo "==> 生成了 config.yaml（纸面模式，凭据都是空的）"
fi

echo "==> 自测"
SELFTEST_LOG="$(mktemp)"
if ! .venv/bin/python -m unittest discover -s tests >"$SELFTEST_LOG" 2>&1; then
  tail -30 "$SELFTEST_LOG"
  rm -f "$SELFTEST_LOG"
  echo "自测没通过（上面是输出）。先别上实盘。" >&2
  exit 1
fi
tail -1 "$SELFTEST_LOG"
rm -f "$SELFTEST_LOG"

cat <<'EOF'

装好了。
  看两家有哪些同名合约：  .venv/bin/python main.py pairs
  纸面跑（不碰钱）：      .venv/bin/python main.py run
  面板：                  http://127.0.0.1:8910/   （远程：ssh -L 8910:127.0.0.1:8910 你的服务器）
  实盘：先在 config.yaml 里填两家的凭据 → .venv/bin/python main.py check → 把 mode 改成 live → run
EOF
