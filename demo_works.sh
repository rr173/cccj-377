#!/usr/bin/env bash
# 检修工单「设备条件共用 -> 就绪 -> 签核 -> 结案/停工 -> 交回 -> 重启续接」演示。
#
# 用法：bash demo_works.sh [端口]
# 脚本在临时目录保存状态文件，中途重启服务一次，证明工单依据、步骤签核
# 记录与设备周期都在重启后接续。
set -euo pipefail

PORT="${1:-8099}"
BASE="http://127.0.0.1:${PORT}"
cd "$(dirname "$0")"

STATE_DIR="$(mktemp -d)"
DATA="$STATE_DIR/works-state.json"
SERVER_PID=""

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
echo " 检修工单与设备交回演示（端口 $PORT，状态 $DATA）"
echo "=============================================================="

start_server
echo "### 0) 健康检查：HTTP $(code "$BASE/health")"

echo; echo "### 1) 建章并启用校订：v1 是开单要采用的原文版本"
post /chapters '{"chapter_id":"c-manual","title":"检修手册第3章","product_line":"line-field","content":"步骤一 断电；步骤二 接地"}' >/dev/null
REV1="$(post /chapters/c-manual/collaboration '{"enabled_by":"editor"}' | jget "['current_revision_id']")"
echo "开单依据原文版本 revision_id=$REV1（版本号 1）"

echo; echo "### 2) 检修班组开单：设备 eq-1 断电挂牌、eq-2 接地；任一取不到整单拒绝"
ORDER="$(post /work-orders "{
  \"chapter_id\":\"c-manual\",\"revision_id\":\"$REV1\",\"created_by\":\"team-a\",
  \"steps\":[
    {\"step_id\":\"s1\",\"title\":\"断电挂牌\",\"equipment\":[\"eq-1\"]},
    {\"step_id\":\"s2\",\"title\":\"接地检查\",\"depends_on\":[\"s1\"],\"equipment\":[\"eq-1\",\"eq-2\"]}
  ],
  \"conditions\":{\"eq-1\":\"lockout\",\"eq-2\":\"grounded\"}}")"
echo "$ORDER" | pp
WO="$(echo "$ORDER" | jget "['work_order_id']")"

echo; echo "### 3) 同一设备条件被另一工单共用：eq-1/eq-2 仍是同一周期，持有人两张工单"
ORDER2="$(post /work-orders "{
  \"chapter_id\":\"c-manual\",\"revision_id\":\"$REV1\",\"created_by\":\"team-b\",
  \"steps\":[{\"step_id\":\"t1\",\"title\":\"复核\",\"equipment\":[\"eq-1\"]}],
  \"conditions\":{\"eq-1\":\"lockout\"}}")"
WO2="$(echo "$ORDER2" | jget "['work_order_id']")"
curl -s "$BASE/equipment/eq-1" | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('eq-1 周期', d['active_cycle_id'], '条件', d['active_cycle']['condition'],
      '阶段', d['stage_zh'], '持有工单', d['held_by_work_orders'])"

echo; echo "### 4) 条件不同的工单必须等当前周期交回 -> 409"
echo "另一条件开单 -> HTTP $(code -X POST "$BASE/work-orders" -H 'Content-Type: application/json' -d "{
  \"chapter_id\":\"c-manual\",\"revision_id\":\"$REV1\",
  \"steps\":[{\"step_id\":\"x\",\"equipment\":[\"eq-1\"]}],
  \"conditions\":{\"eq-1\":\"isolated\"}}")"

echo; echo "### 5) 未就绪先签 -> 409；值班员确认就绪后可签"
echo "未就绪签 s1 -> HTTP $(code -X POST "$BASE/work-orders/$WO/steps/s1/sign" -H 'Content-Type: application/json' -d '{"signer":"alice"}')"
post /equipment/eq-1/ready '{"confirmed_by":"duty-01"}' | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('eq-1 阶段:', d['stage_zh'], '就绪时间:', d['active_cycle']['ready_at'])"
post /equipment/eq-2/ready '{"confirmed_by":"duty-01"}' >/dev/null

echo; echo "### 6) 前置未签不得签 s2；按序签核，记录人员与实际依赖周期"
echo "跳步签 s2 -> HTTP $(code -X POST "$BASE/work-orders/$WO/steps/s2/sign" -H 'Content-Type: application/json' -d '{"signer":"bob"}')"
post "/work-orders/$WO/steps/s1/sign" '{"signer":"alice"}' | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('签核后进度:', d['progress'], 'eq-1 仍持有:', [e['held'] for e in d['equipment'] if e['equipment_id']=='eq-1'])"

echo; echo "### 6b) 另一张共用该周期的工单主动停工，解除它对 eq-1 的占用"
post "/work-orders/$WO2/stop" '{"reason":"复核完成","stopped_by":"lead"}' | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('工单', d['work_order_id'], '状态:', d['status_zh'])"

echo; echo "### 7) 重启服务（同一状态文件）：工单依据、已签记录、设备周期接续"
stop_server
start_server
curl -s "$BASE/work-orders/$WO" | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('重启后工单原文:', d['content'])
print('进度:', d['progress'], '已签记录:', [(s['step_id'], s['signer']) for s in d['signatures']])"

echo; echo "### 8) 重启后继续签 s2 -> 工单结案，占用解除"
post "/work-orders/$WO/steps/s2/sign" '{"signer":"bob"}' | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('工单状态:', d['status_zh'], '进度:', d['progress'])"
curl -s "$BASE/equipment/eq-1" | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('eq-1 持有工单:', d['held_by_work_orders'], '可开始交回:', d['can_start_handback'])"

echo; echo "### 9) 值班员开始交回（设备暂停接收新工单），开单被拒"
post /equipment/eq-1/handback '{"started_by":"duty-01"}' | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('eq-1 阶段:', d['stage_zh'])"
echo "交回期间开单 -> HTTP $(code -X POST "$BASE/work-orders" -H 'Content-Type: application/json' -d "{
  \"chapter_id\":\"c-manual\",\"revision_id\":\"$REV1\",
  \"steps\":[{\"step_id\":\"y\",\"equipment\":[\"eq-1\"]}],
  \"conditions\":{\"eq-1\":\"lockout\"}}")"

echo; echo "### 10) 值班员确认交回完成；设备可开启新周期"
OLD_CYCLE="$(curl -s "$BASE/equipment/eq-1" | jget "['active_cycle_id']")"
post /equipment/eq-1/handback/complete '{"confirmed_by":"duty-01"}' | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('当前周期:', d['active_cycle_id'], '历史周期阶段:',
      [(c['cycle_id'], c['stage']) for c in d['cycle_history']])"
NEW_ORDER="$(post /work-orders "{
  \"chapter_id\":\"c-manual\",\"revision_id\":\"$REV1\",
  \"steps\":[{\"step_id\":\"n1\",\"equipment\":[\"eq-1\"]}],
  \"conditions\":{\"eq-1\":\"lockout\"}}")"
NEW_WO="$(echo "$NEW_ORDER" | jget "['work_order_id']")"
NEW_CYCLE="$(echo "$NEW_ORDER" | jget "['equipment'][0]['cycle_id']")"
echo "新一轮工单开启新周期 $NEW_CYCLE（与旧周期 $OLD_CYCLE 不同）"
echo "对旧周期迟到的就绪 -> HTTP $(code -X POST "$BASE/equipment/eq-1/ready" -H 'Content-Type: application/json' -d "{\"cycle_id\":\"$OLD_CYCLE\"}")（不会改动新周期）"
curl -s "$BASE/equipment/eq-1" | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('新周期阶段仍为:', d['stage_zh'], '持有:', d['held_by_work_orders'])"

echo; echo "### 11) 停工演示：新开一张工单，主动停工解除剩余占用、保留已签记录"
ORDER3="$(post /work-orders "{
  \"chapter_id\":\"c-manual\",\"revision_id\":\"$REV1\",
  \"steps\":[{\"step_id\":\"a\",\"equipment\":[\"eq-1\"]},
            {\"step_id\":\"b\",\"depends_on\":[\"a\"],\"equipment\":[\"eq-2\"]}],
  \"conditions\":{\"eq-1\":\"lockout\",\"eq-2\":\"grounded\"}}")"
WO3="$(echo "$ORDER3" | jget "['work_order_id']")"
post /equipment/eq-1/ready '{}' >/dev/null
post "/work-orders/$WO3/steps/a/sign" '{"signer":"carol"}' >/dev/null
post "/work-orders/$WO3/stop" '{"reason":"临时停机","stopped_by":"lead"}' | python3 -I -c "
import sys, json
d = json.load(sys.stdin)
print('工单状态:', d['status_zh'], '停工原因:', d['stop_reason'],
      '保留已签:', [(s['step_id'], s['signer']) for s in d['signatures']])"
echo "停工后继续签核 -> HTTP $(code -X POST "$BASE/work-orders/$WO3/steps/b/sign" -H 'Content-Type: application/json' -d '{"signer":"dave"}')"

echo; echo "=============================================================="
echo " 演示完成。状态文件保留在：$DATA"
echo " 可复跑测试：python3 -I run_tests.py"
echo "=============================================================="
