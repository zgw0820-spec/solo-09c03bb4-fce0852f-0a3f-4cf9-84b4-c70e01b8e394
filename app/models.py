"""Pydantic 模型：清单、申请、响应。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


# ---------- 资源清单（采集 / 种子文件的输入模型） ----------

class CoreInfo(BaseModel):
    """一个物理核（SMT 线程组）。"""
    core_id: int = Field(..., description="物理核编号（同核 SMT 线程共享）")
    numa_node: int
    threads: list[int] = Field(..., min_length=1, description="该核上的全部逻辑 CPU 编号")
    idle: bool = Field(..., description="采集时是否所有线程都空闲")

    @field_validator("threads")
    @classmethod
    def _threads_unique_sorted(cls, v: list[int]) -> list[int]:
        if len(set(v)) != len(v):
            raise ValueError("threads 内 CPU 编号不得重复")
        return sorted(v)


class HugepageInfo(BaseModel):
    numa_node: int
    size_kb: int = Field(2048, description="大页单页大小（KiB），本服务只处理 2 MiB")
    free: int = Field(..., ge=0, description="空闲大页数")
    total: int = Field(..., ge=0)


class VfInfo(BaseModel):
    """一个 SR-IOV VF。"""
    pci_address: str = Field(..., description="VF 的 BDF，如 0000:81:02.0")
    nic_name: str = Field(..., description="所属网卡（物理网卡 / PF 名），如 eth0")
    vf_index: int = Field(..., ge=0, description="该 PF 下的 VF 序号")
    numa_node: int
    iommu_group: int = Field(..., ge=0)


class Inventory(BaseModel):
    cores: list[CoreInfo]
    hugepages: list[HugepageInfo]
    vfs: list[VfInfo]


# ---------- 申请 / 响应模型 ----------

class ReservationRequest(BaseModel):
    container_id: str = Field(..., min_length=1, max_length=128)
    ingress_nic: str = Field(..., min_length=1, description="入向网卡名（清单中的 nic_name）")
    egress_nic: str = Field(..., min_length=1, description="出向网卡名（清单中的 nic_name）")
    cores: int = Field(..., gt=0, description="需要的物理核数（整核，含其全部 SMT 线程）")
    hugepages: int = Field(..., gt=0, description="需要的 2 MiB 大页数")

    @field_validator("container_id")
    @classmethod
    def _container_id_trim(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("container_id 不能为空")
        return v


class ReservedCpu(BaseModel):
    numa_node: int
    core_id: int
    cpus: list[int] = Field(..., description="实际绑定的逻辑 CPU 编号（该核全部 SMT 线程）")


class ReservedVf(BaseModel):
    role: Literal["ingress", "egress"]
    nic_name: str
    pci_address: str
    vf_index: int
    iommu_group: int
    numa_node: int


class ReservationResponse(BaseModel):
    container_id: str
    numa_node: int
    cpus: list[ReservedCpu]
    vfs: list[ReservedVf]
    hugepages: int
    hugepage_size_kb: int


class ReservationSummary(BaseModel):
    container_id: str
    numa_node: int
    cores: int
    hugepages: int
    vfs: list[ReservedVf]
    cpus: list[ReservedCpu]


class ErrorResponse(BaseModel):
    detail: str
