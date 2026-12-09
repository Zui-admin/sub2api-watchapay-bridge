# 架构设计与资金安全机制深度解析

## 1. 为什么采用“EasyPay 协议适配 Sidecar”架构？

**爱猹收 (WatchaPay)** 面向开发者提供的是 **权益额度（Entitlement / Quota）API**，而非传统聚合支付的“按单回调 Webhook”模式：
- `POST /v1/entitlements/access`：查询某用户的剩余额度，并在需要购买时返回支付宝收银链接与二维码。
- `POST /v1/entitlements/consume`：按幂等键原子扣减用户已购额度。

而 **Sub2API v0.2.25+** 原生内置了 **EasyPay（彩虹易支付）** 通道。如果直接魔改 Sub2API Go 源码去硬编码爱猹收，每次上游更新镜像都需要重新解决代码冲突并重新编译。

通过独立 Sidecar `sub2api-watchapay-bridge` 在 Docker 内网模拟 EasyPay 协议：
- **对 Sub2API 零侵入**：官方镜像随升随用；
- **边界极度清晰**：桥接不持有 Sub2API 管理员密码，不直接修改用户余额，所有加款都走 Sub2API 自己的 Webhook 验签与入账事务；
- **进程级安全隔离**：只读根文件系统、无公网端口暴露、最小权限数据库只读角色。

---

## 2. 端到端时序图（含 `ConfirmNotification` 同步回查）

```mermaid
sequenceDiagram
    autonumber
    actor Buyer as 买家（浏览器/支付宝）
    participant Sub2 as Sub2API (:8080)
    participant PG as Sub2 PostgreSQL (只读)
    participant Bridge as watchapay-bridge (:8080)
    participant WP as 爱猹收 WatchaPay API
    participant Mail as SMTP 管理员邮箱

    Buyer->>Sub2: 选择固定档位创建充值订单
    Sub2->>Bridge: POST /mapi.php (EasyPay MD5 签名)
    Bridge->>PG: SELECT payment_orders 核验 user_id 与金额
    Bridge->>WP: POST /v1/entitlements/access (对应档位 SKU)
    WP-->>Bridge: 返回 purchase.url 与 qr_code_url
    Bridge-->>Sub2: 返回 qrcode (https://qr.alipay.com/xxx)
    Sub2-->>Buyer: 渲染二维码，买家支付宝扫码支付

    loop 每 8 秒单飞轮询对账
        Bridge->>WP: POST /v1/entitlements/access 查询 remaining
        WP-->>Bridge: remaining >= 订单所需 units
        Bridge->>Bridge: SQLite 状态流转 pending -> notifying
        Bridge->>Sub2: POST /api/v1/payment/webhook/easypay
        Note over Sub2,Bridge: Sub2API 同步回查验真
        Sub2->>Bridge: POST /api.php?act=order
        Bridge-->>Sub2: status=1, trade_status=TRADE_SUCCESS
        Sub2-->>Bridge: HTTP 200 "success"（余额已入账）
        Bridge->>Bridge: SQLite 状态流转 notifying -> notified
        Bridge->>WP: POST /v1/entitlements/consume (key=wp-订单号)
        WP-->>Bridge: HTTP 200（核销成功）
        Bridge->>Bridge: SQLite 状态流转 notified -> consumed
        Bridge-->>Mail: 异步队列发送 HTML 收款卡片
    end
```

---

## 3. 关键难点与防双花保证

### 3.1 解决 Sub2API v0.2.25+ `ConfirmNotification` 回查死锁

Sub2API 收到 EasyPay Webhook 后，不会盲信签名，而是**同步反向请求**支付网关的 `/api.php?act=order` 接口确认该笔订单确为 `TRADE_SUCCESS` 且 `status=1`，才会返回 `"success"`。

如果桥接在收到 `"success"` 后才把本地状态改成已支付，就会陷入死锁。因此本桥接引入过渡态 **`notifying`**：
1. 发回调前先将订单落盘为 `notifying`（`api.php?act=order` 对 `notifying / notified / consumed` 均返回 `TRADE_SUCCESS`）。
2. 若回调被 Sub2API 拒绝（返回非 `success` 或超时），立即回滚为 `pending`，**绝不核销爱猹收额度**。
3. 若进程恰在 `notifying` 期间意外崩溃，重启后下一轮对账会先查 Sub2API 数据库的权威状态：
   - Sub2API 已入账（`PAID` / `COMPLETED`）→ 直接晋升为 `notified` 并补做 `consume`，不重复回调；
   - Sub2API 未入账 → 安全回滚到 `pending`。

### 3.2 预留额度机制：彻底杜绝核销失败导致的“双花”

假设买家支付了 10 元，Sub2API 回调入账成功（订单进入 `notified`），但此时爱猹收网络抖动导致 `consume` 返回 `503`。
- 下一轮对账时，爱猹收 `remaining` 仍为 `10`；
- 桥接在计算可用余额前，会**严格扣除所有 `notified` 与 `notifying` 订单的 `reserved` 额度**：
  $$\text{available} = \text{remaining} - \sum_{o \in \{\text{notified}, \text{notifying}\}} \text{units}(o)$$
- 因此即使买家立刻又创建一笔未付款的 10 元订单，此时 `available = 10 - 10 = 0`，**绝不会**被误认领！
- 同时，`notified` 订单**永远不会被 `ORDER_TTL_HOURS` 过期窗口清理**，会持续以固定幂等键 `wp-<out_trade_no>` 重试 `consume`，直到拿到爱猹收 HTTP 200 才进入终态 `consumed`。

### 3.3 单飞对账锁与 Sub2API v0.2.28+ 过期订单自动补单核验

- **单飞对账锁（Single-Flight Lock）**：后台定时轮询线程与手动运维接口 `POST /admin/reconcile` 共享同一把 `threading.Lock`，确保任意时刻最多只有一轮对账在执行，消除并发竞态。
- **过期订单晚付款自动补单（`v2.0.1+`）**：Sub2API `v0.2.28`（PR #9258）移除了过期订单 5 分钟补单窗口，允许验签通过的晚到回调直接将 `EXPIRED` 订单恢复为 `PAID/COMPLETED`。本桥接默认 `SUB2_EXPIRED_GRACE_MINUTES=0`，并在对 `EXPIRED` 订单发完回调后**强制执行一次数据库状态回查（`_verify_sub2_credited`）**：
  - 数据库确认为 `PAID / RECHARGING / COMPLETED` → 安全推进至 `notified` 并核销爱猹收额度；
  - 数据库仍为 `EXPIRED`（常见于未升级的旧版 Sub2API `< 0.2.28`）→ 拒绝核销爱猹收额度，标记 `unmatched` 并发送孤儿额度告警邮件，保护买家资金零损失。

### 3.4 状态机全图

```mermaid
stateDiagram-v2
    [*] --> pending: mapi.php 下单成功
    pending --> notifying: 检测到可用额度，准备回调
    notifying --> pending: 回调失败（回滚，不扣额度）
    notifying --> notified: Sub2API 返回 success（或崩溃恢复确认已入账）
    notified --> consumed: WatchaPay consume 返回 HTTP 200
    pending --> unmatched: Sub2 订单已过期/不可入账（超宽限期）
    pending --> expired: 超过 ORDER_TTL_HOURS 轮询窗口
    consumed --> [*]
```

---

## 4. Plan B vs Plan A 对比

| 维度 | Plan B（推荐：`WP_*_TIER_ENTITLEMENTS`） | Plan A（旧版兼容：`WP_*_ENTITLEMENT`） |
| --- | --- | --- |
| SKU 组织方式 | 每个固定金额对应一个独立的爱猹收 Quota 权益 | 所有金额共用一个多档位 Quota 权益 |
| 支付宝错付风险 | **零风险**：收银页仅展示当前档位金额 | 存在买家在支付宝页改选其他档位的可能 |
| 非整数金额支持 | 支持（如 `9.9:ent_990:1`） | 仅支持整数元 |
| 额度扣减粒度 | 支持 1 点 = 1 元，或按次 `1` 单位扣减 | 固定 1 点 = 1 元 |
