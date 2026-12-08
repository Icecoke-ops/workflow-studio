"""脱敏词表：把宿主机绝对路径换成带名字的占位符（读接口与执行子进程共用一套）。

一处定义，两处使用，免得漂移：

- 读出口：``/runs``、``/flow`` 的精修脱敏（知道图目录与工作区，能给出
  ``<graph>`` / ``<workspace>``），以及所有 ``/api`` 响应的统一兜底（只知道
  ``<studio>`` / ``<home>`` / ``<path>``）；
- 执行子进程的错误文案（:func:`wfplatform.worker.scrub` 就是这里的
  :func:`scrub_paths`）。

词表与 ``docs/skill/references/platform.md`` 一致（契约 §10 只指向它，不枚举）：

- 图工作区 → ``<workspace>``，图目录 → ``<graph>``，仓库根 → ``<studio>``，
  用户主目录 → ``<home>``；
- 其余盘符路径、UNC（``\\\\server``）、非 ``http://`` 的双斜杠、``~/`` → ``<path>``。

**不剥前缀**：以前子进程把已知目录整段删掉，``<graph>/flow.json`` 只剩一个
``flow.json``，看不出是哪个目录下的；现在一律换成占位符。与 Studio 的词表不完全
相同：平台是上面五个，Studio 另有 ``<project>`` / ``<python>``。

**幂等**：已经是占位符的文本再过一次不变——占位符里没有盘符 / UNC / ``~/`` 特征，
``<workspace>`` 不会被二次换成 ``<path>``，也不会出现 ``<path>`` 套娃。所以“路由
侧精修，统一出口再兜一遍”是安全的：第二遍不动第一遍的成果。

只处理字符串值：键名、数字、布尔、``None`` 与对象 / 数组结构原样保留。
"""

import os
import re
from pathlib import Path

# 仓库根：给读出口把“项目内路径”换回 <studio>（wfplatform/ 的上一层）。
_ROOT_DIR = Path(__file__).resolve().parents[1]

# 读出口最后的兜底：盘符路径、UNC（``\\server``）、非 ``http://`` 的双斜杠、``~/``。
# ``<>`` 不在字符类里，所以占位符本身不会被吞进路径匹配（幂等的关键）。
_ABS_PATH = re.compile(
    r"(?:(?<![A-Za-z0-9+.-])[A-Za-z]:[\\/]|\\\\|(?<![:>])//|~/)[^\s'\"<>|，。；：）]*"
)

# 连续分隔符收成一个（``proj\\plugins`` 这种双写路径也一起收）。
# 只在“命中已知根”那条分支里用：普通文本和 ``_ABS_PATH`` 的兜底一个字不动。
_SEP_RUN = re.compile(r"[\\/]+")


class Raw(str):
    """标记：“这段文本已经定稿，别脱敏”（图名是用户写的数据，不该被改写）。

    :func:`scrub_json` 遇到它原样返回（连标记一起留着，所以过两遍也不会被
    当成普通字符串替换掉）；``json.dumps`` 照普通字符串序列化。
    """


def redactor(graph_dir=None, workspace_dir=None):
    """绑好这张图的目录 / 工作区的脱敏函数 ``(text) -> text``。

    ``graph_dir`` 是这张图的目录（含 flow.json），``workspace_dir`` 是它的工作区；
    谁给得出来谁就带名字，给不出来就走通用规则。
    """
    return lambda text: scrub_paths(text, graph_dir, workspace_dir)


def scrub_paths(text, graph_dir=None, workspace_dir=None):
    """把字符串里的本机绝对路径换成带名字的占位符，其余路径换 ``<path>``。

    顺序很要紧：先换长的、更具体的根（工作区 → 图目录 → 仓库根 → 主目录），
    最后才把漏网的盘符 / UNC 路径换成 ``<path>``。
    """
    text = str(text)
    roots = (
        (workspace_dir, "<workspace>"),
        (graph_dir, "<graph>"),
        (_ROOT_DIR, "<studio>"),
        (Path.home(), "<home>"),
    )
    for root, name in roots:
        if not root:
            continue
        plain = str(root)
        escaped = plain.replace(os.sep, os.sep * 2)  # OSError 文案会双写反斜杠
        for form in (escaped, plain):
            text = _replace_root(text, form, name)
    return _ABS_PATH.sub("<path>", text)


def _replace_root(text, form, name):
    r"""把一个已知根换成带名字的占位符，并把**它后面那段路径**的分隔符统一成 ``/``。

    ``<home>/proj\plugins`` 这种半截 ``/`` 半截 ``\`` 只是显示难看，跟磁盘上的真实值
    没关系，所以在替换的同一处顺手收干净：连续分隔符也收成一个。

    **边界匹配**：根后面必须紧跟分隔符（``/`` 或 ``\``）或正好到字符串结尾才算命中。
    否则整段不碰，留给 :data:`_ABS_PATH` 按通用规则换成 ``<path>``——``C:\Users\zhang``
    不能被当成 ``<home>`` 的命中（那会把尾巴 ``ang\…`` 漏出来，比不脱敏更糟）。
    普通字符串、图名（:class:`Raw`）与 ``<path>`` 分支都不做任何改写。
    """

    def tighten(match):
        if match.group(1) is None:  # 根后面直接就是结尾：只认根本身
            return name
        return name + "/" + _SEP_RUN.sub("/", match.group(1))

    pattern = re.compile(
        re.escape(form) + r"(?:[\\/]+([^\s'\"<>|，。；：）]*)|(?=$))"
    )
    return pattern.sub(tighten, text)


def scrub_json(value, scrub=None):
    """对任意 JSON 结构递归脱敏：只换字符串里的路径片段。

    键名、数字、布尔、``None`` 与结构（顺序、层级）一个都不动；:class:`Raw`
    （例如图名）原样返回。``scrub`` 是 ``(text) -> text`` 的脱敏函数，不给就用
    :func:`scrub_paths` 的通用口径。返回新对象，不改入参——调用方出错时可以
    放心退回原值。
    """
    if isinstance(value, Raw):
        return value
    if isinstance(value, str):
        return (scrub or scrub_paths)(value)
    if isinstance(value, dict):
        return {key: scrub_json(item, scrub) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub_json(item, scrub) for item in value]
    return value
