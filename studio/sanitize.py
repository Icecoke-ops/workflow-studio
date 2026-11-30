"""宿主机路径脱敏：错误文本里不留盘符路径、UNC、家目录。

只给**错误文本**用；``outputs`` / ``order`` / ``warnings`` 是用户数据，不做处理。
规则按下面的顺序跑，顺序本身就是语义：

1. 已知前缀先换成占位符：项目根 → ``<project>``、仓库根 → ``<studio>``、
   子进程 Python → ``<python>``、家目录 → ``<home>``，保留其后的相对部分。
   项目根在仓库根、家目录之内，必须先跑，否则会被长辈前缀抢先换掉、留下项目目录名。
2. 只有 ``~`` 字面量的路径（``~\\models``）补成 ``<home>``。
3. 引号内的盘符路径整段吃（允许空格，如 ``'C:\\Program Files\\app\\x.py'``）。
4. 裸盘符路径：后续段只有再带分隔符时才继续，``C:\\data 不存在`` 只吃到 ``C:\\data``。
5. 反斜杠 UNC、正斜杠 UNC 剩下的整段换 ``<path>``；``//`` 前面是 ``:`` 的是 URL
   （``http://``、``file://``），跳过。
6. repr 过的路径会留下成对反斜杠，最后收成一个。
"""

import os
import re
import sys

from ._child import ROOT

# 路径字符：空白、引号和句读标点处截断（"C:\data：文件不存在" 只吃 C:\data）
_PUNCT = "：，。；、！？（）【】「」,;:"
_PATH_CHAR = rf"""[^\s"'{_PUNCT}]"""
# 含空格的后续段：后面还跟着分隔符才继续吃，否则停在空格前；只认空格/制表符，
# 跨不了换行（多行错误文本里两行不相干的内容不能并成一条路径）
_SPACED = rf"(?:[ \t]+{_PATH_CHAR}*[\\/]{_PATH_CHAR}*)*"

# 引号内的盘符路径：允许空格，到引号为止
_QUOTED_DRIVE = re.compile(r"""(?<=["'])[A-Za-z]:[\\/][^"'\n]*""")
_DRIVE = re.compile(rf"(?<![A-Za-z0-9])[A-Za-z]:[\\/]{_PATH_CHAR}*{_SPACED}")
# lookbehind 用 ASCII 类而不是 \w：Python 的 \w 含中文，中文紧贴路径时会漏
_UNC = re.compile(rf"(?<![A-Za-z0-9_>])\\\\{_PATH_CHAR}*{_SPACED}")
# 要求 // 后至少一个路径字符：1 // 0 这类文本不能被吞成占位符
_SLASH_UNC = re.compile(rf"""(?<![A-Za-z0-9_:>/])//{_PATH_CHAR}+{_SPACED}""")
# 只有 ~ 字面量的家目录路径（C:\Users\... 由已知前缀处理）
_TILDE = re.compile(r"(?<![A-Za-z0-9_~])~(?=[\\/])")
# repr 过的路径会留下成对反斜杠
_DOUBLE_BACKSLASH = re.compile(r"\\{2,}")


def _prefix_pattern(prefix):
    """把路径前缀变成大小写不敏感、正反斜杠都认的正则；UNC 保留开头的 ``\\\\``。"""
    text = str(prefix).replace("/", "\\")
    leading = ""
    if text.startswith("\\\\"):
        leading = r"\\\\"
        text = text[2:]
    parts = [re.escape(part) for part in text.rstrip("\\").split("\\") if part]
    if not parts:
        return None
    # 后面不能再接路径字符；句点放行（"<project>." 的句点属于句子），
    # 但仍要挡住 C:\proj 误伤 C:\project2
    return re.compile(
        leading + r"[\\/]+".join(parts) + r"(?![A-Za-z0-9_-])", re.IGNORECASE
    )


def sanitize(text, project_root):
    """把 ``text`` 里的宿主机绝对路径换成占位符，返回新字符串。"""
    rules = (
        (_prefix_pattern(project_root), "<project>"),
        (_prefix_pattern(ROOT), "<studio>"),
        (_prefix_pattern(sys.prefix), "<python>"),
        (_prefix_pattern(os.path.expanduser("~")), "<home>"),
    )
    for pattern, label in rules:
        if pattern is not None:
            text = pattern.sub(label, text)
    text = _TILDE.sub("<home>", text)
    # 引号内的先跑：它允许空格，裸盘符规则只吃到第一个空格
    text = _QUOTED_DRIVE.sub("<path>", text)
    text = _DRIVE.sub("<path>", text)
    text = _UNC.sub("<path>", text)
    text = _SLASH_UNC.sub("<path>", text)
    return _DOUBLE_BACKSLASH.sub(lambda match: "\\", text)
