<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/banner-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/banner-light.svg">
    <img alt="CDT Guard — 面向高阶玩家的阿里云 CDT 流量护盾与多机调度控制台" src="docs/banner-light.svg" width="100%">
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
  <a href="#为何选择-cdt-guard">核心优势</a> &nbsp;·&nbsp;
  <a href="#实景">实景</a> &nbsp;·&nbsp;
  <a href="#工作原理">工作原理</a> &nbsp;·&nbsp;
  <a href="#部署前规划">部署规划</a> &nbsp;·&nbsp;
  <a href="#第一步部署-cdt-guard-控制端">控制端部署</a> &nbsp;·&nbsp;
  <a href="#第五步部署并接入-monitor-探针">探针接入</a> &nbsp;·&nbsp;
  <a href="#第六步部署-ecs-失联自保保险丝">失联保险丝</a> &nbsp;·&nbsp;
  <a href="#常见问题与排障">排障</a> &nbsp;·&nbsp;
  <a href="CHANGELOG.md">更新日志</a>
</p>

---

**榨干每一 GB 阿里云 CDT 免费额度，把超额扣费与控制端宕机风险压到零。**

专为多账号、多流量池、抢占式与按量 ECS 集群的高阶 CDT 玩家打造——在单一轻量容器内完成 **24 小时持久化长滞后双轨防超限**、**零冲突多机编排**、**双栈 DDNS 无感切流**与 **ECS 失联自保保险丝**，日常只需在「省心防超限」与「极限榨干模式」之间一键切换。

> [!NOTE]
> 基于 [**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT）深度演进并独立发布为 **CDT Guard**（自动兼容旧版 `cdt-management.db`）。完整上游致谢与第三方许可见 [NOTICE.md](NOTICE.md)。

---

## 为何选择 CDT Guard

高阶玩转阿里云 CDT（非中国内地 `200 GB / 月`、中国内地 `20 GB / 月` 免费公网出向，超额按 `¥0.8 / GB` 或 `$0.11 / GB` 阶梯计费），真正棘手的从来不是写一个定时停机脚本，而是以下六个现实痛点：

| 痛点 | CDT Guard 解法 | 常见脚本 / 单机方案 |
| :--- | :--- | :--- |
| **CDT 官方出账延迟高达 5–6 小时**<br>高峰期接口几小时不涨，高速出向极易穿线扣费 | **24h 持久化长滞后双轨护盾 + 三层自动校准**：官方 CDT 始终为权威基线，可选叠入 [`monitor-probe/monitor`](https://github.com/monitor-probe/monitor) 秒级实测增量（SQLite 持久化，重启不丢水位）；通过**官方追平 / 停机静默 8h 自动归零 / 24h 上限约束**消除长期漂移，配合按余量动态变频（`300s ↔ 30s`）与 `ForceStop=true` 强停 | 仅读延迟数小时的官方账单，或短窗口估算丢弃前几小时在途流量；高负载时软关机超时继续烧钱 |
| **控制端 VPS 突然关机 / 断网**<br>监控面板自身成了最大单点风险 | **ECS 失联自保保险丝（零第三方、零 AK/SK）**：面板一键生成纯 POSIX `sh` + `1 分钟 cron` 脚本（兼容 Alpine / Debian / Ubuntu），仅持只读 Token 锚定云端权威水位；一旦失联且本地估算撞线，**3 分钟内快熔断**，默认**阻断非 SSH 出向**（防管理端恢复误解封、防火墙重启自愈），恢复且账单安全后自动解封 | 控制端宕机后被控机裸奔；或依赖第三方外部心跳，半夜只能发告警无法本地止损 |
| **多账号多实例轮值易断流、抢控制权**<br>脚本互相拉扯启停或 DNS 切太早 | **三选一互斥编排 + 双栈 DDNS**：**单机保活 / 联合换班 / 流量均衡**严格互斥；严格按 `先启新机 → 确认 Running → 同步 Cloudflare/Alidns（A & AAAA）→ 停旧机` 推进，内置 10 秒换班加速通道、故障转移粘滞与全局熔断 | 多脚本互相抢控；未确认就绪即改解析或先停旧机导致业务断流 |
| **轮班机器频繁停机，算不准月底余量**<br>还要在控制台与探针站之间反复切换 | **90 天双口径过月预测 + 7 天三网延迟丢包**：对齐自然月 1 日清零，区分**自然日均**与**在线实速**；同屏查看 `1h / 6h / 24h / 7天` 电信 / 联通 / 移动延迟与丢包曲线，辅助决策轮班时段与节点去留 | 仅看当前已用 GB，轮班停机严重拉偏日均；排查晚高峰丢包需跳转外部系统 |
| **多账号轮询易触 API 限流**<br>跨区域查询慢、配额消耗大 | **有界并发与合并采集**：单轮巡检按阿里云账号自动合并 CDT 查询、按「账号 + 地域」100 台/批预取 ECS 状态、`AcsClient` 复用，空闲期动态变频将调用量再降 80% | 串行逐台轮询易限流；换班被卡在慢速巡检周期里 |
| **高阶能力叠加导致维护负担重**<br>配置墙复杂、周边轮子难维护 | **极简 4 栏设置 + 双场景预设**：主界面只留**「省心防超限」vs「极限榨干模式」**与三档通知策略，13 项内部护栏静默内置最优默认；通知聚焦 **Bark（穿透专注模式）/ Telegram / Webhook**，升级与备份彻底回归标准 Docker 卷与 `docker compose pull` | 数十个开关平铺直给；强绑热更、SMTP、Prometheus 等沉重包袱 |

---

## 实景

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
      <sub>实时探针 · 1h–7天 三网延迟与丢包镜像双轴</sub>
    </td>
    <td width="50%" align="center">
      <a href="docs/screenshots/traffic-history-dark.png">
        <img src="docs/screenshots/traffic-history-dark.png" alt="CDT 账期与月底预测" width="100%">
      </a>
      <br>
      <sub>CDT 账期 · 90 天采样与双口径月底预测</sub>
    </td>
  </tr>
</table>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/notify-showcase-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/notify-showcase-light.png">
    <img alt="三渠道推送：Bark iOS、Telegram 与 Webhook" src="docs/screenshots/notify-showcase-light.png" width="100%">
  </picture>
  <br>
  <sub>三渠道并发推送 · Bark iOS（紧急告警穿透专注模式）/ Telegram / 通用 Webhook</sub>
</p>

---

## 工作原理

单轮对账在有界线程池内完成同 AK 合并查询与分批预取，状态机、24 小时双轨校准、换班加速三重刹车与去重标记细节见 [docs/architecture.md](docs/architecture.md)。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/arch-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/arch-light.svg">
    <img alt="CDT Guard 工作原理：并发采集、双轨流量护盾、三选一编排、解析与可观测" src="docs/arch-light.svg" width="100%">
  </picture>
</p>

---

## 部署前规划

> [!IMPORTANT]
> **部署铁律**：不要把 `CDT Guard` 部署在**被它自己关机的阿里云 CDT ECS** 上。请将其部署在**独立的常驻控制机**（廉价小鸡、NAS、家庭服务器或软路由）上，由它远程纳管所有阿里云 ECS。

### 整体拓扑

```text
┌───────────────────────────────────────────────────────────┐
│  独立常驻控制端 VPS / NAS（不参与 CDT 停机）                 │
│                                                           │
│  [1] CDT Guard（必需）     :8282 -> 容器 :8080             │
│      ├── 调用阿里云 API（CDT / ECS / BSS / Alidns）        │
│      ├── 调用 Cloudflare API（可选 DDNS）                  │
│      ├── 推送 Bark / Telegram / Webhook（可选）            │
│      └── 提供 /api/v1/fuse/heartbeat/{id} 心跳接口         │
│                                                           │
│  [2] Monitor Hub（可选）   :28080                          │
│      └── 接收各 ECS 探针上报，供 CDT Guard 读取实时增量     │
└───────────────▲──────────────────────────▲────────────────┘
                │ HTTPS / HTTP             │ 心跳 + 上报
                │（仅只读保险丝 Token，     │
                │  零阿里云 AK/SK）         │
┌───────────────┴──────────────────────────┴────────────────┐
│  被控阿里云 CDT ECS（1 台或多台，支持跨账号 / 跨地域）        │
│                                                           │
│  [3] Monitor Agent（可选，宿主机进程）                     │
│      └── 秒级上报网卡出向流量、资源与三网 Ping 延迟         │
│                                                           │
│  [4] ECS 失联自保保险丝（推荐，纯 sh + 1 分钟 cron）        │
│      └── 控制端宕机且撞线时 3 分钟内自动阻断非 SSH 出向     │
└───────────────────────────────────────────────────────────┘
```

### 组件选型与执行顺序

如果你是**首次部署**或由 **AI 运维助手代为执行**，严格按以下顺序逐段推进即可，每一步均独立可验收：

| 步骤 | 组件 / 任务 | 部署位置 | 必要性 | 依赖前提 |
| :---: | :--- | :--- | :---: | :--- |
| **第一步** | **CDT Guard 控制端** | 独立常驻 VPS / NAS | **必需** | Linux + Docker（或 `install.sh` 自动装 Docker） |
| **第二步** | **阿里云 RAM 策略与 ECS 接入** | 阿里云控制台 + 面板 | **必需** | 阿里云账号、目标 ECS 实例 ID |
| **第三步** | **护盾模式与多机编排** | CDT Guard 面板 | **必需** | 已添加至少 1 台 ECS |
| **第四步** | **双栈 DDNS 与三渠道通知** | CDT Guard 面板 | **按需** | Cloudflare / Alidns 凭据；Bark / TG / Webhook |
| **第五步** | **Monitor 探针（Hub + Agent）** | 控制端 VPS + 被控 ECS | **推荐高阶** | 开启「极限榨干模式」、对抗 5–6h 出账延迟时必需 |
| **第六步** | **ECS 失联自保保险丝** | 每台被控 ECS | **推荐容灾** | 被控机能访问控制端 URL，且已装 `iptables` 或 `nft` |

---

## 第一步：部署 CDT Guard 控制端

- **部署位置**：独立常驻控制端 VPS / NAS（支持 `linux/amd64` 与 `linux/arm64`）
- **默认端口**：宿主机 `8282` → 容器内部 `8080`
- **持久化目录**：`/opt/docker/cdt-guard`（映射至容器内 `/data`，保存 `cdt-guard.db`、`master.key` 与 `logs/`）
- **镜像地址**：`ghcr.io/tumara411/cdt-guard:latest`

以下三种安装方式**任选其一**（推荐生产环境使用 **方式 A：Docker Compose**，最便于后续升级与反代联调）。

### 方式 A：Docker Compose（推荐）

```bash
mkdir -p /opt/docker/cdt-guard/data
cd /opt/docker/cdt-guard

cat <<'EOF' > docker-compose.yml
services:
  cdt-guard:
    image: ghcr.io/tumara411/cdt-guard:latest
    container_name: cdt-guard
    restart: unless-stopped
    init: true
    ports:
      # 仅本机反代时建议改为 "127.0.0.1:8282:8080"
      - "8282:8080"
    environment:
      TZ: Asia/Shanghai
      CDT_DATA_DIR: /data
      CDT_REFRESH_WORKERS: "6"
      CDT_SECURE_COOKIE: auto
      # 若需免向导自动初始化管理员，取消下面两行注释（密码至少 10 位）：
      # CDT_ADMIN_USERNAME: admin
      # CDT_ADMIN_PASSWORD: ReplaceWithAStrongPassword123
      # 若在 NAS / 家目录部署且不想 chown 10001:10001，填入宿主机 UID/GID：
      # PUID: "1000"
      # PGID: "1000"
    volumes:
      - ./data:/data
    # 若第五步将 Monitor Hub 部署在同一台宿主机，取消注释以允许容器访问宿主机端口：
    # extra_hosts:
    #   - "host.docker.internal:host-gateway"
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    healthcheck:
      test:
        - CMD
        - python
        - -c
        - "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/health',timeout=4).status==200 else 1)"
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 20s
EOF

docker compose up -d
```

### 方式 B：一键脚本（自动装 Docker + 启动 + 探活）

```bash
# 默认端口 8282，默认数据目录 /opt/docker/cdt-guard
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | sudo bash
```

自定义端口、目录或镜像加速前缀：

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | \
  PORT=18282 DIR=/srv/cdt-guard sudo -E bash
```

`install.sh` 支持的全部覆盖环境变量：`PORT`（默认 `8282`）、`DIR`（默认 `/opt/docker/cdt-guard`）、`IMAGE`（自定义镜像或反代前缀）、`NO_DOCKER_INSTALL=1`（禁止自动装 Docker）、`FORCE=1`（强制重建容器）、`UNINSTALL=1`（卸载本项目）、`UNINSTALL=docker`（卸载项目及 Docker）。

### 方式 C：Docker Run

```bash
mkdir -p /opt/docker/cdt-guard/data

docker run -d \
  --name cdt-guard \
  --restart unless-stopped \
  --init \
  --log-opt max-size=10m --log-opt max-file=3 \
  -p 8282:8080 \
  -e TZ=Asia/Shanghai \
  -e CDT_DATA_DIR=/data \
  -e CDT_SECURE_COOKIE=auto \
  -v /opt/docker/cdt-guard/data:/data \
  ghcr.io/tumara411/cdt-guard:latest
```

### 配置 HTTPS 反向代理（公网暴露强烈建议）

若需公网访问面板或让外网被控 ECS 通过 HTTPS 上报失联保险丝心跳，请前置 Caddy / Nginx / Cloudflare Tunnel（`CDT_SECURE_COOKIE=auto` 会自动识别 `X-Forwarded-Proto: https`）：

<details>
<summary>Caddy 与 Nginx 反向代理配置模板</summary>

**Caddy（`/etc/caddy/Caddyfile`，自动签发证书）：**

```caddy
guard.example.com {
    reverse_proxy 127.0.0.1:8282
}
```

**Nginx（`/etc/nginx/conf.d/cdt-guard.conf`）：**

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

### 第一步验收

在控制端执行健康检查，返回 `200 OK` 即启动成功：

```bash
curl -fsS http://127.0.0.1:8282/api/health
```

浏览器打开 `http://<控制端IP>:8282`（或 `https://guard.example.com`），按首次初始化引导设置管理员账号密码并登录（若已在环境变量中提供 `CDT_ADMIN_USERNAME` 与 `CDT_ADMIN_PASSWORD` 则直接登录）。

---

## 第二步：配置阿里云 RAM 最小权限并接入 ECS 实例

### 2.1 创建最小权限 RAM 子账号

切勿直接使用阿里云主账号 AK/SK。登录阿里云 RAM 控制台（[中国站](https://ram.console.aliyun.com/users) · [国际站](https://ram.console.alibabacloud.com/users)）：

1. 进入「**身份管理 → 用户 → 创建用户**」，勾选「**使用永久 AccessKey 访问**」，妥善保存生成的 `AccessKey ID` 与 `AccessKey Secret`。
2. 为该子账号授予以下最小策略集合：

| 权限策略 | 必要性 | 作用 |
| :--- | :---: | :--- |
| `AliyunECSFullAccess` | **必需** | 查询 ECS 实例状态、开机、节省停机与超限强制停机 |
| `AliyunCDTReadOnlyAccess` | **必需** | 读取账号级 CDT 当月公网出向流量用量（`ListCdtInternetTraffic`） |
| `AliyunBSSReadOnlyAccess` | 推荐 | 读取账户余额与实例本月账单（不授也不影响停机护盾） |
| `AliyunDNSFullAccess` | 按需 | 仅当你使用阿里云 DNS（Alidns）做 DDNS 时授予 |

> [!TIP]
> 多账号玩家请为每个阿里云账号分别创建独立 RAM 子账号；同账号多台 ECS 复用同一对 AK/SK 时，CDT Guard 会自动合并同账号的 CDT 查询请求，降低 API 配额消耗。

### 2.2 在面板中添加 ECS 实例

进入左侧导航「**实例管理**」→ 点击「**添加实例**」，逐项填写：

| 字段 | 填写说明 |
| :--- | :--- |
| **实例别名** | 便于辨识的名称，如 `HK-CDT-1`、`SG-CDT-2` |
| **账号站点** | 选择 `中国站`（aliyun.com）或 `国际站`（alibabacloud.com），必须与账号归属一致 |
| **地域** | 选择实例所在 Region（如 `cn-hongkong`、`ap-southeast-1`）；选定后会自动填充对应流量池默认配额 |
| **实例 ID** | 在阿里云 ECS 控制台复制，形如 `i-j6cxxxxxxxxxxxxxxx` |
| **AccessKey ID / Secret** | 填入 2.1 创建的 RAM 子账号凭据（使用 `AES-256-GCM` 加密落盘于 `/data/cdt-guard.db`） |
| **月度免费配额（GB）** | 阿里云默认规则：非中国内地（含中国香港）共享 **`200 GB`** 池，中国内地共享 **`20 GB`** 池；自动填充，支持微调 |
| **停机阈值（GB）** | 达到该值立即执行停机保护。安全垫建议见下表 |
| **停机模式** | 强烈推荐 **`节省停机（StopCharging）`**——按量 ECS 的 CPU、内存与自带按量公网 IP 停止计费，仅保留云盘与独立 EIP 保有费 |
| **强制停机（高级选项）** | 超限护盾默认自动启用 `ForceStop=true`，避免系统高负载卡死导致软关机超时继续跑流 |

**停机阈值安全垫参考表：**

| 使用模式 | 非中国内地 `200 GB` 池建议阈值 | 中国内地 `20 GB` 池建议阈值 | 说明 |
| :--- | :---: | :---: | :--- |
| **纯官方 CDT（省心防超限）** | `180 – 188 GB`（默认 `90%`） | `17 – 18 GB` | 预留应对阿里云 5–6h 出账延迟的缓冲空间 |
| **已接 Monitor 探针（极限榨干模式）** | `192 – 196 GB`（默认 `96%`） | `18.5 – 19 GB` | 24h 滞后窗实时补足未入账流量，可多榨干约 10 GB |

> [!TIP]
> 强烈建议在阿里云 ECS 控制台将实例公网出向带宽峰值限制在合理范围（例如 `50–200 Mbps`），与 CDT Guard 配合可彻底杜绝突发异常打穿免费额度。

### 第二步验收

保存后回到「**运行概览**」，点击底部「**立即同步**」：确认每台实例均显示正确的在线状态（`运行中` / `已停机`）、公网 IP 与当月 CDT 已用流量，即接入成功。

---

## 第三步：选择护盾模式与多机调度编排

### 3.1 选择护盾工作模式

进入「**系统设置 → 护盾策略**」，在两种场景预设中二选一并点击保存：

| 预设模式 | 默认阈值 | 巡检与保护行为 | 适用人群 |
| :--- | :---: | :--- | :--- |
| **省心防超限**（默认） | `90%` | 纯官方 CDT 权威基线、固定巡检间隔（默认 `60s`）、不依赖探针 | 尚未部署 Monitor 探针，追求零维护稳定运行 |
| **极限榨干模式** | `96%` | 开启 **24h 持久化长滞后双轨预停机** + **动态变频校准**（余量充裕 `300s` 巡航，逼近红线或高速出向自动加密至 `30s`） | 已接入 Monitor 探针（第五步），希望压榨到最后几 GB |

同页面下方可选择**三档通知范围**（仅核心止损告警 / 含切换与恢复 / 含每日汇总）及**流量预警线**（默认 `85%`）；自定义基础巡检间隔、时区、BSS 余额/费用预警已折叠收于页面底部「高级参数」。

### 3.2 配置多机调度编排（三选一互斥）

一台实例同一时刻只能归属一种自动化流程（所有流程之上均强制叠加最高优先级的超限停机保护）：

1. **单机保活**（左侧「**单机保活**」）
   - **适用**：单台抢占式实例防回收，或仅需在特定时段在线（支持每日 24h 时间段与每月日期窗口，窗口外自动节省停机）。
   - **配置**：点击「添加保活」→ 选择实例 → 按需配置运行窗口 → 保存并启用。

2. **联合换班**（左侧「**联合换班**」· 多账号多机首选）
   - **适用**：2 台及以上不同账号（各有独立 200 GB 免费池）的 ECS 轮值在线，实现 `N × 200 GB` 叠加并自动切换。
   - **支持模式**：**按时长轮换**（`0.5–720h`，24h 整点对齐）、**每日时刻表**、**按月排班**。
   - **最佳实践（推荐）**：2 台及以上多账号集群，优先采用 **24 小时轮班（例如每日 `04:00` 切换）**——既保证业务几乎全天连续，又能让下班机器自然停机满 8 小时以上，使阿里云 5–6h 的延迟账单完全落定并自动触发探针 8h 归零校准，彻底消除长周期偏差。
   - **切换顺序**：严格执行 `先启新机 → 确认 Running → 同步 DDNS → 停旧机`，期间自动开启 10 秒加速通道（正常 1–2 分钟内无感完成交接）；若当班机宕机或超限停机，自动故障转移至健康备用机。

3. **流量均衡**（左侧「**流量均衡**」）
   - **适用**：多台同构实例不按固定时刻表，而是谁用得少就自动切谁当班，确保各账号 200 GB 池齐头并进。
   - **最佳实践（推荐）**：采用**主备单机运行**（降低闲置实例小时费），评估周期设为 **`12 小时`**，切换差值设为 **`20 GB`**——当班实例超出最低用量成员 ≥ 20 GB 时自动无感切流，并给退位机器留出充足账单落定窗口。

---

## 第四步：配置双栈 DDNS 与三渠道推送

均为可选模块，按实际需求配置即可。

### 4.1 双栈 DDNS（Cloudflare / 阿里云 DNS）

支持在联合换班、流量均衡切换或抢占式实例重开换 IP 时，自动更新 `A`（IPv4）与 `AAAA`（IPv6）解析记录，云端缺失记录会自动补建。

1. **准备凭据**：
   - **Cloudflare（推荐 API Token）**：在 [Cloudflare API Tokens](https://dash.cloudflare.com/profile/api-tokens) 创建自定义 Token，仅授予 `Zone → Zone → Read` 与 `Zone → DNS → Edit`（作用域限定为目标域名 Zone）。
   - **阿里云 DNS（Alidns）**：使用已授予 `AliyunDNSFullAccess` 策略的 RAM 子账号 `AccessKey ID / Secret`。
2. **填入凭据**：进入「**系统设置 → 外部接入 → DDNS 动态解析凭据**」→ 开启 DDNS → 选择服务商并填凭据 → 点击「**测试凭据**」验证通过后保存。
3. **绑定解析记录**：进入左侧「**DNS 解析**」→ 点击「**添加记录**」，填入完整域名（如 `node.example.com`）、选择 `A` 或 `AAAA`、将记录绑定至**单台实例**或**换班组 / 均衡组**，点击「立即同步」确认解析已指向当前当班实例公网 IP。

### 4.2 三渠道推送（Bark / Telegram / Webhook）

进入「**系统设置 → 外部接入 → 通知渠道**」，按需启用一个或多个渠道，保存前务必点击「**发送测试**」验收：

| 渠道 | 必填配置 | 说明 |
| :--- | :--- | :--- |
| **Bark（iOS 推荐）** | `Device Key`（或直接粘贴 App 完整推送 URL）、`服务端地址`（默认 `https://api.day.app`） | 支持「智能分级」：超限停机、熔断与故障转移自动以 `timeSensitive` 穿透 iOS 专注模式 |
| **Telegram Bot** | `Bot Token`（通过 `@BotFather` 获取）、`Chat ID`（通过 `@userinfobot` 获取） | 国内控制机直连不通时，可填写自定义 `API Base` 反代地址或 `HTTP / SOCKS5` 代理 |
| **通用 Webhook** | `Webhook URL`（可选自定义 Header / Secret） | 推送标准 JSON 负载，便于对接飞书、企微、钉钉、Discord、Gotify 或自建服务 |

---

## 第五步：部署并接入 Monitor 探针

> **适用前提**：完全可选。不接入探针时，官方 CDT 防超限、多机编排、DDNS、失联保险丝与 90 天账期预测全部正常工作。
> **为何推荐高阶玩家接入**：阿里云 `ListCdtInternetTraffic` 接口实测存在 **5–6 小时出账滞后**；接入上游 [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor)（MIT）后，CDT Guard 会将实时网卡出向增量与官方账单融合，既可解锁**「极限榨干模式（96%）」**，又可在面板同屏查看秒级网速与 `1h / 6h / 24h / 7天` 三网延迟/丢包曲线。

### 5.1 部署 Monitor Hub（控制端 VPS）

在**控制端 VPS**（可与 CDT Guard 同机部署）运行 Monitor Hub：

```bash
mkdir -p /opt/docker/monitor
cd /opt/docker/monitor

cat <<'EOF' > docker-compose.yml
services:
  monitor:
    image: ghcr.io/monitor-probe/monitor:latest
    container_name: monitor
    restart: unless-stopped
    ports:
      # 如前置 HTTPS 反代，建议改为 "127.0.0.1:28080:28080"
      - "28080:28080"
    environment:
      TZ: Asia/Shanghai
    volumes:
      - monitor-data:/data

volumes:
  monitor-data:
EOF

docker compose up -d
```

启动后访问 `http://<控制端IP>:28080`（或你的反代域名 `https://monitor.example.com`），按 Monitor Hub 首次引导设置后台访问凭据。

### 5.2 在被控阿里云 ECS 安装 Monitor Agent

Monitor Agent 直接运行在 Linux 宿主机（支持 `systemd` 与 Alpine `OpenRC`，无需 Docker）：

1. 登录 Monitor Hub 后台 → 进入「**节点**」→ 点击「**添加节点**」，为该 ECS 命名（建议与 CDT Guard 实例别名保持一致或可辨识）。
2. 复制 Monitor Hub 生成的专属安装命令，SSH 登录对应的**被控阿里云 ECS**，以 `root` 执行安装。
3. （可选）如需查看三网延迟与丢包色块，在 Monitor Hub 后台添加电信 / 联通 / 移动 ICMP/TCP Ping 探测任务。
4. 确认 Monitor Hub 节点列表已显示该 ECS「在线」且有实时网速上报。

### 5.3 在 CDT Guard 中连接 Monitor Hub

1. 进入 CDT Guard「**系统设置 → 外部接入 → Monitor 探针遥测**」，开启「**启用 Monitor 探针遥测**」。
2. 填入 **Hub 地址** 与 **认证方式**（公开免密 / 应急密码 / `monitor_session` Cookie；若前置了 Cloudflare Access 等零信任认证，可在高级项填入自定义请求头 JSON）。
3. 点击「**测试连接并预览匹配**」——系统默认按公网 IP / 节点名自动匹配实例；若有节点未自动匹配，可在「**实例管理 → 编辑实例 → 高级选项 → 绑定探针节点**」中手动指定。
4. 点击保存。

> [!WARNING]
> **同机 Docker 网络避坑**：当 `CDT Guard` 与 `Monitor Hub` 运行在同一台宿主机但各自使用独立容器网络时，**绝对不要**在 Hub 地址里填 `http://127.0.0.1:28080`（容器内的 `127.0.0.1` 指向 CDT Guard 自己）。请改为以下三选一：
> 1. Monitor Hub 的 **HTTPS 反代域名**（如 `https://monitor.example.com`，最推荐）；
> 2. 宿主机的**局域网 / 内网 IP**（如 `http://192.168.1.10:28080`）；
> 3. 在 CDT Guard 的 `docker-compose.yml` 添加 `extra_hosts: ["host.docker.internal:host-gateway"]` 后填 `http://host.docker.internal:28080`（同时确保 Monitor 宿主机端口未仅绑定在 `127.0.0.1` 且防火墙放行 `docker0` 网段）。

### 5.4 开启极限榨干与 24h 长滞后自动校准

完成 5.3 后，前往「**系统设置 → 护盾策略**」切换为「**极限榨干模式**」并保存：

- **24 小时持久化长滞后窗**：每台实例的在途未入账增量实时持久化至 SQLite `probe_calibrations` 表（CDT Guard 重启不丢水位），完美覆盖阿里云 5–6h 延迟出账，同时 24h 窗口上限天然防止月度长期误差无限放大。
- **三层自动漂移校准**：
  1. **官方追平校准**：当阿里云官方 CDT 读数追平或反超估算水位时自动归零滞后差值；
  2. **8h 停机静默自动归零**：实例停机或低速静默满 8 小时且官方读数连续 2 小时不再上涨，判定延迟账单已完全落定，自动校准偏置消除内网/重传虚高；
  3. **24h 窗口上限约束** + **手动一键对齐**：任意时刻可在实例流量分析抽屉点击「**按官方对齐**」（`POST /api/v1/servers/{id}/probe-calibrate`）立刻将偏置归零。
- **24h 持久化临时锁**：探针预停机后自动写入最长 24h 临时锁，防止保活误拉起；一旦官方 CDT 追平、跨月清零或你手动点击「开机」，临时锁立刻自动解除。

---

## 第六步：部署 ECS 失联自保保险丝

> **核心价值**：解决「独立控制端 VPS 突然宕机、断网或被删机」这一单点风险。
> **安全设计**：纯 POSIX `sh` 脚本（零第三方依赖、零 Python/Go 运行时、**零阿里云 AK/SK 落盘**），仅使用 CDT Guard 自动生成的唯一**只读保险丝 Token**，每 1 分钟向控制端拉取权威水位；控制端在线时完全静默，失联后自主接管止损。

### 6.1 检查被控 ECS 前置依赖

SSH 登录需要安装保险丝的**被控阿里云 ECS**，确认具备 `curl` 与防火墙工具之一（`iptables` 或 `nft`）：

```bash
# Debian / Ubuntu（默认通常已有 iptables，若缺少则安装）
apt update && apt install -y curl iptables

# Alpine Linux（极简镜像常缺 iptables，务必先装）
apk add --no-cache curl iptables ip6tables
```

> 若计划使用「`tc` 出向限速」动作而非默认的「阻断非 SSH 出向」，需额外确保已安装 `tc`（Debian/Ubuntu：`apt install -y iproute2`；Alpine：`apk add --no-cache iproute2-tc`）。

### 6.2 在面板一键生成专属安装命令

1. 进入 CDT Guard「**系统设置 → 失联自保**」。
2. 选择要保护的**目标 ECS 实例**。
3. 核对 **CDT Guard 地址**：必须填写**被控 ECS 能够直接连通的地址**（如 `https://guard.example.com` 或 `http://<控制端公网或Tailscale IP>:8282`），切勿填内网回环地址。
4. 选择触发策略与保护动作：

| 选项 | 可选值 | 说明与推荐 |
| :--- | :--- | :--- |
| **触发策略** | **`达线熔断`（默认推荐）**<br>`超时即熔断` | **达线熔断**：控制端失联期间在本地累加网卡 TX；一旦「官方锚定水位 + 失联增量 ≥ 停机阈值」且连续失联满 **3 分钟**立即熔断（未达线不干扰正常业务）。<br>**超时即熔断**：连续失联满设定的宽限分钟数（`3–1440` 分钟，默认 `15`）即强制触发保护。 |
| **保护动作** | **`阻断非 SSH 出向`（默认推荐）**<br>`出向限速`<br>`软停机 poweroff` | **阻断非 SSH 出向**：自动在 `iptables / ip6tables / nftables` 放行 SSH、DNS、私网/Tailscale 及控制端全部解析 IP，阻断其余一切公网出向——流量瞬间归零、不断 SSH、控制端恢复后可**自动解封自愈**。 |
| **SSH 端口** | 默认 `22` | **若你修改过 ECS 的 SSH 端口，务必在此填写真实端口！** 避免熔断后无法 SSH 登录。 |

5. 点击「**生成一键安装命令**」（面板已自动内嵌加密生成的只读保险丝 Token，无需手动拼装）。

### 6.3 在被控 ECS 安装并验收

以 `root` 身份在目标 ECS 粘贴执行面板生成的安装命令。该命令会自动完成：
1. 写入 `/usr/local/bin/cdt-guard-fuse.sh`（权限 `700`）；
2. 注册每分钟执行一次的 `crontab` 任务（`* * * * * /usr/local/bin/cdt-guard-fuse.sh >/dev/null 2>&1`）；
3. 立即执行一次 `/usr/local/bin/cdt-guard-fuse.sh --test` 验证握手与初始锚点。

**预期验收输出**（必须看到握手成功并建立锚点；首次握手未成功前脚本绝不会布防，防止手滑填错地址或端口误锁机）：

```text
✓ 心跳成功并已锚定：网卡=eth0 · 引擎=iptables · 当前=xx.xxx GB / 阈值=192 GB
```

### 6.4 保险丝核心护栏与运维命令

- **防管理端恢复误解封**：本地持久化 `PEAK_EST_GB` 峰值；因撞线触发熔断后，即便控制端重启恢复而阿里云官方账单仍滞后，脚本也会保持拦截（`HOLD_FUSE`），直到跨月清零、云端执行停机、你调高阈值或手动 `--reset`。
- **防火墙重启自愈**：若 ECS 重启或 Docker / UFW 重载冲掉了链规则，1 分钟内 `cron` 巡检会自动补回熔断规则。
- **常用运维命令（在被控 ECS 执行）**：

```bash
# 查看当前锚点、失联累计分钟、估算水位与熔断状态
/usr/local/bin/cdt-guard-fuse.sh --status

# 立即主动测试一次与 CDT Guard 的心跳握手
/usr/local/bin/cdt-guard-fuse.sh --test

# 手动解除防火墙阻断 / tc 限速（应急解封）
/usr/local/bin/cdt-guard-fuse.sh --reset

# 查看保险丝运行日志
tail -n 30 /var/log/cdt-guard-fuse.log
```

- **彻底卸载保险丝**（或直接复制面板生成的卸载命令）：

```bash
([ -x /usr/local/bin/cdt-guard-fuse.sh ] && /usr/local/bin/cdt-guard-fuse.sh --reset || true) && \
((crontab -l 2>/dev/null | grep -v 'cdt-guard-fuse.sh' || true) | crontab - 2>/dev/null || true) && \
rm -rf /usr/local/bin/cdt-guard-fuse.sh /var/lib/cdt-guard-fuse /var/log/cdt-guard-fuse.log
```

> [!TIP]
> **轮换只读 Token**：可在「**系统设置 → 失联自保**」一键轮换保险丝 Token；轮换后需在已安装的 ECS 上重新粘贴执行一次安装命令更新脚本。
> **双重兜底**：可额外将 `https://guard.example.com/api/health` 接入 Uptime Kuma / UptimeRobot，这样控制端宕机时你既能收到停机告警，被控 ECS 又能本地自保止损。

---

## 第七步：升级、备份、迁移与参考手册

### 升级与卸载

```bash
# 方式 A：Docker Compose 标准升级（数据目录无损保留）
cd /opt/docker/cdt-guard
docker compose pull && docker compose up -d

# 方式 B：一键脚本重跑升级（交互终端会弹出更新/卸载菜单，非交互环境直接比对升级）
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | sudo bash

# 一键脚本彻底卸载（需输入 yes 二次确认；非交互环境加 CONFIRM=yes）
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | UNINSTALL=1 sudo -E bash
```

### 备份、恢复与旧版迁移

- **完整备份**：所有配置、实例 AK/SK、排班、90 天采样与校准水位均存于挂载目录 `/data`。备份时**必须同时打包 `cdt-guard.db` 与 `master.key`**（丢失 `master.key` 将无法解密已存凭据）：

```bash
tar -czf cdt-guard-backup-$(date +%F).tar.gz -C /opt/docker/cdt-guard/data cdt-guard.db master.key
```

- **迁移到新机器**：在新宿主机解压上述归档到数据目录并执行 `docker compose up -d` 即可 100% 还原。
- **从旧版 `cdt-management` 迁移**：直接将镜像替换为 `ghcr.io/tumara411/cdt-guard:latest` 并挂载原数据目录。容器检测到 `cdt-management.db`（且 `cdt-guard.db` 不存在）时会自动无缝沿用，无需手动改名。

### 完整环境变量参考

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TZ` | `Asia/Shanghai` | 容器时区（影响日志时间与自然月对齐显示） |
| `CDT_DATA_DIR` | `/data` | SQLite 数据库、`master.key` 与日志持久化目录 |
| `CDT_LISTEN_HOST` | `0.0.0.0` | 容器内监听地址 |
| `CDT_LISTEN_PORT` | `8080` | 容器内监听端口 |
| `CDT_ADMIN_USERNAME` | — | 无人值守模式：首次启动跳过向导直接创建该管理员 |
| `CDT_ADMIN_PASSWORD` | — | 无人值守模式：管理员密码（不少于 10 位） |
| `CDT_RECONCILE_INTERVAL` | `60` | 基础巡检对账周期（秒，下限 `30`） |
| `CDT_REFRESH_WORKERS` | `6` | 并发巡检最大工作线程数（`1–16`） |
| `CDT_HTTP_TIMEOUT` | `12` | 单次阿里云 / 外部 HTTP 调用超时（秒） |
| `CDT_SECURE_COOKIE` | `auto` | 会话 Cookie `Secure` 标志：`auto`（识别 HTTPS 反代）/ `1` / `0` |
| `CDT_SAMPLE_RETAIN_DAYS` | `90` | 流量采样保留天数（`7–365`，默认近 3 个完整账期） |
| `CDT_EVENT_RETAIN_DAYS` | `14` | 系统事件日志保留天数（下限 `1`） |
| `CDT_SHIFT_TIMEOUT_MINUTES` | `10` | 联合换班切换超时判定（分钟，下限 `2`） |
| `PUID` / `PGID` | `10001` | 指定容器运行 UID/GID（NAS / 家目录部署免手动 `chown`） |
| `CDT_DRY_RUN` | `0` | 设为 `1` 时不调用真实阿里云接口，用于本地模拟调试 |

### 关键 HTTP 接口速查（供探活与自动化集成）

| 方法与路径 | 鉴权 | 用途 |
| :--- | :---: | :--- |
| `GET /api/health` | 免鉴权 | 容器健康检查、Uptime Kuma / 外部监控探活 |
| `GET /api/v1/system/init-status` | 免鉴权 | 查询面板是否已完成首次管理员初始化 |
| `GET /api/v1/fuse/heartbeat/{server_id}` | `Bearer <fuse_token>` | ECS 失联自保保险丝心跳（返回官方 CDT、持久化探针水位、阈值与当前账期月） |
| `POST /api/v1/servers/{server_id}/probe-calibrate` | 管理员会话 + CSRF | 手动将指定实例的 24h 探针校准偏置一键对齐至当前官方 CDT 读数 |

---

## 常见问题与排障

| 现象 / 问题 | 排查与解决 |
| :--- | :--- |
| **容器启动报错 `/data` 不可写（PermissionError）** | 容器默认以非 root UID `10001` 运行。三选一解决：① `sudo chown -R 10001:10001 <宿主机数据目录>`；② 在 Compose 中设置 `PUID` / `PGID` 为宿主机目录属主；③ 改用 Docker 具名卷。 |
| **为何面板已用流量比网卡实测慢几个小时？** | 阿里云 CDT 官方 `ListCdtInternetTraffic` 接口按小时批量入账，高峰期延迟可达 **5–6 小时**。请按**第五步**接入 Monitor 探针并启用「**极限榨干模式**」，面板会自动以 24h 持久化滞后窗补足未入账增量。 |
| **探针估算值比阿里云账单偏高怎么办？** | 网卡口径包含少量内网与重传流量。① 多机轮班停机静默满 **8 小时**后系统会自动归零校准；② 也可随时打开该实例「流量分析」抽屉点击「**按官方对齐**」立刻清零偏置。 |
| **同机 Docker 部署 Monitor 探针测试连接超时？** | 切勿填 `127.0.0.1:28080`。请改填 Monitor 的 HTTPS 反代域名、宿主机局域网 IP，或在 CDT Guard Compose 配置 `extra_hosts: ["host.docker.internal:host-gateway"]` 后填 `http://host.docker.internal:28080`。 |
| **保险丝安装后提示缺少 `iptables` 或无法连接控制端？** | Alpine 需先装 `apk add --no-cache curl iptables ip6tables`；确认在「失联自保」填写的 `CDT Guard 地址` 从被控 ECS 执行 `curl -fsS <地址>/api/health` 可直达；随时运行 `/usr/local/bin/cdt-guard-fuse.sh --test` 查看明确报错。 |
| **超限停机后还会扣费吗？** | 默认执行 `StopCharging`（节省停机），按量 ECS 的 CPU、内存与自带按量公网 IP 停止计费，CDT 流量冻结；仅云盘存储费与独立 EIP 保有费继续产生。 |
| **为何换班到点没有瞬间切换？** | 为避免断流，系统严格按「启新机并确认 `Running` → 同步 DDNS → 停旧机」顺序推进，通常有 1–2 分钟平滑交接期。 |
| **一台实例能同时配置单机保活和联合换班吗？** | 不能。单机保活、联合换班、流量均衡三选一互斥，防止多策略争抢控制权。 |
| **国内服务器连不上 Telegram 推送？** | 在「**系统设置 → 外部接入 → 通知渠道 → Telegram**」填入自定义反代 `API Base` 或 HTTP/SOCKS5 代理地址。 |

---

## 致谢与许可

完整版权声明与第三方依赖许可见 [NOTICE.md](NOTICE.md)：

- **核心底座**：[**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT，Copyright © 2026 BeacherZ）
- **安装脚本架构**：[**BeacherZ/dailycheckin-plus**](https://github.com/BeacherZ/dailycheckin-plus)（MIT）
- **探针协议与开源组件**：
  - [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor)（MIT）与 [**monitor-theme-default**](https://github.com/monitor-probe/monitor-theme-default)（MIT）
  - [**Ethan2258/monitor-theme-Glyphscape**](https://github.com/Ethan2258/monitor-theme-Glyphscape)（MIT）
  - [**stqfdyr/ascii-pond**](https://github.com/stqfdyr/ascii-pond)（MIT，原样内置于 `web/src/vendor/ascii-pond/`）
  - [**ayingQAQ/monitor-ascii-pond**](https://github.com/ayingQAQ/monitor-ascii-pond)（MIT）
  - **Natural Earth 1:110m**（Public Domain，经 `world-atlas` ISC）
- **iOS 推送协议**：[**Finb/Bark**](https://github.com/Finb/Bark)（MIT）

以 [MIT License](LICENSE) 开源。
