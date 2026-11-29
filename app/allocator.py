"""资源分配器。

分配规则（与需求逐条对应）：
1. 入向、出向各取 1 个 VF，两张网卡必须不同，且与核、大页位于同一 NUMA 节点；
2. 只有采集时全部 SMT 线程都空闲、且未被预留的整核可用；
3. 同一 IOMMU 组在任意时刻只能属于一个容器（DB 唯一约束 + 事务内预检）；
4. 大页按节点记账，已占页数 + 申请页数不得超过该节点空闲页数；
5. 任一环节无解则整笔回滚，已有预留不受影响；
6. 全部检查与写入在同一个 ``BEGIN IMMEDIATE`` 事务内完成，并发申请串行化，
   不会重复占用同一资源。
"""
from __future__ import annotations

import sqlite3

from .models import (
    ReservationRequest,
    ReservationResponse,
    ReservationSummary,
    ReservedCpu,
    ReservedVf,
)


class AllocationError(Exception):
    """无可行组合或请求非法（HTTP 层映射为 409/400）。"""


# ---------------- 只读查询 ----------------

def list_nics(conn: sqlite3.Connection) -> set[str]:
    return {r["nic_name"] for r in conn.execute("SELECT DISTINCT nic_name FROM vfs")}


def _pick_vf(
    conn: sqlite3.Connection, nic: str, node: int, used_groups: set[int]
) -> sqlite3.Row:
    """在指定网卡 + NUMA 节点上挑一个未预留且 IOMMU 组未被占用的 VF。"""
    row = conn.execute(
        """
        SELECT v.* FROM vfs v
        WHERE v.nic_name = ?
          AND v.node_id = ?
          AND NOT EXISTS (SELECT 1 FROM reserved_vfs rv WHERE rv.vf_uid = v.vf_uid)
          AND v.iommu_group NOT IN (
              SELECT iommu_group FROM reserved_iommu_groups
          )
        ORDER BY v.vf_index
        LIMIT 1
        """,
        (nic, node),
    ).fetchone()
    if row is None:
        raise AllocationError(
            f"NUMA 节点 {node} 的网卡 {nic} 没有可用 VF"
            "（VF 已被预留或其 IOMMU 组已被其他容器占用）"
        )
    if row["iommu_group"] in used_groups:
        raise AllocationError(
            f"网卡 {nic} 候选 VF 的 IOMMU 组 {row['iommu_group']} 与本申请另一块网卡冲突"
        )
    return row


def _free_cores(conn: sqlite3.Connection, node: int) -> list[sqlite3.Row]:
    """该节点上采集时空闲、且整核未被预留的物理核。"""
    # fetchall：立即释放游标，避免未消费行阻塞同一事务内的后续写入
    return conn.execute(
        """
        SELECT c.core_uid, c.core_id,
               GROUP_CONCAT(t.cpu_id) AS cpu_ids
        FROM cores c
        JOIN cpu_threads t ON t.core_uid = c.core_uid
        WHERE c.node_id = ?
          AND c.idle_at_boot = 1
          AND NOT EXISTS (
              SELECT 1 FROM reserved_cores rc WHERE rc.core_uid = c.core_uid
          )
        GROUP BY c.core_uid
        ORDER BY c.core_id
        """,
        (node,),
    ).fetchall()


def _free_hugepages(conn: sqlite3.Connection, node: int) -> int:
    row = conn.execute(
        "SELECT free_at_boot FROM hugepages WHERE node_id = ?", (node,)
    ).fetchone()
    if row is None:
        return 0
    used = conn.execute(
        "SELECT COALESCE(SUM(pages), 0) AS used FROM reserved_hugepages WHERE node_id = ?",
        (node,),
    ).fetchone()["used"]
    return int(row["free_at_boot"]) - int(used)


def _candidate_nodes(conn: sqlite3.Connection) -> list[int]:
    return [r["node_id"] for r in conn.execute(
        "SELECT node_id FROM numa_nodes ORDER BY node_id"
    )]


# ---------------- 申请 / 撤销 ----------------

def reserve(
    conn: sqlite3.Connection, req: ReservationRequest
) -> ReservationResponse:
    if req.ingress_nic == req.egress_nic:
        raise AllocationError("入向网卡与出向网卡必须是两块不同的网卡")

    known_nics = list_nics(conn)
    for nic in (req.ingress_nic, req.egress_nic):
        if nic not in known_nics:
            raise AllocationError(f"清单中不存在网卡: {nic}")

    from .database import transaction

    with transaction(conn):
        # 容器 ID 唯一
        dup = conn.execute(
            "SELECT 1 FROM reservations WHERE container_id = ?",
            (req.container_id,),
        ).fetchone()
        if dup:
            raise AllocationError(f"容器 {req.container_id} 已存在预留")

        errors: list[str] = []
        for node in _candidate_nodes(conn):
            try:
                # 可行性检查全部为 SELECT，失败的节点不会留下任何写入；
                # 全部条件满足后才在同一事务内一次性 INSERT。
                return _try_reserve_on_node(conn, req, node)
            except AllocationError as exc:
                # 继续尝试其他 NUMA 节点（例如本节点核不足，但网卡 VF 在另一节点）
                errors.append(f"节点{node}: {exc}")
                continue
        raise AllocationError(
            f"没有任何 NUMA 节点能同时满足两块网卡 VF、{req.cores} 个整核与"
            f" {req.hugepages} 个大页的要求。各节点原因: " + "；".join(errors)
        )


def _try_reserve_on_node(
    conn: sqlite3.Connection, req: ReservationRequest, node: int
) -> ReservationResponse:
    # 1) 两个 VF（同一 NUMA，IOMMU 组互不相同且未被别人占用）
    used_groups: set[int] = set()
    ingress = _pick_vf(conn, req.ingress_nic, node, used_groups)
    used_groups.add(ingress["iommu_group"])
    egress = _pick_vf(conn, req.egress_nic, node, used_groups)

    # 2) 整核
    cores = _free_cores(conn, node)
    if len(cores) < req.cores:
        raise AllocationError(
            f"NUMA 节点 {node} 空闲整核不足: 需要 {req.cores}，可用 {len(cores)}"
        )
    chosen = cores[: req.cores]

    # 3) 大页
    free_pages = _free_hugepages(conn, node)
    if free_pages < req.hugepages:
        raise AllocationError(
            f"NUMA 节点 {node} 2MiB 大页不足: 需要 {req.hugepages}，可用 {free_pages}"
        )

    # ---- 全部满足，一次写入 ----
    cur = conn.execute(
        "INSERT INTO reservations(container_id, node_id, hugepages) VALUES (?, ?, ?)",
        (req.container_id, node, req.hugepages),
    )
    rid = cur.lastrowid

    conn.execute(
        "INSERT INTO reserved_hugepages(reservation_id, node_id, pages) VALUES (?, ?, ?)",
        (rid, node, req.hugepages),
    )
    for role, vf in (("ingress", ingress), ("egress", egress)):
        conn.execute(
            "INSERT INTO reserved_vfs(vf_uid, reservation_id, role) VALUES (?, ?, ?)",
            (vf["vf_uid"], rid, role),
        )
        # 同组已存在会触发主键冲突 -> 上层回滚（预检之外的兜底）
        conn.execute(
            "INSERT INTO reserved_iommu_groups(iommu_group, reservation_id)"
            " VALUES (?, ?)",
            (vf["iommu_group"], rid),
        )
    for core in chosen:
        conn.execute(
            "INSERT INTO reserved_cores(reservation_id, core_uid) VALUES (?, ?)",
            (rid, core["core_uid"]),
        )
        for cpu_id in (int(x) for x in core["cpu_ids"].split(",")):
            conn.execute(
                "INSERT INTO reserved_cpus(cpu_id, reservation_id) VALUES (?, ?)",
                (cpu_id, rid),
            )

    return _build_response(conn, rid)


def release(conn: sqlite3.Connection, container_id: str) -> bool:
    """撤销预留；幂等，返回是否实际删除了记录。"""
    from .database import transaction

    with transaction(conn):
        row = conn.execute(
            "SELECT reservation_id FROM reservations WHERE container_id = ?",
            (container_id,),
        ).fetchone()
        if row is None:
            return False
        # 外键 ON DELETE CASCADE 会连带释放 cpu/vf/iommu/大页/整核占用
        conn.execute(
            "DELETE FROM reservations WHERE reservation_id = ?",
            (row["reservation_id"],),
        )
        return True


def get_reservation(
    conn: sqlite3.Connection, container_id: str
) -> ReservationSummary | None:
    row = conn.execute(
        "SELECT * FROM reservations WHERE container_id = ?", (container_id,)
    ).fetchone()
    if row is None:
        return None
    return _build_summary(conn, row)


def list_reservations(conn: sqlite3.Connection) -> list[ReservationSummary]:
    rows = conn.execute(
        "SELECT * FROM reservations ORDER BY reservation_id"
    ).fetchall()
    return [_build_summary(conn, r) for r in rows]


# ---------------- 响应组装 ----------------

def _build_response(conn: sqlite3.Connection, rid: int) -> ReservationResponse:
    r = conn.execute(
        "SELECT * FROM reservations WHERE reservation_id = ?", (rid,)
    ).fetchone()
    summary = _build_summary(conn, r)
    hp_size = conn.execute(
        "SELECT size_kb FROM hugepages WHERE node_id = ?", (r["node_id"],)
    ).fetchone()["size_kb"]
    return ReservationResponse(
        container_id=summary.container_id,
        numa_node=summary.numa_node,
        cpus=summary.cpus,
        vfs=summary.vfs,
        hugepages=summary.hugepages,
        hugepage_size_kb=hp_size,
    )


def _build_summary(
    conn: sqlite3.Connection, r: sqlite3.Row
) -> ReservationSummary:
    cpus: list[ReservedCpu] = []
    core_rows = conn.execute(
        """
        SELECT c.core_id, c.node_id, GROUP_CONCAT(t.cpu_id) AS cpu_ids
        FROM reserved_cores rc
        JOIN cores c ON c.core_uid = rc.core_uid
        JOIN cpu_threads t ON t.core_uid = c.core_uid
        WHERE rc.reservation_id = ?
        GROUP BY c.core_uid
        ORDER BY c.core_id
        """,
        (r["reservation_id"],),
    ).fetchall()
    for cr in core_rows:
        cpus.append(ReservedCpu(
            numa_node=cr["node_id"],
            core_id=cr["core_id"],
            cpus=[int(x) for x in cr["cpu_ids"].split(",")],
        ))

    vfs: list[ReservedVf] = []
    vf_rows = conn.execute(
        """
        SELECT rv.role, v.nic_name, v.pci_address, v.vf_index,
               v.iommu_group, v.node_id
        FROM reserved_vfs rv JOIN vfs v ON v.vf_uid = rv.vf_uid
        WHERE rv.reservation_id = ?
        ORDER BY rv.role
        """,
        (r["reservation_id"],),
    ).fetchall()
    for vr in vf_rows:
        vfs.append(ReservedVf(
            role=vr["role"],
            nic_name=vr["nic_name"],
            pci_address=vr["pci_address"],
            vf_index=vr["vf_index"],
            iommu_group=vr["iommu_group"],
            numa_node=vr["node_id"],
        ))

    return ReservationSummary(
        container_id=r["container_id"],
        numa_node=r["node_id"],
        cores=len(cpus),
        hugepages=r["hugepages"],
        vfs=vfs,
        cpus=cpus,
    )
