<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/banner-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/banner-light.svg">
    <img alt="CDT-Management — Aliyun CDT Traffic Shield & Multi-Node Orchestrator" src="docs/banner-light.svg" width="100%">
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
  <a href="#界面预览">界面预览</a> &nbsp;·&nbsp;
  <a href="#系统架构">系统架构</a> &nbsp;·&nbsp;
  <a href="#v20-强化特性">v2.0 特性</a> &nbsp;·&nbsp;
  <a href="#核心调度模块">调度模块</a> &nbsp;·&nbsp;
  <a href="#快速部署">快速部署</a> &nbsp;·&nbsp;
  <a href="#权限安全与运维">权限与运维</a> &nbsp;·&nbsp;
  <a href="#常见问题">常见问题</a>
</p>

---

**CDT-Management** 是一套轻量级自托管 Docker 面板，面向使用阿里云 CDT（云数据传输）免费流量池的 ECS 实例，统一提供**超限强制停机护盾**、**单机保活**、**多机联合换班**、**多机流量均衡**与**双栈动态 DNS**。

> [!NOTE]
> 本项目基于原作者 **BeacherZ** 的 [**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT）深度演进强化，保留全部原项目稳定性设计并完整继承其上游致谢（[**BeacherZ/dailycheckin-plus**](https://github.com/BeacherZ/dailycheckin-plus)）；新版 **墨池 · Claude** 界面视觉与交互结构致敬 [**monitor-probe/monitor-theme-default**](https://github.com/monitor-probe/monitor-theme-default)（MIT）与 [**ayingQAQ/monitor-ascii-pond**](https://github.com/ayingQAQ/monitor-ascii-pond)（MIT）。详情见 [NOTICE.md](NOTICE.md)。

---

## 界面预览

默认启用 **墨池 · Claude（Inkpond）** 主题——温润宣纸浅色（`#F5F4F1`）与暖咖炭黑深色（`#1A1917`）双色自适应，内置像素 ASCII 锦鲤背景、点阵地域地球、等宽遥测数字与双线流量分布图；顶栏支持一键切换景效（`锦鲤` / `收起`）与深浅模式（`浅色` / `深色` / `跟随系统`），亦可在「设置 → 外观」切换为经典「蓝色玻璃」主题。

<table>
  <tr>
    <td width="50%" align="center">
      <a href="docs/screenshots/03-dashboard-dark.png">
        <img src="docs/screenshots/03-dashboard-dark.png" alt="运行概览 · 深色暖咖" width="100%">
      </a>
      <br>
      <sub><strong>深色暖咖（Inkpond Dark）</strong> · 暖咖底色、陶土橙标记与锦鲤动效</sub>
    </td>
    <td width="50%" align="center">
      <a href="docs/screenshots/02-dashboard.png">
        <img src="docs/screenshots/02-dashboard.png" alt="运行概览 · 浅色宣纸" width="100%">
      </a>
      <br>
      <sub><strong>浅色宣纸（Inkpond Light）</strong> · 宣纸卡片、发丝描边与点阵地域筛选</sub>
    </td>
  </tr>
</table>

<details>
<summary>查看通知推送示例（Telegram / Bark / 邮件 / Webhook）</summary>
<br>
<p align="center">
  <a href="docs/screenshots/25-notify-overview.png">
    <img src="docs/screenshots/25-notify-overview.png" width="96%" alt="通知示例：换班完成、故障转移、全局熔断、超限停机、均衡完成、抢占恢复、每日报告">
  </a>
</p>
</details>

---

## 系统架构

单轮巡检内自动按阿里云账号合并 CDT 流量池查询，按「账号 + 地域」分批（100 台/批）预取 ECS 状态，并通过有界线程池并发刷新，显著降低 API 频次与多机延迟。

```mermaid
flowchart LR
    subgraph Collect["并发采集与去重"]
        A["CDT 流量池查询<br/>同 AK 自动合并"]
        B["ECS 状态预取<br/>100 台/批 DescribeInstances"]
        C["BSS 账单与余额<br/>低频快照缓存"]
    end

    subgraph Guard["最高优先级 · 流量护盾"]
        D{"超限 / 预警判定"}
        E["ForceStop + StopCharging<br/>紧急强制节省停机"]
    end

    subgraph Orchestrate["四套互不干扰流程"]
        F["单机保活<br/>运行时段/日期窗口"]
        G["联合换班<br/>按工时或天数轮值"]
        H["流量均衡<br/>整点比差切最低用量"]
        I["闲散手动<br/>人工启停 + 超限保底"]
    end

    subgraph Sink["解析 · 告警 · 可观测"]
        J["双栈 DDNS<br/>Cloudflare / Alidns<br/>A & AAAA"]
        K["多渠道并发告警<br/>Telegram / Bark / SMTP / Webhook"]
        L["运维接口<br/>Prometheus /metrics & API Token"]
    end

    A & B --> D
    D -- "达到停机阈值" --> E
    D -- "正常 / 达预警线" --> F & G & H & I
    F & G & H --> J
    E & F & G & H & C --> K
    A & B & C --> L
```

---

## v2.0 强化特性

| 维度 | 核心能力 |
| :--- | :--- |
| **并发与性能** | 保活、换班、均衡、闲散与账单全面升级为有界线程池并发巡检（`CDT_REFRESH_WORKERS`）；同周期内自动合并同 AK 的 CDT 查询与同地域 100 台批量 `DescribeInstances` 预取；内置 `AcsClient` 连接池复用；后端启用 **GZip 压缩**、静态资源强缓存、SQLite 页缓存与 `/overview` N+1 查询消除；前端支持后台标签页暂停轮询与基于历史采样的 **24 小时流量真实走势与速率估算**。 |
| **防烧钱护盾** | 停机默认使用 `StoppedMode=StopCharging`（节省停机）；超限与熔断支持自动携带 `ForceStop=true` 强制停机防止死机拖延；新增**多级流量提前预警**（按月去重）、**低余额预警（CNY/USD）**与**月账单预算预警**。 |
| **DDNS 与通知** | 原生支持 **Cloudflare** 与 **阿里云 DNS（Alidns）**；支持 **IPv4（`A`）与 IPv6（`AAAA`）双栈同步**；支持 `.com.cn` / `.co.uk` / `.eu.org` 等多级后缀自动拆根；Cloudflare 支持 Zone/Record 缓存与缺失记录自动创建；通知支持 **Telegram（含自定义反代）**、**Bark（iOS 原生推送，支持自建服务、粘贴完整 URL 自动拆分与专注模式智能分级穿透）**、**SMTP 邮件**与 **Webhook**，多渠道并发派发且共用连接池。 |
| **安全与运维** | 自动识别 HTTPS / 反代下发 `Secure` Cookie 并注入安全响应头；提供 `readonly` / `admin` 分权 **外部 API Token**；内置标准 **Prometheus `/metrics`** 指标端点；支持 **WebUI 在线一键升级与自动崩溃回滚**（SHA-256 校验、原地热重启，无需挂载 `docker.sock`，支持可选 GitHub 加速前缀与一键回滚）；支持 **PBKDF2 + AES-256-GCM 加密配置备份与跨机恢复**、CSV/JSON 批量导入实例。 |
| **界面与工程** | 默认切换为 **墨池 · Claude（Inkpond）** 双色编辑风 WebUI，新增 **单实例 24h / 7 天历史流量曲线与阈值触达时间（ETA）预测弹窗**；合并双套前端为单工程单次构建；迁移至 FastAPI `lifespan`；GitHub Actions 集成全量自动化测试、Release 热更包与 `amd64` / `arm64` 多架构自动发版。 |

---

## 核心调度模块

四套能力各自独立，一台实例同时只能归属其中一种自动化流程；所有实例之上均叠加优先级最高的**流量保护**（不限抢占式、按量付费或包年包月）。

| 模块 | 适用场景 | 调度方式 |
| :--- | :--- | :--- |
| **单机保活** | 单台抢占式或需定时启停的实例 | 掉线即自动拉起；支持配置每日时段与每月日期运行窗口，窗口外自动节省停机 |
| **联合换班** | 多台实例按时间轮流在线，摊平多账号 CDT 额度 | 支持「按时长轮换（`6h / 12h / 24h / 48h / 72h / 7天`，最长 30 天，支持 24h 整点对齐）」「每日 24h 固定时刻表（首尾自动衔接）」与「按月日期排班」，先启新机再停旧机 |
| **流量均衡** | 多台部署相同服务，希望流量包均匀消耗 | 按 1 / 3 / 6 / 12 / 24 小时整点评估，当班超出最少用量成员设定差值即无感切换 |
| **DNS 解析** | 换班 / 均衡无感切流，或抢占式重启换 IP 自动续连 | 一条 `A` / `AAAA` 记录绑定实例、换班组或均衡组，目标 IP 变动自动同步解析 |

<details>
<summary>展开查看流量保护与调度细节规则</summary>

- **CDT 免费池口径**：流量读取自 `cdt:ListCdtInternetTraffic`。阿里云按账号划分两个共享池——**中国内地 20 GB/月**、**非中国内地（含中国香港）200 GB/月**。同账号同池下所有实例共用该份额度，面板默认按地域自动填充配额，也可按账号实际额度手动微调。
- **超限与恢复**：任一实例触发停机阈值后立即执行节省停机（紧急路径默认 `ForceStop=true`）并锁定不再拉起；当跨月流量池重置或调高阈值后自动清除标记并恢复调度。
- **故障转移与熔断**：换班组 / 均衡组当班实例超限或连续 3 次拉起失败时自动切换至健康成员；全组超限时触发全局熔断并停机告警。
- **平滑交接原则**：换班与均衡切换均遵循「先拉起接替实例并确认 `Running` → 同步 DDNS → 最后停机旧当班」顺序，确认真实状态到位后收尾并推送通知。

</details>

> [!IMPORTANT]
> **防超额建议**：阿里云 CDT 流量统计存在约 5–15 分钟延迟，请务必为停机阈值预留安全缓冲——例如 200 GB 海外池建议设为 `180–188 GB`，20 GB 内地池建议设为 `17–18 GB`，巡检间隔设为 `60 秒`。同时建议将本面板部署在**非阿里云**或常驻管理节点上，避免停机后失联。

---

## 快速部署

默认数据目录为 `/opt/docker/cdt-management`，容器内监听 `8080` 并映射至宿主机 `8282`。部署完成后访问 `http://<你的地址>:8282` 创建管理员账号。

### 方式一：一键脚本（推荐）

自动检测并安装 Docker，拉取多架构镜像并启动容器：

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/cdt-management/main/install.sh | bash
```

自定义端口或数据目录：

```bash
curl -fsSL https://raw.githubusercontent.com/Tumara411/cdt-management/main/install.sh | PORT=18282 DIR=/srv/cdt bash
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
mkdir -p /opt/docker/cdt-management
docker compose up -d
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

<details>
<summary>环境变量参考、升级与卸载命令</summary>

#### 常用环境变量

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CDT_DATA_DIR` | `/data` | SQLite 数据库与加密主密钥 `master.key` 存放目录 |
| `CDT_REFRESH_WORKERS` | `6` | 并发巡检最大工作线程数 |
| `CDT_SECURE_COOKIE` | `auto` | Cookie `Secure` 标志策略：`auto`（自动识别 HTTPS/反代）/ `1` / `0` |
| `CDT_ADMIN_USERNAME` | — | 无人值守部署时自动初始化管理员用户名 |
| `CDT_ADMIN_PASSWORD` | — | 无人值守部署时自动初始化管理员密码（不少于 10 位） |

#### 升级

```bash
# 一键脚本安装用户：重跑同一条命令即可，数据目录无损保留
curl -fsSL https://raw.githubusercontent.com/Tumara411/cdt-management/main/install.sh | bash

# Docker Compose 用户
docker compose pull && docker compose up -d
```

#### 卸载

```bash
# 仅移除容器、镜像与本项目数据（需二次确认 yes）
curl -fsSL https://raw.githubusercontent.com/Tumara411/cdt-management/main/install.sh | UNINSTALL=1 bash
```

</details>

---

## 权限、安全与运维

### 阿里云 RAM 权限

请在 RAM 访问控制中为对应子账号授予最小必要权限（[国内站控制台](https://ram.console.aliyun.com/users) · [国际站控制台](https://ram.console.alibabacloud.com/users)）：

| 权限策略 | 必要性 | 作用 |
| :--- | :---: | :--- |
| `AliyunECSFullAccess` | 必需 | 查询 ECS 状态、开机、节省停机与强制停机 |
| `AliyunCDTReadOnlyAccess` | 必需 | 读取账号级 CDT 当月公网流量用量 |
| `AliyunBSSReadOnlyAccess` | 推荐 | 查询账户余额与实例本月消费账单（缺少时不影响启停） |
| `AliyunDNSFullAccess` | 按需 | 仅当 DDNS 服务商选用「阿里云 DNS（Alidns）」时需要 |

### 数据备份、API Token 与 Prometheus 监控

在 Web 面板「**设置 → 安全与运维**」中可一站式完成以下操作：

- **一键加密备份与跨机迁移**：输入口令导出 `PBKDF2-SHA256 + AES-256-GCM` 加密 JSON 快照（涵盖实例、已解密重加密的凭据、排班与 DNS 绑定），在新机器上选择 `merge` 或 `replace` 模式无损恢复，**不再需要手动搬运 `master.key`**。
- **外部 API Token**：支持签发 `readonly`（只读）与 `admin`（管理）令牌，数据库仅保存 SHA-256 哈希。
- **Prometheus `/metrics`**：使用 `readonly` Token 即可拉取标准指标，直接接入 Grafana / Alertmanager：

```bash
curl -H "Authorization: Bearer <your_readonly_token>" http://127.0.0.1:8282/metrics
```

> [!TIP]
> 公网访问请务必在前端挂载 HTTPS 反向代理（Nginx / Caddy / Cloudflare Tunnel），面板会自动识别 `X-Forwarded-Proto: https` 并启用 `Secure` Cookie 与全套 HTTP 安全响应头。

---

## 常见问题

| 问题 | 说明与处理方式 |
| :--- | :--- |
| **超阈值自动停机后，阿里云还会扣费吗？** | 本项目默认执行 **`StopCharging`（节省停机）**，停机后按量 ECS 的 CPU/内存与普通按量公网 IP **停止计费**，CDT 流量也不再增长。但**云盘存储费**（系统盘/数据盘按小时计费，通常每月几元）以及手动绑定的**独立弹性公网 IP（EIP）保有费**在停机后仍会继续扣费；建议使用实例自带按量公网 IP 配合本项目 DDNS。 |
| **国内服务器连不上 Telegram 怎么办？** | 在「设置 → 通知 → Telegram」中填写自定义 `API Base`（例如自建 Cloudflare Worker 反代地址）或 HTTP/SOCKS5 代理即可直连。 |
| **同一台实例能同时加入保活和换班组吗？** | 不能。单机保活、联合换班、流量均衡三选一，避免控制权冲突；需变更流程时先从原流程移出。 |
| **手动搬迁数据目录需要备份哪些文件？** | 若不通过面板的加密备份功能迁移，需同时拷贝数据目录下的 `cdt-management.db` 与 `master.key`，丢失 `master.key` 将无法解密 AccessKey Secret。 |
| **为什么换班到点没有立刻切换？** | 为保证业务不断流，系统必须先确认下一台实例进入 `Running` 状态并完成 DDNS 更新后才停机旧实例，通常有 1–2 分钟平滑过渡期。 |

---

## 致谢与许可

衷心感谢以下开源项目与作者的贡献与灵感启发（完整清单与依赖许可详见 [NOTICE.md](NOTICE.md)）：

- **核心原项目**：[**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT，Copyright © 2026 BeacherZ）—— 提供多机换班、保活、流量均衡、CDT 流量保护与加密存储核心底座。
- **安装脚本来源（原项目引用）**：[**BeacherZ/dailycheckin-plus**](https://github.com/BeacherZ/dailycheckin-plus)（MIT）—— 一键安装与分级升级/卸载脚本架构。
- **WebUI 设计与主题灵感**：
  - [**monitor-probe/monitor-theme-default**](https://github.com/monitor-probe/monitor-theme-default)（MIT）及 [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor) 生态 —— 启发了本面板的极简指标布局、分桶趋势聚合与传输优化。
  - [**ayingQAQ/monitor-ascii-pond**](https://github.com/ayingQAQ/monitor-ascii-pond)（MIT，[在线预览](https://inkpond.monitor-themes.pages.dev/)）—— 启发了「墨池 · Claude」主题的暖纸/暖咖色彩体系、像素 ASCII 游鱼画布与点阵地域地球。
- **Bark 推送生态**：[**Finb/Bark**](https://github.com/Finb/Bark)（MIT）—— iOS 原生推送协议与自建服务端生态。
- 本项目继续遵循 [MIT License](LICENSE) 开源，完整保留上游版权声明。
