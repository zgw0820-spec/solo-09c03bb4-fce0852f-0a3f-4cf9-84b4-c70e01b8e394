"""GET /inventory 的实时视图：在静态清单基础上叠加当前预留状态。"""
from __future__ import annotations

import sqlite3


def build_inventory(conn: sqlite3.Connection) -> dict:
    cores = []
    for row in conn.execute(
        """
        SELECT c.core_uid, c.core_id, c.node_id, c.idle_at_boot,
               GROUP_CONCAT(t.cpu_id) AS cpu_ids,
               rc.reservation_id AS rid,
               r.container_id AS container_id
        FROM cores c
        JOIN cpu_threads t ON t.core_uid = c.core_uid
        LEFT JOIN reserved_cores rc ON rc.core_uid = c.core_uid
        LEFT JOIN reservations r ON r.reservation_id = rc.reservation_id
        GROUP BY c.core_uid
        ORDER BY c.node_id, c.core_id
        """
    ):
        threads = [int(x) for x in row["cpu_ids"].split(",")]
        reserved = row["rid"] is not None
        cores.append({
            "core_id": row["core_id"],
            "numa_node": row["node_id"],
            "threads": threads,
            "idle_at_boot": bool(row["idle_at_boot"]),
            "available": bool(row["idle_at_boot"]) and not reserved,
            "reserved_by": row["container_id"],
        })

    hugepages = []
    for row in conn.execute(
        """
        SELECT h.node_id, h.size_kb, h.total_pages, h.free_at_boot,
               COALESCE((SELECT SUM(pages) FROM reserved_hugepages rh
                         WHERE rh.node_id = h.node_id), 0) AS reserved_pages
        FROM hugepages h ORDER BY h.node_id
        """
    ):
        reserved = int(row["reserved_pages"])
        hugepages.append({
            "numa_node": row["node_id"],
            "size_kb": row["size_kb"],
            "total": row["total_pages"],
            "free_at_boot": row["free_at_boot"],
            "reserved": reserved,
            "available": int(row["free_at_boot"]) - reserved,
        })

    vfs = []
    for row in conn.execute(
        """
        SELECT v.vf_uid, v.pci_address, v.nic_name, v.vf_index,
               v.node_id, v.iommu_group,
               rv.role AS role, r.container_id AS container_id,
               rig.reservation_id AS group_rid
        FROM vfs v
        LEFT JOIN reserved_vfs rv ON rv.vf_uid = v.vf_uid
        LEFT JOIN reservations r ON r.reservation_id = rv.reservation_id
        LEFT JOIN reserved_iommu_groups rig
               ON rig.iommu_group = v.iommu_group
        ORDER BY v.node_id, v.nic_name, v.vf_index
        """
    ):
        vfs.append({
            "pci_address": row["pci_address"],
            "nic_name": row["nic_name"],
            "vf_index": row["vf_index"],
            "numa_node": row["node_id"],
            "iommu_group": row["iommu_group"],
            "reserved_by": row["container_id"],
            "role": row["role"],
            # VF 自身未被预留，但其 IOMMU 组里别的 VF 被占用时同样不可再分配
            "available": row["group_rid"] is None,
        })

    summary = conn.execute(
        "SELECT COUNT(*) AS n FROM reservations"
    ).fetchone()["n"]
    return {
        "reservations_total": summary,
        "cores": cores,
        "hugepages": hugepages,
        "vfs": vfs,
    }
