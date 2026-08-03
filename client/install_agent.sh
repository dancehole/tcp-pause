#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# 内网 Linux 设备一键安装 hb-agent（含开机自启动）
#
# 用法（在设备上、以 root 执行）：
#   sudo ./install_agent.sh --server hub.example.com --port 9500 --token XXXX
# 可选参数：
#   --id <device_id>     指定设备 ID（默认 hostname-machineid）
#   --interval <sec>     心跳间隔（默认 60）
#   --sh                 安装纯 bash 版本（设备无 Python 时用）
#   --allow-shell        允许服务端下发 shell 指令
#   --allow-privileged   允许 reboot / GPIO 等特权指令
#   --uninstall          卸载
# ---------------------------------------------------------------------------
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR=/opt/hb-agent
CONF_DIR=/etc/hb-agent
STATE_DIR=/var/lib/hb-agent

SERVER=""; PORT=9500; TOKEN=""; DEVICE_ID=""; INTERVAL=60
USE_SH=0; ALLOW_SHELL=false; ALLOW_PRIV=false; UNINSTALL=0

while [ $# -gt 0 ]; do
    case "$1" in
        --server) SERVER="$2"; shift 2 ;;
        --port) PORT="$2"; shift 2 ;;
        --token) TOKEN="$2"; shift 2 ;;
        --id) DEVICE_ID="$2"; shift 2 ;;
        --interval) INTERVAL="$2"; shift 2 ;;
        --sh) USE_SH=1; shift ;;
        --allow-shell) ALLOW_SHELL=true; shift ;;
        --allow-privileged) ALLOW_PRIV=true; shift ;;
        --uninstall) UNINSTALL=1; shift ;;
        -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
        *) echo "未知参数: $1"; exit 1 ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "请用 root 运行（sudo）"; exit 1; }

SVC="hb-agent"
[ "$USE_SH" -eq 1 ] && SVC="hb-agent-sh"

if [ "$UNINSTALL" -eq 1 ]; then
    for s in hb-agent hb-agent-sh; do
        systemctl disable --now "$s" 2>/dev/null || true
        rm -f "/etc/systemd/system/$s.service"
    done
    systemctl daemon-reload
    rm -rf "$INSTALL_DIR"
    echo "已卸载（配置 $CONF_DIR 与状态 $STATE_DIR 保留，如需彻底清除请手动删除）"
    exit 0
fi

[ -n "$SERVER" ] || { echo "缺少 --server"; exit 1; }
[ -n "$TOKEN" ]  || { echo "缺少 --token（服务端 config.json 里的 device_token）"; exit 1; }

echo ">> 安装目录 $INSTALL_DIR"
mkdir -p "$INSTALL_DIR" "$CONF_DIR" "$STATE_DIR"

if [ "$USE_SH" -eq 1 ]; then
    command -v bash >/dev/null || { echo "未找到 bash"; exit 1; }
    install -m 0755 "$SRC_DIR/hb_client.sh" "$INSTALL_DIR/hb_client.sh"
    if [ ! -f "$CONF_DIR/agent.env" ]; then
        cat > "$CONF_DIR/agent.env" <<EOF
HB_HOST=$SERVER
HB_PORT=$PORT
HB_TOKEN=$TOKEN
HB_INTERVAL=$INTERVAL
HB_BUSY_INTERVAL=5
HB_BUSY_HOLD=30
HB_PONG_TIMEOUT=15
HB_ALLOW_SHELL=$([ "$ALLOW_SHELL" = true ] && echo 1 || echo 0)
$([ -n "$DEVICE_ID" ] && echo "HB_DEVICE_ID=$DEVICE_ID")
EOF
        chmod 600 "$CONF_DIR/agent.env"
        echo ">> 已生成 $CONF_DIR/agent.env"
    else
        echo ">> 已存在 $CONF_DIR/agent.env，保留不覆盖"
    fi
    install -m 0644 "$SRC_DIR/systemd/hb-agent-sh.service" /etc/systemd/system/hb-agent-sh.service
else
    PY=$(command -v python3 || true)
    [ -n "$PY" ] || { echo "未找到 python3，可改用 --sh 安装 bash 版"; exit 1; }
    echo ">> 使用 $PY ($("$PY" -V 2>&1))"
    install -m 0755 "$SRC_DIR/hb_client.py" "$INSTALL_DIR/hb_client.py"
    if [ ! -f "$CONF_DIR/agent.json" ]; then
        "$PY" "$INSTALL_DIR/hb_client.py" --init-config "$CONF_DIR/agent.json" >/dev/null
        "$PY" - "$CONF_DIR/agent.json" <<PYEOF
import json, sys
p = sys.argv[1]
c = json.load(open(p))
c["server_host"] = "$SERVER"
c["server_port"] = int("$PORT")
c["device_token"] = "$TOKEN"
c["heartbeat_interval"] = int("$INTERVAL")
c["state_file"] = "$STATE_DIR/state.json"
c["allow_shell"] = $ALLOW_SHELL
c["allow_privileged"] = $ALLOW_PRIV
did = "$DEVICE_ID"
if did:
    c["device_id"] = did
json.dump(c, open(p, "w"), indent=2, ensure_ascii=False)
print("device_id =", c["device_id"])
PYEOF
        chmod 600 "$CONF_DIR/agent.json"
        echo ">> 已生成 $CONF_DIR/agent.json"
    else
        echo ">> 已存在 $CONF_DIR/agent.json，保留不覆盖"
    fi
    install -m 0644 "$SRC_DIR/systemd/hb-agent.service" /etc/systemd/system/hb-agent.service
    if [ "$ALLOW_PRIV" = true ]; then
        sed -i 's|^ReadWritePaths=/var/lib/hb-agent$|ReadWritePaths=/var/lib/hb-agent /sys/class/gpio|' \
            /etc/systemd/system/hb-agent.service
    fi
fi

echo ">> 连通性自检"
if [ "$USE_SH" -eq 0 ]; then
    if python3 "$INSTALL_DIR/hb_client.py" -c "$CONF_DIR/agent.json" --once; then
        echo ">> 自检通过"
    else
        echo "!! 自检失败，请检查服务器地址/端口/令牌与防火墙，配置文件：$CONF_DIR/agent.json"
    fi
fi

echo ">> 启用开机自启动"
systemctl daemon-reload
systemctl enable "$SVC"
systemctl restart "$SVC"
sleep 1
systemctl --no-pager --lines=15 status "$SVC" || true

cat <<EOF

============================================================
安装完成。常用命令：
  查看状态:  systemctl status $SVC
  查看日志:  journalctl -u $SVC -f
  重启:      systemctl restart $SVC
  改配置:    ${CONF_DIR}/$([ "$USE_SH" -eq 1 ] && echo agent.env || echo agent.json)
  卸载:      $0 --uninstall
============================================================
EOF
