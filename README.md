# hb-hub · 内网设备心跳监控与远程指令系统

内网 Linux 设备 → 公网服务器的**长连接心跳上报**，支持在线状态查询、异常掉线检测、远程指令下发，
以及一个可部署到 **GitHub Pages** 的静态查询页面。

**零第三方依赖**：服务端和客户端都只用 Python 标准库（另附纯 bash 客户端）。

```
┌──────────────────┐        TCP 长连接         ┌─────────────────────┐
│  内网 Linux 设备  │  ── 心跳 2 字节/次 ──>   │   公网服务器         │
│  hb-agent        │  <── 指令下发 ──────      │   hb-hub            │
│  (python / bash) │                          │  ├ TCP  :9500       │
│  systemd 自启动   │                          │  └ HTTP :9600 (API) │
└──────────────────┘                          └──────────┬──────────┘
                                                          │ CORS / JSON
                                              ┌───────────┴──────────┐
                                              │  GitHub Pages 静态页  │
                                              │  查询状态 / 下发指令   │
                                              └──────────────────────┘
```

---

## 特性

- **零第三方依赖**：服务端 / 客户端都是纯 Python 标准库单文件，拷贝即用；另附纯 bash 客户端（无 Python 环境也能跑）
- **低带宽**：心跳包最小 2 字节/次，60s 心跳约 5.8 MB/月/设备
- **低内存**：Python 客户端 RSS 10~14 MB，bash 客户端 3~5 MB（`systemd` 已做 `MemoryMax` 限制）
- **开机自启动**：内置 systemd 单元 + 一键安装脚本，断网/重启自动重连（指数退避 + 随机抖动）
- **断线秒级感知**：进程退出（FIN）立即发现；断电/拔网线（静默）靠心跳超时检测，约 `心跳间隔 × 允许丢失数 + 宽限`
- **指令离线排队**：设备离线时指令先入队，上线自动补发；无实时性要求
- **策略热更新**：心跳频率、重传间隔等参数可随时调整并**实时下发到设备，无需重启**
- **跨域查询页**：单文件 `web/index.html` 可直接部署到 GitHub Pages，跨域调用公网服务器

---

## 环境要求

| 组件 | 要求 |
|---|---|
| 服务端 | Python **3.7+**（建议 3.10+），任意 Linux 发行版；无 pip 依赖 |
| 客户端（Python） | Python **3.7+** |
| 客户端（bash） | 支持 `/dev/tcp` 的 bash（主流 Linux 默认满足，需非 `sh` 模式） |
| 查询页 | 任意现代浏览器；纯静态，可放 GitHub Pages / Nginx / 对象存储 |

---

## 零、快速开始（本地体验，免安装）

不想走完整安装流程？三步即可在本机跑通全链路：

```bash
# ① 服务端：复制配置、改令牌、启动（终端 A）
cp server/config.example.json server/config.json
#   编辑 server/config.json，把 device_token / admin_token 改成你自己的随机串
cd server && python3 hub_server.py -c config.json

# ② 客户端：复制配置、填服务端地址与令牌、启动（终端 B）
cp client/agent.example.json client/agent.json
#   编辑 client/agent.json：server_host=127.0.0.1、server_port=9500、device_token 与①一致
cd client && python3 hb_client.py -c agent.json

# ③ 打开查询页（服务端已内置静态托管，无需单独部署）
#   浏览器访问 http://127.0.0.1:9600/ ，
#   或在 web/index.html 顶部填 API=http://127.0.0.1:9600 + admin_token，点「连接」
```

本地自检客户端握手（不发长连接，验证配置是否正确）：

```bash
python3 client/hb_client.py -c client/agent.json --once
# OK: 注册成功，device_id=xxxx
```

下发一条测试指令并查结果：

```bash
API=http://127.0.0.1:9600
TOKEN=你在config.json里设的admin_token
curl -s -X POST -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
     -d '{"name":"test","args":{"echo":"hello"}}' \
     $API/api/devices/$(python3 -c "import json;print(json.load(open('client/agent.json'))['device_id'])")/commands
```

> 本地体验完成后，把 `server/config.json` 和 `client/agent.json` 删掉即可（它们已被 `.gitignore` 忽略，不会提交）。

---

## 目录结构

```
tcp-pause/
├── server/
│   ├── hub_server.py          # 服务端（TCP Hub + HTTP API + SQLite）单文件
│   ├── install_server.sh      # 一键安装 + systemd 自启
│   ├── config.example.json    # 配置示例
│   └── systemd/hb-hub.service
├── client/
│   ├── hb_client.py           # Python 客户端（推荐）
│   ├── hb_client.sh           # 纯 bash 客户端（无 Python 环境时用）
│   ├── install_agent.sh       # 一键安装 + systemd 自启
│   ├── agent.example.json
│   ├── agent.example.env
│   └── systemd/hb-agent.service
├── web/
│   └── index.html             # 查询页面（单文件，部署到 GitHub Pages）
├── tools/
│   └── test_deadlink.py       # 模拟断电，验证掉线检测时延
└── docs/PROTOCOL.md           # 协议规范
```

---

## 一、部署服务端（公网服务器）

```bash
git clone https://github.com/<你的账号>/<仓库名>.git
cd <仓库名>/server
sudo ./install_server.sh --tcp-port 9500 --http-port 9600
```

脚本会自动完成：创建 `hbhub` 系统用户 → 安装到 `/opt/hb-hub` → 生成随机令牌 →
注册 systemd 服务并开机自启。

安装完成后**记下屏幕上打印的两个令牌**：

- `device_token` —— 内网设备接入用
- `admin_token` —— 网页/接口下发指令用

### 放行端口

```bash
# ufw
sudo ufw allow 9500/tcp && sudo ufw allow 9600/tcp
# firewalld
sudo firewall-cmd --add-port=9500/tcp --add-port=9600/tcp --permanent && sudo firewall-cmd --reload
```

> 云服务器还需要在**安全组**里放行这两个端口，这是最常见的踩坑点。

### 验证

```bash
curl http://127.0.0.1:9600/api/health
# {"ok": true, "time": 1785732100, "uptime": 7, "online": 0}
systemctl status hb-hub
journalctl -u hb-hub -f
```

---

## 二、部署客户端（内网 Linux 设备）

把 `client/` 目录拷到设备上，执行：

```bash
sudo ./install_agent.sh \
    --server your-server-ip-or-domain \
    --port 9500 \
    --token <device_token> \
    --interval 60
```

可选参数：

| 参数 | 说明 |
|---|---|
| `--id my-device-01` | 指定设备 ID（默认 `hostname-machineid前8位`，重装系统才变） |
| `--sh` | 安装纯 bash 版（设备上没有 Python 时） |
| `--allow-privileged` | 允许 reboot / GPIO 等特权指令（接物联网设备时需要） |
| `--allow-shell` | 允许服务端下发任意 shell 指令（**有风险，按需开启**） |
| `--uninstall` | 卸载 |

脚本会先做一次连通性自检，再注册 systemd 服务并设置开机自启。

```bash
systemctl status hb-agent      # 查看状态
journalctl -u hb-agent -f      # 实时日志
```

### 手动自检

```bash
python3 /opt/hb-agent/hb_client.py -c /etc/hb-agent/agent.json --once
# OK: 注册成功，device_id=factory-gw-01
# 生效参数: heartbeat=60s busy=5s pong_timeout=15s
```

---

## 三、部署查询页面到 GitHub Pages

> 注意：GitHub Pages 的「Deploy from a branch」只能选 `/(root)` 或 `/docs` 两个目录，
> **不能直接选 `/web`**。仓库里已经准备好 Actions 工作流来解决这个问题。

1. 把本仓库推到 GitHub
2. 仓库 **Settings → Pages → Source** 选择 **「GitHub Actions」**
3. 推送代码后 `.github/workflows/pages.yml` 会自动把 `web/` 目录发布出去
   （也可以在 Actions 页面手动点 Run workflow）
4. 访问 `https://<你的账号>.github.io/<仓库名>/`
5. 在页面顶部填入 **API 地址**（`http://你的服务器IP:9600`）和 **admin_token**，点「连接 / 刷新」
   （地址和令牌保存在浏览器 localStorage，只存在你本地，不会上传到任何地方）

如果不想用 Actions，也可以直接 `cp web/index.html docs/` 然后把 Pages 目录设成 `/docs`。

也可以用 URL 参数直接带上，方便分享：

```
https://xxx.github.io/repo/?api=https://hub.example.com
```

### ⚠️ HTTPS 混合内容问题（必读）

GitHub Pages 强制 HTTPS，而浏览器**禁止 HTTPS 页面请求 HTTP 接口**。
所以直接用 `http://ip:9600` 会被拦截（页面顶部会有黄色提示）。三个解决方案：

**方案 A（推荐）：给服务器配 HTTPS 反向代理**

有域名的话用 Caddy，两行配置自动申请证书：

```caddyfile
# /etc/caddy/Caddyfile
hub.example.com {
    reverse_proxy 127.0.0.1:9600
}
```

```bash
sudo apt install caddy && sudo systemctl restart caddy
```

然后页面里填 `https://hub.example.com` 即可。

**方案 B：让 hb-hub 直接跑 TLS**

在 `/etc/hb-hub/config.json` 里填证书路径：

```json
"http_tls_cert": "/etc/letsencrypt/live/hub.example.com/fullchain.pem",
"http_tls_key":  "/etc/letsencrypt/live/hub.example.com/privkey.pem"
```

**方案 C：不用 GitHub Pages**

服务端已内置静态页托管，直接访问 `http://你的服务器IP:9600/` 就是同一个页面。

---

## 四、页面能做什么

| 功能 | 说明 |
|---|---|
| 设备列表 | 在线/离线状态、最后心跳时间、来源 IP、累计心跳数、待执行指令数 |
| 设备详情 | 连接时长、协议模式、首次接入、上下线历史 |
| 下发指令 | 预置 `test` / `sysinfo` / `开关灯(GPIO)` 按钮，也可自定义指令名 + JSON 参数 |
| 心跳参数 | 按设备或全局修改心跳间隔、忙碌等待、重传间隔等，**保存后立即热更新到设备，无需重启** |
| 历史记录 | 指令执行结果、上下线事件 |
| 自动刷新 | 3/5/10/30 秒可选 |

---

## 五、可调参数说明

| 参数 | 默认 | 范围 | 含义 |
|---|---|---|---|
| `heartbeat_interval` | 60 | 5~86400 | **心跳频率**：空闲时多久发一次心跳 |
| `busy_interval` | 5 | 1~3600 | 忙碌时的心跳间隔（有指令交互时自动切换，让响应更快） |
| `busy_hold` | 30 | 0~3600 | **忙碌等待时间**：触发忙碌后维持快速心跳多久 |
| `pong_timeout` | 15 | 2~600 | 客户端等不到回应即判定断线并重连 |
| `miss_limit` | 3 | 1~20 | 允许连续丢失几个心跳 |
| `offline_grace` | 15 | 0~3600 | 离线判定的额外宽限 |
| `retransmit_interval` | 20 | 3~3600 | **指令重传时间**：下发后未收到确认的重发间隔 |
| `max_retransmit` | 3 | 0~20 | 最大重传次数，超过标记失败 |
| `cmd_ttl` | 3600 | 10~2592000 | 指令有效期，离线设备的指令排队保留时长 |
| `reconnect_min/max` | 3 / 120 | — | 客户端断线重连的指数退避区间（带随机抖动） |

**离线判定时间 = `heartbeat_interval` × `miss_limit` + `offline_grace`**（再加最多 5 秒的扫描周期）

| 心跳间隔 | 离线检出时间 | 每月流量 |
|---|---|---|
| 20 秒 | ≤ 80 秒 | ≈ 17 MB |
| 60 秒（默认） | ≤ 200 秒 | ≈ 5.8 MB |
| 300 秒 | ≤ 920 秒 | ≈ 1.2 MB |

---

## 六、HTTP API

所有写操作需要 `X-Auth-Token: <admin_token>`（也支持 `Authorization: Bearer` 或 `?token=`）。
只读操作在 `read_token` 为空时公开。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查（无需鉴权） |
| GET | `/api/summary` | 总数 / 在线 / 离线 / 待执行指令数 |
| GET | `/api/devices` | 设备列表 |
| GET | `/api/devices/{id}` | 设备详情（含最近指令与事件） |
| PUT | `/api/devices/{id}` | 修改备注名 |
| DELETE | `/api/devices/{id}` | 删除设备记录 |
| POST | `/api/devices/{id}/commands` | **下发指令** |
| GET | `/api/devices/{id}/commands` | 指令历史 |
| GET/PUT | `/api/devices/{id}/policy` | 单设备心跳参数 |
| GET | `/api/devices/{id}/events` | 上下线事件 |
| GET | `/api/commands/{cid}` | 查询指令执行结果 |
| DELETE | `/api/commands/{cid}` | 取消待执行指令 |
| GET/PUT | `/api/policy` | 全局默认心跳参数 |
| GET | `/api/events` | 全局事件流 |

### 示例

```bash
API=http://hub.example.com:9600
TOKEN=你的admin_token

# 查询所有设备在线状态
curl -s -H "X-Auth-Token: $TOKEN" $API/api/devices | python3 -m json.tool

# 下发测试指令
curl -s -X POST -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
     -d '{"name":"test","args":{"echo":"hello"}}' \
     $API/api/devices/factory-gw-01/commands
# {"ok":true,"command_id":"3f35d4e77feb4607","device_online":true,"note":"指令已入队，正在下发"}

# 查执行结果
curl -s -H "X-Auth-Token: $TOKEN" $API/api/commands/3f35d4e77feb4607

# 开灯（GPIO 17 拉高）
curl -s -X POST -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
     -d '{"name":"set_gpio","args":{"pin":17,"value":1}}' \
     $API/api/devices/factory-gw-01/commands

# 把某台设备心跳改成 20 秒（立即热更新，设备无需重启）
curl -s -X PUT -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
     -d '{"heartbeat_interval":20}' \
     $API/api/devices/factory-gw-01/policy
```

**指令没有实时性要求**：设备离线时指令会先入队，等设备上线自动补发；
超过 `cmd_ttl` 未执行则标记为 `expired`。

---

## 七、内置指令 & 扩展成"开关灯"

客户端已内置：

| 指令 | 参数 | 说明 |
|---|---|---|
| `test` | `{"echo":"任意文本"}` | **测试指令**，返回主机名/时间/运行时长 |
| `ping` | — | 返回 `pong` |
| `sysinfo` | — | 主机名、负载、内存、磁盘剩余 |
| `echo` | `{"text":"..."}` | 原样返回 |
| `set_gpio` | `{"pin":17,"value":1}` | **开关灯示例**，操作 `/sys/class/gpio`（需 `allow_privileged`） |
| `reboot` | `{"delay":3}` | 重启设备（需 `allow_privileged`） |
| `shell` | `{"script":"...","timeout":60}` | 执行 shell（需 `allow_shell`，**有风险**） |

### 新增自己的指令

在 `hb_client.py` 里加一个函数并注册即可，不用改协议、不用改服务端：

```python
def cmd_light(args, cfg):
    """开关灯：{"name":"light","args":{"room":"kitchen","on":true}}"""
    room = args.get("room", "default")
    on = bool(args.get("on"))
    # 这里换成你的实际控制逻辑：串口 / Modbus / 厂商 SDK / 本地 MQTT
    subprocess.run(["/usr/local/bin/light-ctl", room, "on" if on else "off"], timeout=10)
    return True, "%s light -> %s" % (room, "ON" if on else "OFF")

HANDLERS["light"] = cmd_light
```

改完 `systemctl restart hb-agent` 即可，页面上填指令名 `light`、参数 `{"room":"kitchen","on":true}` 就能下发。

---

## 八、资源占用

| 项 | 实测/估算 |
|---|---|
| 客户端内存（Python） | RSS 10~14 MB，systemd 已限制 `MemoryMax=64M` |
| 客户端内存（bash） | RSS 3~5 MB，`MemoryMax=24M` |
| 客户端 CPU | 空闲时 ~0%（阻塞在 select，每秒最多唤醒一次） |
| 网络（60s 心跳） | 约 5.8 MB/月/设备 |
| 服务端内存 | 基础 ~25 MB + 每连接约 10 KB（1000 台设备约 35 MB） |
| 服务端存储 | SQLite，指令历史默认保留 14 天，事件保留 2000 条 |

---

## 九、掉线检测验证

用 `tools/test_deadlink.py` 模拟设备**异常断电**（不发 FIN、完全静默）：

```bash
python3 tools/test_deadlink.py <服务器IP> 9500 <device_token> ghost-dev-01 2
```

输出示例（测试配置 interval=5s, miss_limit=2, grace=3s）：

```
[12:44:53] HELLO_ACK: A {"heartbeat_interval": 5, ...}
[12:44:53] ping #1 sent      recv: b'O 0\n'
[12:44:58] ping #2 sent      recv: b'O 0\n'
>>> 从现在开始完全静默（模拟断电）
>>> 预期服务端在 5×2+3 = 13 秒内判定离线
[12:45:13] +10.4s 服务端主动断开了连接（已判定离线）
```

三层检测机制：

1. **进程被杀/正常关机** → TCP FIN，服务端**立即**感知
2. **断电/拔网线** → 应用层心跳超时，`interval × miss_limit + grace` 内感知
3. **兜底** → TCP Keepalive（60s idle + 15s×4 探测）

---

## 十、安全建议

- 两个令牌都用 `install_server.sh` 生成的随机值，不要复用、不要提交到 Git
- `read_token` 留空 = 任何人可查询设备状态；生产环境建议设置
- 生产环境务必配 HTTPS/TLS（见第三节），否则令牌明文传输
- `allow_shell` 默认关闭，除非确有需要，否则不要开
- `cors_origins` 可从 `["*"]` 收窄成 `["https://你的账号.github.io"]`
- systemd 单元已启用 `NoNewPrivileges` / `ProtectSystem=strict` / `PrivateTmp`

---

## 十一、常见问题

**设备一直显示离线？**
```bash
journalctl -u hb-agent -n 50        # 看客户端日志
# auth failed  → device_token 不匹配
# 连接超时      → 云安全组/防火墙没放行 TCP 端口
python3 /opt/hb-agent/hb_client.py -c /etc/hb-agent/agent.json --once   # 单独自检
```

**网页显示"连接失败"？**
- HTTPS 页面调 HTTP 接口被拦截 → 见第三节 HTTPS 方案
- API 地址写错，注意是 HTTP 端口（9600）不是 TCP 心跳端口（9500）
- 服务器 HTTP 端口未放行

**设备 ID 变了导致重复记录？**
默认 ID = `hostname-machineid前8位`，重装系统会变。生产环境建议安装时用 `--id` 显式指定。

**服务端重启后设备多久恢复？**
客户端指数退避重连，最快 3 秒、最慢 120 秒，带随机抖动避免设备同时冲击服务端。

**能同时接多少设备？**
asyncio 单进程实测支撑数千长连接。超过 1 万台建议加 `LimitNOFILE` 并考虑多进程 + 负载均衡。

---

## 许可

MIT
