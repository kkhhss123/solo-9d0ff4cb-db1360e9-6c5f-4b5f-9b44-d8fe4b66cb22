#!/usr/bin/env bash
# 启动/停止测试服务并驱动整进程重启测试。数据目录由 DATA_DIR 指定。
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export DATA_DIR="${DATA_DIR:-/tmp/restart-data}"
export ENABLE_TEST_RESET=1
export PYTHONPATH="/tmp/pylibs:$ROOT${PYTHONPATH:+:$PYTHONPATH}"
PIDFILE=/tmp/duty-recorder.pid
LOG="${LOG:-/tmp/restart-srv.log}"

start() {
  nohup python3 -m flask --app app.web:app run --host 127.0.0.1 --port 8000 \
    > "$LOG" 2>&1 &
  echo $! > "$PIDFILE"
  for _ in $(seq 1 50); do
    if curl -sf -o /dev/null "http://127.0.0.1:8000/api/state"; then return 0; fi
    sleep 0.1
  done
  echo "服务启动失败" >&2; tail -20 "$LOG" >&2; return 1
}

stop() {
  if [ -f "$PIDFILE" ]; then
    kill "$(cat "$PIDFILE")" 2>/dev/null || true
    for _ in $(seq 1 50); do kill -0 "$(cat "$PIDFILE")" 2>/dev/null || break; sleep 0.1; done
    rm -f "$PIDFILE"
  fi
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  *) echo "用法: $0 start|stop|restart" >&2; exit 2 ;;
esac
