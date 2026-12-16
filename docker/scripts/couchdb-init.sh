#!/usr/bin/env bash
# 一次性初始化容器：只负责服务层（单节点、认证挑战头、CORS、大小限制），不建业务库。
# 业务库与同步账号由宿主机 opslib.deploy 幂等初始化。
# 连续运行两次均应退出 0；第二次不再发建节点请求。本脚本尚未在真实主机上验证。
set -euo pipefail

: "${COUCHDB_USER:?missing COUCHDB_USER}"
: "${COUCHDB_PASSWORD:?missing COUCHDB_PASSWORD}"
BASE="http://couchdb:5984"
AUTH=(-u "${COUCHDB_USER}:${COUCHDB_PASSWORD}")

log() { printf 'couchdb-init: %s\n' "$*" >&2; }

wait_ready() {
  local i
  for i in $(seq 1 60); do
    if curl -fsS "${AUTH[@]}" "${BASE}/_up" >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  log "CouchDB 未在 120 秒内就绪"
  return 1
}

json_field() { # $1=json $2=key
  printf '%s' "$1" | sed -n "s/.*\"$2\"[[:space:]]*:[[:space:]]*\"\{0,1\}\([^\",}]*\)\"\{0,1\}.*/\1/p" | head -n 1
}

header_value() { # $1=完整响应头文本 $2=头名 → 第一条同名头的值（去首尾空白）
  printf '%s\n' "$1" | awk -v want="$2" '
    {
      line = tolower($0)
      if (index(line, tolower(want) ":") == 1) {
        sub(/^[^:]*:[ \t]*/, "")
        sub(/[ \t]+$/, "")
        print
        exit
      }
    }'
}

header_tokens() { # $1=完整响应头文本 $2=头名 → 每行一个去首尾空白的小写 token
  header_value "$1" "$2" | tr ',' '\n' | tr 'A-Z' 'a-z' \
    | sed 's/^[[:space:]]*//; s/[[:space:]]*$//' | sed '/^$/d' | sort -u
}

wait_ready

setup="$(curl -fsS "${AUTH[@]}" "${BASE}/_cluster_setup")"
state="$(json_field "${setup}" state)"
if [ "${state}" = "single_node_enabled" ]; then
  log "已是单节点，跳过建节点"
elif [ "${ALLOW_ENABLE_SINGLE_NODE:-0}" = "1" ]; then
  log "按本次许可执行一次 enable_single_node"
  curl -fsS -X POST "${AUTH[@]}" -H 'Content-Type: application/json' \
    -d '{"action":"enable_single_node","bind_address":"0.0.0.0","username":"'"${COUCHDB_USER}"'","password":"'"${COUCHDB_PASSWORD}"'"}' \
    "${BASE}/_cluster_setup" >/dev/null
  setup="$(curl -fsS "${AUTH[@]}" "${BASE}/_cluster_setup")"
  [ "$(json_field "${setup}" state)" = "single_node_enabled" ] || { log "建节点后状态仍不是 single_node_enabled"; exit 1; }
else
  log "拓扑不是单节点且未获得本次建节点许可，保留现场并退出"
  exit 1
fi

# 匿名请求必须返回 401，且带 WWW-Authenticate 挑战头。
code="$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/")"
[ "${code}" = "401" ] || { log "匿名 GET / 返回 ${code}，应为 401"; exit 1; }
# 真实 HTTP 响应头以 CRLF 结尾，先去掉 CR 再做行首行尾锚定匹配。
anon_headers="$(curl -sS -D - -o /dev/null "${BASE}/" | tr -d '\r')"
grep -qi '^www-authenticate:' <<<"${anon_headers}" || { log "缺少 WWW-Authenticate 挑战头"; exit 1; }

# CORS 预检：Obsidian 三个 Origin、204 状态、精确 Origin、完整方法与请求头。
for origin in app://obsidian.md capacitor://localhost http://localhost; do
  preflight="$(curl -sS -o /dev/null -D - -w '\n%{http_code}' -X OPTIONS "${BASE}/_all_dbs" \
    -H "Origin: ${origin}" -H 'Access-Control-Request-Method: POST' \
    -H 'Access-Control-Request-Headers: authorization, content-type' | tr -d '\r')"
  preflight_code="${preflight##*$'\n'}"
  headers="${preflight%$'\n'*}"
  [ "${preflight_code}" = "204" ] || { log "CORS 预检返回 ${preflight_code}，应为 204"; exit 1; }
  [ "$(header_value "${headers}" 'access-control-allow-origin')" = "${origin}" ] \
    || { log "CORS 源未放行：${origin}"; exit 1; }
  [ "$(header_value "${headers}" 'access-control-allow-credentials')" = "true" ] \
    || { log "CORS credentials 未开启"; exit 1; }
  header_tokens "${headers}" 'access-control-allow-methods' | grep -qx 'post' \
    || { log "CORS 未放行 POST"; exit 1; }
  header_tokens "${headers}" 'access-control-allow-headers' | grep -qx 'authorization' \
    || { log "CORS 未放行 authorization 头"; exit 1; }
  header_tokens "${headers}" 'access-control-allow-headers' | grep -qx 'content-type' \
    || { log "CORS 未放行 content-type 头"; exit 1; }
done

size="$(curl -fsS "${AUTH[@]}" "${BASE}/_node/_local/_config/chttpd/max_http_request_size")"
# CouchDB 配置接口返回 JSON 字符串（带引号），也接受裸值；只剥离成对的包裹引号。
case "${size}" in
  \"*\") size="${size#\"}"; size="${size%\"}" ;;
esac
[ "${size}" = "4294967296" ] || { log "max_http_request_size 不是 4294967296"; exit 1; }

log "服务层初始化完成"
