# 异步管理员邮件通知配置指南

`bridge/mailer.py` 内置了一套**异步、非阻塞、故障隔离**的 SMTP 邮件通知引擎，用于向站点管理员实时推送：

1. **实时收款到账通知**：客户通过爱猹收支付并自动入账 Sub2API 后触发，包含到账金额、支付方式、客户邮箱/昵称、用户标识、订单号、核销状态与本地时间。
2. **未归属孤儿额度告警**：当系统在爱猹收检测到用户仍有已付额度，但无对应待支付 Sub2API 订单时（例如买家在订单过期后晚付款），自动发送去重告警邮件，避免漏单客诉。

<p align="center">
  <img src="images/email-preview.png" alt="Email Preview" width="100%" />
</p>

---

## 一、设计保障

- **绝不阻塞资金主链路**：所有发信请求进入长度上限为 `256` 的内存队列，由单一守护线程异步发送，严格遵守容器 `pids_limit: 64` 限制。即使 SMTP 服务器超时或宕机，Sub2API 入账和爱猹收核销完全不受影响。
- **幂等去重**：每笔订单以 `admin_mail:<out_trade_no>` 写入 SQLite `kv` 表去重，即使爱猹收核销经历多次重试，同一笔收款也只发一次通知邮件；孤儿告警按 `(mode, entitlement_id, user_id, leftover_units)` 去重，核销清零后自动解除标记。
- **HTML + 纯文本双格式**：默认发送 `multipart/alternative` 邮件（现代邮箱展示响应式卡片，纯文本客户端自动降级显示），且所有来自外部的昵称、邮箱、商品名均经过 `html.escape()` 严格转义。
- **凭证安全脱敏**：SMTP 密码在所有错误日志、异常回调和 SQLite 投递记录中都会自动替换为 `<REDACTED>`；`/tiers` 和 `/admin/state` 公开配置仅暴露 `recipient_count`，永不返回收件人邮箱或发件账号。

---

## 二、环境变量说明

| 变量名 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `ADMIN_NOTIFY_EMAIL` | 启用必填 | 空（禁用） | 管理员收件箱，支持英文逗号分隔多个地址 |
| `SITE_NAME` | 否 | `Sub2API` | 显示在邮件标题与卡片顶部的站点名称 |
| `SMTP_HOST` | 启用必填 | 空 | SMTP 服务器地址 |
| `SMTP_PORT` | 否 | `587` | SMTP 端口（`465` 自动推断为 `ssl`，`587` 为 `starttls`） |
| `SMTP_TLS_MODE` | 否 | 自动 | 可选 `ssl` / `starttls` / `none` |
| `SMTP_USERNAME` | 否 | 空 | SMTP 登录账号 |
| `SMTP_PASSWORD` | 否 | 空 | SMTP 密码或应用专用授权码 |
| `SMTP_FROM` | 否 | 同 `SMTP_USERNAME` | 发件人邮箱地址 |
| `SMTP_FROM_NAME` | 否 | 同 `SITE_NAME` | 发件人显示昵称 |
| `ADMIN_NOTIFY_MODES` | 否 | `live` | 触发邮件的环境列表（如 `live` 或 `live,sandbox`） |
| `SMTP_HTML` | 否 | `true` | 是否附带 HTML 精美收款卡片（`false` 仅发送纯文本） |
| `ADMIN_ALERT_ORPHAN` | 否 | `true` | 发现未归属已付额度时是否发送异常告警邮件 |
| `SMTP_MAX_ATTEMPTS` | 否 | `3` | 单封邮件发送失败时的最大重试次数（带线性退避） |
| `MAIL_TIMEZONE_OFFSET` | 否 | `8` | 邮件中时间展示的 UTC 时区偏移小时数（`8` 为北京时间） |
| `MAIL_TIMEZONE_LABEL` | 否 | `北京时间` | 时间后缀文字（偏移非 8 时默认 `UTC+X`） |

---

## 三、常见邮箱服务商配置速查

### 1. QQ 邮箱 / Foxmail（推荐国内个人站长）

> 需先在 QQ 邮箱网页版：**设置 → 账号 → POP3/IMAP/SMTP 服务** 中开启 SMTP 并生成 **16 位授权码**（不要填 QQ 登录密码）。

```env
SMTP_HOST=smtp.qq.com
SMTP_PORT=465
SMTP_TLS_MODE=ssl
SMTP_USERNAME=your-bot@qq.com
SMTP_PASSWORD=你的16位QQ邮箱授权码
SMTP_FROM=your-bot@qq.com
SMTP_FROM_NAME=Sub2API 支付通知
```

### 2. 网易 163 / 126 邮箱

```env
SMTP_HOST=smtp.163.com
SMTP_PORT=465
SMTP_TLS_MODE=ssl
SMTP_USERNAME=your-bot@163.com
SMTP_PASSWORD=你的网易邮箱客户端授权密码
SMTP_FROM=your-bot@163.com
```

### 3. Gmail（需开启两步验证并创建 App Password）

```env
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_TLS_MODE=starttls
SMTP_USERNAME=your-bot@gmail.com
SMTP_PASSWORD=你的16位Google应用专用密码
SMTP_FROM=your-bot@gmail.com
```

### 4. Resend / 企业邮箱 / 飞书邮箱

以 Resend SMTP 为例：

```env
SMTP_HOST=smtp.resend.com
SMTP_PORT=465
SMTP_TLS_MODE=ssl
SMTP_USERNAME=resend
SMTP_PASSWORD=re_你的Resend_API_Key
SMTP_FROM=notify@your-verified-domain.example.com
```

---

## 四、一键测试邮件配置

修改 `.env` 并重启容器（`docker compose up -d`）后，可用任一方式立即测试：

### 方式 A：CLI 命令行测试（推荐）

```bash
docker exec sub2api-watchapay-bridge python -m bridge.main --test-mail
```

成功时会打印：
```text
OK: sent test mail to 1 recipient(s) — [Sub2API 通知测试] 管理员收款邮件通知已启用
```

### 方式 B：通过运维 HTTP 接口测试

```bash
TOKEN=$(grep -m1 '^ADMIN_TOKEN=' .env | cut -d= -f2-)
docker exec -e ADMIN_TOKEN="$TOKEN" sub2api-watchapay-bridge python -c "
import os, urllib.request
req = urllib.request.Request(
    'http://127.0.0.1:8080/admin/test-mail',
    data=b'',
    method='POST',
    headers={'Authorization': 'Bearer ' + os.environ['ADMIN_TOKEN']},
)
print(urllib.request.urlopen(req, timeout=15).read().decode())
"
```

---

## 五、排查邮件发送状态

在 `GET /admin/state` 返回的每个订单对象中，包含 `mail_status` 字段：

- `sent:<timestamp>:sent` — 邮件已成功送达 SMTP 服务器
- `queued:<timestamp>` — 正在异步队列中等待发送
- `failed:<timestamp>:<已脱敏错误原因>` — 重试后仍失败（可检查授权码、端口或防火墙 465/587 出站限制）
- 空字符串 — 该订单环境不在 `ADMIN_NOTIFY_MODES` 范围内，或尚未完成入账
