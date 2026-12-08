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

group_id_by_range() {  # 在首页现行分组表里按星等极差找组 id
  curl -s "$BASE/" | python3 -c "import sys, re
html = sys.stdin.read()
m = re.search(r'<td>G[0-9]{4}</td>.*?0\\.1000.*?/groups/(\\d+)', html, re.S)
print(m.group(1) if m else '')"
}
GID="$(group_id_by_range)"
if [ -z "$GID" ]; then echo "  未找到 x≈50 的稳定组，跳过图块演示"; exit 1; fi

echo "5) 图块换报与核对（针对 x≈50 的稳定组，用未归入该组的 夜4）"
curl -s -D - -o /dev/null -F "batch_id=4" -F "file=@demo/tiles_night4_full.csv" "$BASE/tiles/upload" | grep -i '^location' | show
curl -s -D - -o /dev/null -X POST -d "batch_id=4&margin=1.0" "$BASE/groups/$GID/checks" | grep -i '^location' | show
echo "   换报成有缺口的图块，再核对（应说明覆盖有缺口，不给极限）"
curl -s -D - -o /dev/null -F "batch_id=4" -F "file=@demo/tiles_night4_gap.csv" "$BASE/tiles/upload" | grep -i '^location' | show
curl -s -D - -o /dev/null -X POST -d "batch_id=4&margin=1.0" "$BASE/groups/$GID/checks" | grep -i '^location' | show
echo "   整份换报（含 batch 列，同时登记 夜4/夜5），再核对 夜4 与 夜5"
curl -s -D - -o /dev/null -F "file=@demo/tiles_all.csv" "$BASE/tiles/upload" | grep -i '^location' | show
curl -s -D - -o /dev/null -X POST -d "batch_id=4&margin=1.0" "$BASE/groups/$GID/checks" | grep -i '^location' | show
curl -s -D - -o /dev/null -X POST -d "batch_id=5&margin=1.0" "$BASE/groups/$GID/checks" | grep -i '^location' | show

echo "6) 编号发布现行名单"
curl -s -D - -o /dev/null -X POST "$BASE/publish" | grep -i '^location' | show

echo "7) 撤回 批次3（按原参数只重算其原来所在的各组；之后不能再对批次3核对）"
curl -s -D - -o /dev/null -X POST "$BASE/batches/3/withdraw" | grep -i '^location' | show

echo "8) 再次发布（对比 PUB-0001 / PUB-0002）"
curl -s -D - -o /dev/null -X POST "$BASE/publish" | grep -i '^location' | show

echo
echo "打开 $BASE 查看网页；发布快照见 $BASE/publications/PUB-0001 与 /PUB-0002"
echo "稳定组详情（历史核对记录）：$BASE/groups/$GID"
