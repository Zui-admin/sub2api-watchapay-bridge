# AI Agent 全自动托管部署协议 (AGENT.md)

> 本文件供 **Claude Code / Cursor / Codex / Antigravity / OpenCode** 等 AI Agent 直接读取并执行，将 **爱猹收 (WatchaPay)** 支付桥接与异步收款邮件通知一键全自动托管部署到用户的 **Sub2API (v0.2.28+ 推荐，兼容 v0.2.25+)** 服务器上。

## 一、核心安全红线（执行前必读）

1. **绝不回显或泄露任何密钥**：临时 Agent 凭证、`WP_*_API_KEY`、`WP_*_PKEY`、`SUB2_DSN` 密码、`SMTP_PASSWORD`、`ADMIN_TOKEN` 均严禁打印到终端/聊天回复，严禁提交到 Git，临时 Agent 凭证严禁写入 `.env` 或落盘。
2. **先沙箱，后正式**：除非 Owner 明确要求直连正式环境，否则优先跑通沙箱闭环；**正式环境开通（`--activate-live`）、真实资金付款、切换正式渠道上线（`toggle_provider.sh live on`）前必须征得 Owner 明确确认**。
3. **只查权威状态，不凭口头判断**：Owner 在浏览器完成支付宝签约/定价或扫码测试后，必须通过接口重查 `sandbox-state` / `alipay-state` 为 `active` 或查询 Sub2API 数据库确认余额到账，不把页面回跳当作成功证据。
4. **严格遵循爱猹收官方协议**：平台管理接口契约以 `https://pay.watcha.cn/agent.md` 为准；商品签约、绑定收款账号、真实扫码付款等必须由 Owner 本人在官方托管链接完成，Agent 不得索取浏览器 Cookie 或短信验证码。

---

## 二、全自动托管标准流程（6 步闭环）

### Step 1：探测宿主机 Sub2API 环境（无需打扰 Owner）

先在目标服务器自动采集以下只读信息：
- Sub2API 容器名与版本：`docker ps`、`docker exec sub2api /app/sub2api --version`
- PostgreSQL 容器名、`POSTGRES_USER`、`POSTGRES_DB`
- Sub2API 所在 Docker 网络名：`docker inspect sub2api --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}'`
- 站点公网 HTTPS 地址（用于 `RETURN_URL` 与爱猹收 `application_url`）

### Step 2：向 Owner 确认最小业务输入

仅向 Owner 确认无法从环境推断的 3 项选择：
1. **固定充值档位**：默认 `1,5,10,50,100` 元（Plan B 一档一 SKU，防买家错付）。
2. **爱猹收临时 Agent 凭证**：请 Owner 打开 `https://pay.watcha.cn/console/account` 创建一个临时 Agent 凭证提供给本会话（用完即失效/可随时吊销）。
3. **是否启用管理员收款邮件通知**：如启用，请 Owner 提供管理员收件箱与发件 SMTP 授权码（推荐 QQ/163/Gmail）。

### Step 3：通过官方临时 Agent 接口自动建品与静默注密

克隆仓库后，生成随机内部密钥写入 `.env`（`chmod 600`），然后用环境变量传入临时凭证（**不要写入文件**）运行本仓库内置的引导脚本：

```bash
# 1. 先建沙箱档位 SKU、同步站点 URL、生成沙箱 Server API Key 并静默写入 .env
WATCHAPAY_AGENT_TOKEN="<临时凭证>" python3 scripts/watchapay_bootstrap.py \
  --env sandbox \
  --tiers 1,5,10,50,100 \
  --app-name "Sub2API 余额充值" \
  --app-url "https://<owner-domain>" \
  --env-file .env
```

- 脚本会自动复用已有应用/商品（不重复创建），并对未达到 `active` 状态的档位输出官方配置托管链接。
- 将待配置的链接发给 Owner，待 Owner 完成后执行重查同步：
  ```bash
  WATCHAPAY_AGENT_TOKEN="<临时凭证>" python3 scripts/watchapay_bootstrap.py \
    --env sandbox --tiers 1,5,10,50,100 --env-file .env --sync-only
  ```
- 确认输出中所有档位均为 `status=active`。

### Step 4：初始化数据库只读角色、启动容器与注册 Sub2API 渠道

```bash
./scripts/init_postgres_role.sh .env
mkdir -p data && chown -R 10001:10001 data && chmod 700 data
docker compose up -d --build

# 脱敏自检 + 邮件测试
docker exec sub2api-watchapay-bridge python -m bridge.main --check-config
docker exec sub2api-watchapay-bridge python -m bridge.main --test-mail   # 若已配 SMTP

# 自动向 Sub2API 注册 EasyPay 支付实例（默认关闭）
./scripts/configure_sub2.sh .env
```

### Step 5：沙箱闭环验收

```bash
USER_ID=1 AMOUNT=1.00 ./scripts/sandbox_new_order.sh .env
```

把输出的 `PAYURL` / `QRCODE` 发给 Owner 在沙箱完成模拟支付；完成后运行：

```bash
USER_ID=1 ./scripts/sandbox_status.sh .env
```

验收通过标准：桥接订单为 `consumed`、Sub2API `payment_orders.status = COMPLETED`、测试用户 `balance` 精确增加 `1.00`。

### Step 6：经 Owner 确认后切换到正式环境

获得 Owner 明确批准后，为正式环境建品并同步 `application_url`（避免支付宝交易限额）：

```bash
WATCHAPAY_AGENT_TOKEN="<临时凭证>" python3 scripts/watchapay_bootstrap.py \
  --env live \
  --tiers 1,5,10,50,100 \
  --app-name "Sub2API 余额充值" \
  --app-url "https://<owner-domain>" \
  --env-file .env \
  --activate-live
```

将正式档位的支付宝签约/定价托管链接交付 Owner（首次签约需等待支付宝审核短信，审核期间切勿重复签约）；全部档位 `alipay-state == active` 后：

```bash
docker compose up -d --force-recreate
./scripts/configure_sub2.sh .env
./scripts/toggle_provider.sh sandbox off
./scripts/toggle_provider.sh live on
```

> 可选：若 Owner 需要隐藏 Sub2API 充值页自定义金额输入框并同步固定档位，运行：
> `python3 scripts/patch_sub2_frontend.py <sub2api-assets-dir> --tiers 1,5,10,50,100 --backup`

---

## 三、交付汇报清单

完成后向 Owner 清晰汇报（不含任何明文密钥）：
- Sub2API 版本与桥接版本（`/health` 输出）
- 沙箱 / 正式环境的档位到权益映射与 `active` 核验结果
- PostgreSQL 最小权限核验（`payment_orders=t, users=f`）
- 管理员邮件测试结果
- 当前仍需 Owner 跟进的待办（如支付宝签约审核中、正式小额真实验收提示）
