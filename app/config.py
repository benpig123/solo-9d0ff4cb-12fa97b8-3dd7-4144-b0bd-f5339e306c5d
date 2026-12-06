"""服务配置：全部可通过环境变量覆盖，便于 Docker Compose 与本地实测。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MASTER = REPO_ROOT / "data" / "sample-master.raw"
DEFAULT_STORE = REPO_ROOT / "data" / "copies"
# 异地来件收件目录：与副本库 DEFAULT_STORE 同在 data/ 下，标准部署中位于同一文件系统，
# 来件只做整份投递或同文件系统原子替换（rename），这是“按收件文件名验收入库”的前提。
DEFAULT_INBOX = REPO_ROOT / "data" / "inbox"


@dataclass(frozen=True)
class Settings:
    master_raw_path: Path
    master_explicit: bool
    copy_store_dir: Path
    max_range_bytes: int
    max_batch: int
    max_total_copies: int
    host: str
    port: int
    inbox_dir: Path = DEFAULT_INBOX

    @classmethod
    def from_env(cls) -> "Settings":
        master_env = os.environ.get("MASTER_RAW_PATH")
        store_env = os.environ.get("COPY_STORE_DIR")
        inbox_env = os.environ.get("INBOX_DIR")
        return cls(
            master_raw_path=Path(master_env) if master_env else DEFAULT_MASTER,
            master_explicit=master_env is not None,
            copy_store_dir=Path(store_env) if store_env else DEFAULT_STORE,
            max_range_bytes=int(os.environ.get("MAX_RANGE_BYTES", str(64 * 1024 * 1024))),
            max_batch=int(os.environ.get("MAX_BATCH", "16")),
            max_total_copies=int(os.environ.get("MAX_TOTAL_COPIES", "100")),
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8000")),
            inbox_dir=Path(inbox_env) if inbox_env else DEFAULT_INBOX,
        )


settings = Settings.from_env()
