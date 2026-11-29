# DPDK 双口转发容器资源预留 API（单机）

为双口 DPDK 转发容器在启动前一次性预留 **整核 CPU、SR-IOV VF（两块网卡各一个）、
2 MiB 大页**，并保证三者落在同一 NUMA 节点。FastAPI + SQLite，Docker Compose 启动。

## 1. 资源模型与采集

服务启动时生成一次资源清单（`GET /inventory` 可随时查看实时占用）：

| 资源 | 采集方式（生产，sysfs） | 关键字段 |
| --- | --- | --- |
| SMT 线程组/整核 | `/sys/devices/system/cpu/cpuN/topology/{core_id,physical_package_id}` 聚合 | 物理核编号、全部逻辑 CPU、NUMA、启动时是否全线程空闲 |
| CPU 空闲状态 | 两次采样 `/proc/stat`（默认间隔 0.2s），忙时占比阈值默认 0（要求完全空闲） | `idle` |
| 2 MiB 大页 | `/sys/devices/system/node/nodeN/hugepages/hugepages-2048kB/{nr,free}_hugepages` | NUMA、总页数、空闲页数 |
| SR-IOV VF | `/sys/class/net/<nic>/device/virtfn*` 软链 | BDF、网卡名、VF 序号、NUMA、**IOMMU 组** |

- 清单优先取 `INVENTORY_FILE`（静态 JSON，演示/测试可复现）；文件不存在时自动走 sysfs。
- 生产容器挂载 `/sys:/sys:ro` 并去掉 `INVENTORY_FILE` 即自动采集（compose 中已留注释）。
- 只有 **采集时该核所有 SMT 线程都空闲** 的整核才参与分配；返回给编排器的是整核的全部逻辑 CPU 编号。

## 2. 分配规则

1. 入向、出向网卡各分配 1 个 VF，两块网卡必须不同；
2. 两个 VF、申请的全部物理核、大页必须在 **同一个 NUMA 节点**；逐节点尝试，任一节点可行即落单；
3. 核按整核分配（含全部 SMT 线程），忙核、已预留核不参与；
4. **同一 IOMMU 组在任意时刻只能属于一个容器**——即使同组的另一个 VF 本身没被预留也不可再分；
5. 大页按节点记账，已占 + 申请不得超过该节点空闲页数；
6. 任一条件不满足则整笔失败（HTTP 409），事务回滚，已有预留不受影响；
7. 撤销后 CPU、VF、IOMMU 组、大页全部归还，可再次分配。

## 3. 并发安全

- SQLite 启用 **WAL**；所有写操作在一个 `BEGIN IMMEDIATE` 事务内完成「检查 + 占用」，
  申请在数据库层串行化，并发请求不会重复占用同一资源；
- 占用表带唯一约束兜底：`reserved_cpus.cpu_id`、`reserved_vfs.vf_uid`、
  `reserved_iommu_groups.iommu_group`、`reservations.container_id`、`reserved_cores.core_uid`；
- 服务按线程持有独立连接（`ConnectionPool`），`busy_timeout=30s` 处理锁等待；
- Compose 固定单 uvicorn worker（SQLite 单写者模型），读请求仍由事件循环并发处理。

## 4. 启动

```bash
docker compose up --build -d
docker compose logs -f
# 交互式 API 文档： http://127.0.0.1:8000/docs
```

数据持久化在 `./data`（SQLite 库 `reservation.db`；种子清单 `inventory.json`）。
重启服务时库内预留保留；需要重置直接删除 `data/reservation.db*` 后重启。

本地裸跑（开发/测试）：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

## 5. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/inventory` | 资源清单与实时可用/占用状态（VF 含网卡与 IOMMU 组） |
| POST | `/reservations` | 申请预留（全有或全无），201 返回 CPU 编号、VF、大页节点 |
| GET | `/reservations` | 全部预留 |
| GET | `/reservations/{container_id}` | 单个预留 |
| DELETE | `/reservations/{container_id}` | 撤销（204）；不存在返回 404 |

### 申请示例

```bash
curl -X POST http://127.0.0.1:8000/reservations \
  -H 'Content-Type: application/json' \
  -d '{
    "container_id": "dpdk-app-1",
    "ingress_nic": "eth0",
    "egress_nic": "eth1",
    "cores": 2,
    "hugepages": 128
  }'
```

响应（`cpus` 即可直接写入容器 cpuset 的逻辑 CPU；两个 VF 与核/大页同 NUMA）：

```json
{
  "container_id": "dpdk-app-1",
  "numa_node": 0,
  "cpus": [
    {"numa_node": 0, "core_id": 0, "cpus": [0, 8]},
    {"numa_node": 0, "core_id": 1, "cpus": [1, 9]}
  ],
  "vfs": [
    {"role": "ingress", "nic_name": "eth0", "pci_address": "0000:81:02.0",
     "vf_index": 0, "iommu_group": 10, "numa_node": 0},
    {"role": "egress",  "nic_name": "eth1", "pci_address": "0000:81:0a.0",
     "vf_index": 0, "iommu_group": 12, "numa_node": 0}
  ],
  "hugepages": 128,
  "hugepage_size_kb": 2048
}
```

无解时（409，整笔退回，错误信息列出每个 NUMA 节点失败原因）：

```json
{"detail": "没有任何 NUMA 节点能同时满足两块网卡 VF、10 个整核与 64 个大页的要求。各节点原因: 节点0: NUMA 节点 0 空闲整核不足: 需要 10，可用 3；节点1: NUMA 节点 1 的网卡 eth0 没有可用 VF（VF 已被预留或其 IOMMU 组已被其他容器占用）"}
```

### 撤销示例

```bash
curl -X DELETE http://127.0.0.1:8000/reservations/dpdk-app-1 -i
# HTTP/1.1 204 No Content
```

更多流程见 `examples/api-examples.sh`，并发演示见 `examples/concurrent-demo.sh`
（脚本依赖 `jq`）。

## 6. 自测

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

## 7. 目录结构

```
app/
  config.py         # 环境变量配置
  models.py         # Pydantic 模型与入参校验
  collector.py      # sysfs 采集 + 静态清单加载
  database.py       # SQLite schema、连接池、事务
  allocator.py      # NUMA 同节点分配、整核/IOMMU/大页规则、撤销
  inventory_view.py # /inventory 实时视图
  main.py           # FastAPI 路由
data/inventory.json # 演示用种子清单（双 NUMA、忙核、同 IOMMU 组 VF 等场景）
tests/test_api.py   # 16 项端到端测试（含并发）
examples/           # curl 示例脚本
docker-compose.yml / Dockerfile
```

## 8. 已知边界（余项）

- 清单在进程启动时采集一次，运行期主机热插拨 VF/大页变化不会自动刷新；重置需重启服务。
- 大页只处理 2 MiB（`hugepages-2048kB`）；1 GiB 大页未纳入。
- 单机单实例设计，未做高可用；多机编排需在上层叠加。
- sysfs 自动采集已用假 sysfs 树验证逻辑，尚未在真实 SR-IOV/DPDK 主机上做硬件联调。
