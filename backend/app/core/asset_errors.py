class AssetNotFoundError(Exception):
    """资源不存在，或不属于当前用户。"""


class AssetStateConflictError(Exception):
    """资源的当前状态不允许此操作。"""
