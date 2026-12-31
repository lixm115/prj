#!/usr/bin/env bash
# 本机刷新 WorkBuddy token 并写入 GitHub 仓库 Secret（WORKBUDDY_TOKEN）
# 用法：
#   bash scripts/refresh_token.sh                    # 在当前 git 仓库写入 secret
#   bash scripts/refresh_token.sh lixm115/prj        # 指定仓库
#
# 安全约束：
#   - token 只在内存与 600 权限临时文件中流转，绝不打印、绝不写入仓库文件
#   - 解释器路径全部用 command -v 动态获取，不硬编码版本号

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ARG="${1:-}"

PY="$(command -v python3 || command -v python || true)"
NODE="$(command -v node || true)"
GH="$(command -v gh || true)"
# 用户级 PATH 尚未在当前会话刷新时，回退到本机 gh 安装目录
if [ -z "$GH" ] && [ -x "$HOME/.workbuddy/gh-cli/bin/gh.exe" ]; then
  GH="$HOME/.workbuddy/gh-cli/bin/gh.exe"
fi

[ -n "$PY" ] || { echo "ERROR: 未找到 python/python3" >&2; exit 1; }
[ -n "$NODE" ] || { echo "ERROR: 未找到 node（WorkBuddy 自带 node 也可加入 PATH）" >&2; exit 1; }
[ -n "$GH" ] || { echo "ERROR: 未找到 gh，请先安装并登录 GitHub CLI" >&2; exit 1; }

# 1) 从本机登录态提取 at-rest 构建密钥（不打印 token）
AT_REST_KEY="$("$PY" "$SCRIPT_DIR/extract_at_rest_key.py")"
[ -n "$AT_REST_KEY" ] || { echo "ERROR: 无法读取本地加密密钥" >&2; exit 1; }

# 2) 解密出 accessToken，写入仅当前用户可读的临时文件
TMP_TOKEN="$(mktemp)"
trap 'rm -f "$TMP_TOKEN"' EXIT
chmod 600 "$TMP_TOKEN"
WORKBUDDY_AT_REST_SECRET_KEY="$AT_REST_KEY" \
  "$NODE" "$SCRIPT_DIR/decrypt_token.js" > "$TMP_TOKEN"

[ -s "$TMP_TOKEN" ] || { echo "ERROR: token 为空，请确认客户端已登录" >&2; exit 1; }

# 3) 写入 GitHub Secret（stdin 重定向，token 不进命令行、不进日志）
if [ -n "$REPO_ARG" ]; then
  "$GH" secret set WORKBUDDY_TOKEN --repo "$REPO_ARG" < "$TMP_TOKEN"
else
  "$GH" secret set WORKBUDDY_TOKEN < "$TMP_TOKEN"
fi

echo "OK: WORKBUDDY_TOKEN 已更新（token 未显示、未写入仓库文件）"
