from functools import partial
from importlib.metadata import version
from math import isfinite

from app.rag.parsing.canonical import Element, SourceSpan
from app.rag.parsing.docling_loader import model_files_sha256
from app.rag.parsing.loader import Loader, ParsedContent
from app.rag.parsing.text_loaders import ParseRejected
from app.assets.services.asset_validator import MAX_IMAGE_PIXELS

IMAGE_MIMES = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/tiff": "TIFF",
    "image/webp": "WEBP",
}
MAX_FRAMES = 20


def build_rapid_ocr(models):
    from rapidocr import EngineType, LangDet, LangRec, ModelType, OCRVersion, RapidOCR

    paths = {
        "Det": models / "RapidOcr" / "PP-OCRv6_det_small.onnx",
        "Cls": models / "RapidOcr" / "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
        "Rec": models / "RapidOcr" / "PP-OCRv6_rec_small.onnx",
    }
    if not all(path.is_file() for path in paths.values()):
        raise ParseRejected("image_required_offline_models_unavailable")
    params = {
        "Det.lang_type": LangDet.MULTI,
        "Det.ocr_version": OCRVersion.PPOCRV6,
        "Rec.lang_type": LangRec.CH,
        "Rec.ocr_version": OCRVersion.PPOCRV6,
        "Det.model_type": ModelType.SMALL,
        "Rec.model_type": ModelType.SMALL,
        "Global.text_score": 0.5,
        "Global.use_cls": True,
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    }
    for part, path in paths.items():
        params[f"{part}.model_path"] = str(path)
        params[f"{part}.engine_type"] = EngineType.ONNXRUNTIME
    return RapidOCR(params=params)


def _ocr_spans(reading, frame, element_id, width, height):
    output = []
    if reading.boxes is None or reading.txts is None or reading.scores is None:
        return output
    if len(reading.boxes) != len(reading.txts) or len(reading.txts) != len(
        reading.scores
    ):
        raise ParseRejected("ocr_output_alignment_invalid")
    for box, text, score in zip(
        reading.boxes, reading.txts, reading.scores, strict=True
    ):
        x_values, y_values = zip(*box, strict=True)
        x0, y0 = min(x_values), min(y_values)
        x1, y1 = max(x_values), max(y_values)
        if (
            not text.strip()
            or not isfinite(score)
            or not 0 <= score <= 1
            or not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height)
        ):
            raise ParseRejected("ocr_output_location_invalid")
        output.append(
            (
                text,
                float(score),
                SourceSpan(
                    element_id=element_id,
                    frame=frame,
                    precision="element",
                    bbox=(x0, y0, x1, y1),
                    coordinate_system="image_top_left_px",
                ),
            )
        )
    return output


def load_images(path, *, image_format, models):
    from PIL import Image, ImageOps, UnidentifiedImageError

    engine = build_rapid_ocr(models)
    elements, warnings = [], set()
    try:
        with Image.open(path, formats=(image_format,)) as image:
            total_pixels = 0
            frame_count = getattr(image, "n_frames", 1)
            if not 1 <= frame_count <= MAX_FRAMES:
                raise ParseRejected("image_frame_budget_exceeded")
            for index in range(frame_count):
                image.seek(index)
                total_pixels += image.width * image.height
                if total_pixels > MAX_IMAGE_PIXELS:
                    raise ParseRejected("image_pixel_budget_exceeded")
                frame = index + 1
                normalized = ImageOps.exif_transpose(image).convert("RGB")
                try:
                    reading = engine(normalized)
                    element_id = f"e{frame:06d}"
                    lines = _ocr_spans(
                        reading, frame, element_id, normalized.width, normalized.height
                    )
                finally:
                    normalized.close()
                scores = [score for _, score, _ in lines]
                if not scores:
                    warnings.add("image_ocr_no_text")
                elif min(scores) < 0.75:
                    warnings.add("image_ocr_low_confidence")
                elements.append(
                    Element(
                        element_id=element_id,
                        type="image",
                        order=frame,
                        image_ref=f"source_asset:frame:{frame}",
                        ocr_text="\n".join(text for text, _, _ in lines) or None,
                        ocr_confidence=min(scores) if scores else None,
                        source_spans=tuple(span for _, _, span in lines)
                        or (
                            SourceSpan(
                                element_id=element_id, precision="element", frame=frame
                            ),
                        ),
                    )
                )
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ParseRejected("image_damaged_or_unsupported") from None
    return ParsedContent(
        tuple(elements), warnings=tuple(sorted(warnings)), needs_review=bool(warnings)
    )


def image_loaders(models):
    dependencies = {
        name: version(name) for name in ("pillow", "rapidocr", "onnxruntime")
    }
    identity = model_files_sha256(models)
    return {
        mime: Loader(
            "image",
            "rapidocr",
            dependencies["rapidocr"],
            partial(load_images, image_format=image_format, models=models),
            options={"dependencies": dependencies, "local_models_sha256": identity},
        )
        for mime, image_format in IMAGE_MIMES.items()
    }
