#!/usr/bin/env bash
# 本地 bot 启停脚本（无需 systemd，也不依赖开机自启）
#
#   ./botctl.sh start     后台启动
#   ./botctl.sh stop      停止
#   ./botctl.sh restart   重启
#   ./botctl.sh status    查看状态
#   ./botctl.sh logs      跟踪日志
#
# 为什么要 setsid：直接 `python src/main.py &` 启动的进程挂在当前终端/进程组上，
# 终端一关或父进程一结束就被连带杀掉（实测过：DSH 的 bash 任务被中止，
# bot 也跟着没了，日志里没有任何关闭记录）。setsid 让它脱离控制终端独立成组。

set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

PY="$PROJECT_DIR/.venv/bin/python"
ENTRY="$PROJECT_DIR/src/main.py"
PID_FILE="$PROJECT_DIR/.local_state_bak/bot.pid"
CONSOLE_LOG="$PROJECT_DIR/logs/console.log"

mkdir -p "$(dirname "$PID_FILE")" "$PROJECT_DIR/logs"

# 找出真正在跑的 bot 进程（排除本脚本自身）
find_pid() {
    local pid
    local args
    if [[ -r "$PID_FILE" ]] && read -r pid <"$PID_FILE" && [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then
        args="$(ps -ww -p "$pid" -o args= 2>/dev/null)"
        # 只认本项目启动的实例。
        if [[ "$args" == "$PY $ENTRY" ]]; then
            echo "$pid"
            return
        fi
    fi
    # 兼容直接用 uv run 启动的实例，不匹配 uv 父进程或其他项目。
    pgrep -f '^([^ ]*/)?python([0-9.]+)? src/main[.]py$' 2>/dev/null | while read -r pid; do
        if [[ "$(readlink "/proc/$pid/cwd")" == "$PROJECT_DIR" ]]; then
            echo "$pid"
            break
        fi
    done
}

is_running() {
    local pid
    pid="$(find_pid)"
    [ -n "$pid" ]
}

do_start() {
    if is_running; then
        echo "已在运行（PID $(find_pid)），未重复启动"
        return 0
    fi
    # 先同步，再直接启动解释器，确保记录的 PID 属于 bot 而非 uv。
    UV_PROJECT_ENVIRONMENT="$PROJECT_DIR/.venv" uv sync --locked --no-dev --inexact || return 1

    echo "启动中... 控制台输出 → $CONSOLE_LOG"
    local before
    before="$(latest_log)"
    setsid nohup "$PY" "$ENTRY" >>"$CONSOLE_LOG" 2>&1 &
    local pid=$!
    echo "$pid" >"$PID_FILE"

    # 等它真正起来（最多 30 秒）。
    # 必须等一个「比启动前更新」的新日志，否则会把上一次运行的日志
    # 当成这次的启动成功信号（旧日志里当然也有「飞书机器人已启动」）。
    local i new_log
    for i in $(seq 1 30); do
        sleep 1
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "❌ 启动失败，进程已退出。最近的控制台输出：" >&2
            tail -20 "$CONSOLE_LOG" >&2
            rm -f "$PID_FILE"
            return 1
        fi
        new_log="$(latest_log)"
        if [ -n "$new_log" ] && [ "$new_log" != "$before" ] \
           && grep -q "飞书机器人已启动" "$new_log" 2>/dev/null; then
            echo "✅ 已启动（PID $pid）"
            echo "   运行日志: $new_log"
            return 0
        fi
    done
    echo "⚠️ 进程在跑（PID $pid），但 30 秒内没等到启动完成标志，请检查日志："
    echo "   $(latest_log)"
    return 0
}

do_stop() {
    local pid
    pid="$(find_pid)"
    if [ -z "$pid" ]; then
        echo "没有在运行的 bot 进程"
        rm -f "$PID_FILE"
        return 0
    fi
    echo "停止中（PID $pid）..."
    kill "$pid" 2>/dev/null
    local i
    for i in $(seq 1 20); do
        sleep 1
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "✅ 已停止"
            rm -f "$PID_FILE"
            return 0
        fi
    done
    echo "⚠️ 20 秒未退出，强制结束" >&2
    kill -9 "$pid" 2>/dev/null
    rm -f "$PID_FILE"
}

latest_log() {
    ls -t "$PROJECT_DIR"/logs/run_*.log 2>/dev/null | head -1
}

do_status() {
    local pid
    pid="$(find_pid)"
    if [ -z "$pid" ]; then
        # 进程查不到时用日志兜底：浏览器/GUI 或某些沙箱里 pgrep 看不到
        # 别的进程，但日志还在长就说明它活着。
        local log
        log="$(latest_log)"
        if [ -n "$log" ] && [ -n "$(find "$log" -mmin -3 2>/dev/null)" ]; then
            echo "状态: ✅ 运行中（PID 不可见，但日志仍在更新）"
            echo "运行日志: $log"
            echo "最近一行: $(tail -1 "$log" | cut -c1-100)"
            return 0
        fi
        echo "状态: ⛔ 未运行"
        return 1
    fi
    echo "状态: ✅ 运行中（PID $pid）"
    echo "启动至今: $(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ')"
    echo "运行日志: $(latest_log)"
}

do_logs() {
    local log
    log="$(latest_log)"
    if [ -z "$log" ]; then
        echo "还没有运行日志"
        return 1
    fi
    echo "跟踪 $log（Ctrl+C 退出）"
    tail -f "$log"
}

case "${1:-status}" in
    start)   do_start ;;
    stop)    do_stop ;;
    restart) do_stop; sleep 1; do_start ;;
    status)  do_status ;;
    logs)    do_logs ;;
    *)
        echo "用法: $0 {start|stop|restart|status|logs}" >&2
        exit 2
        ;;
esac
