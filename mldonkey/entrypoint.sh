#!/bin/bash
# mldonkey 启动脚本：生成/修补配置 → 后台运行 mlnet（3.1.6 已移除 -daemon 参数）
set -e

HOME_DIR=/var/lib/mldonkey
INCOMING=/downloads/ed2k/incoming/files
TEMP_DIR=/downloads/ed2k/incoming/temp
DONE_DIR=/downloads/ed2k/done

mkdir -p "$HOME_DIR" "$INCOMING" "$TEMP_DIR" "$DONE_DIR" "$(dirname "$INCOMING")/directories"
chmod 777 "$DONE_DIR" 2>/dev/null || true
# ed2k 客户端端口固定 4662（mldonkey 默认 7633，会和端口映射/防火墙对不上）
if [ -f "$HOME_DIR/donkey.ini" ]; then
    sed -i -E 's|^[[:space:]]*port[[:space:]]*=.*|port = 4662|' "$HOME_DIR/donkey.ini"
fi

chown -R mldonkey:mldonkey "$HOME_DIR" /downloads/ed2k 2>/dev/null || true

start_core() {
    runuser -u mldonkey -- sh -c "cd $HOME_DIR && nohup /usr/bin/mlnet > $HOME_DIR/mlnet.log 2>&1 &"
}

if [ ! -f "$HOME_DIR/downloads.ini" ]; then
    echo "[entrypoint] generating default config..."
    start_core
    for i in $(seq 1 40); do
        [ -f "$HOME_DIR/downloads.ini" ] && break
        sleep 1
    done
    sleep 2
    pkill -u mldonkey mlnet 2>/dev/null || true
    sleep 1
fi

set_array_opt() {
    # 数组型选项（如 allowed_ips = [ "a"; "b";]）可能跨多行，必须整块替换
    key="$1"; value="$2"
    awk -v key="$key" -v val="$3" '
      index($0, key " =") == 1 { print val; skip=1; next }
      skip && /\]/ { skip=0; next }
      skip { next }
      { print }
    ' "$HOME_DIR/downloads.ini" > "$HOME_DIR/downloads.ini.new" \
      && mv "$HOME_DIR/downloads.ini.new" "$HOME_DIR/downloads.ini"
}

set_opt() {
    key="$1"; value="$2"
    if grep -qE "^[[:space:]]*${key}[[:space:]]*=" "$HOME_DIR/downloads.ini"; then
        sed -i -E "s|^[[:space:]]*${key}[[:space:]]*=.*|${key} = ${value}|" "$HOME_DIR/downloads.ini"
    else
        printf '\n%s = %s\n' "$key" "$value" >> "$HOME_DIR/downloads.ini"
    fi
}

set_opt http_port 4080
set_opt http_root_url '"/mldonkey/"'
set_opt telnet_port 4000
set_opt port 4662
set_opt incoming_directory "\"$INCOMING\""
set_opt temp_directory "\"$TEMP_DIR\""
set_opt enable_kademlia true
set_opt enable_servers true
set_array_opt allowed_ips '[ "0.0.0.0/0" ]'
set_opt max_hard_download_rate 0
set_opt max_hard_upload_rate 0
set_opt max_hard_upload_rate 10
set_opt max_hard_upload_rate_2 10
set_opt max_concurrent_downloads 5
# auto_commit=true：完成文件自动进 incoming_files，由后端统一扫描上传
set_opt auto_commit true
# 磁盘满时暂停下载而不是退出核心（2026-12-10 事故）
set_opt hdd_coredir_stop_core false
set_opt hdd_temp_stop_core false
set_opt hdd_temp_minfree 3000
set_opt hdd_coredir_minfree 500

# A2: shared_directories absolute
# auto_commit=true 时，完成文件 commit 到 shared_directories 中 strategy=incoming_files
# 的目录。该 dirname 相对 HOME_DIR，会落到 mldonkey_data 卷，而后端只挂 downloads，
# 扫不到 -> 完成文件只增不减把盘写满（2026-12-10 事故）。
# 改成 downloads 卷下的绝对路径，让「下载(temp) -> 完成 -> 上传 -> 删除」同卷闭环。
# 注意：镜像里没有 python3，只能用 sed/awk。
patch_shared_directories() {
    local ini="$HOME_DIR/downloads.ini"
    local base
    base="$(dirname "$INCOMING")"
    [ -f "$ini" ] || return 0
    grep -q 'dirname = "incoming/files"' "$ini" 2>/dev/null || {
        echo "[entrypoint] shared_directories already absolute"
        return 0
    }
    sed -i -e "s|dirname = \"incoming/files\"|dirname = \"$base/files\"|g" \
           -e "s|dirname = \"incoming/directories\"|dirname = \"$base/directories\"|g" "$ini"
    echo "[entrypoint] shared_directories -> absolute: $base"
}

patch_shared_directories

chown -R mldonkey:mldonkey "$HOME_DIR" "$INCOMING" "$TEMP_DIR" 2>/dev/null || true

echo "[entrypoint] starting mlnet..."
start_core
sleep 5
if ! pgrep -u mldonkey mlnet >/dev/null 2>&1; then
    echo "[entrypoint] mlnet not running, log:"
    tail -30 "$HOME_DIR/mlnet.log" || true
    exit 1
fi
echo "[entrypoint] mlnet running"

# ---------------------------------------------------------------
# 服务器列表维护
# 容器里已装 curl（Dockerfile）。之前缺 curl，导致 servers 请求静默失败，
# server.met 从未更新，服务器逐个掉光 -> 找不到源（2026-12-09 事故）。
# ---------------------------------------------------------------
MLD_STATE=/var/lib/mldonkey
SUB="http://127.0.0.1:4080/mldonkey/submit"

mld_cmd() {
    curl -s -m 25 --get --data-urlencode "q=$1" "$SUB" >/dev/null 2>&1 || true
}

refresh_servers() {
    for url in \
        "https://upd.emule-security.org/server.met" \
        "http://emulefans.com/server.met" \
        "http://www.gruk.org/server.met.gz"; do
        out="$MLD_STATE/server-refresh.met"
        if curl -fsSL -m 30 -A "MLdonkey/3.1.6" -o "$out" "$url" 2>/dev/null; then
            sz=$(wc -c < "$out" 2>/dev/null || echo 0)
            if [ "$sz" -gt 200 ]; then
                mld_cmd "servers $out"
                sleep 2
                mld_cmd "c 1"; mld_cmd "c 2"; mld_cmd "c 3"
                echo "[entrypoint] server list loaded from $url (${sz}B)"
                return 0
            fi
        fi
    done
    echo "[entrypoint] WARN: all server.met sources failed"
    return 1
}

# 等 http 接口就绪（最多 60 秒）
for i in $(seq 1 30); do
    if curl -s -m 3 -o /dev/null "http://127.0.0.1:4080/mldonkey/submit?q=vd"; then
        break
    fi
    sleep 2
done

refresh_servers

# 后台自愈：每 10 分钟检查，服务器太少就重拉列表，否则主动重连
(
  while true; do
    sleep 600
    n=0
    if [ -f "$MLD_STATE/servers.ini" ]; then
      n=$(grep -c 'server_addr' "$MLD_STATE/servers.ini" 2>/dev/null || echo 0)
    fi
    if [ "${n:-0}" -lt 5 ]; then
      echo "[entrypoint] server list low ($n), refreshing"
      refresh_servers
    else
      mld_cmd "c 1"; mld_cmd "c 2"; mld_cmd "c 3"; mld_cmd "c 4"; mld_cmd "c 5"
    fi
  done
) &

echo "[entrypoint] server list maintenance started"

tail -f /dev/null
