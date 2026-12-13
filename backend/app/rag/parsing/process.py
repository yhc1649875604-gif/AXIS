import resource
import sys
from pathlib import Path

from app.rag.runtime.identity import enforce_offline


def registry_for(config_version, models):
    from app.rag.parsing.docling_loader import docling_loaders
    from app.rag.parsing.image_loader import image_loaders
    from app.rag.parsing.loader import LoaderRegistry, text_loaders
    from app.rag.parsing.spreadsheet import XLSX_MIME, spreadsheet_loader

    loaders = {
        **text_loaders(),
        **docling_loaders(models),
        XLSX_MIME: spreadsheet_loader(),
    }
    if models is not None:
        loaders.update(image_loaders(models))
    return LoaderRegistry(loaders, config_version=config_version)


def main():
    source, task, target, config_version, models, cpu, output_limit = sys.argv[1:]
    resource.setrlimit(resource.RLIMIT_CPU, (int(cpu), int(cpu) + 1))
    resource.setrlimit(resource.RLIMIT_FSIZE, (int(output_limit), int(output_limit)))
    enforce_offline()

    from app.rag.services.import_admission import ParseInput

    # 先从临时输入读取原件身份，再打开只读原件快照。
    plan = ParseInput.model_validate_json(Path(task).read_bytes())
    registry = registry_for(config_version, None if models == "-" else Path(models))
    result = registry.parse(Path(source), plan)
    Path(target).write_text(result.model_dump_json(), encoding="utf-8")


if __name__ == "__main__":
    main()
