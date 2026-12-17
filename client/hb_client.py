#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hb-agent —— 内网 Linux 设备侧心跳客户端

纯 Python 标准库实现（要求 Python >= 3.6），特点：
  * 低内存：无第三方依赖，常驻 RSS 约 10~14 MB；配合 systemd MemoryMax 限制更稳
  * 低流量：默认文本模式心跳 "P\\n" 仅 2 字节（含 TCP/IP 头约 44 字节）
            60s 一次心跳 ≈ 每天 120 KB 上下行
  * 抗断网：指数退避重连 + PONG 超时判死 + TCP Keepalive
  * 可远程调参：服务端可热更新心跳间隔 / 忙碌间隔 / 超时等参数
  * 指令执行在独立 worker 线程，长指令不会阻塞心跳

用法：
    python3 hb_client.py -c /etc/hb-agent/agent.json
    python3 hb_client.py --init-config /etc/hb-agent/agent.json
    python3 hb_client.py -c agent.json --once     # 连一次并打印握手结果后退出（自检）
"""

import argparse
import base64
import json
import logging
import os
import platform
import random
import select
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time

try:
    import queue
except ImportError:  # pragma: no cover
    import Queue as queue  # type: ignore

# 心跳模式常量
MODE_COMMAND = "command"    # 指令态：高频，低延迟
MODE_NORMAL  = "normal"     # 普通态：平衡
MODE_HEARTBEAT = "heartbeat"  # 心跳态：低频保活，指数退避
MODE_HEARTBEAT_MAX = 1800   # 心跳态最长间隔（秒）
MODE_HEARTBEAT_STEP = 15    # 每次退避增加（秒）
MODE_IDLE_TO_HEARTBEAT = 3  # 连续多少次空闲后切入心跳态

# ----------------------------- 协议常量（与服务端一致） ----------------------- #
MAGIC = 0xA7
T_HELLO, T_HELLO_ACK, T_PING, T_PONG = 0x01, 0x02, 0x03, 0x04
T_CMD, T_CMD_ACK, T_CMD_RESULT, T_CFG = 0x05, 0x06, 0x07, 0x08
T_PULL, T_BYE, T_ERR = 0x09, 0x0A, 0x0B

PONG_FLAG_CMD_PENDING = 0x01
PONG_FLAG_CFG_CHANGED = 0x02

DEFAULT_CONFIG = {
    "server_host": "127.0.0.1",
    "server_port": 9500,
    "device_id": "",                  # 留空则自动生成（machine-id / hostname）
    "device_token": "CHANGE-ME-device",
    "protocol_mode": "text",          # text（2 字节心跳）| bin（4 字节心跳）
    "use_tls": False,
    "tls_insecure": False,
    "tls_ca": "",
    "heartbeat_interval": 60,
    "busy_interval": 5,
    "busy_hold": 30,
    "pong_timeout": 15,
    "reconnect_min": 3,
    "reconnect_max": 120,
    "connect_timeout": 10,
    "state_file": "/var/lib/hb-agent/state.json",
    "allow_shell": False,             # 是否允许服务端下发 shell 指令（默认关闭）
    "allow_privileged": False,        # 是否允许 reboot 之类的高危指令
    "cmd_timeout": 60,
    "log_level": "INFO",
    "tags": {},                       # 自定义元信息，会随注册上报
}

# 可被服务端热更新的字段
REMOTE_TUNABLE = (
    "heartbeat_interval", "busy_interval", "busy_hold",
    "pong_timeout", "reconnect_min", "reconnect_max",
)


# ----------------------------- 工具函数 ----------------------------- #
def b64e(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return base64.b64encode(data).decode("ascii")


def b64d(text):
    if not text:
        return b""
    pad = "=" * (-len(text) % 4)
    return base64.b64decode(text + pad)


def auto_device_id():
    """优先用 machine-id（重装系统才会变），其次 hostname+MAC。"""
    for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(p, "r") as f:
                mid = f.read().strip()
            if mid:
                return "%s-%s" % (socket.gethostname()[:24], mid[:8])
        except OSError:
            continue
    try:
        import uuid as _uuid
        return "%s-%x" % (socket.gethostname()[:24], _uuid.getnode() & 0xFFFFFF)
    except Exception:
        return socket.gethostname()[:32] or "unknown-device"


def read_first_line(path, default=""):
    try:
        with open(path, "r") as f:
            return f.readline().strip()
    except OSError:
        return default


def collect_meta(cfg):
    meta = {
        "host": socket.gethostname(),
        "os": "%s %s" % (platform.system(), platform.release()),
        "py": platform.python_version(),
        "agent": "1.0",
        "boot": int(time.time() - uptime_seconds()),
    }
    tags = cfg.get("tags") or {}
    if isinstance(tags, dict):
        for k, v in list(tags.items())[:10]:
            meta[str(k)[:16]] = str(v)[:48]
    return meta


def uptime_seconds():
    try:
        with open("/proc/uptime", "r") as f:
            return float(f.read().split()[0])
    except Exception:
        return 0.0


# ----------------------------- 指令处理器 ----------------------------- #
def cmd_test(args, cfg):
    """测试指令：验证链路是否通、设备是否能正常执行。"""
    return True, json.dumps({
        "msg": "hb-agent test ok",
        "echo": args.get("echo", ""),
        "host": socket.gethostname(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "uptime_s": int(uptime_seconds()),
    }, ensure_ascii=False)


def cmd_ping(args, cfg):
    return True, "pong"


def cmd_sysinfo(args, cfg):
    info = {
        "host": socket.gethostname(),
        "uptime_s": int(uptime_seconds()),
        "loadavg": read_first_line("/proc/loadavg"),
        "kernel": platform.release(),
    }
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith(("MemTotal", "MemAvailable")):
                    k, v = line.split(":", 1)
                    info[k] = v.strip()
    except OSError:
        pass
    try:
        st = os.statvfs("/")
        info["disk_free_mb"] = int(st.f_bavail * st.f_frsize / 1048576)
    except Exception:
        pass
    return True, json.dumps(info, ensure_ascii=False)


def cmd_echo(args, cfg):
    return True, str(args.get("text", ""))


def cmd_reboot(args, cfg):
    if not cfg.get("allow_privileged"):
        return False, "privileged commands disabled (allow_privileged=false)"
    delay = int(args.get("delay", 3))
    subprocess.Popen(["/bin/sh", "-c", "sleep %d && /sbin/reboot" % delay])
    return True, "reboot scheduled in %ds" % delay


def cmd_shell(args, cfg):
    if not cfg.get("allow_shell"):
        return False, "shell commands disabled (allow_shell=false)"
    script = args.get("script") or args.get("cmd") or ""
    if not script:
        return False, "missing 'script'"
    timeout = int(args.get("timeout") or cfg.get("cmd_timeout") or 60)
    try:
        p = subprocess.Popen(
            ["/bin/sh", "-c", script],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        try:
            out = p.communicate(timeout=timeout)[0]
        except subprocess.TimeoutExpired:
            p.kill()
            out = p.communicate()[0]
            return False, "timeout after %ds\n%s" % (timeout, out.decode("utf-8", "replace")[:4000])
        text = out.decode("utf-8", "replace")[:8000]
        return p.returncode == 0, "rc=%d\n%s" % (p.returncode, text)
    except Exception as e:
        return False, "exec error: %s" % e


def cmd_set_gpio(args, cfg):
    """
    物联网示例：开关灯 / 控制继电器。
    调用方式： {"name": "set_gpio", "args": {"pin": 17, "value": 1}}

    默认走 sysfs GPIO；实际设备上可改成 gpioset / 厂商 SDK / MQTT 转发。
    """
    if not cfg.get("allow_privileged"):
        return False, "GPIO 控制未启用（allow_privileged=false）"
    try:
        pin = int(args["pin"])
        value = 1 if int(args.get("value", 0)) else 0
    except (KeyError, TypeError, ValueError):
        return False, "需要参数 pin(int) 与 value(0/1)"
    base = "/sys/class/gpio"
    try:
        if not os.path.isdir("%s/gpio%d" % (base, pin)):
            with open("%s/export" % base, "w") as f:
                f.write(str(pin))
            time.sleep(0.1)
        with open("%s/gpio%d/direction" % (base, pin), "w") as f:
            f.write("out")
        with open("%s/gpio%d/value" % (base, pin), "w") as f:
            f.write(str(value))
        return True, "gpio%d = %d" % (pin, value)
    except Exception as e:
        return False, "gpio error: %s" % e


HANDLERS = {
    "test": cmd_test,
    "ping": cmd_ping,
    "sysinfo": cmd_sysinfo,
    "echo": cmd_echo,
    "reboot": cmd_reboot,
    "shell": cmd_shell,
    "set_gpio": cmd_set_gpio,
}


# ----------------------------- 客户端主体 ----------------------------- #
class Agent(object):
    def __init__(self, cfg, cfg_path=None):
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.stop_flag = False
        self.sock = None
        self.mode = cfg.get("protocol_mode", "text")
        self.rbuf = b""
        self.awaiting_pong = 0.0
        self.backoff = float(cfg["reconnect_min"])
        self.cmd_q = queue.Queue()      # 待执行指令
        self.res_q = queue.Queue()      # 执行结果
        self.worker = None
        self.stats = {"pings": 0, "cmds": 0, "reconnects": 0, "tx": 0, "rx": 0}
        self._load_state()
        # === 心跳模式状态机 ===
        self.hb_mode = MODE_NORMAL          # 当前模式
        self.idle_count = 0                  # 连续空闲心跳数
        self.hb_interval_eff = 0            # 当前实际生效的心跳间隔（由模式决定）
        self.cmd_active_until = 0.0         # 指令态保持到什么时候

    # ---------- 状态持久化（保存服务端下发的参数，断网重启也生效） ----------
    def _load_state(self):
        path = self.cfg.get("state_file")
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                st = json.load(f)
            pol = st.get("policy") or {}
            for k in REMOTE_TUNABLE:
                if k in pol:
                    self.cfg[k] = pol[k]
            LOG.debug("loaded state from %s", path)
        except Exception as e:
            LOG.debug("load state failed: %s", e)

    def _save_state(self, policy):
        path = self.cfg.get("state_file")
        if not path:
            return
        try:
            d = os.path.dirname(os.path.abspath(path))
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"policy": policy, "ts": int(time.time())}, f)
            os.replace(tmp, path)
        except Exception as e:
            LOG.debug("save state failed: %s", e)

    # ---------- 网络 ----------
    def connect(self):
        host = self.cfg["server_host"]
        port = int(self.cfg["server_port"])
        s = socket.create_connection((host, port), timeout=float(self.cfg["connect_timeout"]))
        s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for opt, val in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
            o = getattr(socket, opt, None)
            if o is not None:
                try:
                    s.setsockopt(socket.IPPROTO_TCP, o, val)
                except OSError:
                    pass
        try:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        if self.cfg.get("use_tls"):
            ctx = ssl.create_default_context()
            if self.cfg.get("tls_ca"):
                ctx.load_verify_locations(self.cfg["tls_ca"])
            if self.cfg.get("tls_insecure"):
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            s = ctx.wrap_socket(s, server_hostname=host)
        s.settimeout(None)
        self.sock = s
        self.rbuf = b""
        return s

    def send(self, data):
        if not data or self.sock is None:
            return
        self.sock.sendall(data)
        self.stats["tx"] += len(data)

    def enc(self, mtype, obj=None):
        """按当前模式编码一条消息。"""
        if self.mode == "bin":
            if mtype in (T_PING, T_PULL, T_BYE):
                return struct.pack(">BBH", MAGIC, mtype, 0)
            payload = json.dumps(obj or {}, ensure_ascii=False).encode("utf-8")
            return struct.pack(">BBH", MAGIC, mtype, len(payload)) + payload
        # 文本行模式
        if mtype == T_PING:
            return b"P\n"
        if mtype == T_PULL:
            return b"L\n"
        if mtype == T_BYE:
            return b"B\n"
        if mtype == T_HELLO:
            return ("H %s %s %s\n" % (
                obj["device_id"], obj["token"],
                json.dumps(obj.get("meta") or {}, ensure_ascii=False, separators=(",", ":")),
            )).encode("utf-8")
        if mtype == T_CMD_ACK:
            return ("A %s\n" % obj["id"]).encode("ascii")
        if mtype == T_CMD_RESULT:
            return ("R %s %d %s\n" % (
                obj["id"], 1 if obj["ok"] else 0, b64e(obj.get("output") or ""),
            )).encode("ascii")
        return b""

    def recv_messages(self):
        """非阻塞读取并解析出全部完整消息，返回 [(mtype, obj), ...]。"""
        chunk = self.sock.recv(4096)
        if not chunk:
            raise ConnectionError("server closed connection")
        self.stats["rx"] += len(chunk)
        self.rbuf += chunk
        out = []
        while True:
            if self.mode == "bin":
                if len(self.rbuf) < 4:
                    break
                if self.rbuf[0] != MAGIC:
                    raise ConnectionError("bad magic byte")
                ln = struct.unpack(">H", self.rbuf[2:4])[0]
                if len(self.rbuf) < 4 + ln:
                    break
                mtype = self.rbuf[1]
                payload = self.rbuf[4:4 + ln]
                self.rbuf = self.rbuf[4 + ln:]
                out.append(self._decode_bin(mtype, payload))
            else:
                idx = self.rbuf.find(b"\n")
                if idx < 0:
                    if len(self.rbuf) > 65536:
                        raise ConnectionError("line too long")
                    break
                line = self.rbuf[:idx]
                self.rbuf = self.rbuf[idx + 1:]
                msg = self._decode_text(line)
                if msg:
                    out.append(msg)
        return out

    @staticmethod
    def _decode_bin(mtype, payload):
        if mtype == T_PONG:
            return T_PONG, {"flags": payload[0] if payload else 0}
        try:
            obj = json.loads(payload.decode("utf-8")) if payload else {}
        except Exception:
            obj = {}
        return mtype, obj

    @staticmethod
    def _decode_text(line):
        s = line.decode("utf-8", "replace").strip()
        if not s:
            return None
        tag = s[0]
        if tag == "O":
            parts = s.split(" ", 1)
            flags = 0
            if len(parts) > 1:
                try:
                    flags = int(parts[1])
                except ValueError:
                    flags = 0
            return T_PONG, {"flags": flags}
        if tag == "A":
            try:
                return T_HELLO_ACK, json.loads(s[2:])
            except Exception:
                return T_HELLO_ACK, {}
        if tag == "C":
            parts = s.split(" ", 3)
            if len(parts) < 3:
                return None
            args = {}
            if len(parts) == 4:
                try:
                    args = json.loads(b64d(parts[3]).decode("utf-8"))
                except Exception:
                    args = {}
            return T_CMD, {"id": parts[1], "name": parts[2], "args": args}
        if tag == "F":
            try:
                return T_CFG, json.loads(s[2:])
            except Exception:
                return T_CFG, {}
        if tag == "E":
            return T_ERR, {"msg": s[2:]}
        return None

    # ---------- 配置热更新 ----------
    def apply_policy(self, pol):
        changed = {}
        for k in REMOTE_TUNABLE:
            if k in pol:
                try:
                    v = int(pol[k])
                except (TypeError, ValueError):
                    continue
                if self.cfg.get(k) != v:
                    changed[k] = v
                    self.cfg[k] = v
        if changed:
            LOG.info("policy updated by server: %s", changed)
            self._save_state({k: self.cfg[k] for k in REMOTE_TUNABLE})
        return changed

    # ---------- 心跳模式状态机 ----------
    def _enter_command(self):
        """进入指令态（高频心跳）。"""
        if self.hb_mode != MODE_COMMAND:
            self.hb_mode = MODE_COMMAND
            LOG.info("heartbeat mode -> command (高频)")
        self.idle_count = 0
        self.cmd_active_until = max(self.cmd_active_until, time.time() + float(self.cfg["busy_hold"]))

    def _enter_normal(self):
        if self.hb_mode != MODE_NORMAL:
            self.hb_mode = MODE_NORMAL
            LOG.info("heartbeat mode -> normal (平衡)")
        self.idle_count = 0

    def _enter_heartbeat(self):
        if self.hb_mode != MODE_HEARTBEAT:
            self.hb_mode = MODE_HEARTBEAT
            self.idle_count = 0   # 进入心跳态后重新开始计
            LOG.info("heartbeat mode -> heartbeat (低频保活, 指数退避)")

    def _heartbeat_interval_eff(self):
        """计算当前模式下实际的心跳间隔。"""
        base = float(self.cfg["heartbeat_interval"])
        if self.hb_mode == MODE_COMMAND:
            return float(self.cfg["busy_interval"])   # 指令态直接用 busy_interval
        if self.hb_mode == MODE_NORMAL:
            return base
        # 心跳态：指数退避
        step = MODE_HEARTBEAT_STEP * max(1, self.idle_count // 3)  # 每 3 次心跳加一档
        return min(base + step, MODE_HEARTBEAT_MAX)

    def _tick_idle(self):
        """一次心跳完没收到指令，调用一下。"""
        self.idle_count += 1
        # 指令态到期 → 普通态
        if self.hb_mode == MODE_COMMAND and time.time() > self.cmd_active_until:
            self._enter_normal()
        # 普通态空闲太久 → 心跳态
        if self.hb_mode == MODE_NORMAL and self.idle_count >= MODE_IDLE_TO_HEARTBEAT * 2:
            self._enter_heartbeat()
        # 心跳态继续累积
        return self._heartbeat_interval_eff()

    # ---------- 指令执行 worker ----------
    def _worker_loop(self):
        while not self.stop_flag:
            try:
                item = self.cmd_q.get(timeout=1.0)
            except queue.Empty:
                continue
            if item is None:
                break
            cid, name, args = item
            handler = HANDLERS.get(name)
            t0 = time.time()
            if handler is None:
                ok, out = False, "unknown command: %s" % name
            else:
                try:
                    ok, out = handler(args or {}, self.cfg)
                except Exception as e:
                    ok, out = False, "handler error: %s" % e
            LOG.info("cmd done id=%s name=%s ok=%s (%.2fs)", cid, name, ok, time.time() - t0)
            self.res_q.put((cid, ok, str(out)[:8000]))

    # ---------- 主循环 ----------
    def run(self):
        self.worker = threading.Thread(target=self._worker_loop, name="cmd-worker", daemon=True)
        self.worker.start()
        while not self.stop_flag:
            try:
                self.session()
            except KeyboardInterrupt:
                break
            except Exception as e:
                LOG.warning("session ended: %s", e)
            if self.stop_flag:
                break
            self.stats["reconnects"] += 1
            self._close_sock()
            delay = min(self.backoff, float(self.cfg["reconnect_max"]))
            delay = delay * (0.8 + 0.4 * random.random())  # 抖动，避免设备同时重连打爆服务端
            LOG.info("reconnect in %.1fs", delay)
            end = time.time() + delay
            while not self.stop_flag and time.time() < end:
                time.sleep(min(0.5, end - time.time()))
            self.backoff = min(self.backoff * 2, float(self.cfg["reconnect_max"]))
        self._close_sock()
        LOG.info("agent stopped; stats=%s", self.stats)

    def _close_sock(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def session(self, handshake_only=False):
        cfg = self.cfg
        LOG.info("connecting to %s:%s (%s)", cfg["server_host"], cfg["server_port"], self.mode)
        self.connect()

        # --- 注册 ---
        self.send(self.enc(T_HELLO, {
            "device_id": cfg["device_id"],
            "token": cfg["device_token"],
            "meta": collect_meta(cfg),
        }))

        # --- 等待 HELLO_ACK ---
        deadline = time.time() + float(cfg["connect_timeout"])
        acked = False
        while time.time() < deadline and not acked:
            r, _, _ = select.select([self.sock], [], [], max(0.1, deadline - time.time()))
            if not r:
                continue
            for mtype, obj in self.recv_messages():
                if mtype == T_HELLO_ACK:
                    self.apply_policy(obj)
                    acked = True
                    LOG.info("registered as '%s'; heartbeat=%ss busy=%ss",
                             cfg["device_id"], cfg["heartbeat_interval"], cfg["busy_interval"])
                elif mtype == T_ERR:
                    raise ConnectionError("server rejected: %s" % obj.get("msg"))
        if not acked:
            raise ConnectionError("no HELLO_ACK from server")

        if handshake_only:
            self.send(self.enc(T_BYE))
            return True

        self.backoff = float(cfg["reconnect_min"])
        last_ping = 0.0
        self.awaiting_pong = 0.0   # >0 表示已发 PING 但还没收到 PONG

        while not self.stop_flag:
            t = time.time()
            interval = self._heartbeat_interval_eff()
            wait = max(0.0, (last_ping + interval) - t)
            if not self.res_q.empty():
                wait = 0.0          # 有结果待回传，立刻处理
            wait = min(wait, 1.0)   # 最长睡 1s，保证信号与超时检查及时

            r, _, _ = select.select([self.sock], [], [], wait)
            if r:
                for mtype, obj in self.recv_messages():
                    self._handle(mtype, obj)

            # 回传指令执行结果
            while True:
                try:
                    cid, ok, out = self.res_q.get_nowait()
                except queue.Empty:
                    break
                self.send(self.enc(T_CMD_RESULT, {"id": cid, "ok": ok, "output": out}))
                self._enter_command()

            t = time.time()
            # PONG 超时判死：比干等 TCP 超时快得多，触发后立即重连
            if self.awaiting_pong and (t - self.awaiting_pong) > cfg["pong_timeout"]:
                raise ConnectionError("PONG timeout (>%ss)" % cfg["pong_timeout"])

            # 模式状态机决定当前心跳间隔
            interval = self._heartbeat_interval_eff()
            self.hb_interval_eff = interval
            if t - last_ping >= interval:
                self.send(self.enc(T_PING))
                self.stats["pings"] += 1
                last_ping = t
                if not self.awaiting_pong:
                    self.awaiting_pong = t
                # 一次心跳完：idle 计数 +1，可能触发模式切换
                self._tick_idle()
                LOG.debug("ping sent (mode=%s interval=%.0fs idle_count=%d)",
                          self.hb_mode, interval, self.idle_count)

        self.send(self.enc(T_BYE))
        return True

    def _handle(self, mtype, obj):
        if mtype == T_PONG:
            self.awaiting_pong = 0.0
            flags = obj.get("flags", 0)
            if flags & PONG_FLAG_CMD_PENDING:
                LOG.debug("server has pending command, pulling")
                self._enter_command()
                self.send(self.enc(T_PULL))
        elif mtype == T_CMD:
            cid = obj.get("id")
            name = obj.get("name")
            LOG.info("cmd recv id=%s name=%s", cid, name)
            self.send(self.enc(T_CMD_ACK, {"id": cid}))
            self.stats["cmds"] += 1
            self._enter_command()        # 收到指令 → 进入指令态（高频心跳）
            self.cmd_q.put((cid, name, obj.get("args") or {}))
        elif mtype == T_CFG:
            self.apply_policy(obj)
        elif mtype == T_HELLO_ACK:
            self.apply_policy(obj)
        elif mtype == T_ERR:
            LOG.error("server error: %s", obj.get("msg"))


# ----------------------------- 启动 ----------------------------- #
def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    elif path:
        sys.stderr.write("警告: 配置文件不存在 %s，将使用默认值/环境变量\n" % os.path.abspath(path))
    # 环境变量覆盖，方便容器化部署
    for env, key, cast in (
        ("HB_SERVER_HOST", "server_host", str),
        ("HB_SERVER_PORT", "server_port", int),
        ("HB_DEVICE_ID", "device_id", str),
        ("HB_DEVICE_TOKEN", "device_token", str),
        ("HB_INTERVAL", "heartbeat_interval", int),
    ):
        v = os.environ.get(env)
        if v:
            try:
                cfg[key] = cast(v)
            except ValueError:
                pass
    if not cfg.get("device_id"):
        cfg["device_id"] = auto_device_id()
    return cfg


def write_config_template(path):
    tpl = dict(DEFAULT_CONFIG)
    tpl["device_id"] = auto_device_id()
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(tpl, f, indent=2, ensure_ascii=False)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    print("配置模板已写入: %s" % path)
    print("请修改 server_host / device_token 后再启动")


def main():
    ap = argparse.ArgumentParser(description="hb-agent 心跳客户端")
    ap.add_argument("-c", "--config", default=os.environ.get("HB_AGENT_CONFIG", "/etc/hb-agent/agent.json"))
    ap.add_argument("--init-config", metavar="PATH", help="生成配置模板后退出")
    ap.add_argument("--once", action="store_true", help="只做一次连接+注册自检")
    ap.add_argument("--server", help="覆盖服务端地址 host:port")
    ap.add_argument("--id", help="覆盖 device_id")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if args.init_config:
        write_config_template(args.init_config)
        return 0

    cfg = load_config(args.config)
    if args.server:
        if ":" in args.server:
            h, p = args.server.rsplit(":", 1)
            cfg["server_host"], cfg["server_port"] = h, int(p)
        else:
            cfg["server_host"] = args.server
    if args.id:
        cfg["device_id"] = args.id

    level = logging.DEBUG if args.verbose else getattr(
        logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-5s: %(message)s",
        datefmt="%H:%M:%S",
    )

    agent = Agent(cfg, args.config)

    if args.once:
        try:
            agent.session(handshake_only=True)
            print("OK: 注册成功，device_id=%s" % cfg["device_id"])
            print("生效参数: heartbeat=%ss busy=%ss pong_timeout=%ss" % (
                cfg["heartbeat_interval"], cfg["busy_interval"], cfg["pong_timeout"]))
            return 0
        except Exception as e:
            print("FAIL: %s" % e)
            return 1
        finally:
            agent._close_sock()

    def _sig(signum, frame):
        LOG.info("signal %s received, shutting down", signum)
        agent.stop_flag = True
        try:
            if agent.sock:
                agent.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    LOG.info("hb-agent starting: device_id=%s server=%s:%s",
             cfg["device_id"], cfg["server_host"], cfg["server_port"])
    agent.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
