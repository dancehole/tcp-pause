# 心跳协议规范 v1.0

## 为什么选 TCP 自定义协议

| 方案 | 心跳包大小 | 额外部署 | 断线感知 | 结论 |
|---|---|---|---|---|
| **TCP + 极简自定义协议** | **2 B**（文本）/ 4 B（二进制） | 无 | 应用层心跳，秒级 | ✅ 采用 |
| MQTT | PINGREQ 2 B，但需 broker | 需要 mosquitto/EMQX + 运维 | Keep Alive 机制完善 | 设备少时过重 |
| WebSocket | 帧头 2~6 B + HTTP 握手 | 需要 HTTP 服务 | Ping/Pong 帧 | 适合浏览器，设备端无优势 |
| HTTP 轮询 | 每次 ≥ 200 B + 握手 | 无 | 取决于轮询周期 | 流量高一个数量级 |

TCP 长连接省掉了 broker 与 HTTP 头部，单条心跳的**应用层开销只有 2 字节**，
且服务端能立刻知道连接断开（收到 FIN/RST），配合应用层超时可覆盖断电场景。

---

## 双模设计

服务端根据**连接的第一个字节**自动判定协议模式，同一端口同时支持两种客户端：

- 首字节 == `0xA7` → **二进制帧模式**（适合 C/嵌入式实现，解析零歧义）
- 首字节 != `0xA7` → **文本行模式**（适合 shell/nc 实现，可直接 telnet 调试）

一条连接的模式在首字节确定后不再改变。

---

## 二进制帧格式

```
 0        1        2        3                          N
+--------+--------+--------+--------+ ... ------------+
| MAGIC  |  TYPE  |     LENGTH      |     PAYLOAD     |
| 0xA7   | 1 byte |  2 bytes (BE)   |  LENGTH bytes   |
+--------+--------+--------+--------+ ... ------------+
```

- `LENGTH` 为大端 uint16，最大 65535（实现限制 64 KB）
- `PAYLOAD` 除 PONG 外均为 UTF-8 JSON 对象；无 payload 时 LENGTH=0

### 消息类型

| 值 | 名称 | 方向 | Payload |
|---|---|---|---|
| 0x01 | HELLO | C→S | `{"device_id","token","meta":{}}` |
| 0x02 | HELLO_ACK | S→C | 策略配置 JSON + `server_time` |
| 0x03 | PING | C→S | 空（帧共 4 字节） |
| 0x04 | PONG | S→C | 1 字节 flags |
| 0x05 | CMD | S→C | `{"id","name","args":{}}` |
| 0x06 | CMD_ACK | C→S | `{"id"}` |
| 0x07 | CMD_RESULT | C→S | `{"id","ok":bool,"output":str}` |
| 0x08 | CFG | S→C | 策略配置 JSON（热更新） |
| 0x09 | PULL | C→S | 空，主动拉取待执行指令 |
| 0x0A | BYE | C→S | 空，正常下线 |
| 0x0B | ERR | S→C | `{"msg"}` |

### PONG flags 位定义

| bit | 含义 |
|---|---|
| 0 (0x01) | 服务端有待执行指令，客户端应发 PULL 或等待推送 |
| 1 (0x02) | 策略已变更 |

---

## 文本行格式

每条消息一行，以 `\n` 结尾，字段用单个空格分隔。

### 客户端 → 服务端

```
H <device_id> <token> <meta_json>      注册
P                                       心跳（2 字节，最省）
A <cmd_id>                              指令已接收
R <cmd_id> <0|1> <base64(output)>       指令结果
L                                       拉取待执行指令
B                                       正常下线
```

### 服务端 → 客户端

```
A <policy_json>                         注册确认
O <flags>                               心跳回应（flags 为十进制整数）
C <cmd_id> <name> <base64(args_json)>   下发指令
F <policy_json>                         策略热更新
E <message>                             错误
```

`base64` 用于避免参数中的空格与换行破坏行结构。

### 用 nc 手工调试

```bash
$ nc hub.example.com 9500
H my-test-device YOUR_DEVICE_TOKEN {"host":"laptop"}
A {"heartbeat_interval": 60, "busy_interval": 5, ...}
P
O 0
```

---

## 会话流程

```
Client                                   Server
  |                                        |
  |------- HELLO (id + token) ------------>|  校验令牌，注册设备
  |<------ HELLO_ACK (策略配置) -----------|  下发心跳间隔等参数
  |                                        |
  |                                        |  若有离线期间积压的指令 → 立即推送
  |<------ CMD -------------------------  -|
  |------- CMD_ACK ---------------------- >|  状态: sent → running
  |        (worker 线程执行)                |
  |------- CMD_RESULT ------------------- >|  状态: running → done/failed
  |                                        |
  |------- PING --------------------------->|  更新 last_seen，hb_count++
  |<------ PONG (flags) --------------------|
  |            ... 每 heartbeat_interval 秒 ...
  |                                        |
  |------- BYE ---------------------------->|  正常下线（可选）
```

---

## 掉线检测机制（三层）

| 场景 | 检测方式 | 时延 |
|---|---|---|
| 进程被杀 / 正常关机 | TCP FIN → 服务端 read 返回 0 | **立即** |
| 断电 / 拔网线 / 光纤断 | 应用层心跳超时 | `interval × miss_limit + grace`（+ 最多 5 秒扫描周期） |
| 网络中间设备静默丢包 | 客户端 PONG 超时 → 主动重连 | `pong_timeout` |
| 兜底 | TCP Keepalive（60s idle / 15s × 4 探测） | 约 120 秒 |

**默认配置下（interval=60, miss_limit=3, grace=15）：断电后最长 200 秒判定离线。**
若需更快检测，把 `heartbeat_interval` 调到 20 秒即可做到 **75 秒内**发现。

---

## 流量估算（文本模式）

单次心跳往返的链路层字节数：

```
上行 PING:  2 B 载荷 + 20 B TCP 头 + 20 B IP 头 + 14 B 以太网帧 = 56 B
下行 PONG:  4 B 载荷 + 20 B TCP 头 + 20 B IP 头 + 14 B 以太网帧 = 58 B
（外网通常还有 TCP 时间戳选项 +12 B，按 ~70 B/包 估算更保守）
```

| 心跳间隔 | 每小时 | 每天 | 每月（30天） |
|---|---|---|---|
| 20 秒 | ≈ 25 KB | ≈ 590 KB | ≈ 17 MB |
| 60 秒 | ≈ 8.2 KB | ≈ 197 KB | ≈ 5.8 MB |
| 300 秒 | ≈ 1.6 KB | ≈ 39 KB | ≈ 1.2 MB |

对比 HTTP 轮询（每次约 400~800 B）：**流量下降 85% 以上**。

---

## 实现自己的客户端

最小可用客户端只需要三步：

1. 连接 TCP，发送 `H <id> <token> {}\n`
2. 收到以 `A ` 开头的行即注册成功，解析其中的 `heartbeat_interval`
3. 每隔 `heartbeat_interval` 秒发送 `P\n`

不需要处理指令的场景（纯存活监测），忽略 `C ` 开头的行即可。
