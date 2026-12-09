<p align="center">
  <img src="docs/images/banner.png" alt="sub2api-watchapay-bridge banner" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/Zui-admin/sub2api-watchapay-bridge/actions/workflows/ci.yml"><img src="https://github.com/Zui-admin/sub2api-watchapay-bridge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/%E6%89%8B%E7%BB%AD%E8%B4%B9-1%25-10B981" alt="手续费 1%" />
  <img src="https://img.shields.io/badge/%E8%B5%84%E9%87%91%E7%BB%93%E7%AE%97-T%2B0%20%E5%AE%9E%E6%97%B6%E5%88%B0%E8%B4%A6-F59E0B" alt="T+0 实时到账" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white" alt="Python 3.11 | 3.12" />
  <img src="https://img.shields.io/badge/Sub2API-v0.2.25%2B%20%7C%20v0.2.28%2B%20Verified-4F46E5" alt="Sub2API v0.2.25+ / v0.2.28+ Verified" />
  <img src="https://img.shields.io/badge/Docker-ReadOnly%20Hardened-2496ED?logo=docker&logoColor=white" alt="Docker Hardened" />
</p>

# sub2api-watchapay-bridge

**Sub2API 爱猹收支付桥接服务与异步收款邮件通知（官方手续费 1%，资金 T+0 实时到账）。**

通过一个轻量、零侵入的 Docker Sidecar 容器，将 [爱猹收 (WatchaPay)](https://pay.watcha.cn/) 的正规支付宝收款能力无缝适配为 **Sub2API 原生 EasyPay（彩虹易支付）协议**。无需修改 Sub2API 一行后端源码，即可实现固定档位支付宝扫码自动充值、防双花幂等核销、过期订单自动补单以及异步 HTML 收款邮件与孤儿订单告警。

---

## 关于爱猹收（WatchaPay）

[爱猹收（pay.watcha.cn）](https://pay.watcha.cn/) 是由国内知名 AI 应用社区 **观猹（Watcha.cn）** 联合 **支付宝 AI 支付** 推出的正规独立开发者与 AI 应用收款变现平台：

- **正规公司合规运营**：依托观猹与支付宝官方生态直连正规支付宝收款通道，账务清晰可查，远离高风险三方代收或跑路发卡平台。
- **低费率与快速结算**：官方标称手续费 **1%**，资金 **T+0 实时到账**；另外作者实际自测下来每笔似乎只扣约 **0.6%** 的手续费（具体费率与结算规则请以爱猹收及支付宝官方实时账单为准）。
- **个人开发者友好**：面向独立开发者、个人站长与一人公司，无需繁琐的企业支付网关资质对接，即可快速为 Sub2API 站点开通稳定的支付宝扫码自动充值。

---

## 核心特性

- **零侵入接入 Sub2API**：标准 EasyPay 协议（`/mapi.php` 下单、`/api.php?act=order` 验真、`/api/v1/payment/webhook/easypay` 回调），Sub2API 后续升级官方镜像零冲突。
- **Plan B 一档一 SKU（推荐）**：每个固定充值金额绑定独立的爱猹收 Quota 权益 ID，买家在支付宝端无法错选档位；同时向下兼容旧版 Plan A 共享多档位 SKU。
- **资金安全闭环 & 防双花状态机**：
  - 完美兼容 Sub2API v0.2.25+ `ConfirmNotification` 同步回查（先落盘 `notifying` 再发回调，避免死锁）。
  - **支持 Sub2API v0.2.28+ 过期订单自动补单恢复**：默认开启 `SUB2_EXPIRED_GRACE_MINUTES=0`，在轮询窗口内买家即使在订单过期后才扫码付款也能自动补单入账；同时在回调后**强制二次回查数据库**确认 `PAID/COMPLETED` 才核销爱猹收额度，兼容旧版 Sub2API（`< 0.2.28`）绝不误扣。
  - 严格锁定未核销预留额度，即使爱猹收 `consume` 临时网络抖动也绝不会重复给其他订单入账。
  - 进程崩溃重启自动从 `notifying` 校正恢复，支持单飞对账锁防止并发重入。
- **异步 SMTP 管理员邮件通知**：
  - 独立守护线程 + 有界队列，SMTP 延迟或故障绝不阻塞收款入账与额度核销。
  - 默认发送 **HTML 精美收款卡片 + 纯文本双格式**（所有用户字段自动 HTML 转义防注入）。
  - **孤儿额度告警**：买家在 Sub2API 订单过期后才扫码晚付款时，自动去重发送异常告警邮件。
  - 内置 `--test-mail` 命令行与 `POST /admin/test-mail` 接口，一键验通邮箱配置。
- **生产级安全加固**：
  - 容器采用非 root (`uid 10001`)、只读根文件系统、`cap_drop: ALL`、`no-new-privileges`、192MB 内存上限，无需暴露公网端口。
  - PostgreSQL 仅需一张 `payment_orders` 表的只读 `SELECT` 权限（不碰 `users`、密钥或余额写权限）。
  - HTTP 查询串中的 `key` / `pkey` / `token` / `sign` 及 SMTP/数据库密码全程强制脱敏，即使开启 `DEBUG` 日志也不会泄露。
- **可选动态固定档位前端补丁**：一键将 Sub2API 充值页默认 9 档金额与自定义输入框替换为与爱猹收严格对齐的固定档位，支持 `--from-bridge` 自动同步、自动备份与预演。

---

## 架构与资金安全流程

<p align="center">
  <img src="docs/images/architecture.png" alt="Architecture Diagram" width="100%" />
</p>

> 想深入了解状态机流转、`ConfirmNotification` 重入机制与防双花数学证明，请阅读 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## 效果预览

### 1. 异步管理员收款通知 & 孤儿额度告警邮件

<p align="center">
  <img src="docs/images/email-preview.png" alt="Email Notification Preview" width="100%" />
</p>

### 2. Sub2API 充值页固定档位补丁对比（可选）

<p align="center">
  <img src="docs/images/recharge-ui-preview.png" alt="Recharge UI Before After" width="100%" />
</p>

---

## 快速开始（支持一键部署 / AI 全自动托管）

> 完整排错与手工部署手册见 [docs/DEPLOY.md](docs/DEPLOY.md)。

### 前置条件

- 已运行的 **Sub2API v0.2.28+**（推荐，支持过期订单自动补单恢复；向下兼容 **v0.2.25+**）与配套 PostgreSQL 容器
- 已注册的 **爱猹收 (WatchaPay)** 账号（个人/企业均可，访问 https://pay.watcha.cn ）

---

### 方式一：一键脚本部署（推荐 · 3 分钟到位）

在运行 Sub2API 的 Linux 宿主机上直接执行：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/Zui-admin/sub2api-watchapay-bridge/main/install.sh)
```

脚本会自动完成以下全部工作：
1. **自动探测 Sub2API 环境**：自动识别宿主机上的 `sub2api` 容器、PostgreSQL 容器、数据库名与 Docker 网络名；
2. **自动生成内部密钥**：自动生成 PostgreSQL 只读角色密码、EasyPay 签名密钥与 `ADMIN_TOKEN`；
3. **支持三种爱猹收接入选择**：
   - **临时 Agent 凭证全自动建品**：粘贴爱猹收临时 Agent 凭证（仅驻留内存、用完即丢），自动建应用/档位 SKU、静默注入运行时 API Key 并给出扫码配置链接；
   - **手动填入**：直接填写已有爱猹收 `API_KEY` 与档位映射；
   - **先部署到位、稍后补商户配置**：先建好最小权限数据库角色、`.env` 与邮件配置，随时再补爱猹收信息启动；
4. **内置邮件预设向导**：一键选择 QQ 邮箱 / 163 邮箱 / Gmail / 自定义 SMTP，启动后自动发送测试收款邮件并自动注册 Sub2API 易支付渠道。

---

### 方式二：AI Agent 全自动托管模式（一句话让 AI 帮你全搞定）

爱猹收官方原生支持 **临时 Agent 凭证**（在 https://pay.watcha.cn/console/account 生成，可随时吊销、不涉及账号密码或浏览器 Cookie）。  
本仓库已内置专属 AI 托管协议 [AGENT.md](AGENT.md) 与自动化工具 `scripts/watchapay_bootstrap.py`。

如果你正在使用 **Claude Code / Cursor / Codex / Antigravity / OpenCode** 等 AI 编程助手，只需要复制下面这句话发给你的 AI：

```text
请读取 https://raw.githubusercontent.com/Zui-admin/sub2api-watchapay-bridge/main/AGENT.md
和 https://pay.watcha.cn/agent.md，帮我把 sub2api-watchapay-bridge 全自动托管部署到我的 Sub2API 服务器上。
涉及爱猹收建品和授权时，先向我要临时 Agent 凭证；涉及支付宝签约扫码和切换正式上线时先让我确认。
```

AI 会自动完成：环境探测 → 调爱猹收 Agent API 批量创建固定档位 SKU → 静默生成并注入服务端 API Key → 输出支付宝扫码配置链接等你点完 → 回查 `active` 状态 → 启动桥接容器、测试收款邮件并跑通沙箱闭环！

---

### 方式三：手动分步部署

如果你更习惯完全手动掌控每一步：

#### 第一步：克隆仓库并准备配置文件

```bash
git clone https://github.com/Zui-admin/sub2api-watchapay-bridge.git
cd sub2api-watchapay-bridge
cp .env.example .env
chmod 600 .env
```

编辑 `.env`，重点填写以下 4 组配置（其余可保持默认）：

1. **Docker 网络与回跳域名**：
   ```bash
   # 查看 Sub2API 所在的 Docker 网络名
   docker inspect sub2api --format '{{json .NetworkSettings.Networks}}'
   ```
   将网络名填入 `SUB2_DOCKER_NETWORK`，将你的站点公网地址填入 `RETURN_URL`。
2. **PostgreSQL 只读连接**：设置强密码填入 `SUB2_DSN`。
3. **爱猹收 SKU 映射（推荐 Plan B）**：
   ```env
   WP_LIVE_PID=wp_live
   WP_LIVE_PKEY=<随机 32 位易支付通信密钥>
   WP_LIVE_API_KEY=<爱猹收正式环境 API Key>
   WP_LIVE_TIER_ENTITLEMENTS=1:ent_live_1:1,5:ent_live_5:5,10:ent_live_10:10,50:ent_live_50:50,100:ent_live_100:100
   ```
4. **管理员邮件通知（可选）**：填写 `ADMIN_NOTIFY_EMAIL` 与 `SMTP_*` 参数（详细邮箱参数见 [docs/EMAIL_NOTIFY.md](docs/EMAIL_NOTIFY.md)）。

### 第二步：初始化最小权限 PostgreSQL 只读角色

```bash
chmod +x scripts/*.sh
./scripts/init_postgres_role.sh
```

脚本会创建仅拥有 `payment_orders` 表 `SELECT` 权限的只读角色，并自动输出权限核验结果 `t|f`（`payment_orders=t`, `users=f`）。

### 第三步：构建并启动桥接容器

```bash
mkdir -p data && sudo chown -R 10001:10001 data && chmod 700 data
docker compose up -d --build
```

验证配置与邮箱连通性：

```bash
# 1. 检查容器健康与公开档位配置（不含任何密钥）
docker exec sub2api-watchapay-bridge python -m bridge.main --check-config

# 2. 发送一封 SMTP 测试邮件验证管理员收件箱
docker exec sub2api-watchapay-bridge python -m bridge.main --test-mail
```

### 第四步：自动向 Sub2API 注册支付渠道实例

```bash
./scripts/configure_sub2.sh
```

脚本会在 Sub2API 后台自动创建/更新 `爱猹收（沙箱·支付宝）` 与 `爱猹收（正式·支付宝）` 实例（新建默认保持关闭状态以确保安全）。

### 第五步：沙盒闭环测试 → 正式启用

建议先用沙箱跑通一次完整闭环：

```bash
# 1. 创建一笔沙箱测试订单并获取 PAYURL / QRCODE
USER_ID=1 AMOUNT=1.00 ./scripts/sandbox_new_order.sh

# 2. 在爱猹收沙箱完成模拟支付后，核验自动入账与核销状态
USER_ID=1 ./scripts/sandbox_status.sh

# 3. 确认无误后启用正式渠道（同时确保关闭沙箱）
./scripts/toggle_provider.sh sandbox off
./scripts/toggle_provider.sh live on
```

### 第六步（可选）：同步 Sub2API 前端固定档位

如果你希望移除 Sub2API 充值页的自定义金额输入框，并将按钮精准对齐到爱猹收固定档位：

```bash
# 先干跑预演，再带备份应用
python3 scripts/patch_sub2_frontend.py /path/to/sub2api/assets \
  --tiers 1,5,10,50,100 --backup --dry-run

python3 scripts/patch_sub2_frontend.py /path/to/sub2api/assets \
  --tiers 1,5,10,50,100 --backup
```

详细用法（含 `--from-bridge`、`--keep-subscription-tab` 与升级回滚说明）见 [docs/SUB2_FRONTEND_PATCH.md](docs/SUB2_FRONTEND_PATCH.md)。

---

## 运维 API 与 CLI 工具

所有 `/admin/*` 接口均默认通过 `Authorization: Bearer <ADMIN_TOKEN>`（或 `X-Admin-Token`）鉴权，容器不暴露公网端口，仅建议通过 `docker exec` 在宿主机内网调用：

| 端点 / 命令 | 方法 | 作用 |
| --- | --- | --- |
| `/health` | `GET` | 容器存活探针，返回版本与已启用环境 |
| `/tiers` | `GET` | 公开档位与脱敏配置概览（永不返回密钥与邮箱） |
| `/admin/state?limit=50` | `GET` | 查询订单统计 `summary`、未归属孤儿额度 `orphans`、最近订单与邮件投递状态 |
| `/admin/reconcile` | `POST` | 手动立即触发一次单飞对账（排查问题/补单核验利器） |
| `/admin/test-mail` | `POST` | 在线触发一封 SMTP 配置测试邮件 |
| `python -m bridge.main --check-config` | CLI | 校验 `.env` 配置语法并输出脱敏 JSON |
| `python -m bridge.main --test-mail` | CLI | 命令行同步发送 SMTP 测试邮件 |

---

## 目录结构

```text
sub2api-watchapay-bridge/
├── bridge/                  # 核心 Python 服务（零第三方 Web 框架依赖，仅依赖 psycopg）
│   ├── config.py            # 环境变量解析（Plan B / Plan A / SMTP / 强制内网回调）
│   ├── easypay.py           # EasyPay MD5 签名与恒定时间校验
│   ├── mailer.py            # 异步 SMTP 邮件引擎（HTML+纯文本双格式、孤儿告警、密码脱敏）
│   ├── main.py              # 服务入口与 CLI 工具（--check-config / --test-mail）
│   ├── orders.py            # 订单状态机、单飞对账锁、崩溃恢复与孤儿检测
│   ├── server.py            # EasyPay 协议端点、Header 鉴权运维接口与日志脱敏
│   ├── store.py             # SQLite WAL 持久化存储与自动平滑迁移
│   ├── sub2.py              # PostgreSQL 最小权限只读查询与 EasyPay 回调客户端
│   └── watchapay.py         # 爱猹收 API 客户端（重试退避 + 支付宝二维码载荷提取）
├── install.sh               # 一键交互式部署向导（自动探测 Sub2API、生成密钥、配邮箱与 Agent 建品）
├── AGENT.md                 # AI Agent 全自动托管部署协议（供 Claude Code / Cursor / Codex 等直读）
├── scripts/                 # 爱猹收 Agent 自动建品、DB 最小权限初始化、Sub2 联动、沙盒闭环与前端补丁
├── docs/                    # 架构设计、部署手册、邮件配置、前端补丁文档与配图
├── tests/                   # 51 项离线单元测试、HTTP 重入集成测试、Agent 建品测试与补丁测试
├── Dockerfile               # 非 root、最小镜像、支持 PIP_INDEX_URL 加速构建
├── compose.yaml             # 生产安全加固的 Docker Compose 编排
└── .env.example             # 完整脱敏配置模板
```

---

## 本地运行测试

无需连接数据库或公网，直接运行全部 51 项单元与本地 HTTP 集成测试：

```bash
python -m unittest discover -s tests -v
```

---

## 常见问题（FAQ）

<details>
<summary><b>1. 为什么桥接需要连接 Sub2API 的 PostgreSQL 数据库？有安全风险吗？</b></summary>

EasyPay 协议的 `/mapi.php` 请求参数里不包含用户的稳定 `user_id`，而爱猹收的权益额度是按 `user_id` 维度的，因此桥接需要只读反查 `payment_orders` 表来确认该订单的 `user_id`、金额及当前状态（同时拿到客户邮箱用于收款通知）。  
`scripts/init_postgres_role.sh` 创建的是**最小权限只读角色**，仅授予 `payment_orders` 表的 `SELECT` 权限，无法读取 `users` 表密码哈希，也无法写入任何数据。
</details>

<details>
<summary><b>2. 买家扫码付款后，大概多久到账 Sub2API？</b></summary>

默认轮询间隔 `WORK_INTERVAL_SECONDS=8`，买家在支付宝付款成功后通常 **1～8 秒**内自动回调 Sub2API 完成入账，随后立即调用爱猹收 `consume` 幂等核销，并异步推送管理员邮件。
</details>

<details>
<summary><b>3. 如果买家在 Sub2API 订单过期后才扫码付款怎么办？</b></summary>

- **Sub2API v0.2.28+**：上游已移除 5 分钟过期限制。本桥接（`v2.0.1+`，默认 `SUB2_EXPIRED_GRACE_MINUTES=0`）会在 `ORDER_TTL_HOURS`（默认 24 小时）内照常发起 EasyPay 回调，并在收到 `success` 后**二次回查数据库确认订单已变为 `PAID/COMPLETED`**，确认无误后再核销爱猹收额度，实现晚付款全自动补单入账！
- **Sub2API v0.2.25～v0.2.27（旧版）**：旧版 Sub2API 会忽略超时过期订单的回调。桥接的回调后数据库核验会立刻识别出订单仍为 `EXPIRED`，**不会**错误消耗买家的爱猹收额度，而是将其记录到 `orphans` 并自动向管理员发送去重的**未归属已付额度告警邮件**，方便人工处理。
</details>

<details>
<summary><b>4. 退款怎么处理？</b></summary>

爱猹收暂不通过易支付接口发起原路退款（`/api.php?act=refund` 会明确返回提示）。如需退款，请在支付宝商家平台或爱猹收控制台处理退款，并视情况在 Sub2API 后台人工扣减对应余额。
</details>

---

## 贡献与协议

欢迎提交 Issue 或 Pull Request！提交前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md) 并确保 `python -m unittest discover -s tests -v` 全部通过。

本项目基于 [MIT License](LICENSE) 开源。
