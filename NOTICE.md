# 致谢与来源说明（Third-Party Notices）

**CDT Guard**（原 `CDT-Management`，保留旧版 `cdt-management.db` 与加密备份格式兼容）基于以下优秀开源项目演进、集成与致敬，严格遵循各自开源许可证，并在 `web/src/vendor/` 保留上游原始 `LICENSE` 文件与版权声明。

## 核心业务原项目

- [**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT，Copyright (c) 2026 BeacherZ）
  - 本项目的核心业务逻辑底座：多机联合换班、单机保活与运行窗口、流量均衡、CDT 流量池保护、故障转移、全局熔断、事件进度持久化与加密存储架构均源自原项目。
  - 在此基础上持续演进：并发巡检与 API 请求去重、超限强制停机护盾、阿里云 DNS / IPv6 双栈、Bark（iOS）推送、API Token / Prometheus / 加密备份恢复、三模式灵活轮班、90 天科学账期分析抽屉、面板零 `docker.sock` 在线热升级与全新编辑风界面。

## 安装脚本引用致谢

- [**BeacherZ/dailycheckin-plus**](https://github.com/BeacherZ/dailycheckin-plus)（MIT）
  - 一键脚本 `install.sh` 的整体骨架：root 校验 → Docker 自动安装 → 镜像版本比对 → 版本一致不动容器；
  - 交互式升级 / 卸载菜单，以及 `UNINSTALL=1` / `UNINSTALL=docker` 分级卸载；
  - `PORT` / `DIR` / `FORCE` / `NO_DOCKER_INSTALL` 覆盖变量语义与安装后自动探测访问地址。

## WebUI 视觉风格、点阵地球与内置互动引擎

| 项目 / 来源 | 位置 / 集成方式 | 许可 |
| --- | --- | --- |
| [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor) | 探针实时数据协议集成（`app/probe.py`）与实时状态页设计理念 | MIT |
| [**monitor-probe/monitor-theme-default**](https://github.com/monitor-probe/monitor-theme-default) | 官方默认主题架构与信息层级参考 | MIT © 2026 stqfdyr |
| [**Ethan2258/monitor-theme-Glyphscape**](https://github.com/Ethan2258/monitor-theme-Glyphscape) | Inkpond / Glyphscape 双场景配色体系、3D 点阵地球渲染（`web/src/lib/globe.ts`）、Ping 延迟色块分级算法与顶栏三态菜单参考 | MIT © 2026 Ethan2258 |
| [**stqfdyr/ascii-pond**](https://github.com/stqfdyr/ascii-pond) | 原版互动 ASCII 锦鲤池塘引擎（点击投食、水波涟漪、鼠标拨水与文字避让），原样内置于 `web/src/vendor/ascii-pond/` | MIT © 2026 stqfdyr |
| [**Ethan2258/ascii-ghost**](https://github.com/Ethan2258/ascii-ghost) | 原版互动 ASCII 幽灵鬼域引擎（点击涟漪探查、鼠标静置吸引、雾青/暗夜双调色盘），原样内置于 `web/src/vendor/ascii-ghost/` | MIT © 2026 Ethan2258 |
| [**ayingQAQ/monitor-ascii-pond**](https://github.com/ayingQAQ/monitor-ascii-pond) | 早期墨池 · 锦鲤主题灵感与延迟挂载策略参考 | MIT |
| **Natural Earth 1:110m 陆地数据**（经 `world-atlas`，ISC） | `web/src/lib/land.ts` 1° 海岸线位图 | 公有领域（Public Domain） |
| **Anthropic Claude 编辑排版美学** | 暖纸 / 暖咖克制中性色调、文档与多渠道通知排版规范 | — |

## 推送协议与第三方依赖

| 项目 / 依赖 | 用途 | 许可 |
| --- | --- | --- |
| [Finb/Bark](https://github.com/Finb/Bark) | iOS 原生推送客户端与 Push API v2 协议 | MIT |
| [FastAPI](https://github.com/fastapi/fastapi) | HTTP / ASGI Web 框架 | MIT |
| [uvicorn](https://github.com/encode/uvicorn) | ASGI 服务器 | BSD-3-Clause |
| [cryptography](https://github.com/pyca/cryptography) | PBKDF2-SHA256 + AES-256-GCM 凭据与备份加密 | Apache-2.0 / BSD-3-Clause |
| [requests](https://github.com/psf/requests) | HTTP 连接池客户端 | Apache-2.0 |
| [aliyun-python-sdk-core](https://github.com/aliyun/aliyun-openapi-python-sdk) | 阿里云 RPC 签名与客户端 | Apache-2.0 |
| [aliyun-python-sdk-ecs](https://github.com/aliyun/aliyun-openapi-python-sdk) | ECS 启停与实例查询 | Apache-2.0 |
| [React](https://github.com/facebook/react) / [Vite](https://github.com/vitejs/vite) / [lucide-react](https://github.com/lucide-icons/lucide) | 前端框架、构建与图标库 | MIT / ISC |

## 服务接口

- 阿里云 CDT：`ListCdtInternetTraffic`（`2021-08-13`）
- 阿里云 ECS：`DescribeInstances` / `StartInstances` / `StopInstances`（`2014-05-26`）
- 阿里云 BSS：`QueryAccountBalance` / `DescribeInstanceBill`（`2017-12-14`）
- 阿里云 DNS（Alidns）：`DescribeSubDomainRecords` / `UpdateDomainRecord` / `AddDomainRecord`（`2015-01-09`）
- Cloudflare API v4：`/zones`、`/zones/{id}/dns_records`
- Bark Push API v2：`POST {server}/push`
- Monitor Hub HTTP API：`GET /api/me`、`GET /api/nodes`、`GET /api/nodes/{id}/metrics`、`POST /api/auth/login`
