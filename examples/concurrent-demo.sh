#!/usr/bin/env bash
# 并发申请演示：同时发起 N 个相同申请，观察只有资源足够的请求成功、互不重叠。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
N="${N:-6}"

pids=()
for i in $(seq 1 "$N"); do
  (
    code=$(curl -s -o "/tmp/par-${i}.json" -w '%{http_code}' -X POST "${BASE}/reservations" \
      -H 'Content-Type: application/json' \
      -d "{
        \"container_id\": \"par-${i}\",
        \"ingress_nic\": \"eth2\",
        \"egress_nic\": \"eth3\",
        \"cores\": 1,
        \"hugepages\": 32
      }")
    echo "req par-${i} -> HTTP ${code}"
  ) &
  pids+=($!)
done
wait "${pids[@]}"

echo "--- 成功预留占用的 CPU / VF / IOMMU 组（应两两不重叠） ---"
curl -fsS "${BASE}/reservations" | jq '{
  containers: [.[].container_id],
  cpus: ([.[].cpus[].cpus] | flatten),
  vfs: [.[].vfs[].pci_address],
  iommu_groups: [.[].vfs[].iommu_group]
}'

echo "--- 清理 ---"
for i in $(seq 1 "$N"); do
  curl -s -o /dev/null -X DELETE "${BASE}/reservations/par-${i}" || true
done
echo done
