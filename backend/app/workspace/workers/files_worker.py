"""Run one bounded operation on the VM over a private management transport."""

import base64
import json
import sys
import re
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import UUID

from app.workspace.services.files import ARTIFACT_BYTES, RESULT_BYTES, WorkspaceError, WorkspaceFiles

MAX_REQUEST_BYTES = 4 * ((RESULT_BYTES + 2) // 3) + 8192


def main(*, binary_output, binary_input=False):
    if binary_input:
        size = int.from_bytes(sys.stdin.buffer.read(4), "big")
        if not 0 < size <= 8192:
            raise WorkspaceError("invalid_request")
        body = sys.stdin.buffer.read(size)
        if len(body) != size:
            raise WorkspaceError("invalid_request")
    else:
        body = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(body) > MAX_REQUEST_BYTES:
        raise WorkspaceError("capacity_exceeded")
    request = json.loads(body)
    arguments_count = len(sys.argv) - int(binary_output) - int(binary_input)
    scope = sys.argv[2] if arguments_count == 3 else None
    files = WorkspaceFiles(Path(sys.argv[1]), quota_scope=scope)
    methods = {
        "initialize": files.initialize,
        "verify": files.initialize,
        "list": files.list,
        "discard_output": files.discard_output,
        "read": files.read,
        "read_source": files.read_source,
        "write": files.write,
        "edit": files.edit,
        "search": files.search,
        "copy": files.copy,
        "stage_input": files.stage_input,
        "save_result": files.save_result,
        "reclaim": files.reclaim,
    }
    operation = request["operation"]
    arguments = request["arguments"]
    if binary_output != (operation == "export_output"):
        raise WorkspaceError("invalid_request")
    if binary_output:
        def announce_size(size):
            sys.stdout.buffer.write(size.to_bytes(8, "big"))
            sys.stdout.buffer.flush()

        files.export_output(
            request["user_id"], request["run_id"], arguments["path"],
            sys.stdout.buffer, announce_size=announce_size,
        )
        return None
    if binary_input:
        if operation in {"stage_input", "write"}:
            ceiling = ARTIFACT_BYTES if operation == "stage_input" else RESULT_BYTES
            if not 0 < arguments["size"] <= ceiling or (operation == "write" and not re.fullmatch(r"[0-9a-f]{64}", arguments.get("source_sha256", ""))):
                raise WorkspaceError("invalid_request")
            return methods[operation](request["user_id"], request["run_id"], source=sys.stdin.buffer, **arguments)
        if operation != "edit":
            raise WorkspaceError("invalid_request")
        sizes = arguments.pop("text_sizes")
        expected = arguments.pop("source_sha256")
        if len(sizes) != 2 or any(type(size) is not int or size < 0 for size in sizes) or not 0 < sum(sizes) <= RESULT_BYTES:
            raise WorkspaceError("invalid_request")
        checksum = sha256()
        for key, size in zip(("old_text", "new_text"), sizes):
            content = sys.stdin.buffer.read(size)
            if len(content) != size:
                raise WorkspaceError("source_changed")
            checksum.update(content)
            arguments[key] = content.decode("utf-8")
        if sys.stdin.buffer.read(1) or checksum.hexdigest() != expected:
            raise WorkspaceError("source_changed")
        return files.edit(request["user_id"], request["run_id"], **arguments)
    if operation in {"write", "stage_input", "save_result"}:
        content = base64.b64decode(arguments.pop("content"), validate=True)
        if operation == "stage_input":
            arguments.update(source=BytesIO(content), size=len(content))
        else:
            arguments["content"] = content
    if operation == "save_result":
        arguments["execution_id"] = UUID(arguments["execution_id"])
    return methods[operation](request["user_id"], request["run_id"], **arguments)


if __name__ == "__main__":
    binary_output = sys.argv[-1] == "--binary-output"
    try:
        response = {"result": main(binary_output=binary_output, binary_input=sys.argv[-1] == "--binary-input")}
    except WorkspaceError as exc:
        response = {"error": exc.code}
    except (TypeError, ValueError, KeyError):
        response = {"error": "invalid_request"}
    if binary_output:
        if "error" in response:
            sys.exit(2)
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(json.dumps(response, separators=(",", ":")))
