"""群聊和邮件模型共用的读取预算与四批重试规则。"""

from collections.abc import Callable, Iterator
from http.client import IncompleteRead
from pathlib import Path
import ssl
import subprocess
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError


MODEL_CALL_SECONDS = 300.0
_RECOVERY_SECONDS = 65.0
_MIN_RECOVERY_SECONDS = 20.0
_MIN_RETRY_SECONDS = 2.0


def model_time_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('模型调用超过总读取时间预算')
    return remaining


def model_response_chunks(response: object, deadline: float, max_bytes: int | None = None) -> Iterator[bytes]:
    """优先用 read1 读取已有数据，在每次阻塞读取前后检查总预算。"""
    remaining = max_bytes
    read = getattr(response, 'read1', None) or getattr(response, 'read')
    while True:
        model_time_remaining(deadline)
        chunk = read(8192 if remaining is None else min(8192, remaining + 1))
        model_time_remaining(deadline)
        if not chunk:
            return
        if remaining is not None:
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError('模型响应超过大小上限')
        yield chunk


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, HTTPError):
        return exc.code in (502, 503, 504)
    if isinstance(exc, URLError):
        return not isinstance(exc.reason, ssl.SSLCertVerificationError)
    return isinstance(exc, (IncompleteRead, TimeoutError, ConnectionError))


def four_batch_retry_deadline(config: dict[str, Any], exc: Exception, call_deadline: float,
                              recover: Callable[[float], bool]) -> float | None:
    batch_deadline = config.get('_four_batch_retry_deadline')
    if batch_deadline is None or not _is_transient(exc):
        return None
    deadline = min(call_deadline, batch_deadline)
    timeout = min(_RECOVERY_SECONDS, deadline - time.monotonic() - _MIN_RETRY_SECONDS)
    # 为模型连通性检查和最后一次响应保留时间。
    if timeout < _MIN_RECOVERY_SECONDS:
        return None
    if not recover(timeout) or deadline - time.monotonic() < _MIN_RETRY_SECONDS:
        return None
    return deadline


def recover_model_network(config_path: Path, timeout: float) -> bool:
    """复用网络检查入口，用子进程超时限制恢复对四批处理的阻塞时间。"""
    helper = Path(__file__).resolve().with_name('network_guard.py')
    try:
        result = subprocess.run([sys.executable, str(helper), str(config_path)], timeout=timeout,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f'模型重试前网络检查未完成：{type(exc).__name__}', flush=True)
        return False
    return result.returncode == 0
