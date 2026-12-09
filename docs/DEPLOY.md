# 生产部署与沙箱验收指南

本文档提供 **Sub2API（推荐 v0.2.28+，向下兼容 v0.2.25+）+ 爱猹收 (WatchaPay) + 异步管理员邮件通知** 的完整部署与验收步骤。

> **懒人捷径**：
> - 想一键交互式完成部署：直接运行 `bash <(curl -fsSL https://raw.githubusercontent.com/Zui-admin/sub2api-watchapay-bridge/main/install.sh)`
> - 想交给 AI Agent 全自动托管（配合爱猹收临时 Agent 凭证）：见仓库根目录 [AGENT.md](../AGENT.md) 与 `scripts/watchapay_bootstrap.py`

---

## 一、在爱猹收控制台准备商品与权益（Plan B 推荐）

为什么推荐 **Plan B（一档一 SKU）**？  
如果所有金额共用同一个多档位 SKU（Plan A），用户在 Sub2API 选了 `¥10`，但在支付宝收银页仍可能看到多个价格选项而误选 `¥50`。  
使用 **Plan B** 时，每个固定档位（如 `1 / 5 / 10 / 50 / 100` 元）在爱猹收各自对应一个**单档位 Quota 商品与独立 `entitlement_id`**，前端选中哪一档就拉取哪一档专属二维码，从根源杜绝错付。

1. 登录 [爱猹收控制台](https://pay.watcha.cn/)。
2. 建议先在 **沙箱环境**，再在 **正式环境**，按你的目标档位（例如 `1 / 5 / 10 / 50 / 100` 元）分别创建 Quota（按量/按点）权益商品。
   - 例如 `¥10` 商品：售价 10 元，发放额度 10 单位（或 1 次），记下它的 `entitlement_id`（形如 `ent_xxx`）。
   - 如果商品按“次”计费（买 1 份发放 `1` 单位而非 `50` 单位），在配置中显式写明第 3 段单位数，如 `50:ent_live_50:1`。
3. 获取对应环境的 **Server API Key**（仅具备 `/v1/entitlements/access` 与 `/v1/entitlements/consume` 运行时权限）。

---

## 二、配置 `.env`

```bash
cp .env.example .env
chmod 600 .env
```

### 1. 查找 Sub2API 容器名与 Docker 网络名

```bash
docker ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}"
docker inspect sub2api --format '{{json .NetworkSettings.Networks}}'
```

将查到的容器名与网络名填入 `.env`：

```env
BRIDGE_CONTAINER=sub2api-watchapay-bridge
SUB2_CONTAINER=sub2api
SUB2_PG_CONTAINER=sub2api-postgres
SUB2_PG_USER=sub2api
SUB2_PG_DB=sub2api
SUB2_DOCKER_NETWORK=<填你查到的实际网络名>
```

### 2. 生成强随机密钥

```bash
# 生成 3 个强随机密钥分别用于：PostgreSQL 只读角色密码、EasyPay PKEY、ADMIN_TOKEN
openssl rand -hex 20
openssl rand -hex 24
openssl rand -hex 24
```

填入 `.env` 中的 `SUB2_DSN`、`WP_SANDBOX_PKEY`、`WP_LIVE_PKEY`、`ADMIN_TOKEN`。

> **提示**：国内服务器构建镜像如果访问 PyPI 较慢，可以在 `.env` 中设置：
> ```env
> PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
> ```

---

## 三、创建最小权限 PostgreSQL 只读角色

```bash
chmod +x scripts/*.sh
./scripts/init_postgres_role.sh
```

预期输出包含：
```text
==> Verifying least-privilege grants (expected: t|f)
t|f
```
- `t` 表示该角色对 `payment_orders` 有 `SELECT` 权限；
- `f` 表示该角色对 `users` 等敏感表**无任何权限**。

---

## 四、启动桥接容器与自检

```bash
mkdir -p data
sudo chown -R 10001:10001 data
chmod 700 data

docker compose up -d --build
docker ps --filter name=sub2api-watchapay-bridge
```

运行内置自检命令：

```bash
# 校验配置并打印脱敏后的公开档位 JSON
docker exec sub2api-watchapay-bridge python -m bridge.main --check-config

# 验证 Sub2API 容器内网访问桥接健康端点
docker exec sub2api sh -c "wget -qO- http://watchapay-bridge:8080/health || curl -s http://watchapay-bridge:8080/health"

# 如已配置邮箱通知，发送一封 SMTP 测试邮件
docker exec sub2api-watchapay-bridge python -m bridge.main --test-mail
```

---

## 五、向 Sub2API 注册支付渠道实例

```bash
./scripts/configure_sub2.sh
```

> 如果你的 Sub2API 容器环境变量中没有 `ADMIN_EMAIL` / `ADMIN_PASSWORD`（例如改过后台密码），可临时通过环境变量传入：
> ```bash
> SUB2_ADMIN_EMAIL="admin@example.com" SUB2_ADMIN_PASSWORD="your-password" ./scripts/configure_sub2.sh
> ```

脚本会自动把桥接中的 `tiers_cny` 最小值与最大值同步到 Sub2API 渠道的 `singleMin` / `singleMax` 限额中。

---

## 六、沙盒闭环验收（强烈推荐）

在开放真实收款前，用沙箱验证整条链路（含 Sub2API `ConfirmNotification` 同步回查与爱猹收幂等核销）：

```bash
# 1. 给测试用户（默认 USER_ID=1）插入一笔 1 元 PENDING 订单并生成沙箱二维码
USER_ID=1 AMOUNT=1.00 ./scripts/sandbox_new_order.sh

# 2. 用浏览器或沙箱工具打开输出的 PAYURL 完成模拟支付
# 3. 等待 8 秒（或手动触发一次对账）后查询入账与核销状态
USER_ID=1 ./scripts/sandbox_status.sh
```

验收通过标准：
- `bridge status` 中该订单状态变为 **`consumed`**；
- Sub2API `payment_orders` 表中状态变为 **`COMPLETED`** 且 `completed = t`；
- 测试用户的 `users.balance` 精确增加了 `1.00`；
- 如设置了 `ADMIN_NOTIFY_MODES=live,sandbox`，管理员邮箱收到沙箱测试收款卡片。

---

## 七、切换上线

```bash
# 关闭沙箱，开启正式环境
./scripts/toggle_provider.sh sandbox off
./scripts/toggle_provider.sh live on
```

并在 Sub2API 管理后台确认全局支付开关已开启（支付方式包含支付宝）。

---

## 八、日常运维常用命令

```bash
# 查看订单统计、孤儿额度与最近 20 笔订单（使用 Header 鉴权，不在 URL 暴露令牌）
TOKEN=$(grep -m1 '^ADMIN_TOKEN=' .env | cut -d= -f2-)
docker exec -e ADMIN_TOKEN="$TOKEN" sub2api-watchapay-bridge python -c "
import os, urllib.request
req = urllib.request.Request('http://127.0.0.1:8080/admin/state?limit=20', headers={'Authorization': 'Bearer ' + os.environ['ADMIN_TOKEN']})
print(urllib.request.urlopen(req, timeout=10).read().decode())
"

# 手动立即触发一次对账
docker exec -e ADMIN_TOKEN="$TOKEN" sub2api-watchapay-bridge python -c "
import os, urllib.request
req = urllib.request.Request('http://127.0.0.1:8080/admin/reconcile', data=b'', method='POST', headers={'Authorization': 'Bearer ' + os.environ['ADMIN_TOKEN']})
print(urllib.request.urlopen(req, timeout=20).read().decode())
"

# 查看实时日志
docker logs -f --tail 100 sub2api-watchapay-bridge
```
