#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="$SCRIPT_DIR/.venv/bin/python"
PID_DIR="$SCRIPT_DIR/run"
PID_FILE="$PID_DIR/mcp-log-analytics.pid"
LOG_DIR="$SCRIPT_DIR/logs"
LOG_FILE="$LOG_DIR/service.log"

runtime_value() {
  local key="$1"
  local fallback="$2"
  "$PYTHON" - "$key" "$fallback" "$SCRIPT_DIR/.env" <<'PY'
import os
import sys
from dotenv import dotenv_values

key, fallback, env_path = sys.argv[1:]
value = dotenv_values(env_path).get(key) if os.path.exists(env_path) else None
print(value or fallback)
PY
}

require_runtime() {
  if [[ ! -x "$PYTHON" ]]; then
    echo "Python environment missing. Run: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
    exit 1
  fi
}

read_pid() {
  [[ -f "$PID_FILE" ]] && tr -d '[:space:]' < "$PID_FILE"
}

owns_process() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  local command
  command="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  [[ "$command" == *"server.py"* ]] || return 1
  if command -v lsof >/dev/null 2>&1; then
    local cwd
    cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1)"
    [[ -z "$cwd" || "$cwd" == "$SCRIPT_DIR" ]] || return 1
  fi
}

health_url() {
  local port
  port="$(runtime_value APP_PORT 5088)"
  echo "http://127.0.0.1:${port}/api/health/ready"
}

wait_ready() {
  local pid="$1"
  local url
  url="$(health_url)"
  for _ in {1..30}; do
    if curl --silent --fail --max-time 2 "$url" >/dev/null 2>&1; then
      echo "Service ready: $url"
      return 0
    fi
    if ! owns_process "$pid"; then
      echo "Service exited before becoming ready. Last log lines:" >&2
      tail -n 30 "$LOG_FILE" 2>/dev/null || true
      return 1
    fi
    sleep 1
  done
  echo "Readiness check timed out: $url" >&2
  return 1
}

start_service() {
  require_runtime
  mkdir -p "$PID_DIR" "$LOG_DIR"
  local existing
  existing="$(read_pid || true)"
  if [[ -n "$existing" ]] && owns_process "$existing"; then
    echo "Service already running (PID $existing)."
    return 0
  fi
  [[ -f "$SCRIPT_DIR/.env" ]] || {
    echo "Missing $SCRIPT_DIR/.env. Copy .env.example and configure it first." >&2
    exit 1
  }
  rm -f "$PID_FILE"
  (
    cd "$SCRIPT_DIR"
    nohup "$PYTHON" server.py >> "$LOG_FILE" 2>&1 &
    echo "$!" > "$PID_FILE"
  )
  local pid
  pid="$(read_pid)"
  echo "Starting MCP Log Analytics (PID $pid)..."
  wait_ready "$pid"
}

stop_service() {
  local pid
  pid="$(read_pid || true)"
  if [[ -z "$pid" ]]; then
    echo "Service is not running."
    return 0
  fi
  if ! owns_process "$pid"; then
    echo "PID file does not belong to this project; refusing to signal PID $pid." >&2
    rm -f "$PID_FILE"
    return 1
  fi
  kill -TERM "$pid"
  for _ in {1..15}; do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PID_FILE"
      echo "Service stopped."
      return 0
    fi
    sleep 1
  done
  if owns_process "$pid"; then
    kill -KILL "$pid"
  fi
  rm -f "$PID_FILE"
  echo "Service force-stopped after timeout."
}

status_service() {
  require_runtime
  local pid
  pid="$(read_pid || true)"
  if [[ -z "$pid" ]] || ! owns_process "$pid"; then
    echo "Service: stopped"
    return 1
  fi
  local url
  url="$(health_url)"
  if curl --silent --fail --max-time 2 "$url" >/dev/null 2>&1; then
    echo "Service: running (PID $pid, ready, $url)"
    return 0
  fi
  echo "Service: running (PID $pid), but readiness check failed: $url"
  return 1
}

show_logs() {
  mkdir -p "$LOG_DIR"
  touch "$LOG_FILE"
  tail -n 100 -f "$LOG_FILE"
}

open_service() {
  require_runtime
  local port url
  port="$(runtime_value APP_PORT 5088)"
  url="http://127.0.0.1:${port}/"
  if command -v open >/dev/null 2>&1; then
    open "$url"
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$url"
  else
    echo "$url"
  fi
}

show_help() {
  cat <<'EOF'
Usage: ./manage.sh <command>

Commands:
  start     Start the service and wait for readiness
  resume    Alias for start
  stop      Stop only this project's recorded process
  pause     Alias for stop
  restart   Stop, start, and verify readiness
  status    Show PID ownership and readiness status
  logs      Follow the service log
  open      Open the dashboard in the local browser
  help      Show this help
EOF
}

command="${1:-help}"
case "$command" in
  start|resume) start_service ;;
  stop|pause) stop_service ;;
  restart) stop_service; start_service ;;
  status) status_service ;;
  logs) show_logs ;;
  open) open_service ;;
  help|-h|--help) show_help ;;
  *) echo "Unknown command: $command" >&2; show_help; exit 2 ;;
esac
