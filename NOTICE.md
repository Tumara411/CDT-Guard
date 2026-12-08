# 致谢与来源说明

本项目基于以下开源项目演进与致敬，遵循各自开源许可证（均为 MIT / Apache-2.0 / BSD 等宽松许可）并保留全部上游版权声明。

## 核心原项目

- [**BeacherZ/cdt-management**](https://github.com/BeacherZ/cdt-management)（MIT，Copyright (c) 2026 BeacherZ）
  - 本项目的核心业务逻辑底座：多机联合换班、单机保活与运行窗口、流量均衡、CDT 流量池保护、故障转移、全局熔断、事件进度持久化与加密存储架构均源自原项目。
  - 在此基础上，本仓库进行了并发巡检、API 请求去重、超限强制停机、阿里云 DNS / IPv6 双栈、Bark 推送、安全运维接口、三模式灵活轮班与编辑风界面重构等持续增强。

## 原项目引用与安装脚本致谢

- [**BeacherZ/dailycheckin-plus**](https://github.com/BeacherZ/dailycheckin-plus)（MIT）
  - 一键脚本 `install.sh` 的整体骨架：root 校验 → Docker 自动安装 → 镜像版本比对 → 版本一致不动容器
  - 交互式升级/卸载菜单，以及 `UNINSTALL=1` / `UNINSTALL=docker` 的分级卸载
  - `PORT` / `DIR` / `FORCE` / `NO_DOCKER_INSTALL` 覆盖变量的命名与语义
  - 装完自动检测并打印内网 / 公网访问地址

## WebUI 设计与主题灵感来源

- [**monitor-probe/monitor-theme-default**](https://github.com/monitor-probe/monitor-theme-default)（MIT）及 [**monitor-probe/monitor**](https://github.com/monitor-probe/monitor)（MIT）
  - 致谢 Monitor 官方默认主题与探针生态：启发了本面板的顶栏信息架构、卡片与列表双态排版、服务端分桶历史采样聚合、GZip 传输优化与极简指标呈现方式。
- [**ayingQAQ/monitor-ascii-pond**](https://github.com/ayingQAQ/monitor-ascii-pond)（MIT）
  - 致谢「墨池 · 锦鲤（Inkpond）」主题（在线预览：[inkpond.monitor-themes.pages.dev](https://inkpond.monitor-themes.pages.dev/)）：启发了本面板默认皮肤「墨池 · Claude」的暖纸浅色 / 暖咖深色色彩体系、陶土橙点缀、像素 ASCII 游鱼画布与点阵地域地球的视觉氛围。
- **Anthropic Claude 编辑排版美学**
  - 启发了本项目的克制暖中性色调、`README.md` 极简文档结构与清晰的信息层级。

## 推送协议与第三方依赖

| 项目 / 依赖 | 用途 | 许可 |
| --- | --- | --- |
| [Finb/Bark](https://github.com/Finb/Bark) | iOS 原生推送客户端与推送接口协议 | MIT |
| [FastAPI](https://github.com/fastapi/fastapi) | HTTP / ASGI Web 框架 | MIT |
| [uvicorn](https://github.com/encode/uvicorn) | ASGI 服务器 | BSD-3-Clause |
| [cryptography](https://github.com/pyca/cryptography) | PBKDF2 + AES-256-GCM 凭据与备份加密 | Apache-2.0 / BSD-3-Clause |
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
