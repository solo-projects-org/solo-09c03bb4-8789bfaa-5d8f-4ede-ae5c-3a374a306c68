#!/usr/bin/env bash
# 演示脚本：对运行中的服务（默认 http://127.0.0.1:8000）走一遍
# 上传 → 核查 → 入选 → 发布 → 撤回 → 再发布 的完整流程。
set -euo pipefail
BASE="${1:-http://127.0.0.1:8000}"
cd "$(dirname "$0")/.."

show() {  # 解析 303 跳转里的 msg/err
  python3 -c "import sys, urllib.parse, re
u = urllib.parse.unquote(sys.stdin.read())
m = re.search(r'(msg|err)=([^&]*)', u)
print('  →', m.group(2) if m else u.strip())"
}

echo "1) 上传 夜1~夜4（demo/batch1..4.csv）"
for i in 1 2 3 4; do
  curl -s -D - -o /dev/null -F "name=夜$i" -F "file=@demo/batch$i.csv" "$BASE/batches" | grep -i '^location' | show
done

echo "2) 上传两个坏批次（应整批退回）"
curl -s -D - -o /dev/null -F "name=缺字段" -F "file=@demo/bad_missing_field.csv" "$BASE/batches" | grep -i '^location' | show
curl -s -D - -o /dev/null -F "name=坐标重复" -F "file=@demo/bad_duplicate.csv" "$BASE/batches" | grep -i '^location' | show

echo "3) 运行核查（半径 3.0，星等差阈值 0.5）"
curl -s -D - -o /dev/null -X POST -d "radius=3.0&mag_threshold=0.5" "$BASE/review" | grep -i '^location' | show

echo "4) 上传 夜5（新批次，下次核查才纳入）并再次核查"
curl -s -D - -o /dev/null -F "name=夜5" -F "file=@demo/batch5.csv" "$BASE/batches" | grep -i '^location' | show
curl -s -D - -o /dev/null -X POST -d "radius=3.0&mag_threshold=0.5" "$BASE/review" | grep -i '^location' | show

echo "5) 编号发布现行名单"
curl -s -D - -o /dev/null -X POST "$BASE/publish" | grep -i '^location' | show

echo "6) 撤回 批次3（按原参数只重算其原来所在的各组）"
curl -s -D - -o /dev/null -X POST "$BASE/batches/3/withdraw" | grep -i '^location' | show

echo "7) 再次发布（对比 PUB-0001 / PUB-0002）"
curl -s -D - -o /dev/null -X POST "$BASE/publish" | grep -i '^location' | show

echo
echo "打开 $BASE 查看网页；发布快照见 $BASE/publications/PUB-0001 与 /PUB-0002"
