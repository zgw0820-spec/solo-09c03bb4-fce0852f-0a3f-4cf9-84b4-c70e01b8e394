"""SQLite 持久层。

并发安全策略：
- 启用 WAL，允许一个写事务与多个读事务并行；
- 所有写操作在同一连接上以 ``BEGIN IMMEDIATE`` 开始，立刻拿到写锁，
  申请全流程在一个事务内完成（检查 + 占用），杜绝并发申请重复占用；
- 关键占用表加唯一约束（CPU / VF / IOMMU 组 / 容器 ID）作为第二道防线；
- busy_timeout 让锁竞争时等待而不是立即报错。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from collections.abc import Iterator

from .models import Inventory

SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    loaded_at TEXT NOT NULL DEFAULT (datetime('now')),
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS numa_nodes (
    node_id INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS cores (
    core_uid INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id INTEGER NOT NULL REFERENCES numa_nodes(node_id),
    core_id INTEGER NOT NULL,
    phys_pkg INTEGER NOT NULL DEFAULT 0,
    idle_at_boot INTEGER NOT NULL,
    UNIQUE (phys_pkg, core_id)
);

CREATE TABLE IF NOT EXISTS cpu_threads (
    cpu_id INTEGER PRIMARY KEY,
    core_uid INTEGER NOT NULL REFERENCES cores(core_uid),
    node_id INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS hugepages (
    node_id INTEGER PRIMARY KEY REFERENCES numa_nodes(node_id),
    size_kb INTEGER NOT NULL,
    total_pages INTEGER NOT NULL,
    free_at_boot INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS vfs (
    vf_uid INTEGER PRIMARY KEY AUTOINCREMENT,
    pci_address TEXT NOT NULL UNIQUE,
    nic_name TEXT NOT NULL,
    vf_index INTEGER NOT NULL,
    node_id INTEGER NOT NULL REFERENCES numa_nodes(node_id),
    iommu_group INTEGER NOT NULL,
    UNIQUE (nic_name, vf_index)
);

CREATE TABLE IF NOT EXISTS reservations (
    reservation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    container_id TEXT NOT NULL UNIQUE,
    node_id INTEGER NOT NULL REFERENCES numa_nodes(node_id),
    hugepages INTEGER NOT NULL CHECK (hugepages > 0),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS reserved_cores (
    reservation_id INTEGER NOT NULL REFERENCES reservations(reservation_id) ON DELETE CASCADE,
    core_uid INTEGER NOT NULL UNIQUE REFERENCES cores(core_uid),
    PRIMARY KEY (reservation_id, core_uid)
);

CREATE TABLE IF NOT EXISTS reserved_cpus (
    cpu_id INTEGER PRIMARY KEY REFERENCES cpu_threads(cpu_id),
    reservation_id INTEGER NOT NULL REFERENCES reservations(reservation_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS reserved_vfs (
    vf_uid INTEGER PRIMARY KEY REFERENCES vfs(vf_uid),
    reservation_id INTEGER NOT NULL REFERENCES reservations(reservation_id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('ingress', 'egress'))
);

-- 同一 IOMMU 组只能给一个容器（含同组多 VF 的情况，由唯一约束兜底）
CREATE TABLE IF NOT EXISTS reserved_iommu_groups (
    iommu_group INTEGER PRIMARY KEY,
    reservation_id INTEGER NOT NULL REFERENCES reservations(reservation_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS reserved_hugepages (
    reservation_id INTEGER PRIMARY KEY REFERENCES reservations(reservation_id) ON DELETE CASCADE,
    node_id INTEGER NOT NULL,
    pages INTEGER NOT NULL CHECK (pages > 0)
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    # check_same_thread=False：连接按线程借还（见 ConnectionPool），
    # 同一连接不会被两个线程同时使用。
    conn = sqlite3.connect(
        db_path, timeout=30, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


class ConnectionPool:
    """每线程一个连接的池。

    SQLite 单连接同时只能承载一个事务，FastAPI 的同步路由在线程池中执行，
    因此按线程借用独立连接；写事务由 ``BEGIN IMMEDIATE`` 在数据库层串行化，
    WAL 允许读写并发。
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._local = threading.local()

    def initialize(self, inventory: Inventory, source: str) -> None:
        """建表并在空库上导入清单；已有数据（重启场景）保持不变。"""
        conn = connect(self.db_path)
        try:
            initialize(conn, inventory, source)
        finally:
            conn.close()

    def get(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = connect(self.db_path)
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """立即获取写锁的事务，异常自动回滚。"""
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


def initialize(conn: sqlite3.Connection, inventory: Inventory, source: str) -> None:
    """建表并在空库上导入清单；已有数据（重启场景）保持不变。"""
    conn.executescript(SCHEMA)
    already = conn.execute("SELECT 1 FROM inventory_meta WHERE id = 1").fetchone()
    if already:
        return
    with transaction(conn):
        nodes = {c.numa_node for c in inventory.cores}
        nodes |= {h.numa_node for h in inventory.hugepages}
        nodes |= {v.numa_node for v in inventory.vfs}
        conn.executemany(
            "INSERT INTO numa_nodes(node_id) VALUES (?)",
            [(n,) for n in sorted(nodes)],
        )
        for core in inventory.cores:
            cur = conn.execute(
                "INSERT INTO cores(node_id, core_id, phys_pkg, idle_at_boot)"
                " VALUES (?, ?, ?, ?)",
                (core.numa_node, core.core_id, 0, int(core.idle)),
            )
            core_uid = cur.lastrowid
            conn.executemany(
                "INSERT INTO cpu_threads(cpu_id, core_uid, node_id) VALUES (?, ?, ?)",
                [(cpu_id, core_uid, core.numa_node) for cpu_id in core.threads],
            )
        for hp in inventory.hugepages:
            conn.execute(
                "INSERT INTO hugepages(node_id, size_kb, total_pages, free_at_boot)"
                " VALUES (?, ?, ?, ?)",
                (hp.numa_node, hp.size_kb, hp.total, hp.free),
            )
        for vf in inventory.vfs:
            conn.execute(
                "INSERT INTO vfs(pci_address, nic_name, vf_index, node_id, iommu_group)"
                " VALUES (?, ?, ?, ?, ?)",
                (vf.pci_address, vf.nic_name, vf.vf_index, vf.numa_node, vf.iommu_group),
            )
        conn.execute(
            "INSERT INTO inventory_meta(id, source) VALUES (1, ?)", (source,),
        )
