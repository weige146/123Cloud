from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# 搬运离线等待的真实时间常量在测试里调小，避免轮询/宽限/退避真实等待拖慢 CI。
# 生产默认值不变（见 app/transfer_pipeline.py）。
try:
    from app import transfer_pipeline as _tp

    _tp.OFFLINE_SUBMIT_LIST_GRACE_MS = 0
    _tp.OFFLINE_LIST_MIN_INTERVAL_MS = 0
    _tp.OFFLINE_ROOT_LIST_CACHE_MS = 0
    _tp.OFFLINE_STATUS_PROBE_MIN_MS = 60000
    _tp.OFFLINE_STATUS_PROBE_MAX_MS = 120000
    _tp.OFFLINE_RESUBMIT_BACKOFF_MS = [0, 0, 0]
    _tp.OFFLINE_SUBMIT_BACKOFF_MS = [0, 0, 0, 0]
except Exception:
    pass
