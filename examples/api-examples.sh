#!/usr/bin/env bash
# DPDK 资源预留 API 使用示例（依赖 curl 与 jq）。
# 用法：
#   ./examples/api-examples.sh           # 跑完整流程
#   BASE=http://10.0.0.1:8000 ./examples/api-examples.sh
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
CID="${CID:-dpdk-demo-001}"

echo "== 1. 健康检查 =="
curl -fsS "${BASE}/health"; echo

echo "== 2. 查看资源清单（NUMA / 整核 / 大页 / VF 及 IOMMU 组、可用状态） =="
curl -fsS "${BASE}/inventory" | jq '.vfs[0], .hugepages'

echo "== 3. 申请预留：容器 ${CID}，eth0 入 / eth1 出，2 个物理核，128 个 2MiB 大页 =="
# 返回的 cpus 为可直接绑定的逻辑 CPU 编号（整核的全部 SMT 线程）；
# vfs 为两个 VF 的 BDF、网卡、VF 序号与 IOMMU 组；numa_node 为共同 NUMA 节点。
curl -fsS -X POST "${BASE}/reservations" \
  -H 'Content-Type: application/json' \
  -d "{
    \"container_id\": \"${CID}\",
    \"ingress_nic\": \"eth0\",
    \"egress_nic\": \"eth1\",
    \"cores\": 2,
    \"hugepages\": 128
  }" | jq .

echo "== 4. 查询单个预留 / 全部预留 =="
curl -fsS "${BASE}/reservations/${CID}" | jq .
curl -fsS "${BASE}/reservations" | jq 'length'

echo "== 5. 无解示例（核数超出全机空闲整核），返回 409 且不影响已有预留 =="
curl -s -o /tmp/dpdk-err.json -w 'HTTP %{http_code}\n' -X POST "${BASE}/reservations" \
  -H 'Content-Type: application/json' \
  -d "{
    \"container_id\": \"dpdk-impossible\",
    \"ingress_nic\": \"eth0\",
    \"egress_nic\": \"eth1\",
    \"cores\": 99,
    \"hugepages\": 64
  }"
jq . /tmp/dpdk-err.json

echo "== 6. 撤销预留（释放 CPU / VF / IOMMU 组 / 大页，可再次分配） =="
curl -fsS -o /dev/null -w 'DELETE HTTP %{http_code}\n' \
  -X DELETE "${BASE}/reservations/${CID}"

echo "== 7. 撤销后同规格可再次申请成功 =="
curl -fsS -o /dev/null -w 're-reserve HTTP %{http_code}\n' -X POST "${BASE}/reservations" \
  -H 'Content-Type: application/json' \
  -d "{
    \"container_id\": \"${CID}-rebirth\",
    \"ingress_nic\": \"eth0\",
    \"egress_nic\": \"eth1\",
    \"cores\": 2,
    \"hugepages\": 128
  }"
curl -fsS -o /dev/null -w 'cleanup DELETE HTTP %{http_code}\n' \
  -X DELETE "${BASE}/reservations/${CID}-rebirth"
