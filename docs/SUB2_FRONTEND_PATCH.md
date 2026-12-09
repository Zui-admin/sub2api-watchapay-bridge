# Sub2API 充值页固定档位前端补丁指南（可选）

<p align="center">
  <img src="images/recharge-ui-preview.png" alt="Frontend Patch Preview" width="100%" />
</p>

## 为什么提供这个可选补丁？

Sub2API 默认的充值页面（`PaymentView`）包含：
1. 9 个预设快捷金额（`10 / 20 / 50 / 100 / 200 / 500 / 1000 / 2000 / 5000`）；
2. 一个允许输入任意金额的「自定义金额」输入框。

由于爱猹收（WatchaPay）采用**固定档位商品 SKU**，虽然桥接后端会对非法金额做强校验并返回中文友好提示（`当前仅支持 1 / 5 / 10 / 50 / 100 元固定档位`），但如果你希望用户在前端点选时“所见即所付”，可以使用 `scripts/patch_sub2_frontend.py` 对构建产物进行无痛微调。

> **说明**：此补丁完全可选。不应用补丁不影响支付核心链路与资金安全。

---

## 补丁功能

1. 将预设快捷金额替换为你的爱猹收实际档位（支持 `--tiers` 手动指定，或 `--from-bridge` 直接从运行中的桥接 `/tiers` 接口同步）。
2. 为每个档位按钮自动添加货币前缀 `¥`（可通过 `--currency-symbol` 自定义），并切换为自适应平衡网格布局。
3. 默认隐藏自定义金额输入框（传 `--keep-custom-amount` 可保留）。
4. 默认隐藏「订阅」页签并拦截 `?tab=subscription` 跳转，同时调整中文文案为「余额充值 / 选择充值档位」（如果你的站点同时售卖订阅套餐，请传 `--keep-subscription-tab` 保留）。
5. **支持幂等重复修改**：后续新增或调整档位时，可直接重新运行脚本覆盖为新档位，无需先还原。

---

## 使用方法

> 适用于通过 Nginx/宿主机卷挂载自定义静态资源目录部署 Sub2API 前端的场景（例如挂载目录 `/var/www/sub2api-assets`）。

### 1. 先干跑预演（不修改任何文件）

```bash
python3 scripts/patch_sub2_frontend.py /path/to/sub2api/assets \
  --tiers 1,5,10,50,100 \
  --backup \
  --dry-run
```

### 2. 确认匹配成功后正式应用

```bash
python3 scripts/patch_sub2_frontend.py /path/to/sub2api/assets \
  --tiers 1,5,10,50,100 \
  --backup
```

### 3. 如果你的站点同时使用“订阅套餐”功能

```bash
python3 scripts/patch_sub2_frontend.py /path/to/sub2api/assets \
  --tiers 10,20,50,100 \
  --keep-subscription-tab \
  --backup
```

### 4. 从运行中的桥接自动拉取档位

```bash
# 如将桥接 8080 端口绑定到了本机 127.0.0.1，或在同网络容器内执行：
python3 scripts/patch_sub2_frontend.py /path/to/sub2api/assets \
  --from-bridge http://127.0.0.1:8080/tiers \
  --mode live \
  --backup
```

---

## 回滚与 Sub2API 升级注意事项

- **回滚**：使用 `--backup` 时，脚本会在首次修改前生成 `<原文件名>.orig.bak`。将备份文件覆盖回原名即可 100% 还原。
- **升级 Sub2API**：升级 Sub2API 镜像并重新导出前端静态资源后，再次运行本脚本即可。若上游前端大幅重构导致正则模式变化，脚本会安全报错退出而**不会破坏原文件**，此时请提 Issue 或等待适配更新。
