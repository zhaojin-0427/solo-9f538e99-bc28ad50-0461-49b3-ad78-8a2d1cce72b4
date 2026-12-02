#!/usr/bin/env bash
# 端到端冒烟：用 curl 复刻 /docs 的登记 -> 换图 -> 取图流程
set -u
BASE="${BASE:-http://127.0.0.1:8012}"
IMG="${1:-demo-images}"
PY="${PYTHON:-python3}"
J() { "$PY" -c "import sys,json;d=json.load(sys.stdin);print(d$1)"; }
pass=0; fail=0
check() { if [ "$1" = "$2" ]; then echo "  OK: $3 (= $1)"; pass=$((pass+1)); else echo "  FAIL: $3 (got $1 want $2)"; fail=$((fail+1)); fi; }

echo "== 1. 建薄片 demo =="
check "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/sections" -H 'Content-Type: application/json' -d '{"section_id":"demo"}')" 201 "建薄片"
check "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/sections" -H 'Content-Type: application/json' -d '{"section_id":"demo"}')" 409 "重复薄片 409"

echo "== 2. A 组建组并传两张图 =="
GA=$(curl -s -X POST "$BASE/api/sections/demo/groups" | J "['group_id']")
up() { curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/groups/$1/images" -F "x0=$2" -F "y0=$3" -F "scale=$4" -F "rotation=$5" -F "file=@$6;type=image/png"; }
check "$(up "$GA" 0 0 5 0 "$IMG/a_wide.png")" 201 "a_wide 上传"
check "$(up "$GA" 200 150 1 0 "$IMG/a_detail.png")" 201 "a_detail 上传"
check "$(up "$GA" 0 0 1 45 "$IMG/a_wide.png")" 422 "非法角度 422"

echo "== 3. 启用 A 组 =="
check "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/groups/$GA/activate")" 200 "启用 A 组"

echo "== 4. 登记圈注 =="
M1='{"annotation_no":"M-01","x_min":250,"y_min":200,"x_max":350,"y_max":300}'
M2='{"annotation_no":"M-02","x_min":700,"y_min":700,"x_max":850,"y_max":850}'
check "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/sections/demo/annotations" -H 'Content-Type: application/json' -d "$M1")" 201 "登记 M-01"
check "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/sections/demo/annotations" -H 'Content-Type: application/json' -d "$M2")" 201 "登记 M-02"
BAD='{"annotation_no":"M-BAD","x_min":900,"y_min":900,"x_max":1100,"y_max":1100}'
check "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/api/sections/demo/annotations" -H 'Content-Type: application/json' -d "$BAD")" 422 "盖不全 422"
curl -s -X POST "$BASE/api/sections/demo/annotations" -H 'Content-Type: application/json' -d "$BAD" | "$PY" -m json.tool

echo "== 5. 取 M-01（应命中 scale 更小的 a_detail）=="
H=$(curl -sD /tmp/h1 -o /tmp/m01.png "$BASE/api/sections/demo/annotations/M-01/image")
check "$("$PY" -c "print(open('/tmp/m01.png','rb').read(8)==b'\x89PNG\r\n\x1a\n')")" "True" "M-01 返回 PNG"
grep -i "^X-Scale-Um-Per-Px:" /tmp/h1 | tr -d '\r'
grep -i "^X-Crop-Window-Px:" /tmp/h1 | tr -d '\r'
"$PY" -c "from PIL import Image; im=Image.open('/tmp/m01.png'); print('  M-01 裁图尺寸:', im.size)"

echo "== 6. B 组复拍（旋转 90）整组替换 =="
GB=$(curl -s -X POST "$BASE/api/sections/demo/groups" | J "['group_id']")
check "$(up "$GB" 0 1000 4 90 "$IMG/b_wide.png")" 201 "b_wide 上传"
check "$(up "$GB" 100 500 0.5 90 "$IMG/b_detail.png")" 201 "b_detail 上传"
# staging 期间取图仍走 A 组
curl -sD /tmp/h2 -o /dev/null "$BASE/api/sections/demo/annotations/M-01/image"
check "$(grep -i '^X-Group-Id:' /tmp/h2 | tr -d '\r' | awk '{print $2}')" "$GA" "staging 期间仍用 A 组"
ACT=$(curl -s -X POST "$BASE/api/groups/$GB/activate")
echo "  activate B -> $ACT"
check "$(echo "$ACT" | J "['switched']")" "True" "B 组切换成功"
curl -sD /tmp/h3 -o /tmp/m01b.png "$BASE/api/sections/demo/annotations/M-01/image"
check "$(grep -i '^X-Scale-Um-Per-Px:' /tmp/h3 | tr -d '\r' | awk '{print $2}')" "0.5" "切换后取图命中 b_detail(scale 0.5)"
"$PY" -c "from PIL import Image; im=Image.open('/tmp/m01b.png'); print('  切换后 M-01 裁图尺寸:', im.size)"

echo "== 7. C 组盖不全，启用失败且原组不动 =="
GC=$(curl -s -X POST "$BASE/api/sections/demo/groups" | J "['group_id']")
check "$(up "$GC" 0 0 2 0 "$IMG/c_partial.png")" 201 "c_partial 上传"
CODE=$(curl -s -o /tmp/c_act.json -w '%{http_code}' -X POST "$BASE/api/groups/$GC/activate")
check "$CODE" 422 "C 组启用被拒 422"
cat /tmp/c_act.json | "$PY" -m json.tool
curl -sD /tmp/h4 -o /dev/null "$BASE/api/sections/demo/annotations/M-02/image"
check "$(grep -i '^X-Group-Id:' /tmp/h4 | tr -d '\r' | awk '{print $2}')" "$GB" "原组 B 仍 active"

echo "== 8. /docs 与 OpenAPI =="
check "$(curl -s -o /dev/null -w '%{http_code}' "$BASE/docs")" 200 "/docs 可访问"
check "$(curl -s -o /dev/null -w '%{http_code}' "$BASE/openapi.json")" 200 "openapi.json 可访问"

echo
echo "PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ]
