#!/bin/bash
# mldonkey 下载完成回调：只「通知」后端把完成文件入队上传，不搬动文件。
#
# 背景（2026-12-18 修复）：旧脚本靠 $TEMPNAME/$1 定位文件再 mv 到 done 目录，
# 但 file_completed_cmd 被调用时 mldonkey 已完成 commit——文件已经按
# shared_directories 的 strategy=incoming_files 规则落到 incoming/files，
# temp 下原路径不存在，于是 [ -f "$SRC" ] 判假、脚本静默 exit 0，
# 既不搬文件也不通知后端，自动上传路径等于从未生效（只能靠 8 小时兜底扫描）。
#
# 现在的做法：用 $FILENAME 拼出 commit 后的真实路径（incoming/files 固定，
# 由 downloads.ini 的 shared_directories 决定），POST 给后端入队。
# 文件由后端上传 Telegram 后删除，下载器不再自己移动（见运维手册 §8.4）。

INCOMING="${ED2K_INCOMING_DIR:-/downloads/ed2k/incoming/files}"
BACKEND="${UP_BACKEND_URL:-http://backend:8000}"
SECRET="${UP_HOOK_SECRET:-}"

NAME="$FILENAME"
if [ -z "$NAME" ]; then
    # 极少数情况下只给了 $1（temp 下的名字），拿不到真实文件名就直接放弃，
    # 交给后端 8 小时兜底扫描处理。
    echo "on_complete: FILENAME empty, skipping" >&2
    exit 0
fi

TARGET="$INCOMING/$NAME"
if [ ! -f "$TARGET" ]; then
    echo "on_complete: $TARGET not found, skipping" >&2
    exit 0
fi

# 文件名可能含 " 或 \，直接塞进 JSON 会破坏报文，先转义再拼。
ESCAPED=$(printf '%s' "$TARGET" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')

# 通知后端；失败不影响下载器（后端会由定时扫描兜底）。
curl -s -m 15 -X POST "${BACKEND}/up/api/hooks/complete" \
    -H "Content-Type: application/json" \
    -H "X-Hook-Secret: ${SECRET}" \
    -d "{\"source\":\"ed2k\",\"id\":\"${ESCAPED}\"}" >/dev/null 2>&1 || true

exit 0
