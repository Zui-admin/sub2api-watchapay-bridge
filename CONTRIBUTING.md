# 贡献指南 (Contributing)

感谢你对 `sub2api-watchapay-bridge` 的关注与贡献！

## 开发环境要求

- Python 3.11 或 3.12（运行离线测试无需安装第三方依赖，全部使用标准库 `unittest`）
- Docker（可选，用于构建镜像与本地联调）

## 提交代码前请确认

1. **确保测试全部通过**：
   ```bash
   python -m compileall -q bridge scripts tests
   python -m unittest discover -s tests -v
   ```
2. **严禁提交任何敏感信息**：切勿在代码、文档、截图或测试中夹带真实域名、公网 IP、商户密钥、SMTP 授权码、数据库密码或真实客户邮箱。请统一使用 `example.com`、`CHANGE_ME_*` 等标准占位符。
3. **保持最小依赖与容器加固**：核心 `bridge/` 尽量保持仅依赖标准库 + `psycopg`，确保非 root 只读容器与 `pids_limit: 64` 稳定运行。
4. **补充单元测试**：任何新功能或缺陷修复都请附带对应的 `unittest` 用例（特别是涉及资金状态机、幂等核销、安全验签与脱敏逻辑的改动）。

## 提交规范

推荐使用清晰的约定式提交前缀：
- `feat:` 新功能
- `fix:` 缺陷修复
- `security:` 安全加固
- `docs:` 文档与配图改进
- `test:` 测试补充
- `chore:` 构建/CI/依赖维护
