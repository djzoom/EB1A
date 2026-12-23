#!/usr/bin/env bash
# 本机值守入口（逻辑在 local_watch.py）。文件名沿用旧的，已装过的 crontab 不用改。
#
#   bash scripts/uscis_chart_watch.sh            # 跑一次
#   bash scripts/uscis_chart_watch.sh --install  # 装成每小时一次的后台任务
#   bash scripts/uscis_chart_watch.sh --remove   # 卸载
set -uo pipefail
exec python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/local_watch.py" "$@"
