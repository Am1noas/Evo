"""读取本地与导出日志：按原写入顺序分析，并兼容旧版倒序导出的压缩包。"""

import re

# 仅认行首时间戳 保留消息内截图时间不另起记录
_STAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{3})?"
_COLUMN = "  │  "
_ENTRY = re.compile(rf"^({_STAMP})({_COLUMN}| )(.*)")
# 兼容老无级别日志与新 [INFO]/[WARN]/[ERROR] 日志 供分析工具单点剥离级别前缀
_LEVEL = re.compile(r"^\[(?:DEBUG|INFO|WARN|WARNING|ERROR|CRITICAL)\] ")


def chronological_entries(path):
    """按原写入顺序产出带续行的记录。首条记录的分栏符区分正常日志和旧版倒序导出，假设单文件不混拼格式。"""
    with open(path, encoding="utf-8-sig", errors="replace") as stream:
        legacy_reversed = None
        rows = []
        current = None

        def flush():
            nonlocal current
            if current is None:
                return
            entry = (current[0], "\n".join(current[1]))
            current = None
            if legacy_reversed:
                rows.append(entry)
                return None
            return entry

        for raw_line in stream:
            line = raw_line.rstrip("\r\n")
            match = _ENTRY.match(line)
            if match:
                if (ready := flush()) is not None:
                    yield ready
                stamp, separator, message = match.groups()
                message = _LEVEL.sub("", message, count=1)
                if legacy_reversed is None:
                    # 此处有意为之 仅按首条记录分栏符判定整份日志格式 假设单文件内不混拼新旧格式
                    legacy_reversed = separator == _COLUMN
                current = [stamp, [message]]
            elif current is not None:
                if not line or line.startswith(("Fatal Python error:", "Windows fatal exception:")):
                    if (ready := flush()) is not None:
                        yield ready
                else:
                    current[1].append(line)
        if (ready := flush()) is not None:
            yield ready
    yield from reversed(rows)
