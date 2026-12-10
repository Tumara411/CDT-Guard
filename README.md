<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/banner-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/banner-light.svg">
    <img alt="CDT Guard — 阿里云 CDT 流量看护与多机调度面板" src="docs/banner-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/Tumara411/CDT-Guard/releases/latest"><img src="https://img.shields.io/github/v/release/Tumara411/CDT-Guard?style=flat-square&color=C8623F&labelColor=262523&label=release" alt="Release"></a>
  <a href="https://github.com/Tumara411/CDT-Guard/actions/workflows/build.yml"><img src="https://img.shields.io/github/actions/workflow/status/Tumara411/CDT-Guard/build.yml?style=flat-square&color=5F8A52&labelColor=262523&label=ci" alt="CI"></a>
  <img src="https://img.shields.io/badge/docker-amd64%20%7C%20arm64-4F7EA6?style=flat-square&labelColor=262523" alt="Docker Multi-Arch">
  <img src="https://img.shields.io/badge/python-3.13-68635C?style=flat-square&labelColor=262523" alt="Python 3.13">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-68635C?style=flat-square&labelColor=262523" alt="MIT License"></a>
</p>

<p align="center">
  <a href="#能解决什么问题">核心能力</a> &nbsp;·&nbsp;
  <a href="#截图">截图</a> &nbsp;·&nbsp;
  <a href="#工作流程">工作流程</a> &nbsp;·&nbsp;
  <a href="#快速部署">部署指南</a> &nbsp;·&nbsp;
  <a href="#常见问题">常见问题</a> &nbsp;·&nbsp;
  <a href="CHANGELOG.md">更新日志</a>
</p>

---

**给深度用阿里云 CDT 的人做的流量看护与多机调度面板。**

帮你把多账号、多台抢占式 / 按量 ECS 每月 200 GB 免费公网流量尽量用足，防住**官方账单延迟超额**、**轮班切机断线**和**控制机突然宕机**三个最容易翻车的坑。

> [!NOTE]
> 基于 [**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT）演进并作为 **CDT Guard** 独立维护，直接兼容旧版 `cdt-management.db`。完整上游来源与第三方许可见 [NOTICE.md](NOTICE.md)。

---

## 能解决什么问题

| 能力 | 解决什么痛点 |
| :--- | :--- |
| **扛住 5–6 小时出账延迟** | 阿里云 CDT 接口高峰期常几小时不动；可选接 [`monitor-probe/monitor`](https://github.com/monitor-probe/monitor) 补算未入账流量并自动校准误差，逼近停机线自动提速到 30 秒一查，撞线直接强制节省停机 |
| **控制机挂了也能止损** | 被控 ECS 可装轻量 Shell **失联自保脚本**（不存阿里云密钥）；面板掉线且本地算到快超线，3 分钟内自动切断宿主机及 Docker 容器（`DOCKER-USER`）的非 SSH 出向，支持开机即刻校准、防误自锁与恢复自动解封 |
| **多账号多机不断线切换** | **单机保活 / 联合换班 / 流量均衡**三选一不打架；支持**无损换班**：提前预热、代理/业务端口主动探活、先改域名再延迟排空并优雅软停旧机，切流后 60 秒异常自动热回滚、面板支持一键回滚，原生支持 Cloudflare 和阿里云 DNS（IPv4 / IPv6） |
| **算清月底余量、顺手看线路** | 90 天采样按自然月 1 号清零，分开算含停机日均与开机实速；走势图直接对比官方与探针差值带，同屏可看 1h–7 天三网延迟和丢包 |
| **防限流、日常少操心** | 同账号自动合并查 CDT、按地域批量拉状态；日常在「省心防超限（90%）」和「极限榨干（96%）」之间切一下即可，支持 Bark（iOS 穿透专注模式）/ Telegram / Webhook |

---

## 截图

<table>
  <tr>
    <td width="50%" align="center">
      <a href="docs/screenshots/dashboard-dark.png">
        <img src="docs/screenshots/dashboard-dark.png" alt="运行概览（深色）" width="100%">
      </a>
      <br>
      <sub>运行概览 · 深色</sub>
    </td>
    <td width="50%" align="center">
      <a href="docs/screenshots/dashboard-light.png">
        <img src="docs/screenshots/dashboard-light.png" alt="运行概览（浅色）" width="100%">
      </a>
      <br>
      <sub>运行概览 · 浅色</sub>
    </td>
  </tr>
</table>

<table>
  <tr>
    <td width="50%" align="center">
      <a href="docs/screenshots/probe-latency-dark.png">
        <img src="docs/screenshots/probe-latency-dark.png" alt="实时探针与三网延迟丢包" width="100%">
      </a>
      <br>
      <sub>实时探针 · 1h–7天 三网延迟与丢包</sub>
    </td>
    <td width="50%" align="center">
      <a href="docs/screenshots/traffic-history-dark.png">
        <img src="docs/screenshots/traffic-history-dark.png" alt="CDT 账期与月底预测" width="100%">
      </a>
      <br>
      <sub>CDT 账期 · 90 天采样与月底预测</sub>
    </td>
  </tr>
</table>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/notify-showcase-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/notify-showcase-light.png">
    <img alt="Bark、Telegram 与 Webhook 通知" src="docs/screenshots/notify-showcase-light.png" width="100%">
  </picture>
  <br>
  <sub>消息推送 · Bark（iOS 穿透专注模式）/ Telegram / Webhook</sub>
</p>

---

## 工作流程

完整状态机、换班加速刹车与模块分层见 [docs/architecture.md](docs/architecture.md)。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/arch-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/arch-light.svg">
    <img alt="CDT Guard 工作流程图" src="docs/arch-light.svg" width="100%">
  </picture>
</p>

---

## 快速部署

> [!IMPORTANT]
> **不要把 CDT Guard 装在会被它自己关机的那台阿里云 ECS 上。** 找一台一直开着的闲置小鸡、NAS 或软路由跑控制端，远程管你的阿里云 ECS。

### Docker Compose（推荐）

支持 `amd64` 和 `arm64`，容器内监听 `8080`、默认映射到宿主机 `8282`：

```yaml
services:
  cdt-guard:
    image: ghcr.io/tumara411/cdt-guard:latest
    container_name: cdt-guard
    restart: unless-stopped
    init: true
    ports:
      - "8282:8080"
    environment:
      TZ: Asia/Shanghai
      CDT_DATA_DIR: /data
      CDT_SECURE_COOKIE: auto
    volumes:
      - ./data:/data
```

```bash
mkdir -p /opt/docker/cdt-guard/data && cd /opt/docker/cdt-guard
# 将上方配置保存为 docker-compose.yml 后启动：
docker compose up -d
```

### 一键脚本

没装 Docker 会自动装，默认用 `8282` 端口、`/opt/docker/cdt-guard` 目录：

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | sudo bash
```

启动后验证 `curl -fsS http://127.0.0.1:8282/api/health`，然后浏览器打开 `http://<控制机IP>:8282` 创建管理员账号。

---

### 分步详细教程（按需点开）

<details>
<summary><strong>开始前：机子怎么分工（拓扑图与组件清单）</strong></summary>

```text
┌──────────────────────────────────────────────────────────┐
│  常驻控制机（任意一直开着的 Linux 小鸡 / NAS）              │
│                                                          │
│  1. CDT Guard（必需）       宿主机 :8282 -> 容器 :8080    │
│     - 查阿里云 CDT / 控 ECS 开关机 / 改 DDNS / 发通知      │
│     - 给被控机提供心跳接口 /api/v1/fuse/heartbeat/{id}     │
│                                                          │
│  2. Monitor 服务端（可选）   宿主机 :28080                 │
│     - 收集各台 ECS 的实时网速、流量和三网延迟               │
└──────────────▲──────────────────────────▲────────────────┘
               │ 每分钟报平安（仅只读 Token， │ 探针上报
               │ 不存阿里云 AK/SK）          │
┌──────────────┴──────────────────────────┴────────────────┐
│  被控的阿里云 ECS（1 台或多台，可跨账号、跨地域）            │
│                                                          │
│  3. Monitor Agent（可选，直接装在宿主机）                  │
│  4. 失联自保脚本（推荐，纯 Shell + cron）                  │
└──────────────────────────────────────────────────────────┘
```

| 步骤 | 做什么 | 装在哪 | 要不要装 |
| :---: | :--- | :--- | :---: |
| **一** | 安装 CDT Guard 面板 | 常驻控制机 | 必需 |
| **二** | 配阿里云 RAM 子账号，把 ECS 加进面板 | 阿里云后台 + 面板 | 必需 |
| **三** | 选保护模式，配保活 / 换班 / 均衡 | 面板 | 必需 |
| **四** | 配 DDNS 和消息推送 | 面板 | 按需 |
| **五** | 装 Monitor 探针（解决 5–6 小时出账延迟） | 控制机 + 被控 ECS | 推荐 |
| **六** | 装失联自保脚本（防控制机突然挂了） | 每台被控 ECS | 推荐 |

</details>

<details>
<summary><strong>第一步补充：Docker Run、脚本参数、NAS 权限与 HTTPS 反代（Caddy / Nginx）</strong></summary>

**Docker Run：**

```bash
mkdir -p /opt/docker/cdt-guard/data
docker run -d --name cdt-guard --restart unless-stopped --init \
  --log-opt max-size=10m --log-opt max-file=3 \
  -p 8282:8080 \
  -e TZ=Asia/Shanghai \
  -e CDT_DATA_DIR=/data \
  -e CDT_SECURE_COOKIE=auto \
  -v /opt/docker/cdt-guard/data:/data \
  ghcr.io/tumara411/cdt-guard:latest
```

**一键脚本自定义参数：**

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | \
  PORT=18282 DIR=/srv/cdt-guard sudo -E bash
```

支持覆盖变量：`PORT`（默认 `8282`）、`DIR`（默认 `/opt/docker/cdt-guard`）、`IMAGE`（镜像地址或加速前缀）、`NO_DOCKER_INSTALL=1`、`FORCE=1`、`UNINSTALL=1`、`UNINSTALL=docker`。

**常用 Compose 扩展项：**
- 跳过网页初始化向导直接建管理员：添加 `CDT_ADMIN_USERNAME` 与 `CDT_ADMIN_PASSWORD`（不少于 10 位）。
- NAS / 普通用户目录部署免手动 `chown 10001:10001`：添加 `PUID` 和 `PGID` 为宿主机目录属主。
- 与 Monitor 同机部署允许容器访问宿主机端口：添加 `extra_hosts: ["host.docker.internal:host-gateway"]`。

**Caddy 反代（`/etc/caddy/Caddyfile`）：**

```caddy
guard.example.com {
    reverse_proxy 127.0.0.1:8282
}
```

**Nginx 反代（`/etc/nginx/conf.d/cdt-guard.conf`）：**

```nginx
server {
    listen 443 ssl http2;
    server_name guard.example.com;

    ssl_certificate     /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8282;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

</details>

<details>
<summary><strong>第二步：配阿里云 RAM 子账号并添加 ECS 实例（含停机阈值建议）</strong></summary>

1. **建最小权限子账号**（不要用主账号密钥）：打开阿里云 RAM 控制台（[中国站](https://ram.console.aliyun.com/users) · [国际站](https://ram.console.alibabacloud.com/users)）→「身份管理 → 用户 → 创建用户」→ 勾选「使用永久 AccessKey 访问」，并授予以下权限：

| 权限策略 | 要不要给 | 用来干嘛 |
| :--- | :---: | :--- |
| `AliyunECSFullAccess` | 必需 | 查 ECS 状态、开机、节省停机、超限强停 |
| `AliyunCDTReadOnlyAccess` | 必需 | 查当月 CDT 流量用量 |
| `AliyunBSSReadOnlyAccess` | 推荐 | 查余额和本月消费（不给也不影响停机保护） |
| `AliyunDNSFullAccess` | 按需 | 用阿里云 DNS 做 DDNS 时再给 |

> 多账号请分别建子账号；同账号多台 ECS 填同一对密钥，面板会自动合并它们的 CDT 查询。

2. **添加 ECS**：进面板「**实例管理 → 添加实例**」，按实填写别名、账号站点（中国站 / 国际站）、地域、实例 ID（`i-xxxx`）和刚建的子账号 AK/SK（AES-256-GCM 加密落盘）。
   - **停机模式**：选 **`节省停机（StopCharging）`**——按量 ECS 的 CPU、内存和自带按量公网 IP 停止计费，只保留云盘和独立 EIP 保有费。
   - **停机阈值建议**：

| 使用方式 | 200 GB 非内地池 | 20 GB 内地池 | 说明 |
| :--- | :---: | :---: | :--- |
| **只用官方接口（没装探针）** | `180 – 188 GB` | `17 – 18 GB` | 给阿里云 5–6 小时出账延迟留够缓冲 |
| **接了 Monitor 探针** | `192 – 196 GB` | `18.5 – 19 GB` | 探针实时补算未入账流量，可多用出约 10 GB |

> 建议顺手在阿里云 ECS 控制台限制出网带宽峰值（如 50–200 Mbps），防止突发异常瞬间打穿额度。

3. **验收**：回到「**运行概览**」点底部「**立即同步**」，看到实例状态、IP 与当月 CDT 流量正常刷新即接入成功。

</details>

<details>
<summary><strong>第三步：选护盾模式与多机调度（保活 / 换班 / 均衡）</strong></summary>

1. **选护盾模式**（进「**系统设置 → 护盾策略**」）：
   - **省心防超限（默认，90%）**：纯走阿里云官方接口，每 60 秒查一次，没装探针选这个。
   - **极限榨干模式（96%）**：把探针未入账流量算进停机判断，并按余量自动变频（余量多 5 分钟查一次，逼近红线或跑得猛自动切 30 秒）。等第五步接通探针后再切这个。
   - 同页可选三档通知触发范围和流量预警比例（默认 85%）。

2. **配调度方式（三选一，一台机子只走一种规则）**：
   - **单机保活**：适合单台抢占式 ECS 防回收，或按每天时段 / 每月日期定时开关机。
   - **联合换班**：适合多账号多台 ECS 轮流值班。支持按小时轮换、每天时刻表与按月排班；**2 台及以上不同账号最推荐每天凌晨（如 04:00）按 24 小时轮换**，让下班机停满 8 小时以上把延迟账单结清、顺带触发探针自动归零。
     - **无损换班模式**：编辑换班组时可开启（新建组默认开启）：换班前默认提前 **`180 秒`** 预热新机，支持 **`TCP 端口` / `TLS` / `HTTP(S)`** 主动探活（代理场景推荐选 `TCP 端口` 填代理监听端口），到点后**先改 DDNS 切流**、旧机保留热运行排空（默认 **`120 秒`**，接了探针且连接清空会自动提前收口）再优雅软停；切流后 60 秒内新机失活自动热回滚，卡片上也支持随时**一键回滚**。初次切换可先填「影子域名」做一次灰度验证。
   - **流量均衡**：谁用得少切谁当班。推荐**主备单机运行**（省小时费），评估周期选 **`12 小时`**、差值 **`20 GB`**，同样支持延迟排空平滑过渡连接。

</details>

<details>
<summary><strong>第四步（按需）：配置 DDNS 与消息通知</strong></summary>

**DDNS（支持 Cloudflare / 阿里云 DNS，`A` 与 `AAAA` 双栈，缺失记录自动补建，多记录并发更新防裂脑）：**
1. Cloudflare 去 [API Tokens](https://dash.cloudflare.com/profile/api-tokens) 建自定义 Token，仅勾选 `Zone → Zone → Read` 和 `Zone → DNS → Edit`；阿里云 DNS 使用带 `AliyunDNSFullAccess` 的子账号 AK/SK。
2. 进「**系统设置 → 外部接入 → DDNS 动态解析凭据**」启用、填凭据并点「**测试凭据**」通过后保存。
3. 进左侧「**DNS 解析 → 添加记录**」，填完整域名、选 `A` 或 `AAAA`、绑到实例或换班/均衡组，点「立即同步」。若多条记录或双栈同步时部分失败，系统会自动把已改动记录回滚至旧 IP 防止裂脑。

> 换班域名推荐使用 **Cloudflare** 并把 TTL 设为 `60 秒`（或 Auto）；阿里云 DNS 免费版强制最小 `TTL=600s` 会拉长排空等待，触发时事件列表会自动提醒。

**三渠道推送（进「系统设置 → 外部接入 → 通知渠道」，配完点「发送测试」）：**
- **Bark（iOS 推荐）**：直接粘贴 App 完整推送地址或 Device Key（默认 `https://api.day.app`，支持自建），「智能分级」下超限/熔断/故障转移自动穿透专注模式。
- **Telegram**：填 `@BotFather` 拿到的 Bot Token 和 Chat ID；国内控制机直连不通可填反代 `API Base` 或 HTTP/SOCKS5 代理。
- **Webhook**：填目标地址（支持自定义请求头与模板），可对接飞书、企微、钉钉、Discord 等。

</details>

<details>
<summary><strong>第五步（推荐）：部署并接入 Monitor 探针（解决 5–6 小时出账延迟）</strong></summary>

不装探针基础功能照常可用；接上上游 [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor)（MIT）后可补足阿里云 5–6 小时未入账流量、解锁「极限榨干模式」并同屏看实时网速和三网延迟丢包。

**1. 在控制机起 Monitor 服务端：**

```bash
mkdir -p /opt/docker/monitor && cd /opt/docker/monitor
cat <<'EOF' > docker-compose.yml
services:
  monitor:
    image: ghcr.io/monitor-probe/monitor:latest
    container_name: monitor
    restart: unless-stopped
    ports:
      - "28080:28080"   # 挂了反代建议改为 127.0.0.1:28080:28080
    environment:
      TZ: Asia/Shanghai
    volumes:
      - monitor-data:/data

volumes:
  monitor-data:
EOF
docker compose up -d
```

**2. 在被控 ECS 装 Monitor Agent：**
登录 Monitor 后台 →「**节点 → 添加节点**」→ 复制专属安装命令，SSH 到对应被控 ECS 以 `root` 执行（直接装在宿主机，支持 `systemd` 与 Alpine `OpenRC`）。想看三网延迟/丢包就在后台加电信、联通、移动的 Ping 任务。

**3. 回 CDT Guard 连接：**
进「**系统设置 → 外部接入 → Monitor 探针遥测**」，打开开关、填地址与认证方式，点「**测试连接并预览匹配**」后保存（默认按 IP/别名自动配对，也可在实例编辑页手动绑定）。

> **同机 Docker 避坑**：与 Monitor 装在同一台机器时**不要填 `http://127.0.0.1:28080`**，请改填 Monitor 的 HTTPS 反代域名、宿主机局域网 IP，或配置 `extra_hosts` 后填 `http://host.docker.internal:28080`。

**4. 切到「极限榨干模式」：**
去「**系统设置 → 护盾策略**」切换保存即可。网卡统计略高于账单时，官方追平、停机静默满 8 小时或超过 24 小时都会自动校准；也可以随时在「流量分析」抽屉里点「**按官方对齐**」。

</details>

<details>
<summary><strong>第六步（推荐）：在被控 ECS 装失联自保脚本（防控制机宕机）</strong></summary>

纯 POSIX `sh` 脚本，**不在被控机上放阿里云密钥**，只用面板自动生成的只读 Token 每分钟报一次平安。

**1. 检查被控 ECS 依赖：**

```bash
# Debian / Ubuntu
apt update && apt install -y curl iptables

# Alpine Linux（精简镜像常缺 iptables，务必先装）
apk add --no-cache curl iptables ip6tables
```

> 选「出向限速」动作时再补装 `tc`（Debian/Ubuntu：`apt install -y iproute2`；Alpine：`apk add --no-cache iproute2-tc`）。

**2. 在面板生成命令并安装：**
1. 进「**系统设置 → 失联自保**」，选目标 ECS，核对被控机能连上的 **CDT Guard 地址**。
2. 选策略与动作：
   - 触发策略推荐 **`达线熔断`**（失联期间本地累加网卡出向，算到超线且失联满 **3 分钟**立即动手，未超线不打扰；也可改 `超时即熔断`）。
   - 保护动作推荐 **`阻断非 SSH 出向`**（自动放行 SSH、DNS、私网/Tailscale 和面板 IP，同步挂载 `DOCKER-USER` 链防止 Docker 容器绕过，断掉其余公网出向；带 `@reboot --boot-sync` 开机即刻校准、`flock` 互斥防并发写坏状态，并支持换班/回滚开机防误自锁与面板恢复自动解封）。
   - **改过 SSH 端口的一定在这里填写真实端口！**
3. 点「**生成一键安装命令**」，以 `root` 粘贴到被控 ECS 执行。看到下面这行即布防成功（首次没连上前绝不误锁机）：

```text
✓ 心跳成功并已锚定：网卡=eth0 · 引擎=iptables · 当前=23.10 GB / 阈值=190 GB
```

**3. 日常运维与卸载（在被控 ECS 执行）：**

```bash
/usr/local/bin/cdt-guard-fuse.sh --status   # 看状态、失联计数和估算用量
/usr/local/bin/cdt-guard-fuse.sh --test     # 手动测一次心跳
/usr/local/bin/cdt-guard-fuse.sh --reset    # 应急手动解封 / 取消限速
tail -n 30 /var/log/cdt-guard-fuse.log      # 看运行日志
```

```bash
# 彻底卸载
([ -x /usr/local/bin/cdt-guard-fuse.sh ] && /usr/local/bin/cdt-guard-fuse.sh --reset || true) && \
((crontab -l 2>/dev/null | grep -v 'cdt-guard-fuse.sh' || true) | crontab - 2>/dev/null || true) && \
rm -rf /usr/local/bin/cdt-guard-fuse.sh /var/lib/cdt-guard-fuse /var/log/cdt-guard-fuse.log
```

> 面板里可随时轮换只读 Token（轮换后重贴一次命令覆盖脚本）；建议顺手把 `/api/health` 挂到 Uptime Kuma / UptimeRobot 做外部掉线提醒。

</details>

<details>
<summary><strong>第七步：升级、备份迁移、完整环境变量与常用接口</strong></summary>

**升级与卸载：**

```bash
# Docker Compose 升级（数据无损保留）
cd /opt/docker/cdt-guard && docker compose pull && docker compose up -d

# 一键脚本升级
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | sudo bash

# 一键脚本卸载（需输入 yes 确认；非交互加 CONFIRM=yes）
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | UNINSTALL=1 sudo -E bash
```

**备份与旧版迁移：**
- 打包备份 `/data` 时 **`cdt-guard.db` 和 `master.key` 必须一起保留**（丢了 `master.key` 解不开密钥）：

```bash
tar -czf cdt-guard-backup-$(date +%F).tar.gz -C /opt/docker/cdt-guard/data cdt-guard.db master.key
```

- 从旧版 `cdt-management` 迁移：直接换镜像 `ghcr.io/tumara411/cdt-guard:latest` 并挂原数据目录，程序会自动沿用旧的 `cdt-management.db`。

**环境变量一览：**

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TZ` | `Asia/Shanghai` | 容器时区 |
| `CDT_DATA_DIR` | `/data` | 数据库、`master.key` 与日志目录 |
| `CDT_LISTEN_HOST` / `CDT_LISTEN_PORT` | `0.0.0.0` / `8080` | 容器监听地址与端口 |
| `CDT_ADMIN_USERNAME` / `CDT_ADMIN_PASSWORD` | — | 首次启动直接建管理员（密码不少于 10 位） |
| `CDT_RECONCILE_INTERVAL` | `60` | 默认巡检间隔（秒，最低 30） |
| `CDT_REFRESH_WORKERS` | `6` | 并发拉取线程数（1–16） |
| `CDT_HTTP_TIMEOUT` | `12` | 单次外部接口超时（秒） |
| `CDT_SECURE_COOKIE` | `auto` | 会话 Cookie Secure 标志：`auto` / `1` / `0` |
| `CDT_SAMPLE_RETAIN_DAYS` / `CDT_EVENT_RETAIN_DAYS` | `90` / `14` | 流量采样（7–365）与事件日志保留天数 |
| `CDT_SHIFT_TIMEOUT_MINUTES` | `10` | 换班超时判定（分钟，最低 2） |
| `PUID` / `PGID` | `10001` | 指定容器运行 UID/GID（NAS 部署免改权限） |
| `CDT_DRY_RUN` | `0` | 设为 `1` 时走模拟数据，不调真实阿里云接口 |

**常用接口与验收脚本：**
- `GET /api/health`（免鉴权）：健康检查与外部监控探活
- `GET /api/v1/system/init-status`（免鉴权）：查询初始化状态
- `GET /api/v1/fuse/heartbeat/{server_id}`（`Bearer <只读 Token>`）：失联自保心跳
- `POST /api/v1/servers/{server_id}/probe-calibrate`（管理员 + CSRF）：手动按官方对齐探针偏置
- `POST /api/v1/groups/{group_id}/rollback`（管理员 + CSRF）：原生原子一键热回滚
- `scripts/redteam/`：内置代理长流压测（`verify_proxy_stream.py`）、HTTP 双池切流探针（`verify_http_cutover.py`）、多递归 DNS 收敛检测（`verify_dns_convergence.sh`）与应急回滚脚本（`cdt-emergency-rollback.sh`）

</details>

---

## 常见问题

| 问题 | 怎么处理 |
| :--- | :--- |
| **启动报错 `/data` 没写权限** | 容器默认以 UID `10001` 运行：`sudo chown -R 10001:10001 <数据目录>`，或在 Compose 里设 `PUID` / `PGID` |
| **面板流量比实际跑的慢几个小时** | 阿里云 CDT 接口按小时入账，高峰期常慢 5–6 小时；按**第五步**接上 Monitor 并开「极限榨干模式」即可实时补显 |
| **探针估算比官方账单略高** | 网卡计数含少量内网和重传；停满 8 小时会自动归零校准，也可在「流量分析」里随时点「**按官方对齐**」 |
| **超限停机后还会扣钱吗** | 选「节省停机（StopCharging）」后按量 ECS 的 CPU、内存与自带公网 IP 停计费，仅云盘和独立 EIP 继续计费 |
| **换班到点为什么旧机没立刻停** | 开启**无损换班**后，会提前 3 分钟预热新机并探活，整点**先改 DDNS 切流**，随后旧机继续热运行排空 2 分钟（让老连接平滑过渡不断线）再优雅软停 |
| **同一台机能同时保活和换班吗** | 不能，单机保活、联合换班、流量均衡三选一，避免互相抢控制权 |

---

## 致谢与许可

完整版权说明与第三方组件许可见 [NOTICE.md](NOTICE.md)：

- **项目底座**：[**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT，Copyright © 2026 BeacherZ）
- **一键脚本参考**：[**BeacherZ/dailycheckin-plus**](https://github.com/BeacherZ/dailycheckin-plus)（MIT）
- **探针协议与开源组件**：[**monitor-probe/monitor**](https://github.com/monitor-probe/monitor)（MIT）、[**monitor-theme-default**](https://github.com/monitor-probe/monitor-theme-default)（MIT）、[**Ethan2258/monitor-theme-Glyphscape**](https://github.com/Ethan2258/monitor-theme-Glyphscape)（MIT）、[**stqfdyr/ascii-pond**](https://github.com/stqfdyr/ascii-pond)（MIT，内置于 `web/src/vendor/ascii-pond/`）、[**ayingQAQ/monitor-ascii-pond**](https://github.com/ayingQAQ/monitor-ascii-pond)（MIT）、**Natural Earth 1:110m**（Public Domain）
- **iOS 推送协议**：[**Finb/Bark**](https://github.com/Finb/Bark)（MIT）

以 [MIT License](LICENSE) 开源。
