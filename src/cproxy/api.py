"""向后兼容导入层：实际实现已迁移至 :mod:`cproxy.backend.api`。"""

from __future__ import annotations

from .backend.api import APIBackend as APIBackend
from .backend.api import APIRequestError as APIRequestError
from .backend.api import APIUnavailableError as APIUnavailableError
