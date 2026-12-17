# hb-hub · 内网设备心跳监控与远程指令系统

> 🔥 **一台公网服务器，搞定所有内网设备的在线监控 + 远程控制**
> 零依赖 · 零 pip · 三端接入（TCP 客户端 / HTTP 网页 / 手机浏览器）· 三种心跳模式自适应

---

## ✨ 为什么选 hb-hub？

你手里可能有一堆藏在 NAT 后面的设备——家里的树莓派、办公室的网关、工厂的采集终端、门店的广告屏、路由器、机顶盒……
**它们没有公网 IP，你想远程看一眼"还活着吗"都做不到**。

hb-hub 就是为这个场景设计的：

```
                      公网服务器（唯一需要公网 IP 的东西）
                      ┌───────────────────────────┐
                      │     hb-hub                │
                      │  ├ TCP  :9500 (心跳)      │
                      │  └ HTTP :9600 (API + 网页) │
                      └─────┬─────────────┬──────┘
                            │ 设备主动连出   │ 设备主动连出
              ┌────────────┼──────────────┼────────────┐
              ▼            ▼              ▼            ▼
     ┌────────────┐  ┌───────────┐  ┌──────────┐  ┌───────────┐
     │ 内网设备 A  │  │  内网设备 B │  │ 手机浏览器 │  │ 电视浏览器 │
     │ Python 客户端│  │ bash 客户端│  │ (HTTP心跳) │  │ (HTTP心跳) │
     └────────────┘  └───────────┘  └──────────┘  └───────────┘
```

**设备主动连出去**，所以 NAT、端口映射、IPv6 全都不用管——能上网就能接入。

### 对比同类方案

| 方案 | 依赖 | 内存 | 部署复杂度 | 跨 NAT | 命令式控制 |
|---|---|---|---|---|---|
| **✨ hb-hub** | Python 标准库 | 10-16MB | 单文件 + systemd | ✅ 主动连 | ✅ 可扩展 |
| MQTT (Mosquitto) | C 库 + broker | ~3MB | 需配 ACL + 证书 | ✅ broker 中转 | ❌ 纯 pub/sub |
| EMQX EE | Erlang VM | ~300MB+ | Docker 集群 | ✅ | ❌ |
| Node-RED | Node.js + broker | ~200MB | 复杂 | ✅ | ✅ |
| IoTOS (OpenHarmony) | NuttX RTOS | ~几十KB | 只适合 MCU | ❌ 需直连 | ❌ |

**结论**：对于「内网 Linux 设备 + 手机/网页/浏览器 + 公网服务器中转远程控制」这个场景，hb-hub **是最轻量、最零依赖的选择**。

---

## 🎯 三种心跳模式（自动切换 · 省流量省电）

客户端内置三档自适应模式，**根据是否有指令自动切换**，在"低延迟"和"省流量"之间找平衡：

| 模式 | 心跳间隔 | 忙碌间隔 | 自动触发 | 离线判定 |
|---|---|---|---|---|
| ⚡ **指令态** command | 15s | **1s（每秒轮询）** | 收到指令 / PONG flags 有待执行 | 30s |
| ◯ **普通态** normal（默认） | 60s | 5s | 启动 / 指令态到期 | **75s** |
| ♡ **心跳态** heartbeat | 120s → **指数退避到 1800s** | 15s | 连续 6 次空闲心跳 | 135s~1815s |

### 指数退避算法（心跳态）

```
心跳次数   实际间隔
──────    ────────
#1~3      120s     (基础)
#4~6      135s     (+15s)
#7~9      150s     (+15s)
#10~12    165s
...
#345+     1800s    (封顶，最长 30 分钟发一次)
```

收到指令后**立即重置为指令态**，退避计数器清零。

### 模式切换示例

```
[00:00] 启动 → 普通态 (60s)
[01:00] idle_count++;  心跳
[02:00] idle_count=2;  心跳
[03:00] idle_count=3;  心跳
[04:00] idle_count=4;  心跳
[05:00] idle_count=5;  心跳
[06:00] idle_count=6;  ★ 自动切到心跳态
[07:00] 心跳间隔: 120s (base)
[09:00] 心跳间隔: 120s
[11:00] 心跳间隔: 135s (+15)
[13:00] 心跳间隔: 150s
[15:00] 心跳间隔: 165s
[16:30] 收到指令!  ★ 立即切到指令态
         心跳间隔: 1s (busy_interval)
         执行中, 60s 后切回普通态
[17:30] 切回普通态 (60s)
```

### 前端一键切换

监控台设备详情页 → **心跳参数 Tab** 顶部有 3 个彩色预设按钮：

```
⚡ 指令态 (15s/1s)    ◯ 普通态 (60s/5s)    ♡ 心跳态 (120s→1800s)
```

点一下自动填好参数，保存后**实时热更新到设备，无需重启**。

---

## 🔧 三端接入方式

### ① Python 客户端（推荐，7×24 Linux 设备）

```bash
sudo ./install_agent.sh \
    --server 你的服务器 \
    --port 9500 \
    --token device_token \
    --id shanghai-gateway-01
```

- 心跳包最小 **2 字节/次**（`"P\n"`）
- RSS 内存 **10~14 MB**
- 支持 systemd 守护 + 指数退避重连 + PONG 超时判定
- 支持指令执行（`test` / `sysinfo` / `set_gpio` / `shell` / `reboot`）

### ② 纯 bash 客户端（无 Python 环境时）

```bash
sudo ./install_agent.sh --server ... --token ... --sh
```

- RSS **3~5 MB**
- 依赖 bash + `/dev/tcp`（主流 Linux 默认具备）

### ③ 网页客户端（最通用，无需安装）

**任何浏览器**（手机 / 平板 / 电视 / 老旧设备）打开 `http://服务器:9600/`，切到「📱 网页客户端」Tab 就能接入：

```bash
# URL 一键启动（手机浏览器最方便）
https://hub.example.com/?page=client&api=https://hub.example.com&device_id=phone-myhome&token=xxx
```

| 特性 | 说明 |
|---|---|
| HTTP 心跳 | `POST /api/hb-pulse`，服务端与 TCP 同一鉴权同一表 |
| 极简模式 | 全屏绿色呼吸灯大字状态，浏览器「添加到主屏幕」变 App |
| localStorage | 配置自动保存，下次打开不用重填 |
| 后台节流 | 浏览器后台时 setInterval 被节流到 ~1/分钟，离线判定有 75s 宽限 |

---

## 🚀 快速开始（5 分钟）

### 一、部署服务端

```bash
# 1) 公网服务器上执行
git clone https://github.com/dancehole/tcp-pause.git && cd tcp-pause/server
sudo ./install_server.sh --tcp-port 9500 --http-port 9600
#    记下屏幕上打印的 device_token 和 admin_token

# 2) 放行端口（云安全组也要放行！）
sudo ufw allow 9500/tcp && sudo ufw allow 9600/tcp

# 3) 验证
curl http://127.0.0.1:9600/api/health
# {"ok": true, "online": 0}  ✅
```

### 二、部署客户端（任选其一）

```bash
# 方式 A：Linux 设备装 Python 客户端
sudo ./install_agent.sh --server 你的服务器IP --port 9500 --token device_token --id kitchen-pi

# 方式 B：老旧设备装 bash 客户端
sudo ./install_agent.sh --server ... --sh

# 方式 C：手机/电视直接用浏览器
# 打开 http://服务器IP:9600/ → 切到「📱 网页客户端」Tab → 填参数启动
```

### 三、打开监控台

浏览器访问 `http://服务器IP:9600/`，顶部 Tab 切换：

- **📊 监控台** — 设备列表 / 下发指令 / 改心跳参数 / 历史记录
- **📱 网页客户端** — 当前浏览器作为心跳设备接入
- **📖 项目文档** — 完整使用说明

---

## 📐 协议与离线检测

### 三种心跳机制统一离线判定

| 场景 | 检测方式 | 时延 |
|---|---|---|
| **进程被杀 / 关机** | TCP FIN → 服务端 read() 返回 0 | **立即** |
| **断电 / 拔网线（TCP 设备）** | 心跳超时：`heartbeat_interval × miss_limit + offline_grace` | 普通态 **75s** |
| **断电 / 拔网线（HTTP 设备）** | 维护循环每 5s 扫 `http_pulse_at`，同公式 | 普通态 **75s** |
| **网络中断（客户端存活）** | 客户端 PONG 超时 15s → 主动指数退避重连 | 客户端 15s 开始重连，服务端 75s 判离线 |

> HTTP 心跳设备和 TCP 心跳设备**共用一套离线判定公式**——维护循环同时扫描 `conns` 和 `http_pulse_at`，DB 里统一标记 `online=0`。

### 协议常量

```text
T_HELLO      0x01  C→S  注册
T_HELLO_ACK  0x02  S→C  注册确认（下发策略）
T_PING       0x03  C→S  心跳（文本模式 "P\n" = 2B）
T_PONG       0x04  S→C  心跳回应（带 flags 0x01=有待执行指令）
T_CMD        0x05  S→C  下发指令
T_CMD_ACK    0x06  C→S  已接收
T_CMD_RESULT 0x07  C→S  执行结果
T_CFG        0x08  S→C  热更新策略
T_PULL       0x09  C→S  主动拉取指令
T_BYE        0x0A  C→S  正常下线
T_ERR        0x0B  S→C  错误
```

双模协议：首字节为 `0xA7` 走二进制帧，否则走文本行模式——**nc / telnet 也能直接调试**：

```bash
nc hub.example.com 9500
H my-test-device YOUR_TOKEN {}
A {"heartbeat_interval":60,"...":"..."}
P
O 0
```

---

## 📁 目录结构

```
tcp-pause/
├── server/
│   ├── hub_server.py          # 服务端（单文件：TCP Hub + HTTP API + SQLite）
│   ├── install_server.sh      # 一键安装脚本
│   ├── config.example.json
│   └── systemd/hb-hub.service
├── client/
│   ├── hb_client.py           # Python 客户端（推荐）
│   ├── hb_client.sh           # 纯 bash 客户端
│   ├── install_agent.sh       # 一键安装脚本
│   ├── agent.example.json
│   └── systemd/hb-agent.service
├── web/
│   └── index.html             # 监控台 + 网页客户端 + 文档（单文件，GitHub Pages 可部署）
├── tools/
│   └── test_deadlink.py       # 模拟断电验证掉线时延
└── docs/PROTOCOL.md           # 协议规范
```

---

## 🧮 参数速查

### 心跳参数

| 参数 | 默认 | 范围 | 含义 |
|---|---|---|---|
| `heartbeat_interval` | 60 | 5~86400 | 空闲心跳频率 |
| `busy_interval` | 5 | 1~3600 | 忙碌时心跳（指令态直接用这个） |
| `busy_hold` | **60** | 0~3600 | 指令触发后维持忙碌状态多久 |
| `pong_timeout` | 15 | 2~600 | 客户端等 PONG 的超时，触发重连 |
| `miss_limit` | **1** | 1~20 | 允许丢失的心跳数（1=严格） |
| `offline_grace` | 15 | 0~3600 | 离线判定额外宽限 |
| `retransmit_interval` | 20 | 3~3600 | 指令未 ACK 重传间隔 |
| `max_retransmit` | 3 | 0~20 | 指令最大重传次数 |
| `cmd_ttl` | 3600 | 10~2592000 | 指令有效期（离线排队时长） |
| `reconnect_min/max` | 3 / 120 | — | 客户端指数退避区间（带抖动） |

**离线判定时间** = `heartbeat_interval × miss_limit + offline_grace` + 最多 5s 扫描周期

### 三种模式离线判定对比

| 模式 | 心跳间隔 | miss_limit | offline_grace | 离线判定 |
|---|---|---|---|---|
| ⚡ 指令态 | 15s | 1 | 15s | **30s** |
| ◯ 普通态 | 60s | 1 | 15s | **75s** |
| ♡ 心跳态（max） | 1800s | 1 | 15s | **1815s** |

---

## 🔌 HTTP API

所有写操作需要 `X-Auth-Token: <admin_token>`。只读在 `read_token` 为空时公开。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET | `/api/summary` | 总数/在线/离线/待执行 |
| **POST** | **`/api/hb-pulse`** | **HTTP 心跳（网页/手机设备用）** |
| GET | `/api/devices` | 设备列表 |
| GET | `/api/devices/{id}` | 设备详情 + 最近指令/事件 |
| PUT | `/api/devices/{id}` | 修改备注名 |
| DELETE | `/api/devices/{id}` | 删除设备 |
| POST | `/api/devices/{id}/commands` | **下发指令** |
| GET | `/api/devices/{id}/commands` | 指令历史 |
| GET/PUT | `/api/devices/{id}/policy` | 单设备参数 |
| GET | `/api/devices/{id}/events` | 上下线事件 |
| GET | `/api/policy` | 全局参数（含 mode_presets） |
| PUT | `/api/policy` | 修改全局参数（实时下发所有在线设备） |
| GET | `/api/events` | 全局事件流 |

### 示例

```bash
API=http://hub.example.com:9600
TOKEN=你的admin_token

# HTTP 心跳（网页客户端用，与 TCP 同一 device_token）
curl -s -X POST -H "Content-Type: application/json" \
     -d '{"device_id":"phone-myhome","token":"device_token"}' \
     $API/api/hb-pulse
# {"ok": true, "device_id": "phone-myhome", "interval": 60}

# 查所有设备状态
curl -s -H "X-Auth-Token: $TOKEN" $API/api/devices | python3 -m json.tool

# 下发 test 指令
curl -s -X POST -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
     -d '{"name":"test","args":{"echo":"hello"}}' \
     $API/api/devices/factory-gw-01/commands

# 开灯（GPIO 17）
curl -s -X POST -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
     -d '{"name":"set_gpio","args":{"pin":17,"value":1}}' \
     $API/api/devices/factory-gw-01/commands

# 把某台设备切到指令态（立即热更新）
curl -s -X PUT -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
     -d '{"heartbeat_interval":15,"busy_interval":1,"busy_hold":60}' \
     $API/api/devices/factory-gw-01/policy
```

---

## 🛠 内置指令

| 指令 | 参数 | 说明 |
|---|---|---|
| `test` | `{"echo":"..."}` | 测试链路通不通 |
| `ping` | — | 返回 pong |
| `sysinfo` | — | 主机名/负载/内存/磁盘 |
| `echo` | `{"text":"..."}` | 原样返回 |
| `set_gpio` | `{"pin":17,"value":1}` | 开关灯（需 `allow_privileged`） |
| `reboot` | `{"delay":3}` | 重启（需 `allow_privileged`） |
| `shell` | `{"script":"..."}` | 执行 shell（需 `allow_shell`，**有风险**） |

### 扩展：新增自己的指令

在 `hb_client.py` 里加一个函数并注册——**不用改协议、不用改服务端**：

```python
def cmd_light(args, cfg):
    """示例：开灯 {"room":"kitchen","on":true}"""
    room = args.get("room", "default")
    on = bool(args.get("on"))
    subprocess.run(["/usr/local/bin/light-ctl", room, "on" if on else "off"], timeout=10)
    return True, "%s -> %s" % (room, "ON" if on else "OFF")

HANDLERS["light"] = cmd_light   # 注册一下就好
```

`systemctl restart hb-agent` 即可生效。

---

## 📊 资源占用 & 性能

| 项 | 实测 |
|---|---|
| 客户端内存（Python） | RSS 10~14 MB |
| 客户端内存（bash） | RSS 3~5 MB |
| 客户端 CPU | 空闲 ~0%（阻塞在 select，每秒最多唤醒一次） |
| 网络（普通态 60s） | ≈ 5.8 MB/月/设备 |
| 网络（心跳态 1800s） | ≈ 0.2 MB/月/设备 |
| 服务端内存 | 基础 ~25 MB + **每连接约 10 KB** |
| 服务端吞吐 | asyncio 单进程支撑数千长连接 |
| 服务端存储 | SQLite WAL 模式，指令 14 天 + 事件 2000 条 |

> 超过 1 万台设备建议多进程 + 负载均衡，并调 `LimitNOFILE`。

---

## 🌐 HTTPS 与 GitHub Pages

GitHub Pages 强制 HTTPS，会拦截 HTTP 接口请求。最简单解法是给 hb-hub 套一层 Caddy：

```caddyfile
# /etc/caddy/Caddyfile
hub.example.com {
    reverse_proxy 127.0.0.1:9600
}
```

```bash
sudo apt install caddy && sudo systemctl restart caddy
```

然后 Pages 里填 `https://hub.example.com` 即可，Caddy 自动申请 Let's Encrypt 证书。

---

## 🔒 安全建议

- 两个令牌都用 `install_server.sh` 生成的随机值，**不要提交到 Git**
- `read_token` 留空 = 公开只读；生产环境建议设置
- 生产环境务必配 HTTPS（令牌明文传输有风险）
- `allow_shell` 默认关闭，按需开启
- `cors_origins` 从 `["*"]` 收窄成具体域名
- systemd 单元已启用 `NoNewPrivileges` / `ProtectSystem=strict` / `PrivateTmp`

---

## ❓ FAQ

**Q: 设备显示离线但其实在线？**
```bash
journalctl -u hb-agent -n 50          # 看客户端日志
python3 /opt/hb-agent/hb_client.py -c /etc/hb-agent/agent.json --once  # 自检
# auth failed → device_token 不匹配
# 连接超时   → 安全组/防火墙没放行 TCP 9500
```

**Q: 设备 ID 变了导致重复记录？**
默认 `hostname-machineid前8位`，重装系统会变。生产环境安装时用 `--id` 显式指定。

**Q: 服务端重启后设备多久恢复？**
指数退避 + 随机抖动，最快 3 秒、最慢 120 秒，避免设备同时冲击服务端。

**Q: 心跳态最低 120s 还是默认 60s 起步？**
`heartbeat_interval` 在 policy 里配置的是**心跳态的起始基准**。普通态固定用 `heartbeat_interval`；指令态固定用 `busy_interval`。

**Q: HTTP 心跳设备会被维护循环扫离线吗？**
会。维护循环同时扫描 `conns` 和 `http_pulse_at`，公式完全相同，扫到超时就 DB 标记 `online=0`。

---

## 📜 License

MIT
