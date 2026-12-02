#!/usr/bin/env bash
# 离线手册「错版撤回 + 终端增删指令 + 回执结案 + 重启续接」端到端演示。
#
# 用法：bash demo_offline.sh [端口]
# 脚本会在临时目录里保存状态文件，中途重启服务一次以证明签发单号、
# 回执进度与撤回状态在重启后接续。
set -euo pipefail

PORT="${1:-8098}"
BASE="http://127.0.0.1:${PORT}"
cd "$(dirname "$0")"

STATE_DIR="$(mktemp -d)"
DATA="$STATE_DIR/offline-state.json"
SERVER_PID=""

WRONG='错版手册第3章的错误正文（含错误数据）'
RIGHT='正确手册第3章的修订正文（已勘误）'
export WRONG RIGHT
WRONG_LEN="$(python3 -I -c 'import os; print(len(os.environ["WRONG"]))')"

pp() { python3 -I -c "import sys,json; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))"; }
jget() { python3 -I -c "import sys,json; print(json.load(sys.stdin)$1)"; }
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

start_server() {
  python3 -I run_server.py --host 127.0.0.1 --port "$PORT" --data "$DATA" &
  SERVER_PID=$!
  for _ in $(seq 1 60); do
    if curl -s -o /dev/null "$BASE/health"; then return 0; fi
    sleep 0.1
  done
  echo "服务启动失败" >&2
  return 1
}

stop_server() {
  if [ -n "$SERVER_PID" ]; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
    SERVER_PID=""
  fi
}
trap stop_server EXIT

post() { curl -s -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }

echo "=============================================================="
echo " 离线手册撤回与终端同步演示（端口 $PORT，状态 $DATA）"
echo "=============================================================="

start_server
echo "### 0) 健康检查：$(code "$BASE/health")"

echo; echo "### 1) 建章并启用协作校订：v1=错版原文，提交一次整段校订得到 v2=正确原文"
post /chapters "{\"chapter_id\":\"c-manual\",\"title\":\"手册第3章\",\"product_line\":\"line-field\",\"content\":\"$WRONG\"}" | pp
REV1="$(post /chapters/c-manual/collaboration '{"enabled_by":"publisher"}' | jget "['current_revision_id']")"
echo "首版原文版本 revision_id=$REV1（版本号 1）"
post /chapters/c-manual/edits "{\"base_revision\":\"$REV1\",\"author\":\"editor\",\"ops\":[{\"start\":0,\"end\":$WRONG_LEN,\"text\":\"$RIGHT\"}]}" \
  | python3 -I -c "import sys,json; d=json.load(sys.stdin); print('校订后版本号:', d['revision']['number'], '正文:', d['chapter_content'])"

echo; echo "### 2) 出版人员按 章号+原文版本号 发布完整离线清单（选错版 v1）"
PUB="$(post /offline/manifests "{\"product_line\":\"line-field\",\"published_by\":\"publisher\",\"entries\":[{\"chapter_id\":\"c-manual\",\"version\":1}]}")"
echo "$PUB" | pp
EDITION_ID="$(echo "$PUB" | jget "['entries'][0]['edition_id']")"

echo; echo "### 3) 两台现场终端以唯一编号登记到同一产品线（重复登记不重置进度）"
post /terminals '{"terminal_id":"t-field-01","product_line":"line-field","name":"一号现场终端"}' | pp
post /terminals '{"terminal_id":"t-field-02","product_line":"line-field","name":"二号现场终端"}' | pp
post /terminals '{"terminal_id":"t-field-01","product_line":"line-field"}' \
  | python3 -I -c "import sys,json; d=json.load(sys.stdin); print('重复登记幂等: already_registered =', d['already_registered'], '历史单号 =', d['order_nos'])"

echo; echo "### 4) 终端领单：请求号 req-001 -> 全局唯一且对终端递增的单号 + 错版正文"
O1="$(post /terminals/t-field-01/pull '{"request_id":"req-001"}')"
echo "$O1" | pp
O1_NO="$(echo "$O1" | jget "['order_no']")"

echo; echo "### 5) 同请求号重领且状态未变 -> 返回原单（replayed=true，单号仍为 $O1_NO）"
post /terminals/t-field-01/pull '{"request_id":"req-001"}' | pp

echo; echo "### 6) 一号终端已装好错版，按单号提交安装回执（回执可能晚于安装）"
post /terminals/t-field-01/receipts "{\"order_no\":$O1_NO}" | pp
echo "回执后再用同一请求号重领 -> 期望 409 request_expired：HTTP $(code -X POST "$BASE/terminals/t-field-01/pull" -H 'Content-Type: application/json' -d '{"request_id":"req-001"}')"

echo; echo "### 7) 二号终端也领到错版单（req-002），但安装回执还没传回来（断网）"
O2="$(post /terminals/t-field-02/pull '{"request_id":"req-002"}')"
O2_NO="$(echo "$O2" | jget "['order_no']")"
echo "二号终端单号=$O2_NO（其本地已下载安装错版，服务端暂无回执）"

echo; echo "### 8) 出版人员永久撤回错版章版 c-manual@v1，查询本次受影响终端"
WD="$(post /offline/withdrawals "{\"chapter_id\":\"c-manual\",\"version\":1,\"reason\":\"错版数据，永久撤回\",\"withdrawn_by\":\"publisher\"}")"
WD_ID="$(echo "$WD" | jget "['withdrawal_id']")"
echo "$WD" | pp

echo; echo "### 9) 终端恢复联网：用新请求号领单，得到明确删除指令（清单已无该章）"
FIX1="$(post /terminals/t-field-01/pull '{"request_id":"req-010"}')"
echo "一号终端新单："; echo "$FIX1" | pp
FIX1_NO="$(echo "$FIX1" | jget "['order_no']")"
post /terminals/t-field-01/receipts "{\"order_no\":$FIX1_NO}" >/dev/null
FIX2="$(post /terminals/t-field-02/pull '{"request_id":"req-011"}')"
echo "二号终端新单 deletes = $(echo "$FIX2" | jget "['deletes']")"
FIX2_NO="$(echo "$FIX2" | jget "['order_no']")"
post /terminals/t-field-02/receipts "{\"order_no\":$FIX2_NO}" >/dev/null

echo; echo "### 10) 再查撤回报告：两台终端都凭删除单回执结案为「已清除」"
curl -s "$BASE/offline/withdrawals/$WD_ID" | pp

echo; echo "### 11) 出版人员发布正确 v2 清单（未撤回的新版本）；终端重连直接领到正确正文"
post /offline/manifests '{"product_line":"line-field","entries":[{"chapter_id":"c-manual","version":2}]}' \
  | python3 -I -c "import sys,json; d=json.load(sys.stdin); e=d['entries'][0]; print('新清单条目:', e['chapter_id'], 'v'+str(e['source_version']), '正文=', e['content'])"
GOOD1="$(post /terminals/t-field-01/pull '{"request_id":"req-020"}')"
echo "一号终端收到正确安装单："
echo "$GOOD1" | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
for i in d['installs']:
    print('  安装', i['chapter_id'], 'v'+str(i['version']), '正文=', i['content'], '省略正文=', i['content_omitted'])
print('  删除', d['deletes'], '单号', d['order_no'])"
GOOD1_NO="$(echo "$GOOD1" | jget "['order_no']")"
post /terminals/t-field-01/receipts "{\"order_no\":$GOOD1_NO}" >/dev/null

echo; echo "### 12) 撤回黑名单生效：v1 不能再发布（409）、不能从分发接口下载（410）"
echo "重新发布 v1 -> HTTP $(code -X POST "$BASE/offline/manifests" -H 'Content-Type: application/json' -d '{"product_line":"line-field","entries":[{"chapter_id":"c-manual","version":1}]}')"
echo "下载撤回版正文 -> HTTP $(code "$BASE/offline/editions/$EDITION_ID/content")"

echo; echo "### 13) 重启服务（同一状态文件）：签发序号、回执、撤回报告全部接续"
stop_server
start_server
echo "重启后健康检查：HTTP $(code "$BASE/health")"
curl -s "$BASE/offline/withdrawals/$WD_ID" | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('撤回事件', d['withdrawal_id'], '汇总:', d['summary'])
for t in d['terminals']:
    print('  终端', t['terminal_id'], t['status_zh'], '已确认单号', t['confirmed_order_no'], '暴露单', t['exposure_order_nos'])"
AFTER="$(post /terminals/t-field-02/pull '{"request_id":"req-after-restart"}')"
echo "重启后新签单号 = $(echo "$AFTER" | jget "['order_no']")（重启前最大单号为 $GOOD1_NO，序号接续）"
echo "重启后仍禁止发布撤回版 -> HTTP $(code -X POST "$BASE/offline/manifests" -H 'Content-Type: application/json' -d '{"product_line":"line-field","entries":[{"chapter_id":"c-manual","version":1}]}')"

echo; echo "=============================================================="
echo " 演示完成。状态文件保留在：$DATA"
echo " 可复跑测试：python3 -I run_tests.py"
echo "=============================================================="
