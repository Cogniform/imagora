#!/usr/bin/env python3
"""上传接口边界：只收白名单位图（扩展名 + 魔数）且限制大小。

覆盖 /api/upload-ref、/api/canvas/upload 与 /api/generate 的 multipart 兜底上传：
- `.html` / `.svg` / `.exe` 被拒（扩展名白名单）；
- `.png` 里装 HTML 文本被拒（魔数校验）；
- 超过上限返回 413，且不落盘；
- 真实 PNG / JPEG 通过并正常登记。
"""

import tempfile
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

import server
from core import registry
from server import REF_DIR, canvas_images, canvas_upload, generate, upload_ref
from tests.image_bytes import BMP_1X1, PNG_1X1, bmp_bytes, jpeg_bytes, png_bytes


def _upload(name: str, data: bytes) -> UploadFile:
    return UploadFile(
        filename=name,
        file=BytesIO(data),
        headers=Headers({"content-type": "application/octet-stream"}),
    )


def _detail(exc) -> dict:
    return exc.value.detail


def test_upload_ref_rejects_bad_extension_and_bad_magic():
    for name in ("x.html", "x.svg", "x.exe", "x.txt"):
        upload = _upload(name, PNG_1X1)
        with pytest.raises(HTTPException) as ei:
            upload_ref(images=[upload])
        assert ei.value.status_code == 400
        assert _detail(ei)["error"] == "unsupported_media"
        upload.file.close()

    bad_magic = _upload("x.png", b"<html>not an image</html>")
    with pytest.raises(HTTPException) as ei:
        upload_ref(images=[bad_magic])
    assert ei.value.status_code == 400
    assert _detail(ei)["error"] == "invalid_image"
    bad_magic.file.close()
    assert not list(Path(REF_DIR).glob("*"))

    good = _upload("ok.png", PNG_1X1)
    refs = upload_ref(images=[good])["refs"]
    good.file.close()
    assert len(refs) == 1
    assert refs[0]["ext"] == "png"
    assert refs[0]["mime"] == "image/png"
    assert refs[0]["size"] == len(PNG_1X1)
    assert Path(refs[0]["path"]).read_bytes() == PNG_1X1

    jpg = _upload("ok.jpg", jpeg_bytes(b"jpeg-upload"))
    ref_jpg = upload_ref(images=[jpg])["refs"][0]
    jpg.file.close()
    assert ref_jpg["ext"] == "jpg"
    assert ref_jpg["mime"] == "image/jpeg"


def test_canvas_upload_rejects_bad_extension_and_bad_magic():
    for name in ("x.html", "x.svg", "x.exe"):
        upload = _upload(name, PNG_1X1)
        with pytest.raises(HTTPException) as ei:
            canvas_upload(images=[upload])
        assert ei.value.status_code == 400
        assert _detail(ei)["error"] == "unsupported_media"
        upload.file.close()

    bad_magic = _upload("x.png", b"GIF-not-really")
    with pytest.raises(HTTPException) as ei:
        canvas_upload(images=[bad_magic])
    assert ei.value.status_code == 400
    assert _detail(ei)["error"] == "invalid_image"
    bad_magic.file.close()
    assert canvas_images()["images"] == []

    good = _upload("canvas.png", png_bytes(b"canvas-upload"))
    result = canvas_upload(images=[good])
    good.file.close()
    assert len(result["images"]) == 1
    entry = result["images"][0]
    assert entry["ext"] == "png"
    assert Path(entry["absPath"]).read_bytes() == png_bytes(b"canvas-upload")


def test_upload_size_limit_rejects_oversize(monkeypatch):
    monkeypatch.setattr(server, "MAX_UPLOAD_IMAGE_BYTES", 16)
    big = PNG_1X1 + b"x" * 32
    assert len(big) > 16

    for fn in (upload_ref, canvas_upload):
        upload = _upload("big.png", big)
        with pytest.raises(HTTPException) as ei:
            fn(images=[upload])
        assert ei.value.status_code == 413
        assert _detail(ei)["error"] == "file_too_large"
        upload.file.close()
    assert canvas_images()["images"] == []


def test_generate_rejects_non_image_multipart_upload(tmp_path):
    for name, data, error in (
        ("x.html", PNG_1X1, "unsupported_media"),
        ("x.png", b"<html>not an image</html>", "invalid_image"),
    ):
        upload = _upload(name, data)
        with pytest.raises(HTTPException) as ei:
            generate(
                prompt="x",
                size="1024x1024",
                quality="low",
                output_dir=str(tmp_path / "out"),
                ref_paths="",
                images=[upload],
                win=0,
            )
        upload.file.close()
        assert ei.value.status_code == 400
        assert _detail(ei)["error"] == error


def _staged_temps() -> set[Path]:
    return set(Path(tempfile.gettempdir()).glob("imagora_upload_*"))


def _ref_files() -> set[Path]:
    ref_dir = Path(REF_DIR)
    return set(ref_dir.glob("*")) if ref_dir.exists() else set()


def _asset_files() -> set[Path]:
    asset_dir = Path(server.canvas.ASSET_DIR)
    return set(asset_dir.glob("*")) if asset_dir.exists() else set()


def _generate_args(tmp_path, images):
    return {
        "prompt": "batch-test",
        "size": "1024x1024",
        "quality": "low",
        "output_dir": str(tmp_path / "out"),
        "ref_paths": "",
        "images": images,
        "win": 0,
    }


def test_upload_ref_batch_is_atomic(monkeypatch):
    before_refs = _ref_files()
    before_temps = _staged_temps()

    # [valid, invalid]：第 2 张扩展名非法 → 第 1 张不得落进 .refs
    bad = _upload("bad.html", PNG_1X1)
    with pytest.raises(HTTPException) as ei:
        upload_ref(images=[_upload("a.png", PNG_1X1), bad])
    assert ei.value.status_code == 400
    bad.file.close()
    assert _ref_files() == before_refs
    assert _staged_temps() == before_temps

    # [valid, over_limit]：第 2 张超限 → 413，第 1 张不留、临时文件不留
    with monkeypatch.context() as m:
        m.setattr(server, "MAX_UPLOAD_IMAGE_BYTES", len(PNG_1X1) + 8)
        big = _upload("big.png", PNG_1X1 + b"x" * 32)
        with pytest.raises(HTTPException) as ei:
            upload_ref(images=[_upload("a.png", PNG_1X1), big])
        assert ei.value.status_code == 413
        big.file.close()
    assert _ref_files() == before_refs
    assert _staged_temps() == before_temps

    # [valid, valid]：两张都成功，暂存清理干净
    first, second = png_bytes(b"one"), png_bytes(b"two")
    refs = upload_ref(images=[_upload("a.png", first), _upload("b.png", second)])[
        "refs"
    ]
    assert len(refs) == 2
    assert [Path(r["path"]).read_bytes() for r in refs] == [first, second]
    assert _staged_temps() == before_temps


def test_canvas_upload_batch_is_atomic(monkeypatch):
    before_reg = registry.load_registry()
    before_assets = _asset_files()
    before_temps = _staged_temps()

    bad = _upload("bad.png", b"<html>not image</html>")
    with pytest.raises(HTTPException) as ei:
        canvas_upload(images=[_upload("a.png", PNG_1X1), bad])
    assert ei.value.status_code == 400
    bad.file.close()
    assert registry.load_registry() == before_reg
    assert _asset_files() == before_assets
    assert _staged_temps() == before_temps

    with monkeypatch.context() as m:
        m.setattr(server, "MAX_UPLOAD_IMAGE_BYTES", len(PNG_1X1) + 8)
        big = _upload("big.png", PNG_1X1 + b"x" * 32)
        with pytest.raises(HTTPException) as ei:
            canvas_upload(images=[_upload("a.png", PNG_1X1), big])
        assert ei.value.status_code == 413
        big.file.close()
    assert registry.load_registry() == before_reg
    assert _asset_files() == before_assets
    assert _staged_temps() == before_temps

    first, second = png_bytes(b"canvas-one"), png_bytes(b"canvas-two")
    result = canvas_upload(images=[_upload("a.png", first), _upload("b.png", second)])
    assert len(result["images"]) == 2
    assert [Path(e["absPath"]).read_bytes() for e in result["images"]] == [
        first,
        second,
    ]
    assert len(registry.load_registry()) == 2
    assert _staged_temps() == before_temps


def test_generate_upload_batch_is_atomic(monkeypatch, tmp_path):
    class _FakeTaskManager:
        def __init__(self):
            self.tasks = []

        def submit(self, task):
            self.tasks.append(task)
            return task.id

    fake_manager = _FakeTaskManager()
    monkeypatch.setattr(server, "task_manager", fake_manager)
    before_reg = registry.load_registry()
    before_assets = _asset_files()
    before_temps = _staged_temps()

    bad = _upload("bad.png", b"<html>not image</html>")
    with pytest.raises(HTTPException) as ei:
        generate(**_generate_args(tmp_path, [_upload("a.png", PNG_1X1), bad]))
    assert ei.value.status_code == 400
    bad.file.close()
    assert fake_manager.tasks == []
    assert registry.load_registry() == before_reg
    assert _asset_files() == before_assets
    assert _staged_temps() == before_temps

    with monkeypatch.context() as m:
        m.setattr(server, "MAX_UPLOAD_IMAGE_BYTES", len(PNG_1X1) + 8)
        big = _upload("big.png", PNG_1X1 + b"x" * 32)
        with pytest.raises(HTTPException) as ei:
            generate(**_generate_args(tmp_path, [_upload("a.png", PNG_1X1), big]))
        assert ei.value.status_code == 413
        big.file.close()
    assert fake_manager.tasks == []
    assert registry.load_registry() == before_reg
    assert _asset_files() == before_assets
    assert _staged_temps() == before_temps

    # [valid, valid]：正常提交，暂存文件交给 task.temp_bases（由任务池终态清理）
    first, second = png_bytes(b"gen-one"), png_bytes(b"gen-two")
    body = generate(
        **_generate_args(tmp_path, [_upload("a.png", first), _upload("b.png", second)])
    )
    assert body["taskId"]
    assert len(fake_manager.tasks) == 1
    task = fake_manager.tasks[0]
    assert len(task.temp_bases) == 2
    assert [Path(p).read_bytes() for p in task.temp_bases] == [first, second]
    for p in task.temp_bases:
        Path(p).unlink()
    assert _staged_temps() == before_temps


def test_generate_cleans_temps_when_register_or_submit_fails(monkeypatch, tmp_path):
    before_temps = _staged_temps()
    before_reg = registry.load_registry()

    def boom(*args, **kwargs):
        raise RuntimeError("register boom")

    with monkeypatch.context() as m:
        m.setattr(server.graphstore, "register_input_assets", boom)
        with pytest.raises(RuntimeError, match="register boom"):
            generate(
                **_generate_args(
                    tmp_path,
                    [_upload("a.png", png_bytes(b"reg-fail"))],
                )
            )
    assert registry.load_registry() == before_reg
    assert _staged_temps() == before_temps

    class _BoomManager:
        def submit(self, task):
            raise RuntimeError("submit boom")

    with monkeypatch.context() as m:
        m.setattr(server, "task_manager", _BoomManager())
        with pytest.raises(RuntimeError, match="submit boom"):
            generate(
                **_generate_args(
                    tmp_path,
                    [_upload("a.png", png_bytes(b"submit-fail"))],
                )
            )
    assert _staged_temps() == before_temps


def test_bmp_upload_requires_valid_header():
    fake = _upload("fake.bmp", b"BM<html>not a bitmap</html>")
    with pytest.raises(HTTPException) as ei:
        upload_ref(images=[fake])
    assert ei.value.status_code == 400
    assert _detail(ei)["error"] == "invalid_image"
    fake.file.close()

    real = _upload("real.bmp", BMP_1X1)
    ref = upload_ref(images=[real])["refs"][0]
    real.file.close()
    assert ref["ext"] == "bmp"
    assert ref["mime"] == "image/bmp"
    assert Path(ref["path"]).read_bytes() == BMP_1X1

    via_canvas = canvas_upload(images=[_upload("real.bmp", bmp_bytes(b"x"))])
    assert via_canvas["images"][0]["ext"] == "bmp"
