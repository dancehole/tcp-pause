#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
模拟设备"异常断电/拔网线"：建立连接并注册，随后完全静默（不发 FIN、不发心跳）。
用于验证服务端在多长时间内能把该设备判定为离线。

用法：
    python3 tools/test_deadlink.py 127.0.0.1 19500 dev-tok-123 ghost-dev-01
"""
import json
import socket
import sys
import time


def main():
    host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 9500
    token = sys.argv[3] if len(sys.argv) > 3 else "CHANGE-ME-device"
    dev = sys.argv[4] if len(sys.argv) > 4 else "ghost-dev-01"
    beats = int(sys.argv[5]) if len(sys.argv) > 5 else 2

    s = socket.create_connection((host, port), timeout=10)
    s.sendall(("H %s %s %s\n" % (dev, token, json.dumps({"host": "ghost"}))).encode())
    s.settimeout(10)
    ack = s.recv(4096).decode("utf-8", "replace").strip()
    print("[%s] HELLO_ACK: %s" % (time.strftime("%H:%M:%S"), ack[:160]))
    if ack.startswith("E "):
        return 1

    pol = {}
    try:
        pol = json.loads(ack[2:])
    except Exception:
        pass
    iv = pol.get("heartbeat_interval", 60)

    for i in range(beats):
        s.sendall(b"P\n")
        print("[%s] ping #%d sent" % (time.strftime("%H:%M:%S"), i + 1))
        try:
            print("[%s] recv: %r" % (time.strftime("%H:%M:%S"), s.recv(64)))
        except socket.timeout:
            print("no pong")
        time.sleep(iv)

    print("\n>>> 从现在开始完全静默（模拟断电），不再发送任何数据，也不关闭 socket")
    print(">>> 预期服务端在 心跳间隔×允许丢失数+宽限 = %d×%d+%d = %d 秒内判定离线\n" % (
        iv, pol.get("miss_limit", 3), pol.get("offline_grace", 15),
        iv * pol.get("miss_limit", 3) + pol.get("offline_grace", 15)))
    t0 = time.time()
    s.settimeout(300)
    try:
        while True:
            data = s.recv(1024)
            if not data:
                print("[%s] +%.1fs 服务端主动断开了连接（已判定离线）" % (
                    time.strftime("%H:%M:%S"), time.time() - t0))
                break
            print("[%s] +%.1fs recv %r" % (time.strftime("%H:%M:%S"), time.time() - t0, data))
    except socket.timeout:
        print("超过 300 秒服务端仍未断开，检查配置")
    except OSError as e:
        print("[%s] +%.1fs socket error: %s（服务端已断开）" % (
            time.strftime("%H:%M:%S"), time.time() - t0, e))
    s.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
