#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# hb-agent-sh —— 纯 bash 心跳客户端（超低内存备选方案）
#
# 适用场景：设备上没有 Python，或内存极度紧张（本脚本常驻 RSS 约 3~5 MB）
# 依赖：bash >= 4（需要 /dev/tcp 支持，编译时未禁用 --disable-net-redirections）
#       可选：base64、timeout（coreutils），用于指令结果回传
#
# 使用：
#   ./hb_client.sh /etc/hb-agent/agent.env
#   或用环境变量直接跑：
#   HB_HOST=1.2.3.4 HB_PORT=9500 HB_TOKEN=xxx ./hb_client.sh
#
# 局限：仅支持文本行模式；指令执行是串行的（长指令会推迟心跳）。
#       对功能完整性有要求请使用 hb_client.py。
# ---------------------------------------------------------------------------
set -uo pipefail

CONF="${1:-/etc/hb-agent/agent.env}"
[ -f "$CONF" ] && . "$CONF"

HB_HOST="${HB_HOST:-127.0.0.1}"
HB_PORT="${HB_PORT:-9500}"
HB_TOKEN="${HB_TOKEN:-CHANGE-ME-device}"
HB_INTERVAL="${HB_INTERVAL:-60}"          # 空闲心跳间隔（秒）
HB_BUSY_INTERVAL="${HB_BUSY_INTERVAL:-5}" # 忙碌心跳间隔（秒）
HB_BUSY_HOLD="${HB_BUSY_HOLD:-30}"        # 忙碌保持时长（秒）
HB_PONG_TIMEOUT="${HB_PONG_TIMEOUT:-15}"  # 等待 PONG 超时（秒）
HB_RECONNECT_MIN="${HB_RECONNECT_MIN:-3}"
HB_RECONNECT_MAX="${HB_RECONNECT_MAX:-120}"
HB_ALLOW_SHELL="${HB_ALLOW_SHELL:-0}"     # 是否允许服务端下发 shell 指令
HB_LOG_TAG="${HB_LOG_TAG:-hb-agent-sh}"

# 自动生成 device_id：hostname + machine-id 前 8 位
if [ -z "${HB_DEVICE_ID:-}" ]; then
    _mid=""
    [ -r /etc/machine-id ] && _mid="$(head -c 8 /etc/machine-id)"
    [ -z "$_mid" ] && [ -r /var/lib/dbus/machine-id ] && _mid="$(head -c 8 /var/lib/dbus/machine-id)"
    [ -z "$_mid" ] && _mid="$(printf '%04x' $$)"
    HB_DEVICE_ID="$(hostname | cut -c1-24)-${_mid}"
fi

log() { printf '%s %s: %s\n' "$(date '+%F %T')" "$HB_LOG_TAG" "$*"; }

BUSY_UNTIL=0
STOP=0
trap 'STOP=1' TERM INT

b64() {
    if command -v base64 >/dev/null 2>&1; then
        printf '%s' "$1" | base64 | tr -d '\n'
    else
        printf ''
    fi
}
unb64() {
    if command -v base64 >/dev/null 2>&1; then
        printf '%s' "$1" | base64 -d 2>/dev/null
    else
        printf ''
    fi
}

# --------------------------- 指令处理 --------------------------------------
# 新增物联网指令时在这里加分支即可（例如 set_gpio 开关灯）
run_command() {
    local name="$1" args="$2" out="" ok=1
    case "$name" in
        test)
            out="hb-agent-sh test ok | host=$(hostname) | time=$(date '+%F %T') | uptime=$(cut -d' ' -f1 /proc/uptime 2>/dev/null)"
            ;;
        ping)
            out="pong"
            ;;
        sysinfo)
            out="host=$(hostname); uptime=$(cut -d' ' -f1 /proc/uptime 2>/dev/null); load=$(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null); mem=$(awk '/MemAvailable/{print $2" kB"}' /proc/meminfo 2>/dev/null)"
            ;;
        echo)
            out="$args"
            ;;
        set_gpio)
            # args 形如 {"pin":17,"value":1}
            local pin val
            pin="$(printf '%s' "$args" | sed -n 's/.*"pin"[: ]*\([0-9]\+\).*/\1/p')"
            val="$(printf '%s' "$args" | sed -n 's/.*"value"[: ]*\([0-9]\+\).*/\1/p')"
            if [ -n "$pin" ] && [ -n "$val" ]; then
                [ -d "/sys/class/gpio/gpio$pin" ] || echo "$pin" > /sys/class/gpio/export 2>/dev/null
                echo out > "/sys/class/gpio/gpio$pin/direction" 2>/dev/null
                if echo "$val" > "/sys/class/gpio/gpio$pin/value" 2>/dev/null; then
                    out="gpio$pin = $val"
                else
                    out="write gpio$pin failed"; ok=0
                fi
            else
                out="need pin & value"; ok=0
            fi
            ;;
        shell)
            if [ "$HB_ALLOW_SHELL" = "1" ]; then
                local script
                script="$(printf '%s' "$args" | sed -n 's/.*"script"[: ]*"\(.*\)".*/\1/p')"
                out="$(timeout 60 sh -c "$script" 2>&1 | head -c 4000)" || ok=0
            else
                out="shell disabled (HB_ALLOW_SHELL=0)"; ok=0
            fi
            ;;
        *)
            out="unknown command: $name"; ok=0
            ;;
    esac
    printf '%s\t%s' "$ok" "$out"
}

# --------------------------- 一次会话 --------------------------------------
session() {
    exec 3<>"/dev/tcp/${HB_HOST}/${HB_PORT}" || return 1
    log "connected to ${HB_HOST}:${HB_PORT} as ${HB_DEVICE_ID}"

    printf 'H %s %s {"host":"%s","agent":"sh-1.0"}\n' \
        "$HB_DEVICE_ID" "$HB_TOKEN" "$(hostname)" >&3 || return 1

    # 等待 HELLO_ACK
    local line
    if ! IFS= read -r -t 10 line <&3; then
        log "no HELLO_ACK"; return 1
    fi
    case "$line" in
        A\ *) log "registered ok" ;;
        E\ *) log "server rejected: ${line#E }"; return 2 ;;
        *)    log "unexpected reply: $line"; return 1 ;;
    esac
    # 从 ACK 中解析服务端下发的心跳间隔
    local srv_iv srv_busy srv_hold
    srv_iv="$(printf '%s' "$line" | sed -n 's/.*"heartbeat_interval"[: ]*\([0-9]\+\).*/\1/p')"
    srv_busy="$(printf '%s' "$line" | sed -n 's/.*"busy_interval"[: ]*\([0-9]\+\).*/\1/p')"
    srv_hold="$(printf '%s' "$line" | sed -n 's/.*"busy_hold"[: ]*\([0-9]\+\).*/\1/p')"
    [ -n "$srv_iv" ] && HB_INTERVAL="$srv_iv"
    [ -n "$srv_busy" ] && HB_BUSY_INTERVAL="$srv_busy"
    [ -n "$srv_hold" ] && HB_BUSY_HOLD="$srv_hold"
    log "policy: interval=${HB_INTERVAL}s busy=${HB_BUSY_INTERVAL}s hold=${HB_BUSY_HOLD}s"

    local last_ping=0 waiting_pong=0 nowts iv
    while [ "$STOP" -eq 0 ]; do
        nowts=$(date +%s)
        if [ "$nowts" -lt "$BUSY_UNTIL" ]; then iv="$HB_BUSY_INTERVAL"; else iv="$HB_INTERVAL"; fi

        if [ $((nowts - last_ping)) -ge "$iv" ]; then
            printf 'P\n' >&3 || return 1
            last_ping=$nowts
            [ "$waiting_pong" -eq 0 ] && waiting_pong=$nowts
        fi

        # 最多阻塞 1 秒读一行，保证能及时发心跳/响应信号
        if IFS= read -r -t 1 line <&3; then
            case "$line" in
                O*)
                    waiting_pong=0
                    local flags="${line#O }"
                    if [ "${flags:-0}" != "0" ] && [ $(( ${flags:-0} & 1 )) -eq 1 ]; then
                        printf 'L\n' >&3            # 拉取待执行指令
                        BUSY_UNTIL=$(( $(date +%s) + HB_BUSY_HOLD ))
                    fi
                    ;;
                C\ *)
                    # C <id> <name> <base64(args)>
                    set -- $line
                    local cid="$2" cname="$3" cargs_b64="${4:-}"
                    printf 'A %s\n' "$cid" >&3      # 立刻 ACK
                    BUSY_UNTIL=$(( $(date +%s) + HB_BUSY_HOLD ))
                    log "cmd recv id=$cid name=$cname"
                    local cargs res rok rout
                    cargs="$(unb64 "$cargs_b64")"
                    res="$(run_command "$cname" "$cargs")"
                    rok="${res%%$'\t'*}"
                    rout="${res#*$'\t'}"
                    printf 'R %s %s %s\n' "$cid" "$rok" "$(b64 "$rout")" >&3
                    log "cmd done id=$cid ok=$rok"
                    ;;
                F\ *)
                    srv_iv="$(printf '%s' "$line" | sed -n 's/.*"heartbeat_interval"[: ]*\([0-9]\+\).*/\1/p')"
                    srv_busy="$(printf '%s' "$line" | sed -n 's/.*"busy_interval"[: ]*\([0-9]\+\).*/\1/p')"
                    srv_hold="$(printf '%s' "$line" | sed -n 's/.*"busy_hold"[: ]*\([0-9]\+\).*/\1/p')"
                    [ -n "$srv_iv" ] && HB_INTERVAL="$srv_iv"
                    [ -n "$srv_busy" ] && HB_BUSY_INTERVAL="$srv_busy"
                    [ -n "$srv_hold" ] && HB_BUSY_HOLD="$srv_hold"
                    log "policy updated: interval=${HB_INTERVAL}s busy=${HB_BUSY_INTERVAL}s"
                    ;;
                E\ *)
                    log "server error: ${line#E }"; return 2 ;;
                "") : ;;
                *) : ;;
            esac
        else
            # read 超时或连接断开
            if ! { true >&3; } 2>/dev/null; then
                log "connection lost"; return 1
            fi
        fi

        nowts=$(date +%s)
        if [ "$waiting_pong" -ne 0 ] && [ $((nowts - waiting_pong)) -gt "$HB_PONG_TIMEOUT" ]; then
            log "PONG timeout"; return 1
        fi
    done

    printf 'B\n' >&3 2>/dev/null
    exec 3<&- 2>/dev/null
    exec 3>&- 2>/dev/null
    return 0
}

# --------------------------- 主循环 ----------------------------------------
log "starting: device_id=${HB_DEVICE_ID} server=${HB_HOST}:${HB_PORT}"
BACKOFF="$HB_RECONNECT_MIN"
while [ "$STOP" -eq 0 ]; do
    session
    rc=$?
    exec 3<&- 2>/dev/null
    exec 3>&- 2>/dev/null
    [ "$STOP" -ne 0 ] && break
    if [ "$rc" -eq 2 ]; then
        log "fatal (auth/protocol), retry in 60s"
        sleep 60
        continue
    fi
    log "disconnected, reconnect in ${BACKOFF}s"
    sleep "$BACKOFF"
    BACKOFF=$(( BACKOFF * 2 ))
    [ "$BACKOFF" -gt "$HB_RECONNECT_MAX" ] && BACKOFF="$HB_RECONNECT_MAX"
done
log "stopped"
