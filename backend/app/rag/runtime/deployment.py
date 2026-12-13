from ipaddress import ip_address


def development_target(settings):
    """日常开发使用明确配置的私网连接和专用上传身份。"""
    rag = settings.rag
    if (
        rag.mode != "development"
        or not rag.milvus_database
        or not rag.milvus_uri
        or not rag.milvus_uri.startswith("https://")
        or not rag.milvus_tls_ca_file
        or not rag.milvus_token
        or not rag.source_upload_role_arn
        or rag.source_upload_role_arn == settings.oss_upload_role_arn
    ):
        return False
    try:
        return ip_address(settings.db_host).is_private
    except ValueError:
        return False


def rag_source_prefix(user_id):
    return f"assets/{user_id}/rag/daily/"


def document_import_configured(rag):
    return bool(
        rag.import_parser
        and rag.model_socket
        and rag.embedding_manifest
        and rag.reranker_manifest
        and rag.reranker_path
    )
