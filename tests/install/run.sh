#!/usr/bin/env bash
# 在一个干净的容器里按 README 的步骤装一遍，再启动、登录、看两家行情连上没有。需要 docker。
#
#   tests/install/run.sh ubuntu:24.04        光镜像（连 curl 都没有，安装器要自己补）
#   tests/install/run.sh ubuntu:26.04 1      先装上 python3 / curl / openssl，模拟云服务器镜像
#
# 装的是工作区里 git 已跟踪的文件（含没提交的改动；新文件要先 git add）。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
IMAGE="${1:?用法：tests/install/run.sh <镜像> [0|1]}"
PREINSTALL="${2:-0}"
SRC="$(mktemp -d)"
trap 'rm -rf "$SRC"' EXIT
(cd "$ROOT" && git ls-files -z | xargs -0 tar -cf - | tar -xf - -C "$SRC")
chmod -R a+rX "$SRC"
docker run --rm -e PREINSTALL="$PREINSTALL" -v "$SRC":/src:ro "$IMAGE" bash /src/tests/install/in-container.sh
