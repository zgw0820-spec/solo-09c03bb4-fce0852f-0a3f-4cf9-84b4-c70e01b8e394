"""运行期配置，全部通过环境变量覆盖。"""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    # SQLite 数据库文件；测试时指向临时文件
    db_path: str = os.getenv("RESERVATION_DB", "/data/reservation.db")
    # 静态清单（seed JSON）；文件存在时优先于 sysfs 自动采集
    inventory_file: str = os.getenv("INVENTORY_FILE", "/data/inventory.json")
    # sysfs 根，生产机为 /sys；测试可指向假目录
    sysfs_root: str = os.getenv("SYSFS_ROOT", "/sys")
    # 采样 CPU 空闲的间隔（秒），两次采样之间 100% 空闲才算空闲线程
    idle_sample_seconds: float = float(os.getenv("IDLE_SAMPLE_SECONDS", "0.2"))
    # 单线程忙时占比阈值，超过即视为忙（默认 0：要求完全空闲）
    busy_ratio_threshold: float = float(os.getenv("BUSY_RATIO_THRESHOLD", "0.0"))


settings = Settings()
