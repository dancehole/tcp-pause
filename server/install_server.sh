#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# 公网服务器一键安装 hb-hub
#   sudo ./install_server.sh
#   sudo ./install_server.sh --tcp-port 9500 --http-port 9600
#   sudo ./install_server.sh --uninstall
# ---------------------------------------------------------------------------
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR=/opt/hb-hub
CONF_DIR=/etc/hb-hub
DATA_DIR=/var/lib/hb-hub
TCP_PORT=9500
HTTP_PORT=9600
UNINSTALL=0

while [ $# -gt 0 ]; do
    case "$1" in
        --tcp-port) TCP_PORT="$2"; shift 2 ;;
        --http-port) HTTP_PORT="$2"; shift 2 ;;
        --uninstall) UNINSTALL=1; shift ;;
        -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
        *) echo "未知参数: $1"; exit 1 ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "请用 root 运行（sudo）"; exit 1; }

if [ "$UNINSTALL" -eq 1 ]; then
    systemctl disable --now hb-hub 2>/dev/null || true
    rm -f /etc/systemd/system/hb-hub.service
    systemctl daemon-reload
    rm -rf "$INSTALL_DIR"
    echo "已卸载（$CONF_DIR 与 $DATA_DIR 保留）"
    exit 0
fi

PY=$(command -v python3) || { echo "需要 python3"; exit 1; }
echo ">> 使用 $PY ($("$PY" -V 2>&1))"

id -u hbhub >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin hbhub
mkdir -p "$INSTALL_DIR" "$CONF_DIR" "$DATA_DIR" "$INSTALL_DIR/../hb-hub-web"

install -m 0755 "$SRC_DIR/hub_server.py" "$INSTALL_DIR/hub_server.py"
if [ -d "$SRC_DIR/../web" ]; then
    mkdir -p "$INSTALL_DIR/web"
    cp -f "$SRC_DIR/../web/"*.html "$INSTALL_DIR/web/" 2>/dev/null || true
fi

if [ ! -f "$CONF_DIR/config.json" ]; then
    "$PY" "$INSTALL_DIR/hub_server.py" --init-config "$CONF_DIR/config.json"
    "$PY" - "$CONF_DIR/config.json" <<PYEOF
import json, sys
p = sys.argv[1]
c = json.load(open(p))
c["tcp_port"] = int("$TCP_PORT")
c["http_port"] = int("$HTTP_PORT")
c["db_path"] = "$DATA_DIR/hub.db"
c["web_dir"] = "$INSTALL_DIR/web"
json.dump(c, open(p, "w"), indent=2, ensure_ascii=False)
PYEOF
    chmod 600 "$CONF_DIR/config.json"
else
    echo ">> 已存在 $CONF_DIR/config.json，保留不覆盖"
fi

chown -R hbhub:hbhub "$DATA_DIR" "$CONF_DIR"

install -m 0644 "$SRC_DIR/systemd/hb-hub.service" /etc/systemd/system/hb-hub.service
systemctl daemon-reload
systemctl enable hb-hub
systemctl restart hb-hub
sleep 1
systemctl --no-pager --lines=20 status hb-hub || true

DEV_TOKEN=$(python3 -c "import json;print(json.load(open('$CONF_DIR/config.json'))['device_token'])")
ADM_TOKEN=$(python3 -c "import json;print(json.load(open('$CONF_DIR/config.json'))['admin_token'])")

cat <<EOF

============================================================
安装完成。

  TCP  心跳端口: $TCP_PORT   （需在云安全组/防火墙放行）
  HTTP  API 端口: $HTTP_PORT  （需放行）

  device_token = $DEV_TOKEN      <- 内网设备安装时使用
  admin_token  = $ADM_TOKEN      <- 网页/接口下发指令时使用

放行端口示例：
  ufw allow $TCP_PORT/tcp && ufw allow $HTTP_PORT/tcp
  firewall-cmd --add-port=$TCP_PORT/tcp --add-port=$HTTP_PORT/tcp --permanent && firewall-cmd --reload

自检：
  curl http://127.0.0.1:$HTTP_PORT/api/health

常用命令：
  systemctl status hb-hub
  journalctl -u hb-hub -f
============================================================
EOF
