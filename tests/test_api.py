"""端到端测试：通过 FastAPI TestClient 覆盖全部分配规则与并发安全。"""
from __future__ import annotations

import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("RESERVATION_DB", str(db_path))
    monkeypatch.setenv(
        "INVENTORY_FILE",
        os.path.join(os.path.dirname(__file__), "..", "data", "inventory.json"),
    )
    # 配置在 import 时固化，需要 reload 并重建 app
    import importlib

    from app import config, database, main
    importlib.reload(config)
    importlib.reload(database)
    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c
    try:
        main.get_conn().close()
    except AssertionError:
        pass


def _req(container_id, ingress="eth0", egress="eth1", cores=1, hugepages=64):
    return {
        "container_id": container_id,
        "ingress_nic": ingress,
        "egress_nic": egress,
        "cores": cores,
        "hugepages": hugepages,
    }


# ---------------- 基础 ----------------

def test_health_and_inventory(client):
    assert client.get("/health").json() == {"status": "ok"}
    inv = client.get("/inventory").json()
    assert inv["reservations_total"] == 0
    # 8 个物理核，其中 1 个采集时忙
    assert len(inv["cores"]) == 8
    idle_cores = [c for c in inv["cores"] if c["available"]]
    assert len(idle_cores) == 7
    # VF 清单标明网卡与 IOMMU 组
    vf = inv["vfs"][0]
    assert {"nic_name", "iommu_group", "pci_address", "numa_node"} <= set(vf)
    # 两个 NUMA 节点的大页
    assert {h["numa_node"] for h in inv["hugepages"]} == {0, 1}


def test_reserve_basic_returns_cpus_vfs_hugepages(client):
    resp = client.post("/reservations", json=_req("dpdk-1", cores=2, hugepages=128))
    assert resp.status_code == 201
    body = resp.json()
    assert body["container_id"] == "dpdk-1"
    assert body["numa_node"] == 0
    assert body["hugepages"] == 128
    assert body["hugepage_size_kb"] == 2048
    # 两个整核 -> 每个核 2 个 SMT 线程
    assert len(body["cpus"]) == 2
    all_cpus = [cpu for c in body["cpus"] for cpu in c["cpus"]]
    assert len(all_cpus) == 4
    # 两个 VF，角色齐全
    roles = {v["role"] for v in body["vfs"]}
    assert roles == {"ingress", "egress"}
    nics = {v["nic_name"] for v in body["vfs"]}
    assert nics == {"eth0", "eth1"}
    # 全部资源在同一 NUMA
    assert all(v["numa_node"] == 0 for v in body["vfs"])
    assert all(c["numa_node"] == 0 for c in body["cpus"])


# ---------------- 整核规则 ----------------

def test_busy_core_never_allocated(client):
    # NUMA0 有 3 个空闲整核（core 0/1/2），core3 采集时忙，不能被选到。
    # 一次申请 3 核，应取走全部空闲整核，且绝不包含忙核线程 3/11。
    r = client.post("/reservations", json=_req("c0", cores=3, hugepages=16))
    assert r.status_code == 201
    assert r.json()["numa_node"] == 0
    used = {cpu for c in r.json()["cpus"] for cpu in c["cpus"]}
    assert not used.intersection({3, 11})
    inv = client.get("/inventory").json()
    busy = [c for c in inv["cores"] if not c["idle_at_boot"]][0]
    assert busy["core_id"] == 3 and busy["available"] is False
    # 节点0 已无空闲整核：再申请 1 个核，节点0 放不下，
    # 而 eth0/eth1 只存在于节点0 -> 整笔失败且原预留不变
    r2 = client.post("/reservations", json=_req("c1", cores=1, hugepages=16))
    assert r2.status_code == 409
    assert "空闲整核不足" in r2.json()["detail"]
    assert len(client.get("/reservations").json()) == 1


def test_whole_core_all_threads_returned_and_locked(client):
    r = client.post("/reservations", json=_req("c1", cores=1, hugepages=16))
    cpus = r.json()["cpus"][0]["cpus"]
    assert cpus == [0, 8]  # 整核的两个 SMT 线程一起给出
    inv = client.get("/inventory").json()
    locked = {t for c in inv["cores"] if c["reserved_by"] for t in c["threads"]}
    assert set(cpus) <= locked


# ---------------- IOMMU 组互斥 ----------------

def test_same_iommu_group_blocked(client):
    # eth0/vf2(组12) 与 eth1/vf0(组12) 同属一个 IOMMU 组。
    # c1：eth0 选 vf0(组10)，eth1 选 vf0(组12)
    r1 = client.post("/reservations", json=_req("c1", cores=1, hugepages=16))
    assert r1.status_code == 201
    groups1 = {v["iommu_group"] for v in r1.json()["vfs"]}
    assert 12 in groups1
    # c2：eth0 选 vf1(组11)，eth1 选 vf1(组13) —— 成功且与 c1 组不重叠
    r2 = client.post("/reservations", json=_req("c2", cores=1, hugepages=16))
    assert r2.status_code == 201
    groups2 = {v["iommu_group"] for v in r2.json()["vfs"]}
    assert groups1.isdisjoint(groups2)
    # 清单视图：eth0/vf2 自身未被预留，但因同组(12)的 eth1/vf0 被占用而不可再分
    inv = client.get("/inventory").json()
    blocked = next(
        v for v in inv["vfs"]
        if v["nic_name"] == "eth0" and v["vf_index"] == 2
    )
    assert blocked["reserved_by"] is None and blocked["available"] is False
    # c3：eth0 只能选 vf2，但其 IOMMU 组 12 已被 c1 占用 -> 无解
    r3 = client.post("/reservations", json=_req("c3", cores=1, hugepages=16))
    assert r3.status_code == 409
    assert "IOMMU" in r3.json()["detail"]
    # 失败不留任何痕迹
    assert len(client.get("/reservations").json()) == 2


# ---------------- 回滚 / 校验 ----------------

def test_failed_request_rolls_back(client):
    # 申请超过节点大页容量（NUMA0 512），且两个节点都放不下 -> 整笔失败
    r = client.post("/reservations", json=_req("big", cores=1, hugepages=1024))
    assert r.status_code == 409
    assert client.get("/reservations").json() == []
    inv = client.get("/inventory").json()
    assert inv["reservations_total"] == 0
    assert all(h["reserved"] == 0 for h in inv["hugepages"])
    assert all(c["reserved_by"] is None for c in inv["cores"])


def test_duplicate_container_id_rejected(client):
    assert client.post("/reservations", json=_req("dup")).status_code == 201
    r = client.post("/reservations", json=_req("dup"))
    assert r.status_code == 409
    assert "已存在" in r.json()["detail"]


def test_same_nic_for_ingress_egress_rejected(client):
    payload = _req("x", ingress="eth0", egress="eth0")
    r = client.post("/reservations", json=payload)
    assert r.status_code == 409
    assert "不同的网卡" in r.json()["detail"]


def test_unknown_nic_rejected(client):
    r = client.post("/reservations", json=_req("x", ingress="eth9", egress="eth1"))
    assert r.status_code == 409
    assert "不存在网卡" in r.json()["detail"]


def test_validation_errors(client):
    bad = _req("x")
    bad["cores"] = 0
    assert client.post("/reservations", json=bad).status_code == 422
    bad2 = _req("x")
    bad2["hugepages"] = -3
    assert client.post("/reservations", json=bad2).status_code == 422


# ---------------- NUMA 选择 ----------------

def test_fallback_to_other_numa_node(client):
    # 用 eth2/eth3（只存在于 NUMA1）验证：节点1 资源充足时直接落在节点1，
    # 且核、VF、大页全部同节点
    r = client.post(
        "/reservations",
        json=_req("n1", ingress="eth2", egress="eth3", cores=2, hugepages=32),
    )
    assert r.status_code == 201
    body = r.json()
    assert body["numa_node"] == 1
    assert {v["nic_name"] for v in body["vfs"]} == {"eth2", "eth3"}
    assert all(c["numa_node"] == 1 for c in body["cpus"])

    # 跨节点网卡组合无解（eth0 在节点0、eth2 在节点1，没有公共节点）
    r2 = client.post(
        "/reservations",
        json=_req("cross", ingress="eth0", egress="eth2", cores=1, hugepages=16),
    )
    assert r2.status_code == 409
    detail = r2.json()["detail"]
    assert "节点0" in detail and "节点1" in detail


def test_numa0_exhausted_then_node1_succeeds(client):
    # 节点0 大页 512：先占 500，节点0 剩余 12 < 新申请的 64；
    # eth0/eth1 只在节点0 -> 该组合失败；同额度的 eth2/eth3 在节点1 成功
    r0 = client.post(
        "/reservations",
        json=_req("hp0", ingress="eth0", egress="eth1", cores=1, hugepages=500),
    )
    assert r0.status_code == 201 and r0.json()["numa_node"] == 0
    r_fail = client.post(
        "/reservations",
        json=_req("hp1", ingress="eth0", egress="eth1", cores=1, hugepages=64),
    )
    assert r_fail.status_code == 409
    r_ok = client.post(
        "/reservations",
        json=_req("hp2", ingress="eth2", egress="eth3", cores=1, hugepages=64),
    )
    assert r_ok.status_code == 201 and r_ok.json()["numa_node"] == 1


def test_hugepage_exhaustion_on_node(client):
    # NUMA1 只有 256 页：先占 200，再申请 128 应在 NUMA1 失败；
    # 但 eth2/eth3 只存在于 NUMA1，所以整体无解
    r1 = client.post(
        "/reservations",
        json=_req("h1", ingress="eth2", egress="eth3", cores=1, hugepages=200),
    )
    assert r1.status_code == 201
    r2 = client.post(
        "/reservations",
        json=_req("h2", ingress="eth2", egress="eth3", cores=1, hugepages=128),
    )
    assert r2.status_code == 409
    assert "大页不足" in r2.json()["detail"]
    # 失败的申请不影响已有预留
    assert len(client.get("/reservations").json()) == 1


# ---------------- 撤销与复用 ----------------

def test_release_then_resources_reusable(client):
    r = client.post("/reservations", json=_req("rel", cores=2, hugepages=128))
    assert r.status_code == 201
    cpus = {cpu for c in r.json()["cpus"] for cpu in c["cpus"]}

    assert client.delete("/reservations/rel").status_code == 204
    assert client.get("/reservations/rel").status_code == 404
    inv = client.get("/inventory").json()
    assert all(c["reserved_by"] is None for c in inv["cores"])
    assert all(h["reserved"] == 0 for h in inv["hugepages"])

    # 同样的资源可以再次被申请到
    r2 = client.post("/reservations", json=_req("rel2", cores=2, hugepages=128))
    assert r2.status_code == 201
    cpus2 = {cpu for c in r2.json()["cpus"] for cpu in c["cpus"]}
    assert cpus == cpus2


def test_delete_unknown_returns_404(client):
    assert client.delete("/reservations/nope").status_code == 404


# ---------------- 并发 ----------------

def test_concurrent_requests_no_overcommit(client):
    # 节点0：eth0 只有 3 个 VF 且其中组12与 eth1 共享，实际只够 2 个容器；
    # 并发提交 6 个单核申请，成功者拿到的 CPU/VF/IOMMU 组两两不重叠。
    barrier = threading.Barrier(6)

    def fire(i):
        barrier.wait()
        return client.post(
            "/reservations", json=_req(f"par-{i}", cores=1, hugepages=16)
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fire, range(6)))

    ok = [r for r in results if r.status_code == 201]
    fail = [r for r in results if r.status_code == 409]
    assert len(ok) >= 1
    assert len(ok) + len(fail) == 6

    # 成功的申请之间 CPU、VF、IOMMU 组均不重叠
    all_cpus, all_vfs, all_groups = [], [], []
    for r in ok:
        body = r.json()
        all_cpus.extend(cpu for c in body["cpus"] for cpu in c["cpus"])
        all_vfs.extend(v["pci_address"] for v in body["vfs"])
        all_groups.extend(v["iommu_group"] for v in body["vfs"])
    assert len(all_cpus) == len(set(all_cpus))
    assert len(all_vfs) == len(set(all_vfs))
    assert len(all_groups) == len(set(all_groups))

    # 数据库层面也没有任何重复占用
    from app.main import get_conn
    conn = get_conn()
    n_cpus = conn.execute("SELECT COUNT(*) FROM reserved_cpus").fetchone()[0]
    n_distinct = conn.execute(
        "SELECT COUNT(DISTINCT cpu_id) FROM reserved_cpus"
    ).fetchone()[0]
    assert n_cpus == n_distinct
    n_groups = conn.execute(
        "SELECT COUNT(*) FROM reserved_iommu_groups"
    ).fetchone()[0]
    n_distinct_groups = conn.execute(
        "SELECT COUNT(DISTINCT iommu_group) FROM reserved_iommu_groups"
    ).fetchone()[0]
    assert n_groups == n_distinct_groups
