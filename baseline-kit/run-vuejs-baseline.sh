#!/usr/bin/env bash
# 等配额重置后，从 vuejs/docs 导出失败/缺陷 CSV 并算基线。
# 一条命令只取一次数：export 会把 failures.csv、defects.csv、baseline.csv 一起写出来。
set -euo pipefail
cd "$(dirname "$0")"

remaining=$(curl -s --max-time 10 https://api.github.com/rate_limit \
  | python -c 'import sys,json;print(json.load(sys.stdin)["resources"]["core"]["remaining"])')
echo "当前配额剩余：$remaining"
if [ "$remaining" -lt 50 ]; then
  echo "配额不足（本命令约需 47 次），等重置后再跑。" >&2
  exit 1
fi

./day.sh export config_vuejs_docs.yaml exported_vuejs
