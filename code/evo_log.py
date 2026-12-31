"""Evo 统一日志底座：前缀格式、级别、文件模块、限频宏、落盘和子进程转发。

业务模块用 EVO_LOGI/EVO_LOGW/EVO_LOGD/EVO_LOGE 直接写日志；带时间后缀的版本
（如 EVO_LOGI_10s）在同一个代码调用位置按 time.monotonic() 限频，不启后台线程。
"""

import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler

_LEVEL_LABELS = {
    logging.DEBUG: "D",
    logging.INFO: "I",
    logging.WARNING: "W",
    logging.ERROR: "E",
    logging.CRITICAL: "E",
}
_LEVEL_CODES = {
    "DEBUG": "D", "INFO": "I", "WARN": "W", "WARNING": "W", "ERROR": "E", "CRITICAL": "E",
}
_WARN_GLYPH = re.compile(r"^(\[\d{2}:\d{2}:\d{2}\] | {11})?⚠\s*")
_RATE_LOCK = threading.Lock()
_RATE_LAST = {}


def level_letter(level):
    """logging 级别数字或 INFO/WARN/ERROR 名称 → 单字母级别。"""
    if isinstance(level, str):
        return _LEVEL_CODES.get(level.upper(), "I")
    return _LEVEL_LABELS.get(level, "I")


def format_wall(created):
    """墙上时间到毫秒，和原来的 asctime 一样用本机时区。"""
    return datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def format_prefix(mono, created=None, level=logging.INFO, module="evo", *, wall=None):
    """统一前缀：[单调秒 墙上时间(毫秒)] [I/W/E|文件模块]。"""
    if wall is None:
        if created is None:
            created = time.time()
        wall = format_wall(created)
    return f"[{float(mono):.3f} {wall}] [{level_letter(level)}|{module}]"


def module_from_frame(frame):
    """调用日志的文件模块名，和 logging 的 record.module 口径一致。"""
    name = os.path.splitext(os.path.basename(frame.f_code.co_filename))[0]
    return name if name and not name.startswith("<") else "evo"


def log_meta(record):
    """取记录原来的单调时间、墙上时间和文件模块，子进程转发时一并带回主进程。"""
    mono = getattr(record, "evo_mono", None)
    if mono is None:
        mono = time.monotonic()
    created = getattr(record, "evo_created", record.created)
    module = getattr(record, "evo_module", None) or getattr(record, "module", None) or "evo"
    return mono, created, module


class EvoFormatter(logging.Formatter):
    """统一输出 [单调秒 墙上时间(毫秒)] [级别|文件模块]，不修改全局 logging 级别名。"""

    def __init__(self):
        super().__init__("%(evo_prefix)s %(message)s")

    def format(self, record):
        # 同一条记录可能交给文件和控制台两个 handler，第一次格式化时定下单调时间，避免两行差几毫秒
        if not hasattr(record, "evo_mono"):
            record.evo_mono = time.monotonic()
        created = getattr(record, "evo_created", record.created)
        module = getattr(record, "evo_module", None) or getattr(record, "module", None) or "evo"
        record.evo_prefix = format_prefix(record.evo_mono, created, record.levelno, module)
        return super().format(record)


class QueueLogHandler(logging.Handler):
    """把子进程里写进 evo 日志器的记录带真实级别、时间和模块转发回托盘主进程。"""

    def __init__(self, queue):
        super().__init__(logging.DEBUG)
        self.queue = queue
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record):
        try:
            mono, created, module = log_meta(record)
            self.queue.put(("log", record.levelno, self.format(record), mono, created, module))
        except Exception:  # noqa: BLE001 子进程日志转发失败不能反向打断主业务
            pass


class WindowLogHandler(logging.Handler):
    """把独立窗口子进程写进 evo/pywebview 日志器的记录通过既有队列转发回托盘主进程。"""

    def __init__(self, queue):
        super().__init__(logging.DEBUG)
        self.queue = queue
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record):
        try:
            mono, created, module = log_meta(record)
            self.queue.put(("log", (record.levelno, self.format(record), mono, created, module)))
        except Exception:  # noqa: BLE001 窗口日志转发失败不能阻断界面交互
            pass


def _log_to(logger, level, module, message, args=(), *, mono=None, created=None):
    if not logger.isEnabledFor(level):
        return
    if level == logging.WARNING and isinstance(message, str):
        message = _WARN_GLYPH.sub(lambda m: m.group(1) or "", message, count=1)
    if mono is None:
        mono = time.monotonic()
    if created is None:
        created = time.time()
    logger.log(level, message, *args, extra={
        "evo_module": str(module or "evo"), "evo_mono": mono, "evo_created": created,
    })


def emit_log(logger, msg, level=None, *, module="evo", mono=None, created=None):
    """单点分级写入：带显式级别直写，否则自动识别行首 ⚠ 告警和 Traceback 错误。"""
    text = str(msg)
    if level is None:
        if "Traceback (most recent call last):" in text:
            level = logging.ERROR
        elif _WARN_GLYPH.match(text) or any(_WARN_GLYPH.match(line) for line in text.splitlines()[1:]):
            # 多行块内子行带告警标记时整块升档 WARN，保证按级别筛选不漏明细
            level = logging.WARNING
        else:
            level = logging.INFO
    _log_to(logger, level, module, msg, (), mono=mono, created=created)


def make_log(logger):
    """生成兼容普通单参 log(msg) 回调且支持显式级别路由的日志函数。"""
    def emit(msg, level=None, *, module=None, mono=None, created=None):
        if module is None:
            module = module_from_frame(sys._getframe(1))
        if mono is None or created is None:
            now_mono, now_created = time.monotonic(), time.time()
            mono = now_mono if mono is None else mono
            created = now_created if created is None else created
        emit_log(logger, msg, level, module=module, mono=mono, created=created)

    emit._emit_level = emit
    return emit


def write_log(log, msg, level=None, *, mono=None, created=None, module=None):
    """优先走带级别路由的日志入口，单测传入普通 list.append 时原样回退单参调用。"""
    if hasattr(log, "_emit_level"):
        if module is None:
            module = module_from_frame(sys._getframe(1))
        if mono is None or created is None:
            now_mono, now_created = time.monotonic(), time.time()
            mono = now_mono if mono is None else mono
            created = now_created if created is None else created
        log._emit_level(msg, level, module=module, mono=mono, created=created)
    else:
        log(msg)


def setup_logging():
    from paths import LOG_DIR

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("evo")
    logger.setLevel(logging.DEBUG)
    formatter = EvoFormatter()
    handler = RotatingFileHandler(LOG_DIR / "evo.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    if sys.stdout is not None:  # 用源码运行时同时打印到终端；打包后没有终端
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(formatter)
        logger.addHandler(stream)
    return logger


def _plain_macro(level, name):
    def emit(module, message, *args):
        _log_to(logging.getLogger("evo"), level, module, message, args)
    emit.__name__ = name
    return emit


def _limited_macro(level, seconds, name):
    def emit(module, message, *args):
        logger = logging.getLogger("evo")
        if not logger.isEnabledFor(level):
            return
        frame = sys._getframe(1)
        mono = time.monotonic()
        key = (str(module or "evo"), level, seconds, frame.f_code.co_filename, frame.f_lineno)
        with _RATE_LOCK:
            last = _RATE_LAST.get(key)
            if last is not None and mono - last < seconds:
                return
            _RATE_LAST[key] = mono
        _log_to(logger, level, module, message, args, mono=mono, created=time.time())
    emit.__name__ = name
    return emit


def reset_rate_limits():
    """测试用：清空同调用位置的限频记录。"""
    with _RATE_LOCK:
        _RATE_LAST.clear()


EVO_LOGD = _plain_macro(logging.DEBUG, "EVO_LOGD")
EVO_LOGI = _plain_macro(logging.INFO, "EVO_LOGI")
EVO_LOGW = _plain_macro(logging.WARNING, "EVO_LOGW")
EVO_LOGE = _plain_macro(logging.ERROR, "EVO_LOGE")

EVO_LOGD_1s = _limited_macro(logging.DEBUG, 1.0, "EVO_LOGD_1s")
EVO_LOGI_1s = _limited_macro(logging.INFO, 1.0, "EVO_LOGI_1s")
EVO_LOGW_1s = _limited_macro(logging.WARNING, 1.0, "EVO_LOGW_1s")
EVO_LOGE_1s = _limited_macro(logging.ERROR, 1.0, "EVO_LOGE_1s")
EVO_LOGD_5s = _limited_macro(logging.DEBUG, 5.0, "EVO_LOGD_5s")
EVO_LOGI_5s = _limited_macro(logging.INFO, 5.0, "EVO_LOGI_5s")
EVO_LOGW_5s = _limited_macro(logging.WARNING, 5.0, "EVO_LOGW_5s")
EVO_LOGE_5s = _limited_macro(logging.ERROR, 5.0, "EVO_LOGE_5s")
EVO_LOGD_10s = _limited_macro(logging.DEBUG, 10.0, "EVO_LOGD_10s")
EVO_LOGI_10s = _limited_macro(logging.INFO, 10.0, "EVO_LOGI_10s")
EVO_LOGW_10s = _limited_macro(logging.WARNING, 10.0, "EVO_LOGW_10s")
EVO_LOGE_10s = _limited_macro(logging.ERROR, 10.0, "EVO_LOGE_10s")
EVO_LOGD_30s = _limited_macro(logging.DEBUG, 30.0, "EVO_LOGD_30s")
EVO_LOGI_30s = _limited_macro(logging.INFO, 30.0, "EVO_LOGI_30s")
EVO_LOGW_30s = _limited_macro(logging.WARNING, 30.0, "EVO_LOGW_30s")
EVO_LOGE_30s = _limited_macro(logging.ERROR, 30.0, "EVO_LOGE_30s")
EVO_LOGD_60s = _limited_macro(logging.DEBUG, 60.0, "EVO_LOGD_60s")
EVO_LOGI_60s = _limited_macro(logging.INFO, 60.0, "EVO_LOGI_60s")
EVO_LOGW_60s = _limited_macro(logging.WARNING, 60.0, "EVO_LOGW_60s")
EVO_LOGE_60s = _limited_macro(logging.ERROR, 60.0, "EVO_LOGE_60s")
