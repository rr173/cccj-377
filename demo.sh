#!/usr/bin/env bash
# 端到端演示脚本：启动服务并依次演示需求中的每个场景。
# 用法：bash demo.sh
set -euo pipefail

PORT="${1:-8099}"
BASE="http://127.0.0.1:${PORT}"

cd "$(dirname "$0")"
python3 -I run_server.py --port "$PORT" &
PID=$!
trap 'kill "$PID" 2>/dev/null || true' EXIT
sleep 1

j() { python3 -I -c "
import sys, json, re
raw = sys.stdin.read()
obj, _ = json.JSONDecoder().raw_decode(raw.lstrip())
print(json.dumps(obj, ensure_ascii=False, indent=2))
m = re.search(r'\[HTTP \d+\]', raw)
if m:
    print(m.group(0))
"; }

echo "### 1) 旧站稿件与拆分后的两个新章"
curl -s -X POST "$BASE/manuscripts" -H 'Content-Type: application/json' \
  -d '{"legacy_id":"old-5","title":"旧第5章","content":"旧正文v1"}' >/dev/null
curl -s -X POST "$BASE/chapters" -H 'Content-Type: application/json' \
  -d '{"chapter_id":"ch-x","title":"5章X线","product_line":"line-x","content":"X正文"}' >/dev/null
curl -s -X POST "$BASE/chapters" -H 'Content-Type: application/json' \
  -d '{"chapter_id":"ch-y","title":"5章Y线","product_line":"line-y","content":"Y正文"}' >/dev/null

echo "### 2) 外部书签按历史编号访问原稿"
curl -s "$BASE/resolve/legacy/old-5" | j

echo "### 3) 拆分后未选兼容目标 -> 300 歧义候选（不任意挑）"
curl -s -X POST "$BASE/splits" -H 'Content-Type: application/json' \
  -d '{"legacy_id":"old-5","candidate_chapter_ids":["ch-x","ch-y"]}' >/dev/null
curl -s -w "[HTTP %{http_code}]\n" "$BASE/resolve/legacy/old-5" | j || true

echo "### 4) 工作人员登记兼容别名，未认可前仍歧义"
curl -s -X POST "$BASE/aliases" -H 'Content-Type: application/json' \
  -d '{"alias_name":"old-5","target":"ch-x","kind":"mainline","note":"X线承接"}' >/dev/null
curl -s -o /dev/null -w "未认可时解析状态: %{http_code}\n" "$BASE/resolve/legacy/old-5"

echo "### 5) 整组切换含环 -> 整组拒绝（线上状态不变，无中间重定向循环）"
curl -s -w "[HTTP %{http_code}]\n" -X POST "$BASE/aliases/groups" \
  -H 'Content-Type: application/json' \
  -d '{"entries":[{"alias_name":"a","target":"b","kind":"migration"},{"alias_name":"b","target":"a","kind":"migration"}]}' | j || true

echo "### 6) 合法整组切换：old-5 以后只指向主线 ch-x"
curl -s -X POST "$BASE/aliases/groups" -H 'Content-Type: application/json' \
  -d '{"entries":[{"alias_name":"old-5","target":"ch-x","kind":"mainline"}]}' >/dev/null
curl -s "$BASE/resolve/legacy/old-5" | j

echo "### 7) 外部固定引用（pinned）：删稿后仍可读，撤权后 410 并解释原因"
REF=$(curl -s -X POST "$BASE/references" -H 'Content-Type: application/json' \
  -d '{"mode":"pinned","legacy_id":"old-5"}' | python3 -I -c "import sys,json;print(json.load(sys.stdin)['id'])")
curl -s -X DELETE "$BASE/manuscripts/old-5" >/dev/null
echo "删稿后解析固定引用："
curl -s "$BASE/references/$REF" | j
curl -s -X POST "$BASE/manuscripts/old-5/revoke" -H 'Content-Type: application/json' \
  -d '{"reason":"版权回收"}' >/dev/null
echo "作者撤权后解析固定引用（无正文，仅解释）："
curl -s -w "[HTTP %{http_code}]\n" "$BASE/references/$REF" | j || true

echo "### 8) 跟随引用（follow）：跟随管理员认可的兼容别名"
FOLLOW=$(curl -s -X POST "$BASE/references" -H 'Content-Type: application/json' \
  -d '{"mode":"follow","chapter_id":"ch-y"}' | python3 -I -c "import sys,json;print(json.load(sys.stdin)['id'])")
curl -s "$BASE/references/$FOLLOW" | j

echo "### 9) 协作校订：启用章节，当前正文成为首版"
REV=$(curl -s -X POST "$BASE/chapters/ch-x/collaboration" -H 'Content-Type: application/json' \
  -d '{"enabled_by":"editor"}' | python3 -I -c "import sys,json;print(json.load(sys.stdin)['current_revision_id'])")
echo "首版版本: $REV"
curl -s "$BASE/chapters/ch-x/revisions/$REV" | j

echo "### 10) 一次校订：替换区间 + 插入（码点、左闭右开），生成新版本"
curl -s -X POST "$BASE/chapters/ch-x/edits" -H 'Content-Type: application/json' \
  -d "{\"base_revision\":\"$REV\",\"author\":\"alice\",\"ops\":[{\"start\":0,\"end\":1,\"text\":\"Xy\"}]}" | j

echo "### 11) 旧稿上的另一处改动落到当前原文；与已接纳改动相交则整批拒绝"
curl -s -w "[HTTP %{http_code}]\n" -X POST "$BASE/chapters/ch-x/edits" \
  -H 'Content-Type: application/json' \
  -d "{\"base_revision\":\"$REV\",\"ops\":[{\"start\":0,\"end\":1,\"text\":\"Z\"}]}" | j || true

echo "### 12) 译员提交 + 审稿人通过 + 读者按语言取有效译段"
TR=$(curl -s -X POST "$BASE/chapters/ch-x/translations" -H 'Content-Type: application/json' \
  -d "{\"language\":\"fr\",\"text\":\"corps\",\"start\":1,\"end\":3,\"revision_id\":\"$REV\"}" \
  | python3 -I -c "import sys,json;print(json.load(sys.stdin)['translation_id'])")
curl -s -X POST "$BASE/chapters/ch-x/translations/$TR/approve" \
  -H 'Content-Type: application/json' -d '{"reviewer":"reviewer-1"}' >/dev/null
curl -s "$BASE/chapters/ch-x/read?language=fr" | j

echo "### 13) 插入落在译段内部 -> 译段过期，读者不再看到"
CUR=$(curl -s "$BASE/chapters/ch-x/revisions" | python3 -I -c "import sys,json;print(json.load(sys.stdin)['current_revision_id'])")
curl -s -X POST "$BASE/chapters/ch-x/edits" -H 'Content-Type: application/json' \
  -d "{\"base_revision\":\"$CUR\",\"ops\":[{\"start\":3,\"end\":3,\"text\":\"!\"}]}" >/dev/null
curl -s "$BASE/chapters/ch-x/translations?language=fr" | j
curl -s "$BASE/chapters/ch-x/read?language=fr" | j
