MiB = 1024 * 1024


# 初始业务上传限制，不代表 OSS 服务本身的上限
# 后续按模型能力、套餐及媒体处理能力扩展
UPLOAD_RULES = {
    "image/jpeg": (".jpg", 20 * MiB),
    "image/png": (".png", 20 * MiB),
    "image/webp": (".webp", 20 * MiB),
    "image/heic": (".heic", 20 * MiB),
    "audio/mpeg": (".mp3", 50 * MiB),
    "audio/wav": (".wav", 50 * MiB),
    "audio/mp4": (".m4a", 50 * MiB),
    "video/mp4": (".mp4", 100 * MiB),
    "video/quicktime": (".mov", 100 * MiB),
    "application/pdf": (".pdf", 50 * MiB),
}


# 产品侧限额，按模态和 MIME 收窄已通过 OSS 验证的资源。
MODEL_MEDIA_RULES = {
    "image": (frozenset({"image/png", "image/jpeg", "image/webp"}), 5 * 1024**2),
    "file": (frozenset({"application/pdf"}), 5 * 1024**2),
    "audio": (frozenset({"audio/wav", "audio/mpeg"}), 5 * 1024**2),
    "video": (frozenset({"video/mp4"}), 8 * 1024**2),
}


# RAG 原件独立于聊天模态能力。首轮隔离验证的容量上限。
RAG_UPLOAD_RULES = {
    mime: UPLOAD_RULES[mime]
    for mime in ("application/pdf", "image/jpeg", "image/png", "image/webp")
} | {
    "image/tiff": (".tiff", 20 * MiB),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (".docx", 50 * MiB),
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": (".pptx", 50 * MiB),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": (".xlsx", 50 * MiB),
    "text/plain": (".txt", 20 * MiB),
    "text/markdown": (".md", 20 * MiB),
    "text/csv": (".csv", 20 * MiB),
    "text/tab-separated-values": (".tsv", 20 * MiB),
}
