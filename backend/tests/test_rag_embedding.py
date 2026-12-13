import math

import pytest

from app.rag.runtime.embedding import convert_dense, convert_sparse
from app.rag.runtime.identity import RagDataError


def test_invalid_vector_values_are_rejected_and_native_sparse_keeps_positive_weights():
    import numpy as np

    valid = np.zeros(1024, dtype=np.float32)
    valid[22] = 1
    assert sum(convert_dense(valid)) == 1
    with pytest.raises(RagDataError):
        convert_dense(valid * 2)
    valid[1] = float("nan")
    with pytest.raises(RagDataError):
        convert_dense(valid)
    assert convert_sparse([0.25, 0.5, 0.25, 0], [4, 4, 1, 5], {1, 4, 5}, {1}) == {
        4: 0.5
    }
    for bad in (-1, math.nan, math.inf, 1e-80):
        with pytest.raises(RagDataError):
            convert_sparse([bad], [4], {4}, set())
    with pytest.raises(RagDataError):
        convert_sparse([0.25], [4], {2}, set())
