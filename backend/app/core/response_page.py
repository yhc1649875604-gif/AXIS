"""Fit a text page to the actual encoded response, keeping character offsets."""


def fit_page(text, offset, budget, build):
    if offset > len(text):
        raise ValueError("Invalid page offset")
    low, high = 0, min(len(text) - offset, budget)
    while low < high:
        size = (low + high + 1) // 2
        end = offset + size
        result = build(text[offset:end], end if end < len(text) else None)
        if len(result.model_dump_json().encode()) <= budget:
            low = size
        else:
            high = size - 1
    if low == 0 and offset < len(text):
        raise ValueError("Insufficient response budget")
    end = offset + low
    page = build(text[offset:end], end if end < len(text) else None)
    if len(page.model_dump_json().encode()) > budget:
        raise ValueError("Insufficient response budget")
    return page
