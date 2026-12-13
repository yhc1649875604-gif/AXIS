import argparse
import asyncio
import json

from app.core.config import settings
from app.core.rag_settings import COLLECTION_NAME
from app.rag.runtime.identity import RagUnavailable, digest
from app.rag.repositories.milvus_store import initialize_new_collection, inspect_collection
from app.rag.runtime.environment import (
    COLLECTION_DESCRIPTION,
    FIELD_DESCRIPTIONS,
    FIELDS,
    INDEXES,
    new_milvus_client,
)


async def check_target(config):
    if not config.milvus_uri or not config.milvus_database:
        raise RagUnavailable("milvus_target_missing")
    client = new_milvus_client(config.model_copy(update={"milvus_database": "default"}))
    try:
        async with asyncio.timeout(config.timeout_seconds):
            version = await client.get_server_version(timeout=config.timeout_seconds)
            databases = await client.list_databases(timeout=config.timeout_seconds)
        plan = {
            "endpoint_sha256": digest(config.milvus_uri),
            "database": config.milvus_database,
            "database_exists": config.milvus_database in databases,
            "server_version": version,
            "collection": COLLECTION_NAME,
            "schema_sha256": digest(
                [FIELDS, INDEXES, {"nlist": 128, "dynamic": False, "auto_id": False}]
            ),
            "descriptions_sha256": digest([COLLECTION_DESCRIPTION, FIELD_DESCRIPTIONS]),
        }
        return plan
    finally:
        await client.close()


async def apply_plan(config, plan, allow_new_database):
    if not plan["database_exists"]:
        if not allow_new_database:
            raise RagUnavailable("milvus_database_creation_requires_approval")
        client = new_milvus_client(
            config.model_copy(update={"milvus_database": "default"})
        )
        try:
            async with asyncio.timeout(config.timeout_seconds):
                await client.create_database(
                    config.milvus_database, timeout=config.timeout_seconds
                )
        finally:
            await client.close()
    client = new_milvus_client(config)
    try:
        result = await initialize_new_collection(client, config)
        return result.model_dump(mode="json")
    finally:
        await client.close()


async def main(args):
    config = settings.rag
    plan = await check_target(config)
    plan_hash = digest(plan)
    if args.inspect_collection:
        if not plan["database_exists"]:
            raise RagUnavailable("milvus_database_missing")
        client = new_milvus_client(config)
        try:
            identity = await inspect_collection(
                client, config, require_descriptions=args.require_descriptions
            )
            print(json.dumps(identity.model_dump(mode="json"), ensure_ascii=False))
        finally:
            await client.close()
    elif args.apply_target_sha:
        if args.apply_target_sha != plan_hash:
            raise RagUnavailable("milvus_target_plan_changed")
        actual = await apply_plan(config, plan, args.allow_new_database)
        print(json.dumps(actual, ensure_ascii=False))
    else:
        print(json.dumps(plan | {"target_plan_sha256": plan_hash}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="R10 Milvus 目标只读核对与获准首建")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--inspect-collection", action="store_true")
    actions.add_argument("--apply-target-sha")
    parser.add_argument("--allow-new-database", action="store_true")
    parser.add_argument("--require-descriptions", action="store_true")
    arguments = parser.parse_args()
    if arguments.require_descriptions and not arguments.inspect_collection:
        parser.error("--require-descriptions 仅与 --inspect-collection 一起使用")
    try:
        asyncio.run(main(arguments))
    except RagUnavailable as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        raise SystemExit(f"milvus_operation_failed:{type(error).__name__}") from None
