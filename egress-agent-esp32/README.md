# egress-agent-esp32

ESP32 出口桶：设备侧固件（ESP32-C3）+ 网关侧适配器。与
[`egress-agent`](../egress-agent)（Python，跑在设备侧）并列的另一种桶实现，
接入 zen-gw `ZEN_EGRESS_PROXIES` 池的方式完全相同（`CONNECT` + `/healthz` + `/rotate`）。

```
zen-gw 桶池 ──POST /rotate──> gateway-adapter :10005 ──控制通道──> ESP32 ──> 上游路由(WAN)
                 ──CONNECT────┘
```

## 目录

| 路径 | 内容 |
|---|---|
| `firmware/` | PlatformIO 工程（ESP32-C3 SuperMini），`src/main.cpp` 单文件固件；**凭据在 `src/secrets.h`（不入库，模板 `secrets.example.h`）** |
| `gateway-adapter/` | `esp32_bucket_adapter.py`：跑在网关侧（ECS systemd），把标准桶接口翻译成 ESP32 反向隧道协议；含 H5-9 重启换 IP 驱动 |
| `deploy/` | systemd 单元（适配器常驻） |
| `PROTOCOL.md` | **线协议契约（v4）**——改协议先改这里 |
| `POSTMORTEM-2026-11-29.md` | **项目复盘（含本人低级错专项）**——接手先读这份 |

## 现场拓扑（2026-11-29 实况）

- 设备只连一个 SSID（`FAST_0C74`，密码/密钥在 `secrets.h`），无备网列表；
  开机抹 NVS 旧凭据、`persistent(false)` 在 `mode()` 之前——三重保证"只有一个网络"。
- **多个 SSID 背后是同一台总路由 H5-9（192.168.1.1）**；设备可能挂在下游 AP
  （HELLO 的 `gw=` 是 192.168.0.1 之类），**轮换永远打 192.168.1.1**
  （适配器 `H59_ROTATE_TARGET`，默认 192.168.1.1），经 ESP32 反向隧道够到它。

## 设计要点

- **反向连接**：ESP32 主动外连适配器（应对路由器 AP 隔离），适配器不下发任何主动连接。
- **控制/数据分离**：控制通道长连承载指令帧；每条隧道另开一条数据通道，以 `TREADY <id>` 配对。
- **HELLO 鉴权（v4）**：:9999 必须公网可达（有扫描流量），HELLO 末段携带共享密钥
  （固件 `secrets.h` 的 `SECRET_CTRL_KEY` / 适配器 `ESP32_CTRL_SECRET` 环境变量），
  不匹配即断开。**密钥值不入仓库**。
- **并发安全**：固件侧 `MAX_TUNNELS=4` 信号量 + 每任务独立栈上缓冲（见 PROTOCOL.md）。
- **自愈**：控制通道断线自动重连；总路由重启后设备自行重连、HELLO 重注册，
  池轮询 `/healthz` 观测出口 IP 变化（实测 1.5~3 分钟）。

## 换 IP（H5-9 四步流，适配器 `h59_rotate` / `rotate_router`）

1. 经 ESP32 隧道 GET `http://192.168.1.1/` 验指纹（title=H5-9；同 IP 可能是
   TP-Link，**认错不重启**）；
2. POST `/` 登录：`logincode=md5(pwd)` **大写**（页面 hexcase=1）+ `Referer`；
3. GET `web/cmcc/gch/getpage.gch?pid=1002&nextpage=./manager_dev_restart_t.gch`
   取 `session_token`（无 cookie，按源 IP 维持会话；浏览器已登录时骑乘现有 token）；
4. POST 同 URL `IF_ACTION=devrestart&flag=1&_SESSION_TOKEN_USER=<token>`——
   **连接被切断即成功信号**。移动 CGNAT 重拨不保证换 IP，池以 healthz 的
   `egress_ip` 变化为准。

触发方式与另外三桶完全相同：池按 `ZEN_EGRESS_ROTATION`（日请求阈值）/
`ZEN_EGRESS_TOKEN_ROTATION`（日 token 预算）自动 POST `/rotate`，或手动
`curl -X POST http://127.0.0.1:10005/rotate`。

## 部署（网关侧适配器，ECS）

```bash
install -m 600 /dev/null /etc/esp32-bucket-adapter.env   # 内容见下
cp gateway-adapter/esp32_bucket_adapter.py /opt/zen-gw/src/egress-agent-esp32/gateway-adapter/
systemctl restart esp32-bucket-adapter   # 单元已常驻( Restart=always )
```

`/etc/esp32-bucket-adapter.env` 最小集：

```
ESP32_CTRL_SECRET=<与固件 secrets.h 一致>
ESP32_EXPECT_SSID=FAST_0C74        # 跟随设备目标 SSID, 不同步=桶被永久判 wrong_network
H59_ADMIN_USER=user
H59_ADMIN_PWD=<H5-9 管理密码>
# H59_ROTATE_TARGET=192.168.1.1   # 默认即此值; 换总路由才改
```

接桶池（ECS `/opt/proxy_uni_next/oc/env.list`）：`ZEN_EGRESS_PROXIES` 追加
`esp32桶=http://172.18.0.1:10005`；参与轮换还要在 `ZEN_EGRESS_ROTATION` /
`ZEN_EGRESS_TOKEN_ROTATION` 逗号追加 `esp32桶=<阈值>`（**只追加，别动其他桶**）；
改 env.list 后必须 `docker rm -f proxy_uni_next_oc` + 原参数重建才生效。

## 固件烧录

```bash
cd firmware
pio run -t upload          # upload_port 见 platformio.ini（默认 COM5）
pio device monitor         # 115200
```

编译前先有 `firmware/src/secrets.h`（复制 `secrets.example.h` 填真值）——
缺失会编译失败，这是防呆，不是错误。
