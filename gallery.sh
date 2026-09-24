#!/bin/bash
# Portrait Gallery 服务管理脚本
# 用法: ./gallery.sh {start|stop|restart|status}

PROJECT_DIR="/Users/lukai/portrait-gallery"
PYTHON_BIN="/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
VENV_PYTHON="$PROJECT_DIR/.venv/bin/python"
MAIN_SCRIPT="$PROJECT_DIR/app/main.py"
PID_FILE="$PROJECT_DIR/gallery.pid"
LOG_FILE="$PROJECT_DIR/gallery.log"

# 检查进程是否运行
is_running() {
    if [ -f "$PID_FILE" ]; then
        PID=$(cat "$PID_FILE")
        if ps -p "$PID" > /dev/null 2>&1; then
            return 0
        else
            rm -f "$PID_FILE"
            return 1
        fi
    fi
    return 1
}

# 启动服务
start() {
    if is_running; then
        echo "✅ 画廊服务已在运行中 (PID: $(cat "$PID_FILE"))"
        return 0
    fi

    echo "🚀 正在启动画廊服务..."

    # 切换到项目目录
    cd "$PROJECT_DIR" || exit 1

    # 设置环境变量
    export PYTHONPATH="$PROJECT_DIR/app:$PYTHONPATH"
    export PYTHONUNBUFFERED=1

    # 优先使用虚拟环境，如果不存在则使用系统 Python
    if [ -f "$VENV_PYTHON" ]; then
        PYTHON="$VENV_PYTHON"
        echo "🐍 使用虚拟环境: $VENV_PYTHON"
    else
        PYTHON="$PYTHON_BIN"
        echo "🐍 使用系统 Python: $PYTHON_BIN"
    fi

    # 后台启动服务
    nohup "$PYTHON" "$MAIN_SCRIPT" >> "$LOG_FILE" 2>&1 &
    PID=$!

    # 保存 PID
    echo $PID > "$PID_FILE"

    # 等待 2 秒检查是否启动成功
    sleep 2
    if is_running; then
        echo "✅ 画廊服务启动成功 (PID: $PID)"
        echo "📊 访问地址: http://localhost:18889"
        echo "📝 日志文件: $LOG_FILE"
    else
        echo "❌ 画廊服务启动失败，请查看日志: $LOG_FILE"
        rm -f "$PID_FILE"
        return 1
    fi
}

# 停止服务
stop() {
    if ! is_running; then
        echo "⚠️  画廊服务未在运行"
        return 0
    fi

    PID=$(cat "$PID_FILE")
    echo "🛑 正在停止画廊服务 (PID: $PID)..."

    # 发送 SIGTERM
    kill "$PID" 2>/dev/null

    # 等待最多 10 秒
    for i in {1..10}; do
        if ! ps -p "$PID" > /dev/null 2>&1; then
            rm -f "$PID_FILE"
            echo "✅ 画廊服务已停止"
            return 0
        fi
        sleep 1
    done

    # 如果还在运行，强制终止
    if ps -p "$PID" > /dev/null 2>&1; then
        echo "⚠️  服务未响应，强制终止..."
        kill -9 "$PID" 2>/dev/null
        sleep 1
    fi

    rm -f "$PID_FILE"
    echo "✅ 画廊服务已停止"
}

# 重启服务
restart() {
    echo "🔄 重启画廊服务..."
    stop
    sleep 2
    start
}

# 查看状态
status() {
    if is_running; then
        PID=$(cat "$PID_FILE")
        echo "✅ 画廊服务正在运行"
        echo "   PID: $PID"
        echo "   端口: 18889"
        echo "   访问: http://localhost:18889"

        # 检查端口是否真的在监听
        if netstat -an | grep "\.18889 " | grep -q LISTEN; then
            echo "   状态: 🟢 端口已监听"
        else
            echo "   状态: 🟡 进程运行中但端口未监听（可能正在启动）"
        fi

        # 显示最近 5 条日志
        if [ -f "$LOG_FILE" ]; then
            echo ""
            echo "📝 最近日志:"
            tail -5 "$LOG_FILE" | sed 's/^/   /'
        fi
    else
        echo "⚠️  画廊服务未运行"

        # 检查是否有孤立进程占用端口
        if netstat -an | grep "\.18889 " | grep -q LISTEN; then
            echo "   ⚠️  警告: 端口 18889 被占用，但 PID 文件不存在"
            echo "   可能需要手动清理进程"
        fi
    fi
}

# 主逻辑
case "$1" in
    start)
        start
        ;;
    stop)
        stop
        ;;
    restart)
        restart
        ;;
    status)
        status
        ;;
    *)
        echo "用法: $0 {start|stop|restart|status}"
        echo ""
        echo "命令说明:"
        echo "  start   - 启动画廊服务"
        echo "  stop    - 停止画廊服务"
        echo "  restart - 重启画廊服务"
        echo "  status  - 查看服务状态"
        exit 1
        ;;
esac
