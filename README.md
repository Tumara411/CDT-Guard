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
  <a href="#部署指南">部署指南</a> &nbsp;·&nbsp;
  <a href="#常见问题">常见问题</a> &nbsp;·&nbsp;
  <a href="CHANGELOG.md">更新日志</a>
</p>

---

**给深度用阿里云 CDT 的人做的流量看护与多机调度面板。**

阿里云 CDT 每月送 200 GB 非内地公网流量（内地 20 GB），超了就开始按量扣钱（约 ¥0.8 / GB）。单靠写个定时关机脚本其实很容易翻车，这个项目就是为了把多账号、多台抢占式 / 按量 ECS 的免费额度尽量用足，同时防住几个最容易踩坑的地方。

> [!NOTE]
> 本项目基于 [**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT）演进而来，现作为 **CDT Guard** 独立维护，直接兼容旧版 `cdt-management.db`。完整的上游来源与第三方许可见 [NOTICE.md](NOTICE.md)。

---

## 能解决什么问题

相比只查官方接口的简单停机脚本，CDT Guard 重点补齐了下面几块：

- **扛住阿里云 5–6 小时的出账延迟**：阿里云 CDT 官方接口高峰期经常几小时不动，大带宽跑一会儿就超了。平时默认以官方接口为准；接上自建的 [`monitor-probe/monitor`](https://github.com/monitor-probe/monitor) 探针后，会把近 24 小时内还没入账的实时出向流量补算进来（重启容器也不丢）。网卡口径和账单有误差时，停机满 8 小时或官方追上来会自动校准，逼近停机线时自动加快到 30 秒查一次，撞线立刻强制节省停机（`StopCharging` + `ForceStop`）。
- **跑面板的机子挂了也能自己止损**：监控面板装在外部小鸡上，最怕这台小鸡半夜断网或关机。被控 ECS 上可以装一个几十行 Shell 的**失联自保脚本**（不放阿里云 AK/SK，只拿一个只读 Token 每分钟报一次平安）。真和面板失联后，本机算到快超线会在 3 分钟内自动切掉非 SSH 出网流量，SSH 照常能连；面板恢复上线且账单安全后自动解封。
- **多账号多机轮着用不断线**：内置**单机保活**（抢占式被回收自动拉起，可设每天/每月开关时段）、**联合换班**（按小时 / 每天定时 / 按月轮换）和**流量均衡**（谁用得少切谁）三种方式，一台机子只走一套规则不打架。切机严格按「先开新机 → 等就绪 → 更新域名解析 → 关旧机」执行，原生支持 Cloudflare 和阿里云 DNS（IPv4 / IPv6）。
- **看得清月底够不够用，顺手查线路**：保留 90 天历史采样，自动按自然月 1 号清零，把「包含停机的日均」和「实际开机时的消耗速度」分开算，轮班机不会把预测拉偏；走势图里能直接看到官方账单和探针估算的差值带，接了探针也能同屏看 1 小时到 7 天的三网延迟和丢包。
- **多账号不易限流，日常省心**：同一个阿里云账号自动合并查 CDT，按地域分批拉 ECS 状态；日常只需在「省心防超限（90%）」和「极限榨干模式（96%）」之间切一下，告警支持 **Bark（iOS 紧急消息穿透专注模式）/ Telegram / Webhook**。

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

完整状态机、加速换班刹车机制和模块分层见 [docs/architecture.md](docs/architecture.md)。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/arch-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/arch-light.svg">
    <img alt="CDT Guard 工作流程图" src="docs/arch-light.svg" width="100%">
  </picture>
</p>

---

## 部署指南

### 开始前先搞清机子怎么分

> [!IMPORTANT]
> **不要把 CDT Guard 装在会被它自己关机的那台阿里云 ECS 上。** 找一台一直开着的闲置 VPS、NAS 或软路由装控制端，远程管你的阿里云 ECS。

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

按下面顺序一步步装，不用的可选模块直接跳过即可：

| 步骤 | 做什么 | 装在哪 | 要不要装 |
| :---: | :--- | :--- | :---: |
| **一** | 安装 CDT Guard 面板 | 常驻控制机 | 必需 |
| **二** | 配阿里云 RAM 子账号，把 ECS 加进面板 | 阿里云后台 + 面板 | 必需 |
| **三** | 选保护模式，配保活 / 换班 / 均衡 | 面板 | 必需 |
| **四** | 配 DDNS 和消息推送 | 面板 | 按需 |
| **五** | 装 Monitor 探针（解决 5–6 小时出账延迟） | 控制机 + 被控 ECS | 推荐 |
| **六** | 装失联自保脚本（防控制机突然挂了） | 每台被控 ECS | 推荐 |

---

### 一、安装 CDT Guard（常驻控制机）

支持 `amd64` 和 `arm64`，容器内监听 `8080`，默认映射到宿主机 `8282`，数据存在 `/data`（包含 `cdt-guard.db`、`master.key` 和日志）。下面三种装法任选一种，日常维护最推荐 **Docker Compose**。

#### 方式 1：Docker Compose（推荐）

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
      # 如果前面挂了 Nginx / Caddy 反代，建议改成 "127.0.0.1:8282:8080"
      - "8282:8080"
    environment:
      TZ: Asia/Shanghai
      CDT_DATA_DIR: /data
      CDT_REFRESH_WORKERS: "6"
      CDT_SECURE_COOKIE: auto
      # 想跳过网页初始化向导、直接建管理员，放开下面两行（密码至少 10 位）：
      # CDT_ADMIN_USERNAME: admin
      # CDT_ADMIN_PASSWORD: ReplaceWithAStrongPassword123
      # NAS 或普通用户目录部署不想 chown 10001:10001 时，填宿主机 UID/GID：
      # PUID: "1000"
      # PGID: "1000"
    volumes:
      - ./data:/data
    # 如果后面把 Monitor 服务端装在同一台机器上，放开下面两行让容器能连宿主机端口：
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

#### 方式 2：一键脚本

没装 Docker 会自动装，默认用 `8282` 端口、`/opt/docker/cdt-guard` 目录：

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | sudo bash
```

想改端口或目录：

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | \
  PORT=18282 DIR=/srv/cdt-guard sudo -E bash
```

脚本支持传入的变量：`PORT`（宿主机端口）、`DIR`（数据目录）、`IMAGE`（镜像地址或加速前缀）、`NO_DOCKER_INSTALL=1`（不自动装 Docker）、`FORCE=1`（强制重建）、`UNINSTALL=1`（卸载本项目）、`UNINSTALL=docker`（连 Docker 一起卸）。

#### 方式 3：Docker Run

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

#### 挂 HTTPS 反向代理（对外开放建议配）

面板自带 `CDT_SECURE_COOKIE=auto`，检测到反代传来的 `X-Forwarded-Proto: https` 会自动启用安全 Cookie。

<details>
<summary>Caddy 和 Nginx 反代示例</summary>

**Caddy（`/etc/caddy/Caddyfile`）：**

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

#### 确认跑起来了

```bash
curl -fsS http://127.0.0.1:8282/api/health
```

返回 `200` 且内容带 `"ok":true` 就成了。浏览器打开 `http://<控制机IP>:8282`（或你的反代域名），按引导建好管理员账号登录。

---

### 二、配阿里云 RAM 子账号并添加 ECS

#### 1. 建一个最小权限的子账号

不要直接拿主账号密钥填进面板。登录阿里云 RAM 控制台（[中国站](https://ram.console.aliyun.com/users) · [国际站](https://ram.console.alibabacloud.com/users)）：

1. 点「**身份管理 → 用户 → 创建用户**」，勾选「**使用永久 AccessKey 访问**」，记下生成的 `AccessKey ID` 和 `AccessKey Secret`。
2. 给这个子账号挂上下面的权限策略：

| 权限策略 | 要不要给 | 用来干嘛 |
| :--- | :---: | :--- |
| `AliyunECSFullAccess` | 必需 | 查 ECS 状态、开机、节省停机、超限强停 |
| `AliyunCDTReadOnlyAccess` | 必需 | 查当月 CDT 流量用量 |
| `AliyunBSSReadOnlyAccess` | 推荐 | 查余额和本月消费（不给也不影响停机保护） |
| `AliyunDNSFullAccess` | 按需 | 用阿里云 DNS 做 DDNS 时再给 |

> 多个阿里云账号就分别建子账号；同一个账号下的多台 ECS 填同一对密钥即可，面板会自动合并它们的流量查询。

#### 2. 把 ECS 加进面板

进左侧「**实例管理**」→「**添加实例**」：

- **实例别名**：随便起个好认的名字，比如 `HK-CDT-1`。
- **账号站点**：按账号归属选 `中国站` 或 `国际站`。
- **地域**：选机子所在的 Region（如中国香港 `cn-hongkong`）。选完后配额会自动带出来（非中国内地 200 GB、中国内地 20 GB，如有差异可手改）。
- **实例 ID**：阿里云 ECS 控制台里复制，形如 `i-j6cxxxxxxxxxxxxxxx`。
- **AccessKey ID / Secret**：填刚建的子账号密钥（入库时会用 `AES-256-GCM` 加密）。
- **停机模式**：选 **`节省停机（StopCharging）`**——停机后按量 ECS 的 CPU、内存和自带按量公网 IP 都停计费，只剩云盘和独立 EIP 保有费。
- **停机阈值**：参考下表留出安全余量。

| 你的用法 | 200 GB 池建议停机线 | 20 GB 池建议停机线 | 原因 |
| :--- | :---: | :---: | :--- |
| **只用官方接口（没装探针）** | `180 – 188 GB` | `17 – 18 GB` | 给阿里云 5–6 小时出账延迟留够缓冲 |
| **接了 Monitor 探针** | `192 – 196 GB` | `18.5 – 19 GB` | 探针实时补算未入账流量，能多用出约 10 GB |

> 建议同时在阿里云 ECS 控制台把出网带宽峰值限到一个合适的值（比如 50–200 Mbps），避免异常刷流瞬间打穿额度。

保存后回到「**运行概览**」，点底部「**立即同步**」，看到机子状态、IP 和当月 CDT 流量都刷出来就接入完成了。

---

### 三、选护盾模式，配多机调度

#### 1. 选护盾模式

进「**系统设置 → 护盾策略**」，二选一保存：

- **省心防超限（默认，90%）**：纯走阿里云官方接口，每 60 秒查一次，不装探针就用这个。
- **极限榨干模式（96%）**：配合 Monitor 探针，把未入账的实时流量算进停机判断，并按剩余额度自动调整检查频率（余量多 5 分钟查一次，快满或跑得猛缩到 30 秒）。等第五步探针接通后再切到这个模式。

同一页里还能选通知范围（只报紧急止损 / 加上换班恢复 / 再加每日汇总）和提前预警比例（默认 85%）。

#### 2. 配调度方式（三选一，一台机子只走一种）

不管选哪一种，超限强制停机始终排在最前面：

- **单机保活**（左侧「单机保活」）：适合单台抢占式 ECS 防被回收，或者只想在固定时段开机（可设每天几点到几点、每月几号到几号开，窗口外自动节省停机）。
- **联合换班**（左侧「联合换班」）：适合多个账号的 ECS 轮流开机，把各自的 200 GB 叠起来用。支持按时长轮换、每天固定时刻表和按月排班。
  - **实用经验**：2 台及以上不同账号轮班，最推荐**每天凌晨固定时间（如 04:00）按 24 小时轮换**。既不容易影响白天使用，也能让换下来的机子安安静静停满 8 小时以上，等阿里云把延迟账单全部结清并顺手触发探针自动归零，跑一整月误差也很小。
- **流量均衡**（左侧「流量均衡」）：不按时间轮，谁用得少就自动切谁开机。推荐**主备单机运行**（省开两台的小时费），评估周期选 **`12 小时`**、差值选 **`20 GB`**。

---

### 四、按需配置 DDNS 和消息通知

#### 1. 自动改域名解析（DDNS）

切机或抢占式重开换 IP 时，自动把域名指向当前当班机子，支持 `A`（IPv4）和 `AAAA`（IPv6），云端没有的记录会自动补建。

1. **拿密钥**：
   - **Cloudflare**：去 [API Tokens 页面](https://dash.cloudflare.com/profile/api-tokens)建一个自定义 Token，只勾 `Zone → Zone → Read` 和 `Zone → DNS → Edit`，范围限定到你的域名。
   - **阿里云 DNS**：用上面带 `AliyunDNSFullAccess` 的子账号 AK/SK。
2. **填密钥**：进「**系统设置 → 外部接入 → DDNS 动态解析凭据**」打开开关、填完密钥点「**测试凭据**」通过后保存。
3. **绑域名**：进左侧「**DNS 解析**」点「**添加记录**」，填完整域名（如 `hk.example.com`）、选 `A` 或 `AAAA`、绑到某台机子或换班/均衡组，点「立即同步」确认解析生效。

#### 2. 消息通知

进「**系统设置 → 外部接入 → 通知渠道**」，按需开一个或多个，配完务必点「**发送测试**」确认能收到：

- **Bark（iOS 推荐）**：直接粘贴 Bark App 里复制的推送地址或 Device Key（默认服务端 `https://api.day.app`，也支持自建）。分级选「智能分级」，超限停机、熔断和故障转移会自动穿透专注模式。
- **Telegram**：填 Bot Token（找 `@BotFather` 建）和 Chat ID（找 `@userinfobot` 查）。国内控制机直连不上的话，填自定义反代 `API Base` 或 HTTP/SOCKS5 代理。
- **Webhook**：填目标地址即可，支持自定义请求头和模板，用来接飞书、企微、钉钉、Discord 等。

---

### 五、接入 Monitor 探针（可选 · 解决 5–6 小时账单延迟）

> 不装探针也不影响面板基础功能。但如果你想解决阿里云接口慢好几个小时的问题、用上「极限榨干模式（96%）」，或者想在同一个面板看实时网速和三网延迟丢包，按下面 4 步装好上游的 [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor) 即可。

#### 1. 在控制机部署 Monitor 服务端

可以和 CDT Guard 装在同一台控制机上：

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
      # 挂了反代建议改成 "127.0.0.1:28080:28080"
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

打开 `http://<控制机IP>:28080`（或你的反代域名）按提示初始化后台。

#### 2. 在被控阿里云 ECS 上装 Monitor Agent

Agent 是直接跑在宿主机上的（支持 `systemd` 和 Alpine 的 `OpenRC`，不用 Docker）：

1. 登录 Monitor 后台 →「**节点**」→「**添加节点**」，起个名字。
2. 复制生成的安装命令，SSH 连到对应的被控阿里云 ECS，用 `root` 跑完。
3. 想看三网延迟和丢包的话，在 Monitor 后台加几条电信 / 联通 / 移动的 Ping 任务。
4. 回到 Monitor 节点页，看到这台 ECS 显示在线、有网速数据就行。

#### 3. 在 CDT Guard 里连上 Monitor

1. 进 CDT Guard「**系统设置 → 外部接入 → Monitor 探针遥测**」，打开开关。
2. 填好 Monitor 地址和认证方式（公开免密 / 应急密码 / Cookie；套了 Cloudflare Access 可以在高级项填请求头 JSON）。
3. 点「**测试连接并预览匹配**」——默认按公网 IP 和别名自动配对；没自动对上的可以在「实例管理 → 编辑 → 高级选项」里手动选对应节点。
4. 点保存。

> [!WARNING]
> **同机部署注意**：如果 CDT Guard 和 Monitor 都在同一台机器的 Docker 里，**千万别填 `http://127.0.0.1:28080`**（容器里 `127.0.0.1` 是 CDT Guard 自己）。改成下面三种之一：
> 1. Monitor 的 **HTTPS 反代域名**（如 `https://monitor.example.com`，最省心）；
> 2. 宿主机的**局域网 IP**（如 `http://192.168.1.10:28080`）；
> 3. 给 CDT Guard 的 `docker-compose.yml` 加上 `extra_hosts: ["host.docker.internal:host-gateway"]` 后填 `http://host.docker.internal:28080`（确认宿主机防火墙放行了 Docker 网段）。

#### 4. 切到「极限榨干模式」

探针连上后，回「**系统设置 → 护盾策略**」切成「**极限榨干模式**」并保存即可。

关于网卡流量和阿里云账单的误差：探针统计网卡出向会带一点内网和重传，CDT Guard 会在三种情况下自动对齐——官方账单追上来时、机子停机满 8 小时且账单不再涨时、以及超过 24 小时还没入账时。平时如果你刚在机器里做完内网大文件拷贝觉得探针偏高，也可以随时点开实例的「流量分析」，点一下「**按官方对齐**」。

---

### 六、在被控 ECS 上装失联自保脚本（推荐 · 防控制机宕机）

如果跑 CDT Guard 的那台控制机半夜挂了或断网，被控 ECS 靠这个本地脚本自己止损。脚本是纯 POSIX `sh`，不装 Python/Go，**不在被控机上存任何阿里云密钥**，只用面板自动生成的只读 Token 每分钟报一次平安。

#### 1. 先检查被控 ECS 有没有装 `curl` 和防火墙工具

SSH 连到要保护的**被控阿里云 ECS**：

```bash
# Debian / Ubuntu
apt update && apt install -y curl iptables

# Alpine Linux（精简系统通常默认没装 iptables，务必先装）
apk add --no-cache curl iptables ip6tables
```

> 如果下面打算选「出向限速」而不是默认的「阻断非 SSH 出向」，顺手把 `tc` 装上（Debian/Ubuntu：`apt install -y iproute2`；Alpine：`apk add --no-cache iproute2-tc`）。

#### 2. 在面板里生成安装命令

1. 进 CDT Guard「**系统设置 → 失联自保**」。
2. 选要保护的**目标 ECS**。
3. 核对 **CDT Guard 地址**：必须是**这台 ECS 能直接连上的地址**（如 `https://guard.example.com` 或控制机公网/内网 IP）。
4. 选触发策略和保护动作：
   - **触发策略**：推荐默认 **`达线熔断`**——和面板失联后，脚本在本地继续累加网卡出向流量，只有算到「超过停机阈值」且连续失联满 **3 分钟**才动手，没超线不干扰业务。如果希望失联够一定分钟数（如 15 分钟）不管跑没跑满都直接停网，改选 `超时即熔断`。
   - **保护动作**：推荐默认 **`阻断非 SSH 出向`**——用 `iptables / ip6tables / nftables` 放行 SSH、DNS、私网/Tailscale 和面板 IP，拦掉其余公网出向。流量瞬间归零、SSH 不会断；如果机器重启冲掉规则，1 分钟内会自动补回；等面板恢复上线且账单确认安全（跨月、调高阈值或已停机）后自动解封，不用担心面板刚重启而账单还没刷新时误放行。也可选 `出向限速` 或 `软停机 poweroff`。
   - **SSH 端口**：**改过 SSH 端口的一定在这里填写真实端口**，免得触发后把自己锁在外面。
5. 点「**生成一键安装命令**」。

#### 3. 到被控 ECS 上粘贴运行

用 `root` 粘贴执行刚才生成的命令。它会自动写入 `/usr/local/bin/cdt-guard-fuse.sh`、加一条每分钟执行的 `cron`，并立刻测一次心跳。看到下面这行就算布防成功（第一次握手没通前脚本不会生效，防止填错地址误锁机）：

```text
✓ 心跳成功并已锚定：网卡=eth0 · 引擎=iptables · 当前=23.10 GB / 阈值=190 GB
```

#### 4. 平时排查、应急解封和卸载

在被控 ECS 上随时可以用这几个命令：

```bash
# 看当前状态、失联计数和本地估算用量
/usr/local/bin/cdt-guard-fuse.sh --status

# 手动测一次心跳
/usr/local/bin/cdt-guard-fuse.sh --test

# 手动解封 / 取消限速
/usr/local/bin/cdt-guard-fuse.sh --reset

# 看日志
tail -n 30 /var/log/cdt-guard-fuse.log
```

彻底卸载（面板里也能直接复制卸载命令）：

```bash
([ -x /usr/local/bin/cdt-guard-fuse.sh ] && /usr/local/bin/cdt-guard-fuse.sh --reset || true) && \
((crontab -l 2>/dev/null | grep -v 'cdt-guard-fuse.sh' || true) | crontab - 2>/dev/null || true) && \
rm -rf /usr/local/bin/cdt-guard-fuse.sh /var/lib/cdt-guard-fuse /var/log/cdt-guard-fuse.log
```

> 面板「失联自保」里可以随时一键轮换只读 Token；轮换后记得把新命令重新贴到被控 ECS 上覆盖一下。另外建议把 `https://guard.example.com/api/health` 挂到 Uptime Kuma 或 UptimeRobot，控制机真掉线时手机能第一时间收到提醒。

---

### 七、升级、备份、迁移与参考

#### 升级与卸载

```bash
# Docker Compose 升级（数据无损保留）
cd /opt/docker/cdt-guard
docker compose pull && docker compose up -d

# 一键脚本升级（重跑即可；非交互终端直接检查更新）
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | sudo bash

# 一键脚本卸载（需要输入 yes 确认；非交互环境加 CONFIRM=yes）
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | UNINSTALL=1 sudo -E bash
```

#### 备份、换机与旧版迁移

- **备份**：所有配置、密钥和 90 天流量历史都在宿主机挂载的 `/data` 目录里。打包时 **`cdt-guard.db` 和 `master.key` 必须一起留着**（丢了 `master.key` 解不开库里存的阿里云和 DDNS 密钥）：

```bash
tar -czf cdt-guard-backup-$(date +%F).tar.gz -C /opt/docker/cdt-guard/data cdt-guard.db master.key
```

- **换新机**：把备份解压到新机器的数据目录，起容器就行。
- **从旧版 `cdt-management` 迁移**：直接把镜像换成 `ghcr.io/tumara411/cdt-guard:latest`、挂载原来的数据目录即可，程序发现旧的 `cdt-management.db` 会自动接着用，不用改文件名。

#### 环境变量一览

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TZ` | `Asia/Shanghai` | 容器时区 |
| `CDT_DATA_DIR` | `/data` | 数据库、`master.key` 与日志目录 |
| `CDT_LISTEN_HOST` | `0.0.0.0` | 容器监听地址 |
| `CDT_LISTEN_PORT` | `8080` | 容器监听端口 |
| `CDT_ADMIN_USERNAME` | — | 首次启动直接创建的管理员用户名（跳过网页向导） |
| `CDT_ADMIN_PASSWORD` | — | 对应的管理员密码（至少 10 位） |
| `CDT_RECONCILE_INTERVAL` | `60` | 默认巡检间隔（秒，最低 30） |
| `CDT_REFRESH_WORKERS` | `6` | 并发拉取线程数（1–16） |
| `CDT_HTTP_TIMEOUT` | `12` | 单次外部接口超时（秒） |
| `CDT_SECURE_COOKIE` | `auto` | 会话 Cookie Secure 标志：`auto` / `1` / `0` |
| `CDT_SAMPLE_RETAIN_DAYS` | `90` | 历史流量采样保留天数（7–365） |
| `CDT_EVENT_RETAIN_DAYS` | `14` | 事件记录保留天数（最低 1） |
| `CDT_SHIFT_TIMEOUT_MINUTES` | `10` | 换班超时判定（分钟，最低 2） |
| `PUID` / `PGID` | `10001` | 指定容器运行 UID/GID（NAS 部署免手动改目录权限） |
| `CDT_DRY_RUN` | `0` | 设为 `1` 时走模拟数据，不调真实阿里云接口 |

#### 常用接口（探活 / 自动化）

| 接口 | 鉴权 | 说明 |
| :--- | :---: | :--- |
| `GET /api/health` | 无 | 健康检查，可接 Uptime Kuma / UptimeRobot |
| `GET /api/v1/system/init-status` | 无 | 查询是否已完成管理员初始化 |
| `GET /api/v1/fuse/heartbeat/{server_id}` | `Bearer <只读 Token>` | 被控 ECS 失联自保心跳，返回官方流量、探针估算水位、阈值与当前账期月 |
| `POST /api/v1/servers/{server_id}/probe-calibrate` | 管理员登录 + CSRF | 手动把某台实例的探针偏置立刻对齐到当前官方读数 |

---

## 常见问题

| 问题 | 怎么处理 |
| :--- | :--- |
| **启动报错 `/data` 没写权限** | 容器默认以非 root 用户 `10001` 运行。三选一：① `sudo chown -R 10001:10001 <数据目录>`；② 在 Compose 里把 `PUID` / `PGID` 设成宿主机目录属主；③ 改用 Docker 具名卷。 |
| **面板里的流量比实际跑的慢好几个小时** | 阿里云 CDT 官方接口按小时批量入账，高峰期经常慢 5–6 小时。按**第五步**接上 Monitor 探针并打开「极限榨干模式」，面板和走势图就会把未入账的这部分实时补显示出来。 |
| **探针算出来的流量比阿里云账单略高** | 网卡计数包含少量内网和重传流量。轮班机停满 8 小时会自动归零校准；也可以随时点开这台机子的「流量分析」，点一下「**按官方对齐**」。 |
| **Monitor 和面板装在同一台机，测试连接超时** | 别填 `127.0.0.1:28080`。改填 Monitor 的反代域名、宿主机局域网 IP，或者配了 `extra_hosts` 后填 `http://host.docker.internal:28080`。 |
| **失联自保脚本提示缺 `iptables` 或连不上** | Alpine 先装 `apk add --no-cache curl iptables ip6tables`；在被控机上先跑 `curl -fsS <面板地址>/api/health` 确认网络是通的，再跑 `/usr/local/bin/cdt-guard-fuse.sh --test` 看具体提示。 |
| **超限停机后还会扣钱吗** | 选「节省停机（StopCharging）」后，按量 ECS 的 CPU、内存和自带按量公网 IP 都会停计费，流量不再增加；只有云盘和单独买的 EIP 还会继续收保有费。 |
| **到换班时间为什么没秒切** | 为了不断线，面板会先开新机等它进入 `Running`、改完 DDNS 再关旧机，中间一般有 1–2 分钟平滑过渡。 |
| **同一台机子能同时开保活和换班吗** | 不能。单机保活、联合换班、流量均衡只能三选一，避免互相抢控制权。 |
| **国内控制机连不上 Telegram** | 在「系统设置 → 外部接入 → 通知渠道 → Telegram」里填反代 `API Base` 或 HTTP/SOCKS5 代理即可。 |

---

## 致谢与许可

完整版权说明与第三方组件许可见 [NOTICE.md](NOTICE.md)：

- **项目底座**：[**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT，Copyright © 2026 BeacherZ）
- **一键脚本参考**：[**BeacherZ/dailycheckin-plus**](https://github.com/BeacherZ/dailycheckin-plus)（MIT）
- **探针协议与前端开源组件**：
  - [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor)（MIT）与 [**monitor-theme-default**](https://github.com/monitor-probe/monitor-theme-default)（MIT）
  - [**Ethan2258/monitor-theme-Glyphscape**](https://github.com/Ethan2258/monitor-theme-Glyphscape)（MIT）
  - [**stqfdyr/ascii-pond**](https://github.com/stqfdyr/ascii-pond)（MIT，内置于 `web/src/vendor/ascii-pond/`）
  - [**ayingQAQ/monitor-ascii-pond**](https://github.com/ayingQAQ/monitor-ascii-pond)（MIT）
  - **Natural Earth 1:110m**（Public Domain，经 `world-atlas` ISC）
- **iOS 推送协议**：[**Finb/Bark**](https://github.com/Finb/Bark)（MIT）

本项目以 [MIT License](LICENSE) 开源。
