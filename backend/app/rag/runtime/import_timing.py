"""只记录导入阶段、耗时、状态和文档技术标识。"""

import logging
from contextlib import contextmanager
from time import monotonic

logger = logging.getLogger(__name__)


@contextmanager
def import_stage(document, stage):
    start = monotonic()
    outcome = "ok"
    try:
        yield
    except BaseException as error:
        outcome = type(error).__name__
        raise
    finally:
        logger.info(
            "rag_import_stage doc=%s version=%s stage=%s elapsed_ms=%d outcome=%s",
            document.document_id,
            document.document_version_id,
            stage,
            (monotonic() - start) * 1000,
            outcome,
        )
