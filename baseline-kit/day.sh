#!/usr/bin/env bash
# Day 1-10 取数脚本统一入口
set -euo pipefail
cd "$(dirname "$0")"

case "${1:-help}" in
  selftest)
    python baseline_kit.py selftest
    python probe.py selftest
    python compare.py selftest
    ;;
  probe)
    python probe.py -c "${2:-config.yaml}"
    ;;
  run)
    python baseline_kit.py run -c "${2:-config.yaml}" -o "${3:-baseline.csv}"
    ;;
  export)
    python baseline_kit.py export -c "${2:-config.yaml}" -o "${3:-exported}"
    ;;
  compare)
    python compare.py "${2:?需要源 A}" "${3:?需要源 B}" -t "${4:-20}"
    ;;
  *)
    cat <<'USAGE'
用法：
  ./day.sh selftest                              三个脚本自检，先跑这个
  ./day.sh probe  [config.yaml]                  Day 3-5 数据源体检
  ./day.sh run    [config.yaml] [baseline.csv]   Day 6-8 取数
  ./day.sh export [config.yaml] [目录]           从 Issue 与部署状态导出 CSV 并算基线
  ./day.sh compare a.csv b.csv [阈值]            Day 9-10 交叉验证
USAGE
    ;;
esac
