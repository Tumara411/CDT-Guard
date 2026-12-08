<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/banner-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/banner-light.svg">
    <img alt="CDT Guard — 阿里云 CDT 流量护盾、多机联合换班与双栈 DDNS 控制台" src="docs/banner-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/Tumara411/cdt-management/releases/latest"><img src="https://img.shields.io/github/v/release/Tumara411/cdt-management?style=flat-square&color=C8623F&labelColor=262523&label=release" alt="Release"></a>
  <a href="https://github.com/Tumara411/cdt-management/actions/workflows/build.yml"><img src="https://img.shields.io/github/actions/workflow/status/Tumara411/cdt-management/build.yml?style=flat-square&color=5F8A52&labelColor=262523&label=ci" alt="CI"></a>
  <img src="https://img.shields.io/badge/docker-amd64%20%7C%20arm64-4F7EA6?style=flat-square&labelColor=262523" alt="Docker Multi-Arch">
  <img src="https://img.shields.io/badge/python-3.13-68635C?style=flat-square&labelColor=262523" alt="Python 3.13">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-68635C?style=flat-square&labelColor=262523" alt="MIT License"></a>
</p>

<p align="center">
  <a href="#界面与通知预览">界面与通知</a> &nbsp;·&nbsp;
  <a href="#核心能力">核心能力</a> &nbsp;·&nbsp;
  <a href="#工作原理">工作原理</a> &nbsp;·&nbsp;
  <a href="#快速部署">快速部署</a> &nbsp;·&nbsp;
  <a href="#权限安全与运维">权限与运维</a> &nbsp;·&nbsp;
  <a href="#常见问题">常见问题</a> &nbsp;·&nbsp;
  <a href="CHANGELOG.md">更新日志</a>
</p>

---

**CDT Guard**（原 `CDT-Management`，底层仓库与 Docker 镜像路径保持 `cdt-management` 以确保平滑升级）是一套轻量级自托管 Docker 面板，面向使用阿里云 CDT（云数据传输）免费流量池的 ECS 实例，一站式提供**超限强制节省停机护盾**、**单机保活**、**多机联合换班**、**多机流量均衡**、**双栈动态 DNS**、**Monitor 探针实时遥测与三网延迟/丢包分析**、**四渠道统一告警**与**面板在线热升级**。

> [!NOTE]
> 本项目基于 [**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT）演进强化，继承安装脚本上游致谢（[**BeacherZ/dailycheckin-plus**](https://github.com/BeacherZ/dailycheckin-plus)）；界面风格源自 [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor)、[**monitor-theme-default**](https://github.com/monitor-probe/monitor-theme-default) 与 [**Glyphscape**](https://github.com/Ethan2258/monitor-theme-Glyphscape)（MIT），互动背景直接内置原版 [**stqfdyr/ascii-pond**](https://github.com/stqfdyr/ascii-pond)（锦鲤 · MIT）与 [**Ethan2258/ascii-ghost**](https://github.com/Ethan2258/ascii-ghost)（幽灵 · MIT）。完整版权与依赖清单见 [NOTICE.md](NOTICE.md)。

---

## 界面与通知预览

面板、图表与多渠道推送全面统一为 **墨池 · Claude（Inkpond）** 单一精致视觉语言（已彻底移除旧版蓝色玻璃皮肤）——温润宣纸浅色（`#F5F4F1`）与暖咖炭黑深色（`#1A1917`）双色自适应，克制陶土橙（`#C8623F`）点缀；顶栏支持一键切换互动场景（**`锦鲤`** 点击投食 / **`幽灵`** 联动雾青暗夜调色盘 / **`收起`**）与深浅模式（`浅色` / `深色` / `跟随系统`），搭配基于 Natural Earth 1:110m 真实海岸线的交互式 3D 点阵地球。

### 运行概览（深浅双色自适应 · 锦鲤 / 幽灵双互动场景）

<table>
  <tr>
    <td width="50%" align="center">
      <a href="docs/screenshots/dashboard-dark.png">
        <img src="docs/screenshots/dashboard-dark.png" alt="运行概览 · 深色暖咖（锦鲤）" width="100%">
      </a>
      <br>
      <sub><strong>锦鲤 · 深色暖咖（Inkpond Dark）</strong> · 实时双线速率、ASCII 锦鲤投食与 3D 点阵地球</sub>
    </td>
    <td width="50%" align="center">
      <a href="docs/screenshots/dashboard-light.png">
        <img src="docs/screenshots/dashboard-light.png" alt="运行概览 · 浅色宣纸（锦鲤）" width="100%">
      </a>
      <br>
      <sub><strong>锦鲤 · 浅色宣纸（Inkpond Light）</strong> · 宣纸卡片、实时遥测列与快捷地域筛选</sub>
    </td>
  </tr>
</table>

<p align="center">
  <a href="docs/screenshots/dashboard-wraith-dark.png">
    <img src="docs/screenshots/dashboard-wraith-dark.png" alt="运行概览 · 幽灵鬼域（长夜暗黑）" width="94%">
  </a>
  <br>
  <sub><strong>幽灵鬼域（<code>ascii-ghost</code>）</strong> · 顶栏一键切换，整页联动长夜墨黑 / 阴天灰绿调色盘，点击或静置鼠标吸引幽灵</sub>
</p>

### 双 Tab 实例分析抽屉（90 天 CDT 账期预测 & 实时探针三网延迟/丢包）

点击首屏「**延迟与流量**」、实例行「**实时遥测 / CDT 流量**」或「实例管理」卡片迷你条，即可从右侧滑出双 Tab 分析抽屉（支持抽屉内切换任意实例）：

- **CDT 账期与预测**：保留 **`90 天`** 采样，提供 `24h / 7d / 本月账期（默认）/ 30d / 90d` 五档视角，呈现过月健康结论、官方 CDT vs 探针未入账估算对照条、自然日均 vs 在线实速双口径速率、当班在线背景带、月底虚线外推与按日峰值柱状图。
- **实时探针与延迟**（接入 [`monitor-probe/monitor`](https://github.com/monitor-probe/monitor) 后自动解锁）：提供 `1 / 6 / 24 小时` 窗口与 `削峰` 开关，展示 **4 格实时资源卡**、**双列 20 格三网延迟 & 独立丢包色块条**、**`↑ 延迟 (ms) / ↓ 丢包率 (%)` 镜像负轴联动曲线**及 **网络 / CPU & 内存历史迷你图**。

<table>
  <tr>
    <td width="50%" align="center">
      <a href="docs/screenshots/probe-latency-dark.png">
        <img src="docs/screenshots/probe-latency-dark.png" alt="实时探针与三网延迟丢包镜像双轴图" width="100%">
      </a>
      <br>
      <sub><strong>实时探针与延迟</strong> · 双列 20 格延迟/丢包色块 + 镜像双轴联动曲线</sub>
    </td>
    <td width="50%" align="center">
      <a href="docs/screenshots/traffic-history-dark.png">
        <img src="docs/screenshots/traffic-history-dark.png" alt="CDT 账期与预测抽屉" width="100%">
      </a>
      <br>
      <sub><strong>CDT 账期与预测</strong> · 90 天留存、双轨口径对照与月底外推预测</sub>
    </td>
  </tr>
</table>

### 多渠道统一编辑风推送（Telegram / Bark iOS / HTML 邮件 / Webhook）

所有推送渠道统一使用「墨池 · Claude」语义排版与一致的「实例」术语——Telegram 输出克制清晰的等宽结构消息，Bark 自动适配 iOS 锁屏并支持熔断/超限告警穿透专注模式（`timeSensitive`），邮件内置暖宣纸 HTML 卡片模板；同时可在面板「系统设置 → 通知 → 推送样式预览」中实时预览各渠道样式：

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/notify-showcase-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/notify-showcase-light.png">
    <img alt="多渠道推送示例：Telegram、Bark iOS 锁屏与暖宣纸 HTML 邮件" src="docs/screenshots/notify-showcase-light.png" width="100%">
  </picture>
</p>

---

## 核心能力

### 四大核心支柱

| 维度 | 核心能力说明 |
| :--- | :--- |
| **防烧钱流量护盾** | 停机默认使用 `StopCharging`（节省停机），超限与熔断路径支持自动附带 `ForceStop=true` 紧急强停防系统卡死；内置**多级流量预警**、**低余额/月预算预警**、**探针突发上行带宽告警**与默认关闭的**探针辅助预停机护盾**。 |
| **Monitor 探针双轨遥测** | 零侵入对接自建 [`monitor-probe/monitor`](https://github.com/monitor-probe/monitor)（支持免密 / 应急密码 / Cookie 与自定义请求头，自动拦截云元数据 SSRF）；首屏默认展示实时上下行速率与 10 分钟双线曲线（可一键切回 `CDT 额度`），补齐账单延迟窗口未入账估算，**默认停机仍 100% 以阿里云 CDT 官方 API 为准**。 |
| **四套自动化调度** | 单机保活、联合换班、流量均衡与闲散手动各自独立、互不冲突；换班支持**按时长轮换**（0.5–720 小时 / 30 天，24h 整点对齐）、**每日 24h 时刻表**与**按月日期排班**三种模式。 |
| **双栈 DDNS 与四渠道并发告警** | 原生支持 **Cloudflare** 与 **阿里云 DNS（Alidns）**，支持 IPv4（`A`）与 IPv6（`AAAA`）双栈同步、多级公共后缀（`.com.cn` / `.co.uk` / `.eu.org`）自动拆根与缺失记录自动创建；通知支持 **Telegram（含自定义反代）**、**Bark（iOS 原生 / 自建服务）**、**SMTP 暖宣纸 HTML 邮件**与 **Webhook**，多渠道并发派发且复用连接池。 |
| **高性能与零门槛运维** | 有界线程池并发巡检、同 AK CDT 查询去重、100 台/批 ECS 预取、`AcsClient` 复用；后端开启 GZip 压缩、静态资源强缓存与 SQLite 页缓存，前端后台标签页自动暂停轮询；内置 **WebUI 在线热升级与自动崩溃回滚**、加密备份迁移、分权 API Token 与 Prometheus `/metrics`。 |

### 调度模块一览

一台实例同时只能归属其中一种自动化流程；所有实例之上均叠加优先级最高的**超限停机保护**（不限抢占式、按量付费或包年包月）：

| 模块 | 适用场景 | 调度机制 |
| :--- | :--- | :--- |
| **单机保活** | 单台抢占式实例，或按作息定时开关机 | 掉线即自动拉起；支持配置每日 24h 时段与每月日期运行窗口，窗口外自动节省停机 |
| **联合换班** | 多账号多实例按周期轮值，摊平 CDT 免费池 | 支持「按时长轮换（如 `12h / 24h / 48h / 7天`）」「每日时刻表」与「按月日期排班」；严格遵循先启新机 → 同步 DDNS → 停旧机 |
| **流量均衡** | 多台部署同款服务，希望按实际消耗均匀分摊 | 按 1 / 3 / 6 / 12 / 24 小时整点评估，当班超出最少用量成员设定差值即无感切流 |
| **DNS 解析** | 换班 / 均衡无感切换，或抢占式重启换 IP 自动续连 | 一条 `A` / `AAAA` 记录绑定单台实例、换班组或均衡组，目标就绪后自动同步公网地址 |

<details>
<summary>展开查看 CDT 流量池口径、熔断与恢复细节</summary>

- **阿里云 CDT 免费池口径**：数据直接读取自 `cdt:ListCdtInternetTraffic`。阿里云按账号划分两个共享池——**中国内地 20 GB/月**、**非中国内地（含中国香港）200 GB/月**。同账号同池下所有实例共享该额度，面板会按地域自动填充配额，也支持按账号实际额度微调。
- **超限锁定与自动恢复**：任一实例触发停机阈值后立即执行停机并打上锁定标记，不再自动拉起；跨月流量池重置或调高阈值后自动清除标记并恢复调度。
- **故障转移与全局熔断**：当班实例超限或连续拉起超时时自动由健康备用实例接替；若全组均已超限或未开启故障转移，则触发全局熔断并推送紧急告警（Bark 智能分级自动穿透专注模式）。

</details>

> [!IMPORTANT]
> **防超额建议**：阿里云 CDT 流量统计存在约 5–15 分钟延迟，建议为停机阈值预留缓冲——200 GB 海外池建议设为 `180–188 GB`，20 GB 内地池建议设为 `17–18 GB`，巡检间隔设为 `60 秒`。建议将面板部署在**非阿里云**或常驻管理机上，避免停机后失联。

---

## 工作原理

单轮巡检按阿里云账号自动合并 CDT 查询、按「账号 + 地域」分批预取 ECS 状态，并通过有界线程池并发刷新；详细设计说明（状态机、换班加速、去重标记、热更回滚机制）见 [docs/architecture.md](docs/architecture.md)。

```mermaid
flowchart LR
    subgraph Collect["并发采集与双轨遥测"]
        A["CDT 流量池查询<br/>同 AK 自动合并 · 权威源"]
        B["ECS 状态预取<br/>100 台/批 DescribeInstances"]
        C["BSS 账单与余额<br/>低频快照缓存"]
        M["Monitor Hub 探针（可选）<br/>实时速率 · 三网延迟 · 未入账估算"]
    end

    subgraph Guard["最高优先级 · 流量护盾"]
        D{"超限 / 预警 / 突发判定"}
        E["ForceStop + StopCharging<br/>紧急强制节省停机"]
    end

    subgraph Orchestrate["四套互不干扰流程"]
        F["单机保活<br/>时段与日期窗口"]
        G["联合换班<br/>时长 / 时刻表 / 按月"]
        H["流量均衡<br/>整点比差切低用量"]
        I["闲散手动<br/>人工启停 + 超限兜底"]
    end

    subgraph Sink["解析 · 并发告警 · 可观测"]
        J["双栈 DDNS<br/>Cloudflare / Alidns<br/>A & AAAA"]
        K["四渠道并发推送<br/>Telegram / Bark / Email / Webhook"]
        L["运维与自升级<br/>热升级 · 90天ETA · Prometheus"]
    end

    A & B --> D
    M -. "突发告警 / 可选预停机" .-> D
    D -- "达到停机阈值" --> E
    D -- "正常 / 达预警线" --> F & G & H & I
    F & G & H --> J
    E & F & G & H & C --> K
    A & B & C & M --> L
```

---

## 快速部署

默认数据目录为 `/opt/docker/cdt-management`，容器内监听 `8080` 并映射至宿主机 `8282`。部署完成后访问 `http://<你的地址>:8282` 按引导创建管理员账号即可使用。

### 方式一：一键脚本（推荐）

自动检测并安装 Docker，拉取 `amd64 / arm64` 多架构镜像并启动容器：

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/cdt-management/main/install.sh | sudo bash
```

自定义端口或数据目录：

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/cdt-management/main/install.sh | PORT=18282 DIR=/srv/cdt sudo -E bash
```

### 方式二：Docker Compose

```yaml
services:
  cdt-management:
    image: ghcr.io/tumara411/cdt-management:latest
    container_name: cdt-management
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
      - /opt/docker/cdt-management:/data
```

```bash
mkdir -p /opt/docker/cdt-management && docker compose up -d
```

### 方式三：Docker Run

```bash
mkdir -p /opt/docker/cdt-management

docker run -d --name cdt-management --restart unless-stopped --init \
  -p 8282:8080 \
  -e TZ=Asia/Shanghai \
  -e CDT_DATA_DIR=/data \
  -v /opt/docker/cdt-management:/data \
  ghcr.io/tumara411/cdt-management:latest
```

### 在线一键升级与回滚

从 `v2.3.0` 起，无需挂载 `docker.sock`，在面板「**系统设置 → 关于与在线升级**」中即可完成一站式在线升级：

1. 自动检查 GitHub 最新 Release 并展示更新说明与升级包体积（约 570 KB）。
2. 点击「**立即在线升级**」后自动下载、强制校验 SHA-256、核验 Python 依赖兼容性，并通过原地优雅重启平滑切换版本（容器不断线）。
3. 若国内网络访问 GitHub 较慢，可直接在升级卡片中填入可选加速前缀（例如 `https://gh-proxy.com/`）。
4. **双保险护栏**：新版本若连续 2 次未能完成健康启动将自动回滚，日常亦支持随时一键回滚；后续通过 Docker 拉取更高版本镜像时自动清理过期热更并切回镜像内置代码。

<details>
<summary>展开查看完整环境变量、宿主机整镜像升级与卸载命令</summary>

#### 常用环境变量

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CDT_DATA_DIR` | `/data` | SQLite 数据库、加密主密钥 `master.key` 与热更包目录 |
| `CDT_SAMPLE_RETAIN_DAYS` | `90` | 流量历史采样保留天数（7–365，默认 90 天覆盖近 3 个完整 CDT 账期） |
| `CDT_REFRESH_WORKERS` | `6` | 并发巡检最大工作线程数（1–16） |
| `CDT_SECURE_COOKIE` | `auto` | Cookie `Secure` 策略：`auto`（自动识别 HTTPS/反代）/ `1` / `0` |
| `CDT_GITHUB_PROXY` | — | 在线升级默认 GitHub 加速前缀（亦可在 WebUI 中直接配置） |
| `CDT_DISABLE_SELF_UPDATE` | `0` | 设为 `1` 时禁用容器内在线热升级，仅允许镜像级更新 |
| `CDT_ADMIN_USERNAME` | — | 无人值守部署时自动初始化管理员用户名 |
| `CDT_ADMIN_PASSWORD` | — | 无人值守部署时自动初始化管理员密码（不少于 10 位） |
| `PUID` / `PGID` | `10001` | 按宿主机用户身份运行容器（NAS / 家目录部署免手动 `chown`） |

#### 宿主机整镜像升级与卸载

```bash
# 一键脚本升级整镜像（数据目录无损保留）
curl -fsSL https://raw.githubusercontent.com/Tumara411/cdt-management/main/install.sh | sudo bash

# Docker Compose 升级整镜像
docker compose pull && docker compose up -d

# 卸载本项目（容器、镜像与数据目录，需输入 yes 二次确认）
curl -fsSL https://raw.githubusercontent.com/Tumara411/cdt-management/main/install.sh | UNINSTALL=1 sudo -E bash
```

</details>

---

## 权限、安全与运维

### 阿里云 RAM 最小权限

请在 RAM 访问控制中为对应子账号授予最小必要权限（[中国站控制台](https://ram.console.aliyun.com/users) · [国际站控制台](https://ram.console.alibabacloud.com/users)）：

| 权限策略 | 必要性 | 作用 |
| :--- | :---: | :--- |
| `AliyunECSFullAccess` | 必需 | 查询实例状态、开机、节省停机与紧急强制停机 |
| `AliyunCDTReadOnlyAccess` | 必需 | 读取账号级 CDT 当月公网流量用量 |
| `AliyunBSSReadOnlyAccess` | 推荐 | 查询账户余额与实例本月账单（缺少时不影响启停与流量保护） |
| `AliyunDNSFullAccess` | 按需 | 仅当 DDNS 服务商选用「阿里云 DNS（Alidns）」时需要 |

### 账号安全、加密备份与 Prometheus 监控

设置页将安全与运维清晰拆分为两个独立标签页：

- **「系统设置 → 账号与安全」**：修改管理员用户名/密码，签发与吊销分权外部 API Token（`readonly` 只读 / `admin` 管理，数据库仅存 SHA-256 哈希）。
- **「系统设置 → 运维与备份」**：一键导出 `PBKDF2-SHA256 + AES-256-GCM` 加密 JSON 快照（含实例、重加密凭据、探针节点绑定、排班与 DNS 绑定），在新机器上选择 `merge` 或 `replace` 模式无损恢复，**无需手动搬运 `master.key`**；内置 `/metrics` 与 `/api/health` 接入说明。
- **「系统设置 → 探针集成」**：可选接入 `monitor-probe/monitor` Hub，支持一键测试连接与实例自动匹配预览表，配置突发带宽告警与默认关闭的探针辅助预停机护盾。
- **Prometheus `/metrics`**：使用 `readonly` Token 即可接入 Grafana / Alertmanager：

```bash
curl -H "Authorization: Bearer <your_readonly_token>" http://127.0.0.1:8282/metrics
```

> [!TIP]
> 公网访问请务必在前端挂载 HTTPS 反向代理（Nginx / Caddy / Cloudflare Tunnel）。面板会自动识别 `X-Forwarded-Proto: https`，下发 `Secure` Cookie 并注入全套安全响应头（`X-Frame-Options`、`nosniff`、`Referrer-Policy`、`Permissions-Policy`）。

---

## 常见问题

| 问题 | 说明与处理方式 |
| :--- | :--- |
| **超阈值自动停机后，阿里云还会扣费吗？** | 默认执行 **`StopCharging`（节省停机）**，停机后按量 ECS 的 CPU/内存与按量公网 IP **停止计费**，CDT 流量也不再增长；仅**云盘存储费**（通常每月几元）及手动绑定的**独立弹性公网 IP（EIP）保有费**会继续产生。建议使用实例自带按量公网 IP 配合本项目 DDNS。 |
| **面板在线一键升级安全吗？会升挂吗？** | 在线升级仅下载当前仓库 Release 附带的轻量更新包并强制校验 SHA-256，不依赖 `docker.sock` 也不引入宿主机特权；若新版本连续 2 次未能完成健康启动，入口脚本会自动回滚到上一健康版本或镜像内置版本。 |
| **国内服务器连不上 Telegram 或 GitHub 怎么办？** | Telegram 可在「系统设置 → 通知 → Telegram」填写自定义反代 `API Base` 或 HTTP/SOCKS5 代理；在线升级可在「关于与在线升级」填入 GitHub 加速前缀（如 `https://gh-proxy.com/`）。 |
| **同一台实例能同时加入单机保活和联合换班吗？** | 不能。单机保活、联合换班、流量均衡三选一，避免多套策略互相争抢控制权；需要切换流程时先从原流程移出即可。 |
| **为什么换班到点没有瞬间切换？** | 为保证业务不断流，系统严格按「先启动接替实例并确认进入 `运行中` → 完成 DDNS 解析同步 → 最后停机旧实例」顺序推进，通常会有 1–2 分钟平滑交接期。 |
| **手工迁移数据目录需要保留哪些文件？** | 若不使用面板内置的一键加密备份，须同时拷贝数据目录下的 `cdt-management.db` 与 `master.key`；丢失 `master.key` 将无法解密已存的 AccessKey Secret 与通知密钥。 |

---

## 致谢与许可

衷心感谢以下开源项目与作者的贡献与灵感启发（完整清单与第三方依赖许可详见 [NOTICE.md](NOTICE.md)）：

- **核心原项目**：[**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT，Copyright © 2026 BeacherZ）—— 提供多机换班、保活、流量均衡、CDT 流量保护与加密存储核心底座。
- **安装脚本来源（原项目引用）**：[**BeacherZ/dailycheckin-plus**](https://github.com/BeacherZ/dailycheckin-plus)（MIT）—— 一键安装与分级升级/卸载脚本架构。
- **探针协议、WebUI 设计与内置互动引擎**：
  - [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor)（MIT）及 [**monitor-probe/monitor-theme-default**](https://github.com/monitor-probe/monitor-theme-default)（MIT）—— 实时探针后端协议对接与极简状态页信息层级。
  - [**Ethan2258/monitor-theme-Glyphscape**](https://github.com/Ethan2258/monitor-theme-Glyphscape)（MIT）—— Inkpond / Glyphscape 双场景配色体系、3D 点阵地球渲染、三网延迟色块分级算法与顶栏三态菜单参考。
  - [**stqfdyr/ascii-pond**](https://github.com/stqfdyr/ascii-pond)（MIT）—— 原版互动 ASCII 锦鲤池塘引擎（原样内置于 `web/src/vendor/ascii-pond/`）。
  - [**Ethan2258/ascii-ghost**](https://github.com/Ethan2258/ascii-ghost)（MIT）—— 原版互动 ASCII 幽灵鬼域引擎（原样内置于 `web/src/vendor/ascii-ghost/`）。
  - [**ayingQAQ/monitor-ascii-pond**](https://github.com/ayingQAQ/monitor-ascii-pond)（MIT）—— 早期墨池 · 锦鲤主题灵感来源。
  - **Natural Earth 1:110m 陆地数据**（Public Domain，经 `world-atlas` ISC）—— 3D 点阵地球 1° 海岸线位图。
- **iOS 推送协议**：[**Finb/Bark**](https://github.com/Finb/Bark)（MIT）—— iOS 原生推送客户端与 Push API v2 协议。

本项目遵循 [MIT License](LICENSE) 开源，完整保留所有上游版权声明。
