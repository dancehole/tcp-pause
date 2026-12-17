#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hb-hub —— 轻量心跳汇聚服务端（公网侧）

纯 Python 标准库实现（要求 Python >= 3.7），单进程内同时运行三件事：
  1) TCP 心跳服务      —— 内网设备保持长连接，周期上报心跳
  2) HTTP/JSON 管理接口 —— 供静态页面（GitHub Pages）跨域调用
  3) 可选静态页面托管   —— 直接用浏览器访问服务器也能看到面板

设计目标：
  * 低网络占用：文本模式心跳仅 2 字节（"P\\n"），二进制模式 4 字节
  * 低内存占用：无第三方依赖，SQLite 落盘，连接对象使用 __slots__
  * 快速掉线检测：应用层心跳超时 + TCP Keepalive 双保险

用法：
    python3 hub_server.py -c /etc/hb-hub/config.json
    python3 hub_server.py --init-config /etc/hb-hub/config.json   # 生成配置模板
"""

import argparse
import asyncio
import base64
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import ssl
import struct
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

LOG = logging.getLogger("hb-hub")

# --------------------------------------------------------------------------- #
# 协议常量
# --------------------------------------------------------------------------- #
MAGIC = 0xA7  # 二进制帧起始字节；首字节非 0xA7 即判定为文本行模式

T_HELLO = 0x01       # C -> S  设备注册
T_HELLO_ACK = 0x02   # S -> C  注册确认（附带策略配置）
T_PING = 0x03        # C -> S  心跳
T_PONG = 0x04        # S -> C  心跳回应（1 字节 flags）
T_CMD = 0x05         # S -> C  下发指令
T_CMD_ACK = 0x06     # C -> S  指令已接收
T_CMD_RESULT = 0x07  # C -> S  指令执行结果
T_CFG = 0x08         # S -> C  策略配置热更新
T_PULL = 0x09        # C -> S  主动拉取待执行指令
T_BYE = 0x0A         # C -> S  正常下线
T_ERR = 0x0B         # S -> C  错误

PONG_FLAG_CMD_PENDING = 0x01  # 有待执行指令
PONG_FLAG_CFG_CHANGED = 0x02  # 策略已变更

TEXT_MAX_LINE = 64 * 1024
BIN_MAX_PAYLOAD = 64 * 1024

# --------------------------------------------------------------------------- #
# 默认配置
# --------------------------------------------------------------------------- #
DEFAULT_POLICY = {
    "heartbeat_interval": 60,    # 空闲心跳间隔（秒）
    "busy_interval": 5,          # 忙碌时心跳间隔（秒）
    "busy_hold": 60,             # 忙碌状态保持时长（秒），即“忙碌等待时间”
    "pong_timeout": 15,          # 客户端等待 PONG 的超时（秒）
    "miss_limit": 1,             # 允许连续丢失的心跳个数（1=严格，丢一次即离线）
    "offline_grace": 15,         # 离线判定额外宽限（秒）
    "retransmit_interval": 20,   # 指令未确认时的重传间隔（秒）
    "max_retransmit": 3,         # 指令最大重传次数
    "cmd_ttl": 3600,             # 指令默认有效期（秒）
    "reconnect_min": 3,          # 客户端断线重连最小退避（秒）
    "reconnect_max": 120,        # 客户端断线重连最大退避（秒）
}

# 三种模式预设（前端一键应用，也作为设备 policy 存储）
MODE_PRESETS = {
    "command": {
        "label": "指令态",
        "desc": "高频心跳，低延迟远程控制",
        "heartbeat_interval": 15, "busy_interval": 1, "busy_hold": 60,
    },
    "normal": {
        "label": "普通态",
        "desc": "平衡模式，适合日常监控",
        "heartbeat_interval": 60, "busy_interval": 5, "busy_hold": 60,
    },
    "heartbeat": {
        "label": "心跳态",
        "desc": "低频保活，指数退避到 1800s",
        "heartbeat_interval": 120, "busy_interval": 15, "busy_hold": 60,
    },
}

POLICY_INT_RANGE = {
    "heartbeat_interval": (5, 86400),
    "busy_interval": (1, 3600),
    "busy_hold": (0, 3600),
    "pong_timeout": (2, 600),
    "miss_limit": (1, 20),
    "offline_grace": (0, 3600),
    "retransmit_interval": (3, 3600),
    "max_retransmit": (0, 20),
    "cmd_ttl": (10, 30 * 86400),
    "reconnect_min": (1, 600),
    "reconnect_max": (5, 3600),
}

DEFAULT_CONFIG = {
    "tcp_host": "0.0.0.0",
    "tcp_port": 9500,
    "http_host": "0.0.0.0",
    "http_port": 9600,
    "db_path": "hub.db",
    "web_dir": "",                        # 留空则自动探测 ../web
    "device_token": "CHANGE-ME-device",   # 设备接入令牌
    "admin_token": "CHANGE-ME-admin",     # 写接口令牌（下发指令 / 改配置）
    "read_token": "",                     # 只读接口令牌，留空 = 公开只读
    "cors_origins": ["*"],
    "tcp_tls_cert": "",
    "tcp_tls_key": "",
    "http_tls_cert": "",
    "http_tls_key": "",
    "event_keep": 2000,                   # 事件表保留条数
    "command_keep_days": 14,              # 指令历史保留天数
    "log_level": "INFO",
    "policy": dict(DEFAULT_POLICY),
}

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def now() -> float:
    return time.time()


def offline_after(policy) -> float:
    """离线判定阈值：心跳间隔 * 允许丢失数 + 宽限。"""
    return policy["heartbeat_interval"] * policy["miss_limit"] + policy["offline_grace"]


def sanitize_policy(patch, base=None, warnings=None):
    """校验并裁剪策略字段，返回只含合法字段的新 dict。

    越界的值会被夹到允许区间内；传入 warnings 列表可拿到调整说明，
    避免用户改了参数却不知道为什么没生效。
    """
    out = dict(base or {})
    for k, v in (patch or {}).items():
        if k not in POLICY_INT_RANGE:
            if warnings is not None and k not in ("reset",):
                warnings.append("忽略未知字段: %s" % k)
            continue
        try:
            iv = int(v)
        except (TypeError, ValueError):
            if warnings is not None:
                warnings.append("%s 不是整数，已忽略" % k)
            continue
        lo, hi = POLICY_INT_RANGE[k]
        cv = max(lo, min(hi, iv))
        if cv != iv and warnings is not None:
            warnings.append("%s=%d 超出允许范围 [%d, %d]，已调整为 %d" % (k, iv, lo, hi, cv))
        out[k] = cv
    return out


# --------------------------------------------------------------------------- #
# 存储层
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_id   TEXT PRIMARY KEY,
    name        TEXT DEFAULT '',
    first_seen  REAL,
    last_seen   REAL,
    last_ip     TEXT DEFAULT '',
    online      INTEGER DEFAULT 0,
    hb_count    INTEGER DEFAULT 0,
    meta        TEXT DEFAULT '{}',
    policy      TEXT DEFAULT '{}',
    last_online REAL,
    last_offline REAL
);
CREATE TABLE IF NOT EXISTS commands (
    id          TEXT PRIMARY KEY,
    device_id   TEXT NOT NULL,
    name        TEXT NOT NULL,
    args        TEXT DEFAULT '{}',
    status      TEXT NOT NULL,
    created_at  REAL,
    sent_at     REAL,
    acked_at    REAL,
    finished_at REAL,
    expire_at   REAL,
    retries     INTEGER DEFAULT 0,
    ok          INTEGER,
    output      TEXT DEFAULT '',
    source      TEXT DEFAULT 'api'
);
CREATE INDEX IF NOT EXISTS idx_cmd_dev ON commands(device_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_cmd_status ON commands(status);
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL,
    device_id TEXT,
    kind      TEXT,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS idx_ev_ts ON events(ts DESC);
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
"""


class Store:
    """SQLite 封装。单连接 + 可重入锁，兼顾 asyncio 主线程与 HTTP 工作线程。"""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        d = os.path.dirname(os.path.abspath(path))
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            self.db.commit()

    def close(self):
        with self.lock:
            try:
                self.db.commit()
                self.db.close()
            except Exception:
                pass

    # ---------------- settings ----------------
    def get_setting(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["v"])
        except Exception:
            return default

    def set_setting(self, key, value):
        with self.lock:
            self.db.execute(
                "INSERT INTO settings(k,v) VALUES(?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            self.db.commit()

    # ---------------- devices ----------------
    def upsert_device(self, device_id, ip, meta):
        ts = now()
        with self.lock:
            self.db.execute(
                "INSERT INTO devices(device_id, first_seen, last_seen, last_ip, online, meta, policy, last_online) "
                "VALUES(?,?,?,?,1,?, '{}', ?) "
                "ON CONFLICT(device_id) DO UPDATE SET "
                "  last_seen=excluded.last_seen, last_ip=excluded.last_ip, "
                "  online=1, meta=excluded.meta, last_online=excluded.last_online",
                (device_id, ts, ts, ip, json.dumps(meta, ensure_ascii=False), ts),
            )
            self.db.commit()

    def touch_device(self, device_id, inc_hb=1):
        with self.lock:
            self.db.execute(
                "UPDATE devices SET last_seen=?, online=1, hb_count=hb_count+? WHERE device_id=?",
                (now(), inc_hb, device_id),
            )
            self.db.commit()

    def set_offline(self, device_id):
        with self.lock:
            self.db.execute(
                "UPDATE devices SET online=0, last_offline=? WHERE device_id=?",
                (now(), device_id),
            )
            self.db.commit()

    def all_offline(self):
        with self.lock:
            self.db.execute("UPDATE devices SET online=0 WHERE online=1")
            self.db.commit()

    def get_device(self, device_id):
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM devices WHERE device_id=?", (device_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_devices(self):
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM devices ORDER BY online DESC, last_seen DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def set_device_policy(self, device_id, policy):
        with self.lock:
            self.db.execute(
                "UPDATE devices SET policy=? WHERE device_id=?",
                (json.dumps(policy, ensure_ascii=False), device_id),
            )
            self.db.commit()

    def set_device_name(self, device_id, name):
        with self.lock:
            self.db.execute("UPDATE devices SET name=? WHERE device_id=?", (name, device_id))
            self.db.commit()

    def delete_device(self, device_id):
        with self.lock:
            self.db.execute("DELETE FROM devices WHERE device_id=?", (device_id,))
            self.db.execute("DELETE FROM commands WHERE device_id=?", (device_id,))
            self.db.commit()

    # ---------------- commands ----------------
    def add_command(self, device_id, name, args, ttl, source="api"):
        cid = uuid.uuid4().hex[:16]
        ts = now()
        with self.lock:
            self.db.execute(
                "INSERT INTO commands(id, device_id, name, args, status, created_at, expire_at, source) "
                "VALUES(?,?,?,?,'pending',?,?,?)",
                (cid, device_id, name, json.dumps(args, ensure_ascii=False), ts, ts + ttl, source),
            )
            self.db.commit()
        return cid

    def get_command(self, cid):
        with self.lock:
            row = self.db.execute("SELECT * FROM commands WHERE id=?", (cid,)).fetchone()
        return dict(row) if row else None

    def list_commands(self, device_id=None, limit=50, status=None):
        q = "SELECT * FROM commands"
        cond, params = [], []
        if device_id:
            cond.append("device_id=?")
            params.append(device_id)
        if status:
            cond.append("status=?")
            params.append(status)
        if cond:
            q += " WHERE " + " AND ".join(cond)
        q += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        with self.lock:
            rows = self.db.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def pending_commands(self, device_id):
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM commands WHERE device_id=? AND status IN ('pending','sent') "
                "AND expire_at > ? ORDER BY created_at ASC",
                (device_id, now()),
            ).fetchall()
        return [dict(r) for r in rows]

    def pending_count(self, device_id):
        with self.lock:
            row = self.db.execute(
                "SELECT COUNT(*) c FROM commands WHERE device_id=? AND status IN "
                "('pending','sent','running') AND expire_at > ?",
                (device_id, now()),
            ).fetchone()
        return int(row["c"]) if row else 0

    def mark_sent(self, cid, bump_retry=False):
        with self.lock:
            if bump_retry:
                self.db.execute(
                    "UPDATE commands SET status='sent', sent_at=?, retries=retries+1 WHERE id=?",
                    (now(), cid),
                )
            else:
                self.db.execute(
                    "UPDATE commands SET status='sent', sent_at=? WHERE id=?", (now(), cid)
                )
            self.db.commit()

    def mark_acked(self, cid):
        with self.lock:
            self.db.execute(
                "UPDATE commands SET status='running', acked_at=? WHERE id=? AND status IN ('sent','pending')",
                (now(), cid),
            )
            self.db.commit()

    def finish_command(self, cid, ok, output):
        with self.lock:
            self.db.execute(
                "UPDATE commands SET status=?, ok=?, output=?, finished_at=? WHERE id=?",
                ("done" if ok else "failed", 1 if ok else 0, output[:16384], now(), cid),
            )
            self.db.commit()

    def fail_command(self, cid, reason, status="failed"):
        with self.lock:
            self.db.execute(
                "UPDATE commands SET status=?, ok=0, output=?, finished_at=? WHERE id=?",
                (status, reason, now(), cid),
            )
            self.db.commit()

    def expire_commands(self):
        with self.lock:
            cur = self.db.execute(
                "UPDATE commands SET status='expired', finished_at=? "
                "WHERE status IN ('pending','sent','running') AND expire_at <= ?",
                (now(), now()),
            )
            self.db.commit()
            return cur.rowcount

    def stale_sent_commands(self, interval, max_retry):
        """需要重传的指令（已发送但迟迟未 ACK）。"""
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM commands WHERE status='sent' AND sent_at IS NOT NULL "
                "AND sent_at < ? AND retries < ? AND expire_at > ?",
                (now() - interval, max_retry, now()),
            ).fetchall()
        return [dict(r) for r in rows]

    def purge(self, keep_days, event_keep):
        with self.lock:
            self.db.execute(
                "DELETE FROM commands WHERE finished_at IS NOT NULL AND finished_at < ?",
                (now() - keep_days * 86400,),
            )
            self.db.execute(
                "DELETE FROM events WHERE id NOT IN "
                "(SELECT id FROM events ORDER BY id DESC LIMIT ?)",
                (event_keep,),
            )
            self.db.commit()

    # ---------------- events ----------------
    def add_event(self, device_id, kind, detail=""):
        with self.lock:
            self.db.execute(
                "INSERT INTO events(ts, device_id, kind, detail) VALUES(?,?,?,?)",
                (now(), device_id, kind, detail),
            )
            self.db.commit()

    def list_events(self, device_id=None, limit=100):
        q = "SELECT * FROM events"
        params = []
        if device_id:
            q += " WHERE device_id=?"
            params.append(device_id)
        q += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self.lock:
            rows = self.db.execute(q, params).fetchall()
        return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# 连接对象
# --------------------------------------------------------------------------- #
class Peer(object):
    __slots__ = (
        "device_id", "writer", "ip", "mode", "queue", "last_seen",
        "connected_at", "hb_count", "closing", "sess",
    )

    def __init__(self, writer, ip, sess):
        self.device_id = None
        self.writer = writer
        self.ip = ip
        self.mode = None          # 'bin' | 'text'
        self.queue = asyncio.Queue(maxsize=256)
        self.last_seen = now()
        self.connected_at = now()
        self.hb_count = 0
        self.closing = False
        self.sess = sess          # 会话序号，用于踢旧连接


# --------------------------------------------------------------------------- #
# 编解码
# --------------------------------------------------------------------------- #
def encode_bin(mtype, payload=b""):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return struct.pack(">BBH", MAGIC, mtype, len(payload)) + payload


def b64e(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return base64.b64encode(data).decode("ascii")


def b64d(text):
    if not text:
        return b""
    pad = "=" * (-len(text) % 4)
    return base64.b64decode(text + pad)


def encode_msg(mode, mtype, obj):
    """把逻辑消息编码为对应模式的字节串。"""
    if mode == "bin":
        if mtype == T_PONG:
            return encode_bin(T_PONG, bytes([obj & 0xFF]))
        return encode_bin(mtype, json.dumps(obj, ensure_ascii=False))
    # ---- text line mode ----
    if mtype == T_HELLO_ACK:
        return b"A " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"
    if mtype == T_PONG:
        return ("O %d\n" % (obj & 0xFF)).encode("ascii")
    if mtype == T_CMD:
        return ("C %s %s %s\n" % (
            obj["id"], obj["name"],
            b64e(json.dumps(obj.get("args") or {}, ensure_ascii=False)),
        )).encode("utf-8")
    if mtype == T_CFG:
        return b"F " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"
    if mtype == T_ERR:
        return ("E %s\n" % str(obj).replace("\n", " ")).encode("utf-8")
    return b""


class ProtocolError(Exception):
    pass


async def read_message(reader, peer):
    """读取一条消息，返回 (mtype, obj)。首字节决定协议模式。"""
    if peer.mode is None:
        first = await reader.readexactly(1)
        if first[0] == MAGIC:
            peer.mode = "bin"
            return await _read_bin_rest(reader)
        peer.mode = "text"
        if first == b"\n":
            return None, None
        rest = await reader.readuntil(b"\n")
        return _parse_text(first + rest)

    if peer.mode == "bin":
        head = await reader.readexactly(4)
        if head[0] != MAGIC:
            raise ProtocolError("bad magic")
        mtype = head[1]
        ln = struct.unpack(">H", head[2:4])[0]
        if ln > BIN_MAX_PAYLOAD:
            raise ProtocolError("payload too large")
        payload = await reader.readexactly(ln) if ln else b""
        return _decode_bin_payload(mtype, payload)

    line = await reader.readuntil(b"\n")
    return _parse_text(line)


async def _read_bin_rest(reader):
    head = await reader.readexactly(3)
    mtype = head[0]
    ln = struct.unpack(">H", head[1:3])[0]
    if ln > BIN_MAX_PAYLOAD:
        raise ProtocolError("payload too large")
    payload = await reader.readexactly(ln) if ln else b""
    return _decode_bin_payload(mtype, payload)


def _decode_bin_payload(mtype, payload):
    if mtype in (T_PING, T_PULL, T_BYE):
        return mtype, {}
    try:
        obj = json.loads(payload.decode("utf-8")) if payload else {}
    except Exception:
        raise ProtocolError("bad json payload")
    if not isinstance(obj, dict):
        raise ProtocolError("payload must be object")
    return mtype, obj


def _parse_text(raw):
    line = raw.decode("utf-8", "replace").strip()
    if not line:
        return None, None
    tag = line[0]
    if tag == "P":
        return T_PING, {}
    if tag == "H":
        parts = line.split(" ", 3)
        if len(parts) < 3:
            raise ProtocolError("bad hello")
        meta = {}
        if len(parts) == 4 and parts[3].strip():
            try:
                meta = json.loads(parts[3])
            except Exception:
                meta = {"raw": parts[3][:200]}
        return T_HELLO, {"device_id": parts[1], "token": parts[2], "meta": meta}
    if tag == "A":
        parts = line.split(" ", 1)
        if len(parts) < 2:
            raise ProtocolError("bad ack")
        return T_CMD_ACK, {"id": parts[1].strip()}
    if tag == "R":
        parts = line.split(" ", 3)
        if len(parts) < 3:
            raise ProtocolError("bad result")
        out = ""
        if len(parts) == 4:
            try:
                out = b64d(parts[3]).decode("utf-8", "replace")
            except Exception:
                out = parts[3][:1000]
        return T_CMD_RESULT, {"id": parts[1], "ok": parts[2] == "1", "output": out}
    if tag == "L":
        return T_PULL, {}
    if tag == "B":
        return T_BYE, {}
    raise ProtocolError("unknown text tag: %s" % tag[:1])


# --------------------------------------------------------------------------- #
# Hub
# --------------------------------------------------------------------------- #
class Hub:
    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self.conns = {}            # device_id -> Peer
        # HTTP 心跳在线表：给无法跑 TCP 客户端的设备（如电视浏览器）用。
        # device_id -> 最近一次 HTTP 心跳时间戳；判定在线时与 TCP conns 同等对待。
        # 注意：名字不能与方法 http_pulse() 相同，否则实例属性会覆盖方法。
        self.http_pulse_at = {}
        self.loop = None
        self._sess = 0
        stored = store.get_setting("policy") or {}
        self.policy = sanitize_policy(stored, sanitize_policy(cfg.get("policy") or {}, DEFAULT_POLICY))
        self.started_at = now()

    # ---------- HTTP 心跳（电视浏览器等无 TCP 客户端的设备） ----------
    def http_pulse(self, device_id, ip, meta=None):
        """收到一次 HTTP 心跳：注册/更新设备、心跳计数+1、标记 HTTP 在线。"""
        did = str(device_id).strip()
        if not DEVICE_ID_RE.match(did):
            return False
        self.store.upsert_device(did, ip, meta or {})
        self.store.touch_device(did, inc_hb=1)
        self.http_pulse_at[did] = now()
        return True

    # ---------- 策略 ----------
    def device_policy(self, device_id):
        base = dict(self.policy)
        dev = self.store.get_device(device_id)
        if dev:
            try:
                base.update(sanitize_policy(json.loads(dev.get("policy") or "{}")))
            except Exception:
                pass
        return base

    def set_global_policy(self, patch, warnings=None):
        self.policy = sanitize_policy(patch, self.policy, warnings)
        self.store.set_setting("policy", self.policy)
        return self.policy

    # ---------- 线程安全投递 ----------
    def push_threadsafe(self, device_id, item):
        """从 HTTP 工作线程往设备连接投递消息。返回设备当前是否在线。"""
        loop = self.loop
        if loop is None:
            return False
        online = device_id in self.conns

        def _do():
            peer = self.conns.get(device_id)
            if peer and not peer.closing:
                try:
                    peer.queue.put_nowait(item)
                except asyncio.QueueFull:
                    LOG.warning("queue full, drop msg for %s", device_id)

        try:
            loop.call_soon_threadsafe(_do)
        except RuntimeError:
            return False
        return online

    def online_ids(self):
        return set(self.conns.keys())

    # ---------- TCP 连接处理 ----------
    async def handle_client(self, reader, writer):
        ip = "?"
        try:
            peername = writer.get_extra_info("peername")
            if peername:
                ip = peername[0]
        except Exception:
            pass
        sock = writer.get_extra_info("socket")
        if sock is not None:
            _tune_socket(sock)

        self._sess += 1
        peer = Peer(writer, ip, self._sess)
        writer_task = None
        pol = self.policy
        try:
            # --- 第一帧必须是 HELLO ---
            mtype, obj = await asyncio.wait_for(read_message(reader, peer), timeout=20)
            if mtype != T_HELLO:
                await self._send_raw(peer, encode_msg(peer.mode or "text", T_ERR, "hello required"))
                return
            device_id = str(obj.get("device_id") or "").strip()
            token = str(obj.get("token") or "")
            meta = obj.get("meta") or {}
            if not DEVICE_ID_RE.match(device_id):
                await self._send_raw(peer, encode_msg(peer.mode, T_ERR, "invalid device_id"))
                return
            if not secrets.compare_digest(token, self.cfg["device_token"]):
                LOG.warning("auth failed from %s device=%s", ip, device_id)
                self.store.add_event(device_id, "auth_fail", ip)
                await self._send_raw(peer, encode_msg(peer.mode, T_ERR, "auth failed"))
                return

            peer.device_id = device_id
            if not isinstance(meta, dict):
                meta = {"raw": str(meta)[:200]}
            meta["proto"] = peer.mode

            # 踢掉同 ID 的旧连接
            old = self.conns.get(device_id)
            if old is not None and old is not peer:
                old.closing = True
                try:
                    old.writer.close()
                except Exception:
                    pass
            self.conns[device_id] = peer

            self.store.upsert_device(device_id, ip, meta)
            self.store.add_event(device_id, "online", "%s/%s" % (ip, peer.mode))
            LOG.info("device online: %s from %s (%s)", device_id, ip, peer.mode)

            pol = self.device_policy(device_id)
            ack = dict(pol)
            ack["server_time"] = int(now())
            ack["device_id"] = device_id
            await self._send_raw(peer, encode_msg(peer.mode, T_HELLO_ACK, ack))

            writer_task = asyncio.ensure_future(self._writer_loop(peer))

            # 上线补投待执行指令
            for c in self.store.pending_commands(device_id):
                await peer.queue.put(("cmd", c))

            idle_limit = offline_after(pol) + 10
            while not peer.closing:
                try:
                    mtype, obj = await asyncio.wait_for(
                        read_message(reader, peer), timeout=idle_limit
                    )
                except asyncio.TimeoutError:
                    LOG.info("idle timeout: %s (%ds)", device_id, int(idle_limit))
                    self.store.add_event(device_id, "timeout", "no data in %ds" % int(idle_limit))
                    break
                if mtype is None:
                    continue
                if mtype == T_PING:
                    peer.last_seen = now()
                    peer.hb_count += 1
                    self.store.touch_device(device_id)
                    flags = 0
                    if self.store.pending_count(device_id):
                        flags |= PONG_FLAG_CMD_PENDING
                    await self._send_raw(peer, encode_msg(peer.mode, T_PONG, flags))
                    pol = self.device_policy(device_id)
                    idle_limit = offline_after(pol) + 10
                elif mtype == T_CMD_ACK:
                    peer.last_seen = now()
                    cid = str(obj.get("id") or "")
                    self.store.mark_acked(cid)
                elif mtype == T_CMD_RESULT:
                    peer.last_seen = now()
                    cid = str(obj.get("id") or "")
                    ok = bool(obj.get("ok"))
                    out = str(obj.get("output") or "")
                    self.store.finish_command(cid, ok, out)
                    self.store.add_event(device_id, "cmd_result",
                                         "%s ok=%s" % (cid, ok))
                    LOG.info("cmd result %s ok=%s dev=%s", cid, ok, device_id)
                elif mtype == T_PULL:
                    peer.last_seen = now()
                    for c in self.store.pending_commands(device_id):
                        await peer.queue.put(("cmd", c))
                elif mtype == T_BYE:
                    LOG.info("device bye: %s", device_id)
                    self.store.add_event(device_id, "bye", "")
                    break
                else:
                    peer.last_seen = now()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        except asyncio.TimeoutError:
            pass
        except ProtocolError as e:
            LOG.warning("protocol error from %s: %s", ip, e)
        except Exception as e:
            LOG.exception("conn error %s: %s", ip, e)
        finally:
            peer.closing = True
            if writer_task is not None:
                writer_task.cancel()
            did = peer.device_id
            if did and self.conns.get(did) is peer:
                del self.conns[did]
                self.store.set_offline(did)
                self.store.add_event(did, "offline", "disconnect")
                LOG.info("device offline: %s", did)
            try:
                writer.close()
            except Exception:
                pass

    async def _writer_loop(self, peer):
        """把队列中的消息写给设备。"""
        try:
            while not peer.closing:
                kind, data = await peer.queue.get()
                if kind == "cmd":
                    c = data
                    fresh = self.store.get_command(c["id"])
                    if not fresh or fresh["status"] not in ("pending", "sent"):
                        continue
                    payload = {
                        "id": c["id"],
                        "name": c["name"],
                        "args": _safe_json(c.get("args"), {}),
                    }
                    await self._send_raw(peer, encode_msg(peer.mode, T_CMD, payload))
                    self.store.mark_sent(c["id"], bump_retry=(fresh["status"] == "sent"))
                    LOG.info("cmd -> %s: %s %s", peer.device_id, c["id"], c["name"])
                elif kind == "cfg":
                    await self._send_raw(peer, encode_msg(peer.mode, T_CFG, data))
                elif kind == "close":
                    peer.closing = True
                    try:
                        peer.writer.close()
                    except Exception:
                        pass
                    break
        except asyncio.CancelledError:
            pass
        except Exception as e:
            LOG.debug("writer loop end for %s: %s", peer.device_id, e)

    async def _send_raw(self, peer, data):
        if not data:
            return
        try:
            peer.writer.write(data)
            await peer.writer.drain()
        except Exception:
            peer.closing = True
            raise

    # ---------- 后台维护 ----------
    async def maintenance_loop(self):
        tick = 0
        while True:
            try:
                tick += 1
                t = now()
                # 1) TCP 心跳超时检测
                for did, peer in list(self.conns.items()):
                    pol = self.device_policy(did)
                    limit = offline_after(pol)
                    if t - peer.last_seen > limit:
                        LOG.info("heartbeat timeout: %s (%.0fs > %.0fs)",
                                 did, t - peer.last_seen, limit)
                        self.store.add_event(did, "timeout", "heartbeat lost")
                        peer.closing = True
                        try:
                            peer.writer.close()
                        except Exception:
                            pass
                        self.conns.pop(did, None)
                        self.store.set_offline(did)
                # 2) HTTP 心跳离线检测（web/手机客户端）
                for did, pulse_at in list(self.http_pulse_at.items()):
                    # TCP 在线的设备不用扫
                    if did in self.conns:
                        continue
                    dev = self.store.get_device(did)
                    if not dev:
                        self.http_pulse_at.pop(did, None)
                        continue
                    pol = self.device_policy(did)
                    limit = offline_after(pol)
                    if t - pulse_at > limit:
                        LOG.info("HTTP heartbeat timeout: %s (%.0fs > %.0fs)",
                                 did, t - pulse_at, limit)
                        self.http_pulse_at.pop(did, None)
                        # DB 里标记离线（如果之前是在线）
                        if dev.get("online"):
                            self.store.set_offline(did)
                            self.store.add_event(did, "timeout", "HTTP heartbeat lost")
                # 3) 指令过期
                self.store.expire_commands()
                # 4) 指令重传
                pol = self.policy
                stale = self.store.stale_sent_commands(
                    pol["retransmit_interval"], pol["max_retransmit"]
                )
                for c in stale:
                    peer = self.conns.get(c["device_id"])
                    if peer and not peer.closing:
                        try:
                            peer.queue.put_nowait(("cmd", c))
                        except asyncio.QueueFull:
                            pass
                # 5) 到达最大重传仍未确认 -> 标记失败
                for c in self.store.list_commands(limit=200, status="sent"):
                    if (c["retries"] >= pol["max_retransmit"] and c["sent_at"]
                            and t - c["sent_at"] > pol["retransmit_interval"] * 2):
                        self.store.fail_command(c["id"], "no ack after %d retries" % c["retries"])
                # 6) 周期清理
                if tick % 720 == 0:
                    self.store.purge(self.cfg["command_keep_days"], self.cfg["event_keep"])
            except Exception as e:
                LOG.exception("maintenance error: %s", e)
            await asyncio.sleep(5)

    # ---------- 供 HTTP 层使用 ----------
    def device_view(self, row):
        did = row["device_id"]
        pol = self.device_policy(did)
        connected = did in self.conns
        last_seen = row.get("last_seen") or 0
        age = now() - last_seen if last_seen else None
        limit = offline_after(pol)
        # HTTP 心跳（电视浏览器等无法跑 TCP 客户端的设备）也算在线：
        # 只要最近一次 HTTP pulse 在阈值内，且 last_seen 也新鲜，即视为在线。
        pulse_at = self.http_pulse_at.get(did, 0)
        http_fresh = pulse_at > 0 and (now() - pulse_at) <= limit
        online = bool((connected or http_fresh) and age is not None and age <= limit)
        peer = self.conns.get(did)
        return {
            "device_id": did,
            "name": row.get("name") or "",
            "online": online,
            "connected": connected,
            "last_seen": last_seen,
            "last_seen_age": round(age, 1) if age is not None else None,
            "offline_after": limit,
            "last_ip": row.get("last_ip") or "",
            "first_seen": row.get("first_seen"),
            "last_online": row.get("last_online"),
            "last_offline": row.get("last_offline"),
            "hb_count": row.get("hb_count") or 0,
            "session_uptime": round(now() - peer.connected_at, 1) if peer else None,
            "proto": peer.mode if peer else None,
            "meta": _safe_json(row.get("meta"), {}),
            "policy": pol,
            "policy_override": _safe_json(row.get("policy"), {}),
            "pending_commands": self.store.pending_count(did),
        }


def _safe_json(text, fallback):
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text) if text else fallback
    except Exception:
        return fallback


def _tune_socket(sock):
    """开启 TCP Keepalive，作为应用层心跳的兜底。"""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except Exception:
        return
    for opt, val in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
        o = getattr(socket, opt, None)
        if o is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, o, val)
            except Exception:
                pass
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# HTTP 层
# --------------------------------------------------------------------------- #
class ApiHandler(BaseHTTPRequestHandler):
    hub = None
    server_version = "hb-hub/1.0"
    protocol_version = "HTTP/1.1"

    # ---- 基础工具 ----
    def log_message(self, fmt, *args):
        LOG.debug("http %s - %s", self.address_string(), fmt % args)

    def _origin_allowed(self):
        origins = self.hub.cfg.get("cors_origins") or ["*"]
        origin = self.headers.get("Origin")
        if "*" in origins:
            return origin or "*"
        if origin and origin in origins:
            return origin
        return None

    def _cors(self):
        allow = self._origin_allowed()
        if allow:
            self.send_header("Access-Control-Allow-Origin", allow)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,X-Auth-Token,Authorization")
        self.send_header("Access-Control-Max-Age", "86400")

    def _send(self, code, obj, ctype="application/json; charset=utf-8"):
        if isinstance(obj, (dict, list)):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        elif isinstance(obj, bytes):
            body = obj
        else:
            body = str(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _token(self, query):
        t = self.headers.get("X-Auth-Token")
        if t:
            return t
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        vals = query.get("token")
        return vals[0] if vals else ""

    def _auth(self, query, need_admin):
        cfg = self.hub.cfg
        tok = self._token(query)
        if secrets.compare_digest(tok or "", cfg["admin_token"]):
            return True
        if need_admin:
            return False
        rt = cfg.get("read_token") or ""
        if not rt:
            return True
        return secrets.compare_digest(tok or "", rt)

    def _body(self):
        try:
            ln = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            ln = 0
        if ln <= 0 or ln > 1024 * 1024:
            return {}
        raw = self.rfile.read(ln)
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    # ---- HTTP 方法 ----
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")

    # ---- 路由 ----
    def _route(self, method):
        try:
            u = urlparse(self.path)
            path = u.path.rstrip("/") or "/"
            query = parse_qs(u.query)
            if not path.startswith("/api"):
                return self._static(path)

            parts = [p for p in path.split("/") if p][1:]  # 去掉 'api'
            hub = self.hub
            store = hub.store

            # --- 公开健康检查 ---
            if parts == ["health"]:
                return self._send(200, {
                    "ok": True, "time": int(now()),
                    "uptime": int(now() - hub.started_at),
                    "online": len(hub.conns),
                })

            # --- /api/hb-pulse: HTTP 心跳（电视浏览器等无 TCP 客户端的设备） ---
            # 用 device_token 鉴权（与 TCP 协议同一令牌），不走 admin/read 体系。
            if parts == ["hb-pulse"] and method == "POST":
                body = self._body()
                did = str(body.get("device_id") or query.get("device_id", [""])[0] or "").strip()
                tok = str(body.get("token") or self._token(query) or "")
                if not DEVICE_ID_RE.match(did):
                    return self._send(400, {"error": "invalid device_id"})
                if not secrets.compare_digest(tok, hub.cfg["device_token"]):
                    return self._send(401, {"error": "auth failed"})
                ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or self.address_string()
                meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
                meta = dict(meta)
                meta["via"] = "http"
                hub.http_pulse(did, ip, meta)
                return self._send(200, {
                    "ok": True, "device_id": did, "time": int(now()),
                    "interval": hub.policy["heartbeat_interval"],
                })

            need_admin = method in ("POST", "PUT", "DELETE")
            if not self._auth(query, need_admin):
                return self._send(401, {"error": "unauthorized"})

            # --- /api/devices ---
            if parts == ["devices"] and method == "GET":
                rows = store.list_devices()
                data = [hub.device_view(r) for r in rows]
                return self._send(200, {
                    "server_time": int(now()),
                    "count": len(data),
                    "online": sum(1 for d in data if d["online"]),
                    "devices": data,
                })

            if len(parts) >= 2 and parts[0] == "devices":
                did = parts[1]
                row = store.get_device(did)

                # /api/devices/<id>
                if len(parts) == 2:
                    if method == "GET":
                        if not row:
                            return self._send(404, {"error": "device not found"})
                        v = hub.device_view(row)
                        v["recent_commands"] = store.list_commands(did, limit=20)
                        v["recent_events"] = store.list_events(did, limit=20)
                        return self._send(200, v)
                    if method == "DELETE":
                        if not row:
                            return self._send(404, {"error": "device not found"})
                        hub.push_threadsafe(did, ("close", None))
                        store.delete_device(did)
                        return self._send(200, {"ok": True, "deleted": did})
                    if method == "PUT":
                        if not row:
                            return self._send(404, {"error": "device not found"})
                        body = self._body()
                        if "name" in body:
                            store.set_device_name(did, str(body["name"])[:64])
                        return self._send(200, hub.device_view(store.get_device(did)))
                    return self._send(405, {"error": "method not allowed"})

                sub = parts[2]

                # /api/devices/<id>/commands
                if sub == "commands":
                    if method == "GET":
                        limit = int((query.get("limit") or ["50"])[0])
                        return self._send(200, {"commands": store.list_commands(did, min(limit, 500))})
                    if method == "POST":
                        body = self._body()
                        name = str(body.get("name") or "").strip()
                        if not name or len(name) > 64:
                            return self._send(400, {"error": "invalid command name"})
                        args = body.get("args") or {}
                        if not isinstance(args, dict):
                            return self._send(400, {"error": "args must be an object"})
                        if not row:
                            return self._send(404, {"error": "device not found"})
                        pol = hub.device_policy(did)
                        try:
                            ttl = int(body.get("ttl") or pol["cmd_ttl"])
                        except (TypeError, ValueError):
                            ttl = pol["cmd_ttl"]
                        ttl = max(10, min(ttl, 30 * 86400))
                        cid = store.add_command(did, name, args, ttl)
                        store.add_event(did, "cmd_new", "%s %s" % (cid, name))
                        cmd = store.get_command(cid)
                        online = hub.push_threadsafe(did, ("cmd", cmd))
                        return self._send(202, {
                            "ok": True, "command_id": cid, "queued": True,
                            "device_online": online,
                            "note": "指令已入队" + ("，正在下发" if online else "，设备上线后自动下发"),
                        })
                    return self._send(405, {"error": "method not allowed"})

                # /api/devices/<id>/policy
                if sub == "policy":
                    if not row:
                        return self._send(404, {"error": "device not found"})
                    if method == "GET":
                        return self._send(200, {
                            "effective": hub.device_policy(did),
                            "override": _safe_json(row.get("policy"), {}),
                            "global": hub.policy,
                        })
                    if method == "PUT":
                        body = self._body()
                        warns = []
                        if body.get("reset"):
                            store.set_device_policy(did, {})
                        else:
                            cur = _safe_json(row.get("policy"), {})
                            store.set_device_policy(did, sanitize_policy(body, cur, warns))
                        eff = hub.device_policy(did)
                        hub.push_threadsafe(did, ("cfg", eff))
                        store.add_event(did, "policy", json.dumps(eff, ensure_ascii=False))
                        return self._send(200, {"ok": True, "effective": eff, "warnings": warns})
                    return self._send(405, {"error": "method not allowed"})

                # /api/devices/<id>/events
                if sub == "events" and method == "GET":
                    limit = int((query.get("limit") or ["50"])[0])
                    return self._send(200, {"events": store.list_events(did, min(limit, 500))})

                return self._send(404, {"error": "not found"})

            # --- /api/commands/<id> ---
            if parts[:1] == ["commands"]:
                if len(parts) == 1 and method == "GET":
                    limit = int((query.get("limit") or ["50"])[0])
                    st = (query.get("status") or [None])[0]
                    return self._send(200, {"commands": store.list_commands(None, min(limit, 500), st)})
                if len(parts) == 2:
                    c = store.get_command(parts[1])
                    if not c:
                        return self._send(404, {"error": "command not found"})
                    if method == "GET":
                        c["args"] = _safe_json(c.get("args"), {})
                        return self._send(200, c)
                    if method == "DELETE":
                        store.fail_command(parts[1], "canceled by operator", status="canceled")
                        return self._send(200, {"ok": True})
                return self._send(404, {"error": "not found"})

            # --- /api/policy ---
            if parts == ["policy"]:
                if method == "GET":
                    return self._send(200, {
                        "policy": hub.policy,
                        "offline_after": offline_after(hub.policy),
                        "fields": POLICY_INT_RANGE,
                        "mode_presets": MODE_PRESETS,
                    })
                if method == "PUT":
                    body = self._body()
                    warns = []
                    pol = hub.set_global_policy(body, warns)
                    # 立即下发给所有在线设备
                    for did in list(hub.conns.keys()):
                        hub.push_threadsafe(did, ("cfg", hub.device_policy(did)))
                    store.add_event("*", "policy", json.dumps(pol, ensure_ascii=False))
                    return self._send(200, {
                        "ok": True, "policy": pol, "warnings": warns,
                        "offline_after": offline_after(pol),
                    })
                return self._send(405, {"error": "method not allowed"})

            # --- /api/events ---
            if parts == ["events"] and method == "GET":
                limit = int((query.get("limit") or ["100"])[0])
                return self._send(200, {"events": store.list_events(None, min(limit, 1000))})

            # --- /api/summary ---
            if parts == ["summary"] and method == "GET":
                rows = store.list_devices()
                views = [hub.device_view(r) for r in rows]
                return self._send(200, {
                    "server_time": int(now()),
                    "uptime": int(now() - hub.started_at),
                    "total": len(views),
                    "online": sum(1 for v in views if v["online"]),
                    "offline": sum(1 for v in views if not v["online"]),
                    "pending_commands": sum(v["pending_commands"] for v in views),
                    "policy": hub.policy,
                })

            return self._send(404, {"error": "not found", "path": path})
        except BrokenPipeError:
            pass
        except Exception as e:
            LOG.exception("http error: %s", e)
            try:
                self._send(500, {"error": "internal error", "detail": str(e)})
            except Exception:
                pass

    # ---- 静态文件 ----
    def _static(self, path):
        web = self.hub.cfg.get("web_dir") or ""
        if not web or not os.path.isdir(web):
            return self._send(200, "hb-hub is running. API root: /api/health", "text/plain; charset=utf-8")
        rel = "index.html" if path == "/" else path.lstrip("/")
        rel = rel.replace("\\", "/")
        if ".." in rel.split("/"):
            return self._send(403, {"error": "forbidden"})
        full = os.path.join(web, rel)
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if not os.path.isfile(full):
            return self._send(404, {"error": "not found"})
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".png": "image/png",
        }.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
        try:
            with open(full, "rb") as f:
                data = f.read()
        except OSError:
            return self._send(500, {"error": "read failed"})
        return self._send(200, data, ctype)


# --------------------------------------------------------------------------- #
# 启动
# --------------------------------------------------------------------------- #
def load_config(path, required=False):
    cfg = dict(DEFAULT_CONFIG)
    cfg["policy"] = dict(DEFAULT_POLICY)
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            user = json.load(f)
        pol = user.pop("policy", None)
        cfg.update(user)
        if isinstance(pol, dict):
            cfg["policy"] = sanitize_policy(pol, DEFAULT_POLICY)
    elif required:
        # 显式指定了配置文件却找不到 —— 必须报错，否则会静默使用默认端口/令牌
        sys.stderr.write(
            "错误: 配置文件不存在: %s\n"
            "      可用 --init-config %s 生成模板\n" % (os.path.abspath(path), path)
        )
        sys.exit(2)
    if not cfg.get("web_dir"):
        guess = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")
        guess = os.path.normpath(guess)
        cfg["web_dir"] = guess if os.path.isdir(guess) else ""
    return cfg


def write_config_template(path):
    tpl = dict(DEFAULT_CONFIG)
    tpl["device_token"] = secrets.token_urlsafe(24)
    tpl["admin_token"] = secrets.token_urlsafe(24)
    tpl["db_path"] = "/var/lib/hb-hub/hub.db"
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
    print("  device_token = %s" % tpl["device_token"])
    print("  admin_token  = %s" % tpl["admin_token"])


def start_http(hub):
    cfg = hub.cfg
    handler = type("BoundApiHandler", (ApiHandler,), {"hub": hub})
    httpd = ThreadingHTTPServer((cfg["http_host"], int(cfg["http_port"])), handler)
    httpd.daemon_threads = True
    if cfg.get("http_tls_cert") and cfg.get("http_tls_key"):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cfg["http_tls_cert"], cfg["http_tls_key"])
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        LOG.info("HTTP API (TLS) on %s:%s", cfg["http_host"], cfg["http_port"])
    else:
        LOG.info("HTTP API on %s:%s", cfg["http_host"], cfg["http_port"])
    t = threading.Thread(target=httpd.serve_forever, name="http", daemon=True)
    t.start()
    return httpd


async def amain(cfg):
    store = Store(cfg["db_path"])
    store.all_offline()  # 重启后先全部置为离线，等设备重连
    hub = Hub(cfg, store)
    hub.loop = asyncio.get_event_loop()

    ssl_ctx = None
    if cfg.get("tcp_tls_cert") and cfg.get("tcp_tls_key"):
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(cfg["tcp_tls_cert"], cfg["tcp_tls_key"])

    server = await asyncio.start_server(
        hub.handle_client, cfg["tcp_host"], int(cfg["tcp_port"]),
        ssl=ssl_ctx, backlog=256,
    )
    LOG.info("TCP hub on %s:%s%s", cfg["tcp_host"], cfg["tcp_port"], " (TLS)" if ssl_ctx else "")
    httpd = start_http(hub)
    LOG.info("policy: %s", json.dumps(hub.policy, ensure_ascii=False))
    LOG.info("offline detection: %.0fs after last heartbeat", offline_after(hub.policy))

    maint = asyncio.ensure_future(hub.maintenance_loop())
    try:
        async with server:
            await server.serve_forever()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        maint.cancel()
        httpd.shutdown()
        store.close()
        LOG.info("stopped")


def main():
    ap = argparse.ArgumentParser(description="hb-hub 心跳汇聚服务端")
    default_cfg = os.environ.get("HB_HUB_CONFIG", "config.json")
    ap.add_argument("-c", "--config", default=default_cfg)
    ap.add_argument("--init-config", metavar="PATH", help="生成配置模板后退出")
    ap.add_argument("--tcp-port", type=int)
    ap.add_argument("--http-port", type=int)
    ap.add_argument("--db")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if args.init_config:
        write_config_template(args.init_config)
        return

    # 用户显式传了 -c 就必须存在；用默认值时允许缺省（方便零配置试跑）
    cfg = load_config(args.config, required=(args.config != default_cfg))
    if args.tcp_port:
        cfg["tcp_port"] = args.tcp_port
    if args.http_port:
        cfg["http_port"] = args.http_port
    if args.db:
        cfg["db_path"] = args.db

    level = logging.DEBUG if args.verbose else getattr(logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-5s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if cfg["admin_token"].startswith("CHANGE-ME") or cfg["device_token"].startswith("CHANGE-ME"):
        LOG.warning("!! 正在使用默认令牌，请尽快修改 device_token / admin_token")

    try:
        asyncio.run(amain(cfg))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
