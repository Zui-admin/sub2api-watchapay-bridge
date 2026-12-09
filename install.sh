#!/usr/bin/env bash
# =============================================================================
# sub2api-watchapay-bridge 一键交互式部署向导 (install.sh)
#
# 用法 1（远程一键安装）：
#   bash <(curl -fsSL https://raw.githubusercontent.com/Zui-admin/sub2api-watchapay-bridge/main/install.sh)
#
# 用法 2（克隆仓库后运行）：
#   ./install.sh
#
# 功能：
#   1. 自动探测宿主机上的 Sub2API 容器、PostgreSQL 容器与 Docker 网络名
#   2. 自动生成强随机内部密钥（数据库只读密码、EasyPay PKEY、ADMIN_TOKEN）
#   3. 支持三种接入方式：
#      - 爱猹收临时 Agent 凭证全自动建品 & 静默注入运行时 API Key
#      - 手动填入已有爱猹收 API Key 与档位权益映射
#      - 先完成基础部署与数据库/邮箱就绪，稍后再补爱猹收商户配置
#   4. 内置 QQ / 163 / Gmail / 自定义 SMTP 邮箱通知一键配置与实测发信
#   5. 自动初始化最小权限 PostgreSQL 只读角色、构建并启动容器、自动注册 Sub2API 支付渠道
# =============================================================================
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/Zui-admin/sub2api-watchapay-bridge.git}"
INSTALL_DIR="${INSTALL_DIR:-/opt/sub2api-watchapay-bridge}"

c_title() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
c_ok()    { printf '\033[32m✓ %s\033[0m\n' "$*"; }
c_warn()  { printf '\033[33m! %s\033[0m\n' "$*"; }
c_err()   { printf '\033[31m✗ %s\033[0m\n' "$*" >&2; }

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || { c_err "缺少依赖命令: $1，请先安装后重试"; exit 1; }
}

rand_hex() {
  local bytes="${1:-20}"
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex "$bytes"
  else
    python3 -c "import secrets; print(secrets.token_hex($bytes))"
  fi
}

prompt() {
  local label="$1" default="${2:-}" val=""
  if [ -n "$default" ]; then
    read -r -p "$label [$default]: " val </dev/tty
    printf '%s' "${val:-$default}"
  else
    read -r -p "$label: " val </dev/tty
    printf '%s' "$val"
  fi
}

prompt_secret() {
  local label="$1" val=""
  read -r -s -p "$label: " val </dev/tty
  echo >&2
  printf '%s' "$val"
}

echo "==================================================================="
echo "  sub2api-watchapay-bridge 一键部署向导"
echo "  Sub2API v0.2.28+ 爱猹收支付桥接与异步收款邮件通知"
echo "==================================================================="

need_cmd docker
need_cmd python3

# 1. Determine working directory (clone if invoked via curl | bash)
if [ -f "./compose.yaml" ] && [ -d "./bridge" ] && [ -d "./scripts" ]; then
  APP_DIR="$(pwd)"
  c_ok "检测到当前目录已是项目仓库: $APP_DIR"
else
  need_cmd git
  APP_DIR="$(prompt "安装目录" "$INSTALL_DIR")"
  if [ -d "$APP_DIR/.git" ]; then
    c_title "更新已有仓库: $APP_DIR"
    git -C "$APP_DIR" pull --ff-only
  else
    c_title "克隆仓库到: $APP_DIR"
    mkdir -p "$(dirname "$APP_DIR")"
    git clone --depth 1 "$REPO_URL" "$APP_DIR"
  fi
  cd "$APP_DIR"
fi

chmod +x scripts/*.sh scripts/*.py 2>/dev/null || true

# 2. Auto-detect Sub2API Docker topology
c_title "第 1 步：自动探测宿主机 Sub2API 容器环境"

DETECT_SUB2="$(docker ps --format '{{.Names}}' | grep -E '^sub2api$' | head -1 || docker ps --format '{{.Names}}' | grep -i 'sub2api' | grep -viE 'postgres|redis|bridge' | head -1 || echo 'sub2api')"
DETECT_PG="$(docker ps --format '{{.Names}}' | grep -E '^sub2api-postgres$' | head -1 || docker ps --format '{{.Names}}' | grep -i 'postgres' | head -1 || echo 'sub2api-postgres')"
DETECT_NET=""
if docker inspect "$DETECT_SUB2" >/dev/null 2>&1; then
  DETECT_NET="$(docker inspect "$DETECT_SUB2" --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' | awk '{print $1}')"
fi
DETECT_NET="${DETECT_NET:-sub2api_default}"
DETECT_PG_USER="$(docker exec "$DETECT_PG" printenv POSTGRES_USER 2>/dev/null || echo 'sub2api')"
DETECT_PG_DB="$(docker exec "$DETECT_PG" printenv POSTGRES_DB 2>/dev/null || echo 'sub2api')"

echo "  探测结果："
echo "    Sub2API 容器  : $DETECT_SUB2"
echo "    Postgres 容器 : $DETECT_PG (user=$DETECT_PG_USER, db=$DETECT_PG_DB)"
echo "    Docker 网络   : $DETECT_NET"

SUB2_CONTAINER="$(prompt "Sub2API 容器名" "$DETECT_SUB2")"
SUB2_PG_CONTAINER="$(prompt "PostgreSQL 容器名" "$DETECT_PG")"
SUB2_PG_USER="$(prompt "PostgreSQL 管理员用户名" "$DETECT_PG_USER")"
SUB2_PG_DB="$(prompt "PostgreSQL 数据库名" "$DETECT_PG_DB")"
SUB2_DOCKER_NETWORK="$(prompt "Sub2API 所在 Docker 网络名" "$DETECT_NET")"
BRIDGE_CONTAINER="$(prompt "本桥接容器名" "sub2api-watchapay-bridge")"

SITE_URL="$(prompt "你的 Sub2API 公网站点地址（如 https://api.example.com）" "https://your-sub2api-domain.example.com")"
SITE_URL="${SITE_URL%/}"
RETURN_URL="${SITE_URL}/payment/result"
SITE_NAME="$(prompt "站点显示名称（用于收款邮件标题）" "Sub2API")"
PIP_INDEX_URL="$(prompt "可选：国内 pip 加速源（海外机直接回车留空）" "https://pypi.tuna.tsinghua.edu.cn/simple")"

# 3. Auto-generate strong internal secrets
c_title "第 2 步：自动生成强随机内部通信密钥"
DB_READER_PW="$(rand_hex 20)"
WP_SANDBOX_PKEY="$(rand_hex 24)"
WP_LIVE_PKEY="$(rand_hex 24)"
ADMIN_TOKEN="$(rand_hex 24)"
SUB2_DSN="postgresql://bridge_watchapay_reader:${DB_READER_PW}@${SUB2_PG_CONTAINER}:5432/${SUB2_PG_DB}"
c_ok "已生成数据库只读密码、EasyPay 签名密钥与 ADMIN_TOKEN"

# 4. SMTP Email Notification Wizard (optional)
c_title "第 3 步：管理员异步邮件通知配置（可选）"
echo "  1) QQ 邮箱 / Foxmail（smtp.qq.com:465 SSL）"
echo "  2) 网易 163 邮箱（smtp.163.com:465 SSL）"
echo "  3) Gmail（smtp.gmail.com:587 STARTTLS）"
echo "  4) 自定义 SMTP 服务器"
echo "  5) 暂不配置邮件通知"
MAIL_CHOICE="$(prompt "请选择邮箱预设 [1-5]" "5")"

ADMIN_NOTIFY_EMAIL=""
SMTP_HOST=""
SMTP_PORT="465"
SMTP_TLS_MODE="ssl"
SMTP_USERNAME=""
SMTP_PASSWORD=""
SMTP_FROM=""

case "$MAIL_CHOICE" in
  1) SMTP_HOST="smtp.qq.com"; SMTP_PORT="465"; SMTP_TLS_MODE="ssl" ;;
  2) SMTP_HOST="smtp.163.com"; SMTP_PORT="465"; SMTP_TLS_MODE="ssl" ;;
  3) SMTP_HOST="smtp.gmail.com"; SMTP_PORT="587"; SMTP_TLS_MODE="starttls" ;;
  4)
    SMTP_HOST="$(prompt "SMTP 服务器地址" "")"
    SMTP_PORT="$(prompt "SMTP 端口" "465")"
    SMTP_TLS_MODE="$(prompt "TLS 模式 (ssl/starttls/none)" "ssl")"
    ;;
  *) SMTP_HOST="" ;;
esac

if [ -n "$SMTP_HOST" ]; then
  ADMIN_NOTIFY_EMAIL="$(prompt "接收收款通知的管理员邮箱（多个用逗号分隔）" "")"
  SMTP_USERNAME="$(prompt "发件箱 SMTP 登录账号" "$ADMIN_NOTIFY_EMAIL")"
  SMTP_PASSWORD="$(prompt_secret "发件箱 SMTP 授权码/密码（输入不回显）")"
  SMTP_FROM="$(prompt "发件人地址" "$SMTP_USERNAME")"
fi

# 5. WatchaPay configuration mode
c_title "第 4 步：爱猹收 (WatchaPay) 商户接入方式"
echo "  1) 全自动托管模式：使用爱猹收临时 Agent 凭证自动建品并静默注入 API Key（推荐）"
echo "  2) 手动填入模式：直接填入你已创建好的爱猹收 API Key 与档位权益映射"
echo "  3) 先完成部署框架：先初始化数据库角色和配置模板，稍后再填爱猹收密钥并启动"
WP_CHOICE="$(prompt "请选择接入方式 [1-3]" "1")"

WP_LIVE_PID="wp_live"
WP_LIVE_API_KEY="CHANGE_ME_FROM_WATCHAPAY_CONSOLE"
WP_LIVE_TIER_ENTITLEMENTS="1:ent_live_1:1,5:ent_live_5:5,10:ent_live_10:10,50:ent_live_50:50,100:ent_live_100:100"
WP_SANDBOX_PID="wp_sandbox"
WP_SANDBOX_API_KEY=""
WP_SANDBOX_TIER_ENTITLEMENTS=""
TIERS_CSV="1,5,10,50,100"
START_NOW="true"

if [ "$WP_CHOICE" = "2" ]; then
  WP_ENV_PICK="$(prompt "配置哪个环境？(live / sandbox / both)" "live")"
  if [ "$WP_ENV_PICK" = "live" ] || [ "$WP_ENV_PICK" = "both" ]; then
    WP_LIVE_API_KEY="$(prompt_secret "粘贴爱猹收正式环境 Server API Key（不回显）")"
    WP_LIVE_TIER_ENTITLEMENTS="$(prompt "正式环境档位映射（格式 1:ent_xxx:1,5:ent_yyy:5,...）" "$WP_LIVE_TIER_ENTITLEMENTS")"
  else
    WP_LIVE_PID=""
    WP_LIVE_API_KEY=""
    WP_LIVE_TIER_ENTITLEMENTS=""
  fi
  if [ "$WP_ENV_PICK" = "sandbox" ] || [ "$WP_ENV_PICK" = "both" ]; then
    WP_SANDBOX_API_KEY="$(prompt_secret "粘贴爱猹收沙箱环境 Server API Key（不回显）")"
    WP_SANDBOX_TIER_ENTITLEMENTS="$(prompt "沙箱环境档位映射（格式 1:ent_sbx_1:1,5:ent_sbx_5:5）" "1:ent_sbx_1:1,5:ent_sbx_5:5")"
  else
    WP_SANDBOX_PID=""
  fi
elif [ "$WP_CHOICE" = "1" ]; then
  TIERS_CSV="$(prompt "需要创建的固定充值档位（整数元，逗号分隔）" "1,5,10,50,100")"
  WP_SANDBOX_PID="wp_sandbox"
  WP_LIVE_PID="wp_live"
  WP_LIVE_API_KEY=""
  WP_LIVE_TIER_ENTITLEMENTS=""
elif [ "$WP_CHOICE" = "3" ]; then
  START_NOW="false"
  WP_SANDBOX_PID=""
fi

# 6. Write .env safely (chmod 600)
c_title "第 5 步：写入脱敏安全配置 .env（权限 600）"
if [ -f "$APP_DIR/.env" ]; then
  cp -a "$APP_DIR/.env" "$APP_DIR/.env.bak.$(date +%Y%m%d_%H%M%S)"
  c_warn "已备份原有 .env"
fi

umask 077
cat > "$APP_DIR/.env" <<EOF
# Generated by install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)
BRIDGE_CONTAINER=${BRIDGE_CONTAINER}
SUB2_CONTAINER=${SUB2_CONTAINER}
SUB2_PG_CONTAINER=${SUB2_PG_CONTAINER}
SUB2_PG_USER=${SUB2_PG_USER}
SUB2_PG_DB=${SUB2_PG_DB}
SUB2_DOCKER_NETWORK=${SUB2_DOCKER_NETWORK}
PIP_INDEX_URL=${PIP_INDEX_URL}
RETURN_URL=${RETURN_URL}

SUB2_DSN=${SUB2_DSN}
SUB2_NOTIFY_URL=http://${SUB2_CONTAINER}:8080/api/v1/payment/webhook/easypay
SUB2_FORCE_NOTIFY_URL=true
SUB2_EXPIRED_GRACE_MINUTES=0

WP_SANDBOX_PID=${WP_SANDBOX_PID}
WP_SANDBOX_PKEY=${WP_SANDBOX_PKEY}
WP_SANDBOX_API_KEY=${WP_SANDBOX_API_KEY}
WP_SANDBOX_API_BASE=https://pay.watcha.cn
WP_SANDBOX_CURRENCY=CNY
WP_SANDBOX_TIER_ENTITLEMENTS=${WP_SANDBOX_TIER_ENTITLEMENTS}

WP_LIVE_PID=${WP_LIVE_PID}
WP_LIVE_PKEY=${WP_LIVE_PKEY}
WP_LIVE_API_KEY=${WP_LIVE_API_KEY}
WP_LIVE_API_BASE=https://pay.watcha.cn
WP_LIVE_CURRENCY=CNY
WP_LIVE_TIER_ENTITLEMENTS=${WP_LIVE_TIER_ENTITLEMENTS}

USER_ID_PREFIX=sub2
WORK_INTERVAL_SECONDS=8
ORDER_TTL_HOURS=24
HTTP_TIMEOUT_SECONDS=12
ADMIN_TOKEN=${ADMIN_TOKEN}
LOG_LEVEL=INFO
PORT=8080

ADMIN_NOTIFY_EMAIL=${ADMIN_NOTIFY_EMAIL}
SITE_NAME=${SITE_NAME}
SMTP_HOST=${SMTP_HOST}
SMTP_PORT=${SMTP_PORT}
SMTP_TLS_MODE=${SMTP_TLS_MODE}
SMTP_USERNAME=${SMTP_USERNAME}
SMTP_PASSWORD=${SMTP_PASSWORD}
SMTP_FROM=${SMTP_FROM}
SMTP_FROM_NAME=${SITE_NAME} 支付通知
ADMIN_NOTIFY_MODES=live
SMTP_HTML=true
ADMIN_ALERT_ORPHAN=true
SMTP_MAX_ATTEMPTS=3
MAIL_TIMEZONE_OFFSET=8
EOF
chmod 600 "$APP_DIR/.env"
c_ok "配置文件已生成: $APP_DIR/.env"

# 7. Run WatchaPay Agent auto-bootstrap if Mode 1 selected
if [ "$WP_CHOICE" = "1" ]; then
  c_title "第 5.5 步：通过爱猹收临时 Agent 凭证自动建品并注入 API Key"
  echo "  请打开 https://pay.watcha.cn/console/account 创建一个临时 Agent 凭证。"
  AGENT_TOK="$(prompt_secret "粘贴临时 Agent 凭证（仅驻留内存，用完即丢，绝不落盘）")"
  if [ -n "$AGENT_TOK" ]; then
    BOOT_ENV="$(prompt "先初始化哪个环境？推荐先 sandbox 验证，或直接 live" "sandbox")"
    EXTRA_FLAGS=()
    if [ "$BOOT_ENV" = "live" ]; then
      ACT_CONFIRM="$(prompt "若正式环境尚未开通，是否自动确认开通正式环境？(y/N)" "N")"
      if [[ "$ACT_CONFIRM" =~ ^[Yy]$ ]]; then
        EXTRA_FLAGS+=(--activate-live)
      fi
      # Clear unused sandbox pid if only live configured
      sed -i 's/^WP_SANDBOX_PID=.*/WP_SANDBOX_PID=/' "$APP_DIR/.env"
    else
      sed -i 's/^WP_LIVE_PID=.*/WP_LIVE_PID=/' "$APP_DIR/.env"
    fi
    WATCHAPAY_AGENT_TOKEN="$AGENT_TOK" python3 "$APP_DIR/scripts/watchapay_bootstrap.py" \
      --env "$BOOT_ENV" \
      --tiers "$TIERS_CSV" \
      --app-name "${SITE_NAME} 余额充值" \
      --app-url "$SITE_URL" \
      --env-file "$APP_DIR/.env" \
      "${EXTRA_FLAGS[@]}"
    unset AGENT_TOK
  else
    c_warn "未输入 Agent 凭证，跳过自动建品；稍后可手动运行 scripts/watchapay_bootstrap.py"
    START_NOW="false"
  fi
fi

# 8. Initialize least-privilege PostgreSQL read-only role
c_title "第 6 步：初始化 Sub2API PostgreSQL 最小权限只读角色"
"$APP_DIR/scripts/init_postgres_role.sh" "$APP_DIR/.env"

# 9. Prepare SQLite data directory
mkdir -p "$APP_DIR/data"
chown -R 10001:10001 "$APP_DIR/data" 2>/dev/null || true
chmod 700 "$APP_DIR/data"

if [ "$START_NOW" != "true" ]; then
  echo
  c_warn "基础环境与数据库只读角色已全部就绪！"
  echo "接下来只需二选一完成爱猹收商户接入："
  echo "  • 自动建品：python3 $APP_DIR/scripts/watchapay_bootstrap.py --env sandbox --tiers 1,5,10,50,100 --env-file $APP_DIR/.env"
  echo "  • 手动填写：编辑 $APP_DIR/.env 填入 WP_LIVE_API_KEY 与 WP_LIVE_TIER_ENTITLEMENTS"
  echo "然后执行："
  echo "  cd $APP_DIR && docker compose up -d --build && ./scripts/configure_sub2.sh"
  exit 0
fi

# 10. Build & start container
c_title "第 7 步：构建并启动桥接容器"
cd "$APP_DIR"
docker compose up -d --build

READY=0
for i in $(seq 1 25); do
  sleep 2
  if out="$(docker exec "$BRIDGE_CONTAINER" python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).read().decode())" 2>/dev/null)"; then
    c_ok "桥接容器健康就绪: $out"
    READY=1
    break
  fi
done
if [ "$READY" != "1" ]; then
  c_err "容器启动未就绪，请检查日志：docker logs --tail 50 $BRIDGE_CONTAINER"
  exit 1
fi

docker exec "$BRIDGE_CONTAINER" python -m bridge.main --check-config

if [ -n "$SMTP_HOST" ] && [ -n "$ADMIN_NOTIFY_EMAIL" ]; then
  c_title "第 8 步：发送管理员测试邮件"
  docker exec "$BRIDGE_CONTAINER" python -m bridge.main --test-mail || c_warn "测试邮件发送失败，请检查 SMTP 授权码与端口后重试"
fi

c_title "第 9 步：自动向 Sub2API 注册易支付渠道实例"
if "$APP_DIR/scripts/configure_sub2.sh" "$APP_DIR/.env"; then
  c_ok "Sub2API 支付渠道已注册完成（新建渠道默认处于关闭状态以保安全）"
else
  c_warn "未能自动登录 Sub2API 管理接口，可稍后手动执行：SUB2_ADMIN_EMAIL=... SUB2_ADMIN_PASSWORD=... ./scripts/configure_sub2.sh"
fi

echo
echo "==================================================================="
c_ok "一键部署完成！后续推荐操作："
echo "  1. 若上面输出了爱猹收档位配置链接，请先在浏览器完成档位定价与支付宝签约"
echo "  2. 沙箱闭环验收：USER_ID=1 AMOUNT=1.00 ./scripts/sandbox_new_order.sh"
echo "  3. 切换正式上线：./scripts/toggle_provider.sh live on"
echo "==================================================================="
