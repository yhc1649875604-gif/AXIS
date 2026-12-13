"""Separate a committed answer stream from tool planning and user-facing progress."""

import re

ANSWER = "[[answer]]"
COMPOSE = "[[compose]]"
PROGRESS = "[[progress]]"
CHANNEL_GUIDANCE = (
    "\n对用户公开的输出分为三种，标记只能放在开头，不能混用："
    "\n1. 还要调用工具时，只在必要的阶段变化时附上一句简短说明，以 [[progress]] 开头。"
    "例如 [[progress]]我先检查一下目标文件。只描述接下来要做的事，不要给出内部推理、参数、路径或未确认的结果。"
    "\n2. 确定不再调用任何工具时，以 [[answer]] 开头直接给出最终答复。此标记以后禁止调用工具。"
    "\n3. 多步操作完成且需要单独整理答复时，可只返回 [[compose]]，不附正文和工具调用。"
    "\n不要假装工具成功。新建本机文件遇到 file_exists 应先读取同一路径核对内容，完全匹配时说明原文件已符合、未修改；"
    "不匹配时遵从已经提交的冲突选择，不得重复询问或自行覆盖。确实缺少用户决定时才用 request_user_input，不用终态答复代替等待。"
)

# A deliberately narrow public vocabulary. Never put free-form model prose,
# tool arguments, file names, or hidden reasoning into the reliable event log.
_INTENT = re.compile(
    r"我(?:会|来|先|再|接下来会|接下来|现在|现在来|先来|来帮你|会先|会再|再来)"
    r"(?:检查|确认|读取|核对|查看|查找|搜索|定位|整理|分析|验证|创建|写入|编辑|更新|生成|运行|检索|测试|保存|处理)"
    r"(?:一下)?(?:你指定的|当前的?|已有的?|相关的?|这个|这份|目标|本地|桌面上的?|项目中的?)?"
    r"(?:目标文件|文件夹|文件内容|文件位置|文件|同名文件|目录|桌面|代码|脚本|项目|文档|配置|数据|结果|写入结果|资料|知识库|附件|测试|内容|信息|运行环境|执行计划)"
    r"(?:，(?:看看是否(?:已经)?有同名文件|避免覆盖(?:原文件|已有内容)|确认是否需要修改|再核对写入结果|然后检查写入结果))?"
    r"[。！.]"
)


def progress_sentence(text: str) -> str | None:
    value = text.strip()
    if value.startswith(PROGRESS):
        value = value[len(PROGRESS) :].strip()
    return value if _INTENT.fullmatch(value) else None


def public_answer(text: str, *, streaming=False) -> str:
    """Strip repeated channel delimiters, including a delimiter split across chunks."""
    text = text.replace(ANSWER, '')
    for marker in (PROGRESS, COMPOSE):
        text = text.partition(marker)[0]
    if streaming:
        for marker in (ANSWER, PROGRESS, COMPOSE):
            for n in range(len(marker) - 1, 0, -1):
                if text.endswith(marker[:n]):
                    return text[:-n]
    return text


def answer_prefix(text: str, tool_capable: bool) -> str:
    """A tool-capable stream is private until it explicitly commits to text only."""
    value = text.lstrip()
    if value.startswith(ANSWER):
        return public_answer(value[len(ANSWER) :].lstrip(), streaming=True)
    if (
        tool_capable
        or any(tag.startswith(value) for tag in (ANSWER, PROGRESS, COMPOSE))
        or value.startswith((PROGRESS, COMPOSE))
    ):
        return ""
    return public_answer(text, streaming=True)
