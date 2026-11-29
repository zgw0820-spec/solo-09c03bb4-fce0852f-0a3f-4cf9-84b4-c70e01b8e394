"""资源清单采集。

两种来源，优先级：
1. ``INVENTORY_FILE`` 指向的静态 JSON（开发/测试/演示用，保证结果可复现）；
2. 真实主机的 sysfs 自动采集（生产用）：SMT 线程组、CPU 在线/空闲状态、
   各 NUMA 节点 2 MiB 大页、SR-IOV VF 及其 IOMMU 组。
"""
from __future__ import annotations

import json
import os
import time

from .config import Settings
from .models import CoreInfo, HugepageInfo, Inventory, VfInfo


# ---------------- 通用工具 ----------------

def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip()


def _read_cpu_list(path: str) -> list[int]:
    """解析 0-7,16-23 形式的 CPU 列表。"""
    text = _read_text(path)
    cpus: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            cpus.extend(range(int(lo), int(hi) + 1))
        else:
            cpus.append(int(part))
    return cpus


# ---------------- sysfs 采集 ----------------

def _read_online_cpus(root: str) -> set[int]:
    """online 可能不存在（容器内），此时退化为 present 列表。"""
    online_path = os.path.join(root, "devices/system/cpu/online")
    present_path = os.path.join(root, "devices/system/cpu/present")
    path = online_path if os.path.exists(online_path) else present_path
    return set(_read_cpu_list(path))


def _read_idle_cpus(root: str, sample_seconds: float, busy_threshold: float) -> set[int]:
    """两次采样 /proc/stat，忙时占比不超过阈值的 CPU 视为空闲。"""
    stat_path = os.path.join(root, "proc/stat")

    def snapshot() -> dict[int, tuple[int, int]]:
        out: dict[int, tuple[int, int]] = {}
        with open(stat_path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.startswith("cpu"):
                    continue
                fields = line.split()
                label = fields[0]
                if label == "cpu" or not label[3:].isdigit():
                    continue
                cpu_id = int(label[3:])
                nums = [int(x) for x in fields[1:]]
                idle = nums[3] + (nums[4] if len(nums) > 4 else 0)  # idle + iowait
                total = sum(nums)
                out[cpu_id] = (idle, total)
        return out

    first = snapshot()
    time.sleep(sample_seconds)
    second = snapshot()

    idle: set[int] = set()
    for cpu_id, (idle1, total1) in first.items():
        idle2, total2 = second.get(cpu_id, (idle1, total1))
        d_total = total2 - total1
        d_idle = idle2 - idle1
        if d_total <= 0:
            idle.add(cpu_id)
            continue
        busy_ratio = 1.0 - (d_idle / d_total)
        if busy_ratio <= busy_threshold:
            idle.add(cpu_id)
    return idle


def _collect_cores(root: str, online: set[int], idle: set[int]) -> list[CoreInfo]:
    cpu_root = os.path.join(root, "devices/system/cpu")
    # (physical_package_id, core_id) -> (numa_node, threads)
    groups: dict[tuple[int, int], tuple[int, list[int]]] = {}
    for name in sorted(os.listdir(cpu_root)):
        if not (name.startswith("cpu") and name[3:].isdigit()):
            continue
        cpu_id = int(name[3:])
        if cpu_id not in online:
            continue
        topo = os.path.join(cpu_root, name, "topology")
        core_id = int(_read_text(os.path.join(topo, "core_id")))
        phys_pkg = int(_read_text(os.path.join(topo, "physical_package_id")))
        numa_node = _cpu_numa_node(cpu_root, name)
        key = (phys_pkg, core_id)
        if key not in groups:
            groups[key] = (numa_node, [cpu_id])
        else:
            groups[key][1].append(cpu_id)

    cores: list[CoreInfo] = []
    for (phys_pkg, core_id), (numa_node, threads) in sorted(groups.items()):
        threads = sorted(threads)
        cores.append(CoreInfo(
            core_id=core_id,
            numa_node=numa_node,
            threads=threads,
            idle=all(t in idle for t in threads),
        ))
    return cores


def _cpu_numa_node(cpu_root: str, cpu_dir: str) -> int:
    """通过 cpuN/node/nodeX 软链找 NUMA 节点。"""
    node_dir = os.path.join(cpu_root, cpu_dir, "node")
    for name in os.listdir(node_dir):
        if name.startswith("node") and name[4:].isdigit():
            return int(name[4:])
    return 0


def _collect_hugepages(root: str) -> list[HugepageInfo]:
    node_root = os.path.join(root, "devices/system/node")
    pages: list[HugepageInfo] = []
    if not os.path.isdir(node_root):
        return pages
    for name in sorted(os.listdir(node_root)):
        if not (name.startswith("node") and name[4:].isdigit()):
            continue
        numa_node = int(name[4:])
        hp_dir = os.path.join(node_root, name, "hugepages")
        if not os.path.isdir(hp_dir):
            continue
        for hp in sorted(os.listdir(hp_dir)):
            # 只处理 2 MiB（hugepages-2048kB）
            if hp != "hugepages-2048kB":
                continue
            total = int(_read_text(os.path.join(hp_dir, hp, "nr_hugepages")))
            free = int(_read_text(os.path.join(hp_dir, hp, "free_hugepages")))
            pages.append(HugepageInfo(
                numa_node=numa_node, size_kb=2048, free=free, total=total,
            ))
    return pages


def _collect_vfs(root: str) -> list[VfInfo]:
    net_root = os.path.join(root, "class/net")
    vfs: list[VfInfo] = []
    if not os.path.isdir(net_root):
        return vfs
    for nic in sorted(os.listdir(net_root)):
        dev_path = _resolve_under(root, os.path.join(net_root, nic, "device"))
        if not os.path.isdir(dev_path):
            continue
        vf_root = os.path.join(dev_path, "virtfn0")
        if not os.path.exists(vf_root):
            continue  # 该网卡没有使能 SR-IOV VF
        idx = 0
        while True:
            vf_link = os.path.join(dev_path, f"virtfn{idx}")
            if not os.path.exists(vf_link):
                break
            vf_real = _resolve_under(root, vf_link)
            pci_address = os.path.basename(vf_real)
            numa_node = _read_int_or_default(os.path.join(vf_real, "numa_node"), 0)
            iommu_group = _iommu_group(vf_real)
            if iommu_group is None:
                idx += 1
                continue  # 未纳入 IOMMU 管理的 VF 不能用于直通
            vfs.append(VfInfo(
                pci_address=pci_address,
                nic_name=nic,
                vf_index=idx,
                numa_node=max(numa_node, 0),
                iommu_group=iommu_group,
            ))
            idx += 1
    return vfs


def _read_int_or_default(path: str, default: int) -> int:
    try:
        return int(_read_text(path))
    except (OSError, ValueError):
        return default


def _resolve_under(root: str, path: str) -> str:
    """解析软链但保留 ``root`` 前缀。

    生产环境 root=/sys 时与 realpath 等价；测试用假 sysfs 目录时，
    软链目标也在假目录内，不能被 realpath 解析到宿主机真实路径。
    """
    resolved = os.path.realpath(path)
    if os.path.exists(resolved):
        return resolved
    # realpath 落到根外（典型为假 sysfs 测试夹具），按相对根路径重定位
    rel = os.path.relpath(resolved, "/")
    candidate = os.path.join(root, rel)
    return candidate if os.path.exists(candidate) else resolved


def _iommu_group(vf_path: str) -> int | None:
    """解析 .../iommu_group 软链得到组号。

    真实 sysfs 指向 ``/sys/kernel/iommu_groups/<N>``；
    兼容测试夹具里 ``.../group<N>`` 形式，统一取路径末尾数字。
    """
    link = os.path.join(vf_path, "iommu_group")
    if not os.path.exists(link):
        return None
    target = os.path.basename(os.path.realpath(link))
    digits = "".join(ch for ch in target if ch.isdigit())
    return int(digits) if digits else None


def collect_from_sysfs(settings: Settings) -> Inventory:
    root = settings.sysfs_root
    online = _read_online_cpus(root)
    idle = _read_idle_cpus(
        root, settings.idle_sample_seconds, settings.busy_ratio_threshold,
    )
    return Inventory(
        cores=_collect_cores(root, online, idle),
        hugepages=_collect_hugepages(root),
        vfs=_collect_vfs(root),
    )


# ---------------- 种子 JSON ----------------

def load_inventory(settings: Settings) -> Inventory:
    """优先加载静态清单文件；不存在则从 sysfs 采集。"""
    if settings.inventory_file and os.path.exists(settings.inventory_file):
        with open(settings.inventory_file, "r", encoding="utf-8") as f:
            payload = json.load(f)
        return Inventory.model_validate(payload)
    return collect_from_sysfs(settings)
