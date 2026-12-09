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
  <a href="#调度与容灾机制">调度与容灾</a> &nbsp;·&nbsp;
  <a href="#工作原理">工作原理</a> &nbsp;·&nbsp;
  <a href="#快速部署">快速部署</a> &nbsp;·&nbsp;
  <a href="#权限与运维">权限与运维</a> &nbsp;·&nbsp;
  <a href="CHANGELOG.md">更新日志</a>
</p>

---

**榨干每一 GB 阿里云 CDT 免费额度，把超额扣费与控制端宕机风险压到零。**

专为多账号、多流量池、抢占式与按量 ECS 集群的高阶 CDT 玩家打造——在单一轻量容器内完成**滞后窗双轨防超限**、**零冲突多机编排**、**双栈 DDNS 无感切流**与**ECS 失联自保保险丝**，日常只需在「省心防超限」与「极限榨干模式」之间一键切换。

> [!NOTE]
> 基于 [**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT）深度演进并独立发布为 **CDT Guard**（自动兼容旧版 `cdt-management.db`）。完整上游致谢与第三方许可见 [NOTICE.md](NOTICE.md)。

---

## 为何选择 CDT Guard

高阶玩转阿里云 CDT（200 GB / 月免费出向，超额即按 ¥0.8 / GB 或 $0.11 / GB 计费）真正棘手的从来不是「写一个定时停机脚本」，而是以下六个现实痛点：

| 痛点 | CDT Guard 解法 | 常见脚本 / 单机方案 |
| :--- | :--- | :--- |
| **CDT 账单有 5–15 分钟延迟**<br>200 Mbps 跑满 10 分钟就能穿线扣费 | **滞后窗双轨护盾 + 按余量动态变频**：官方 CDT 为权威基线，可选叠加 [`monitor-probe/monitor`](https://github.com/monitor-probe/monitor) 保留 15 分钟在途增量、合并同账号同池多机流量、自动纠偏内网虚高；余量充裕 `300s` 巡航，逼近红线自动加密至 `30s`；撞线实时复核 + 15 分钟持久化临时锁 + `ForceStop=true` 强停 | 单一固定周期轮询，延迟期内跑飞无感知；系统高负载卡死时软关机超时继续烧钱 |
| **控制端 VPS 突然关机 / 断网**<br>监控面板本身成了最大单点风险 | **ECS 失联自保保险丝（零第三方、零 AK/SK）**：面板一键生成纯 POSIX `sh` + `cron` 脚本（兼容 Alpine 与 Debian/Ubuntu），仅持只读 Token 每 3 分钟锚定官方 CDT；一旦 CDT Guard 失联，ECS 自主判定并默认**阻断非 SSH 出向**（或限速 / 软停机），控制端恢复上线即**自动解封自愈** | 控制端宕机后被控机裸奔；或被迫依赖第三方心跳平台，半夜只发告警无法止损 |
| **多账号多实例轮值易断流、抢控制权**<br>脚本互相拉扯启停或 DNS 切换过早 | **三选一互斥编排 + 双栈 DDNS**：**单机保活 / 联合换班 / 流量均衡**严格互斥；切换遵循 `先启新机 → 确认 Running → 同步 CF/Alidns（A & AAAA）→ 停旧机`，内置 10 秒换班加速通道、故障转移粘滞与全局熔断 | 多个脚本冲突；未确认就绪即改解析或先停旧机导致业务中断 |
| **轮班机器频繁停机，算不准月底余量**<br>还要在控制台与探针站间反复切换 | **90 天双口径过月预测 + 7 天三网延迟丢包**：对齐自然月 1 日清零，区分**自然日均**与**在线实速**给出过月健康判定；可选同屏查看 `1h / 6h / 24h / 7天` 三网延迟与丢包镜像曲线，直接辅助决策换班时段与线路去留 | 仅看当前已用 GB，轮班停机拉偏日均；排查晚高峰炸线需跳转外部探针 |
| **多账号轮询易触 API 限流**<br>跨区域查询慢、配额消耗大 | **有界并发与合并采集**：同周期内按阿里云账号合并 CDT 查询、按「账号 + 地域」100 台/批预取 ECS 状态、`AcsClient` 复用，配合动态变频把空闲期调用量再降 80% | 串行逐台轮询，多实例易限流；换班卡死在慢速巡检周期里 |
| **高阶功能一多配置墙就劝退**<br>单人长期维护周边轮子累 | **极简 4 栏设置 + 双场景预设**：主界面只留**「省心防超限」vs「极限榨干模式」**与三档通知策略，13 项内部机制自动内置最优默认；通知聚焦 **Bark（穿透专注模式）/ Telegram / Webhook**，升级与备份彻底回归标准 Docker 卷与 `docker compose pull` | 几十个开关平铺直给；维护热更、邮件、导出器等冗余代码包袱 |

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

## 调度与容灾机制

单台实例同一时刻仅归属一种自动化流程，所有实例均叠加最高优先级的**超限强制节省停机保护**（不限抢占式、按量付费或包年包月）：

| 模块 | 适用场景 | 机制 |
| :--- | :--- | :--- |
| **单机保活** | 抢占式实例防回收，或按作息定时开关 | 掉线自动拉起；支持每日 24h 时段与每月日期运行窗口，窗口外安静节省停机 |
| **联合换班** | 多账号多实例轮值，榨干共享免费池 | 支持**按时长轮换**（0.5–720h，24h 整点对齐）、**每日时刻表**与**按月排班**；`先启 → DDNS → 停旧` |
| **流量均衡** | 同构多机按实际消耗动态摊平额度 | 按 `1 / 3 / 6 / 12 / 24h` 整点评估，当班超出最低用量成员设定差值即无感切流 |
| **DNS 解析** | 轮班 / 均衡切换或抢占换 IP 自动续连 | 单条 `A` / `AAAA` 记录绑定实例或编排组，原生支持 Cloudflare / Alidns 与多级公共后缀 |
| **失联保险丝** | 防止 CDT Guard 宿主机突然关机导致超额 | 零第三方依赖、零 AK/SK 落盘；失联满宽限时间默认自动**阻断非 SSH 出向**，恢复上线自动解封 |

<details>
<summary>双轨防超限、15 分钟临时锁与失联保险丝细则</summary>

- **CDT 流量池口径**：直连 `cdt:ListCdtInternetTraffic`。阿里云按账号划分共享池——中国内地 `20 GB / 月`、非中国内地（含中国香港）`200 GB / 月`，同账号同池实例共享额度；面板按地域自动填充，支持自定义微调。
- **滞后窗单调水位（可选）**：开启「探针辅助预停机护盾」后，官方 CDT 刷新不再洗掉近 15 分钟在途未入账增量，同账号同池多机自动累加（按节点去重）；若为内网虚高，静默 15 分钟后自动平滑回落至官方读数；撞线瞬间实时复核官方 CDT（跨月清零自动撤销停机）并写入持久化 15 分钟临时锁——单机保活不误拉起，换班/均衡组有健康备用机时自动执行无感故障转移，手动点「开机」立即解锁。
- **按余量动态变频校准（可选）**：探针在线且全员余量充裕时拉长至 `300s` 巡航；余量进入警戒线、高速出向（预计 30 分钟内触顶）、突发带宽告警或处于临时锁期时自动加密至 `30s` 并立即唤醒校准。
- **ECS 失联自保保险丝（可选）**：在「**系统设置 → 失联自保**」中一键生成安装命令（系统自动管理并内嵌唯一只读保险丝 Token，支持随时轮换，零 AK/SK 落盘）。被控 ECS 每 3 分钟向 `/api/v1/fuse/heartbeat/{id}` 锚定最新官方读数（首次握手成功才布防，防配置失误锁机）；支持「达线熔断」与「超时即熔断」双模式、动作可选「阻断非 SSH 出向（默认，兼容 `iptables / ip6tables / nftables`）」「`tc` 限速」或「软停机」，SSH 随时可执行 `/usr/local/bin/cdt-guard-fuse.sh --status` 或 `--reset`。
- **探针安全护栏**：`app/probe.py` 统一代理 Monitor Hub（免密 / 应急密码 5 分钟防锁退避 / Cookie / 自定义 Header），凭据 AES-256-GCM 加密落盘，拦截云元数据 SSRF 与 DNS 重绑定，内置 `250 MB/s` 物理跳变护栏。

</details>

> [!IMPORTANT]
> **停机阈值安全垫建议**：
> - **未开启探针预停机**：`200 GB` 海外池建议设为 **`180–188 GB`**，`20 GB` 内地池设为 **`17–18 GB`**，巡检间隔 **`60 秒`**；
> - **已开启极限榨干模式（滞后窗双轨护盾）**：`200 GB` 池可安全上调至 **`192–196 GB`**，多释放约 10 GB 免费额度；同时建议在阿里云 ECS 控制台限制合理的公网出带宽峰值，并将 CDT Guard 部署在**独立常驻机**上。

---

## 工作原理

单轮对账在有界线程池内完成同 AK 合并查询与分批预取，状态机、换班加速三重刹车与去重标记细节见 [docs/architecture.md](docs/architecture.md)。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/arch-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/arch-light.svg">
    <img alt="CDT Guard 工作原理：并发采集、双轨流量护盾、三选一编排、解析与可观测" src="docs/arch-light.svg" width="100%">
  </picture>
</p>

---

## 快速部署

默认数据目录 `/opt/docker/cdt-guard`，容器内监听 `8080` 并映射至宿主机 `8282`。启动后访问 `http://<你的地址>:8282` 按引导创建管理员账号。

### 一键脚本

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | sudo bash
```

自定义端口与目录：

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | PORT=18282 DIR=/srv/cdt sudo -E bash
```

### Docker Compose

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
      CDT_REFRESH_WORKERS: "6"
      CDT_SECURE_COOKIE: auto
    volumes:
      - /opt/docker/cdt-guard:/data
```

```bash
mkdir -p /opt/docker/cdt-guard && docker compose up -d
```

### Docker Run

```bash
mkdir -p /opt/docker/cdt-guard

docker run -d --name cdt-guard --restart unless-stopped --init \
  -p 8282:8080 \
  -e TZ=Asia/Shanghai \
  -e CDT_DATA_DIR=/data \
  -v /opt/docker/cdt-guard:/data \
  ghcr.io/tumara411/cdt-guard:latest
```

### 升级与旧版迁移

- **标准容器升级**：直接执行 `docker compose pull && docker compose up -d`（或重跑一键安装脚本），数据目录 `/data` 无损保留。
- **从旧版 `cdt-management` 迁移**：拉取 `ghcr.io/tumara411/cdt-guard:latest` 并挂载原数据目录——容器检测到 `cdt-management.db`（且 `cdt-guard.db` 不存在）时自动无缝沿用。

<details>
<summary>可选：3 分钟部署并接入 Monitor 探针（零基础指引）</summary>

Monitor 探针**完全可选**——未接入时，CDT 护盾、保活、换班、均衡、DDNS、失联保险丝与 90 天账期预测照常工作。如需秒级网速、滞后窗预停机与 7 天三网延迟 / 丢包曲线，按以下三步部署上游 [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor) 即可（面板「**系统设置 → 外部接入 → Monitor 探针**」内已内置同款指引）：

1. **部署 Monitor Hub（管理端，Docker）**：

```yaml
services:
  monitor:
    image: ghcr.io/monitor-probe/monitor
    container_name: monitor
    restart: unless-stopped
    ports:
      - "28080:28080"   # 公网建议绑定 127.0.0.1:28080:28080 并前置 HTTPS 反代
    environment:
      TZ: Asia/Shanghai
    volumes:
      - monitor-data:/data

volumes:
  monitor-data:
```

2. **在 ECS 安装 Agent（被控端）**：Agent 需直接运行在 Linux 宿主机（支持 `systemd` / `OpenRC`，不提供 Docker 镜像）。登录 Monitor Hub →「节点」→ 添加节点 → 复制专属安装命令，以 `root` 在目标 ECS 上执行；如需三网延迟/丢包图，在 Hub 后台添加电信 / 联通 / 移动 Ping 探测任务。
3. **在 CDT Guard 中连接**：进入「**系统设置 → 外部接入 → Monitor 探针**」，开启遥测并填入 Hub 地址，点击「**测试连接并预览匹配**」（默认按公网 IP 自动匹配，也可在「实例管理 → 编辑 → 高级选项」中手动绑定）。若与 Monitor 同机 Docker 部署，请勿填 `127.0.0.1`，改填反代 HTTPS 域名、宿主机局域网 IP 或 `http://host.docker.internal:28080`。

</details>

<details>
<summary>完整环境变量、整镜像升级与卸载命令</summary>

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CDT_DATA_DIR` | `/data` | SQLite 数据库与 `master.key` 持久化目录 |
| `CDT_SAMPLE_RETAIN_DAYS` | `90` | 流量采样保留天数（7–365，默认覆盖近 3 个完整账期） |
| `CDT_REFRESH_WORKERS` | `6` | 并发巡检最大工作线程数（1–16） |
| `CDT_SECURE_COOKIE` | `auto` | Cookie `Secure` 策略：`auto`（自动识别 HTTPS/反代）/ `1` / `0` |
| `CDT_ADMIN_USERNAME` | — | 无人值守初始化管理员用户名 |
| `CDT_ADMIN_PASSWORD` | — | 无人值守初始化管理员密码（不少于 10 位） |
| `PUID` / `PGID` | `10001` | 指定容器运行 UID/GID（NAS 部署免手动 `chown`） |

```bash
# 一键脚本升级整镜像（数据无损保留）
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | sudo bash

# Docker Compose 升级整镜像
docker compose pull && docker compose up -d

# 卸载（需二次输入 yes 确认）
curl -fsSL https://raw.githubusercontent.com/Tumara411/CDT-Guard/main/install.sh | UNINSTALL=1 sudo -E bash
```

</details>

---

## 权限与运维

### 阿里云 RAM 最小权限

在 RAM 控制台为子账号授予最小必要策略（[中国站](https://ram.console.aliyun.com/users) · [国际站](https://ram.console.alibabacloud.com/users)）：

| 权限策略 | 必要性 | 作用 |
| :--- | :---: | :--- |
| `AliyunECSFullAccess` | 必需 | 实例状态查询、开机、节省停机与紧急强制停机 |
| `AliyunCDTReadOnlyAccess` | 必需 | 读取账号级 CDT 当月公网流量用量 |
| `AliyunBSSReadOnlyAccess` | 推荐 | 查询账户余额与实例本月账单 |
| `AliyunDNSFullAccess` | 按需 | 仅使用阿里云 DNS（Alidns）时必需 |

### 安全、备份与健康探活

- **护盾策略**：在「**系统设置 → 护盾策略**」一键切换「省心防超限」与「极限榨干模式」，配合三档通知触发范围与流量预警线。
- **外部接入**：折叠集中管理 Monitor 探针、Cloudflare / Alidns 凭据，以及 **Bark（iOS）/ Telegram / Webhook** 三渠道推送。
- **失联自保**：在「**系统设置 → 失联自保**」一键生成 ECS 保险丝脚本（自动绑定并加密存储唯一只读 Token，随时一键轮换，零 `admin` Token 暴露面）。
- **备份与探活**：所有配置与密钥集中存于挂载卷 `/data`（备份只需打包 `cdt-guard.db` + `master.key`）；提供免鉴权 `GET /api/health` 供 Docker 与外部探活使用。

> [!TIP]
> 公网暴露请前置 HTTPS 反向代理（Nginx / Caddy / Cloudflare Tunnel）；面板自动识别 `X-Forwarded-Proto: https`，启用 `Secure` Cookie 与标准安全响应头。

---

## 常见问题

| 问题 | 说明 |
| :--- | :--- |
| **CDT Guard 所在服务器突然关机怎么办？** | 在「**系统设置 → 失联自保**」中为目标 ECS 一键生成并安装 **ECS 失联自保保险丝**。脚本零 AK/SK 落盘，每 3 分钟自动锚定官方 CDT；一旦 CDT Guard 失联满宽限时间，ECS 自动**阻断非 SSH 出向**（或限速 / 软停机），待 CDT Guard 恢复上线后自动解封交还控制权。 |
| **超限停机后还会扣费吗？** | 默认执行 `StopCharging`（节省停机），按量 ECS 的 CPU、内存与自带按量公网 IP 停止计费，CDT 流量冻结；仅云盘存储费及独立 EIP 保有费继续产生。 |
| **国内服务器连不上 Telegram？** | 可在「**系统设置 → 外部接入 → 通知渠道 → Telegram**」填入自定义反代 `API Base` 或代理地址。 |
| **为何换班到点没有瞬间切换？** | 为避免断流，系统严格按「启新机并确认 `Running` → 同步 DDNS → 停旧机」顺序推进，通常有 1–2 分钟平滑交接期。 |
| **一台实例能同时保活和换班吗？** | 不能。保活、换班、均衡三选一互斥，防止多策略争抢控制权。 |
| **迁移或备份数据目录需保留什么？** | 直接备份整个 `/data` 挂载目录即可（需同时包含 `cdt-guard.db` 与 `master.key`；丢失 `master.key` 将无法解密已存凭据）。 |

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
