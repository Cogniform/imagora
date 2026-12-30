#!/usr/bin/env python3
"""/api/image 的读取边界：只放行允许目录内的真实位图，堵任意文件读取。

覆盖：
- `.env` / `config.json` / 系统 hosts 等文本文件经路由拿不到；
- 伪装成 .png 的 HTML/文本被魔数校验拒绝；svg/html 扩展名被拒；
- 正常输出图（output 根 / .assets / 历史目录 / 上次输出目录）仍可 200 预览；
- `..` 路径穿越与符号链接逃逸被拒；响应带 nosniff 且只发 image/*。
"""

import json
import os
import urllib.parse
from pathlib import Path

import pytest

import server
from core import history as history_mod
from core.tasks import GenerationTask
from tests.image_bytes import BMP_1X1, PNG_1X1, jpeg_bytes, png_bytes

HOST = "127.0.0.1:7860"


def _get_image(asgi_request, path, host=HOST):
    quoted = urllib.parse.quote(str(path), safe="")
    return asgi_request("GET", f"/api/image?path={quoted}", headers={"host": host})


def test_image_route_rejects_env_config_and_hosts(asgi_request, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside-secret")
    env_file = outside / ".env"
    env_file.write_text("API_KEY_TEST=TOPSECRET_VALUE\n", encoding="utf-8")
    cfg_file = outside / "config.json"
    cfg_file.write_text('{"secret": "TOPSECRET_VALUE"}', encoding="utf-8")
    hosts = (
        Path(os.environ.get("SystemRoot", r"C:\Windows"))
        / "System32"
        / "drivers"
        / "etc"
        / "hosts"
        if os.name == "nt"
        else Path("/etc/hosts")
    )

    for target in (env_file, cfg_file, hosts):
        resp = _get_image(asgi_request, target)
        assert resp.status in (400, 403), (target, resp.status)
        assert b"TOPSECRET_VALUE" not in resp.body
        assert not resp.headers.get("content-type", "").startswith("image/")


def test_image_route_rejects_text_disguised_as_image(asgi_request, tmp_path):
    fake = tmp_path / "fake.png"
    fake.write_bytes(b"<html><script>alert(1)</script></html>")
    resp = _get_image(asgi_request, fake)
    assert resp.status == 415
    assert b"<html>" not in resp.body
    assert resp.headers["content-type"].startswith("application/json")

    svg = tmp_path / "vector.svg"
    svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    resp_svg = _get_image(asgi_request, svg)
    assert resp_svg.status == 400
    assert not resp_svg.headers.get("content-type", "").startswith("image/")

    html = tmp_path / "page.html"
    html.write_text("<html></html>", encoding="utf-8")
    assert _get_image(asgi_request, html).status == 400


def test_image_route_serves_normal_output_and_assets(asgi_request, tmp_path):
    payload = png_bytes(b"normal-output")
    out = tmp_path / "win1" / "result.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(payload)

    resp = _get_image(asgi_request, out)
    assert resp.status == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.body == payload

    asset = tmp_path / ".canvas" / "canv_abc.png"
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_bytes(PNG_1X1)
    resp_asset = _get_image(asgi_request, asset)
    assert resp_asset.status == 200
    assert resp_asset.body == PNG_1X1


def test_image_route_keeps_legacy_mime_mismatch_but_real_image(asgi_request, tmp_path):
    """历史遗留 .png 里装 JPEG 字节：仍按魔数发 image/jpeg（不误杀旧预览）。"""
    legacy = tmp_path / "legacy.png"
    legacy.write_bytes(jpeg_bytes(b"legacy"))
    resp = _get_image(asgi_request, legacy)
    assert resp.status == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_image_route_allows_last_and_history_output_dirs(
    asgi_request, tmp_path, tmp_path_factory
):
    # 1) 上次输出目录（对应工具栏/当前 Saved Pictures 这类自定义目录）
    custom = tmp_path_factory.mktemp("saved-pictures")
    saved = custom / "saved.png"
    saved.write_bytes(png_bytes(b"saved"))
    Path(server.LAST_OUTPUT_DIR_FILE).write_text(str(custom), encoding="utf-8")
    resp_saved = _get_image(asgi_request, saved)
    assert resp_saved.status == 200
    assert resp_saved.body == png_bytes(b"saved")

    # 2) 账本记录过的历史输出目录（不是当前默认 / 上次目录也能看）
    hist_dir = tmp_path_factory.mktemp("history-output")
    old = hist_dir / "old.png"
    old.write_bytes(png_bytes(b"history"))
    ledger = Path(history_mod.HISTORY_FILE)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps(
            {
                "time": "2026-12-20 10:00:00",
                "mode": "txt2img",
                "prompt": "old",
                "size": "1024x1024",
                "quality": "low",
                "status": "ok",
                "cost": 0,
                "seconds": 1.0,
                "output": str(old),
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    resp_old = _get_image(asgi_request, old)
    assert resp_old.status == 200
    assert resp_old.body == png_bytes(b"history")


def test_image_route_rejects_traversal_and_symlink_escape(
    asgi_request, tmp_path, tmp_path_factory
):
    outside = tmp_path_factory.mktemp("outside-images")
    secret = outside / "secret.png"
    secret.write_bytes(png_bytes(b"outside"))

    # 真实路径带 `..` 指到允许根之外（文件存在、扩展名 .png）
    traversal = os.path.join(str(tmp_path), "..", outside.name, "secret.png")
    assert os.path.isfile(traversal)
    resp_traversal = _get_image(asgi_request, traversal)
    assert resp_traversal.status == 403
    assert (
        b"outside" not in resp_traversal.body
        and resp_traversal.body != secret.read_bytes()
    )

    # 允许根内的符号链接逃逸到根外
    link = tmp_path / "escape.png"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError) as exc:  # 无符号链接权限的 Windows 环境
        pytest.skip(f"当前环境无创建符号链接权限：{exc}")
    resp_link = _get_image(asgi_request, link)
    assert resp_link.status == 403
    assert resp_link.body != secret.read_bytes()


def _ledger_line(output: str) -> str:
    return (
        json.dumps(
            {
                "time": "2026-12-20 10:00:00",
                "mode": "txt2img",
                "prompt": "x",
                "size": "1024x1024",
                "quality": "low",
                "status": "ok",
                "cost": 0,
                "seconds": 1.0,
                "output": output,
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def test_history_roots_require_real_image_output(
    asgi_request, tmp_path, tmp_path_factory
):
    arbitrary = tmp_path_factory.mktemp("ledger-arbitrary")
    real_image = arbitrary / "real.png"
    real_image.write_bytes(png_bytes(b"real"))
    non_image = arbitrary / "not-image.png"
    non_image.write_bytes(b"<html>not image</html>")
    ledger = Path(history_mod.HISTORY_FILE)

    # 假记录：output 文件不存在 → 父目录不得进入允许根
    ledger.write_text(_ledger_line(str(arbitrary / "ghost.png")), encoding="utf-8")
    assert _get_image(asgi_request, real_image).status == 403

    # 记录指向的文件存在但不是图片（魔数校验失败）→ 同样不放行
    ledger.write_text(_ledger_line(str(non_image)), encoding="utf-8")
    assert _get_image(asgi_request, real_image).status == 403

    # 记录指向真实存在且通过魔数校验的输出图 → 父目录才放行
    ledger.write_text(_ledger_line(str(real_image)), encoding="utf-8")
    assert _get_image(asgi_request, real_image).status == 200


def test_history_roots_cache_invalidates_when_output_appears(
    asgi_request, tmp_path, tmp_path_factory
):
    target_dir = tmp_path_factory.mktemp("ledger-later")
    other = target_dir / "other.png"
    other.write_bytes(png_bytes(b"other"))
    later = target_dir / "later.png"
    ledger = Path(history_mod.HISTORY_FILE)
    ledger.write_text(_ledger_line(str(later)), encoding="utf-8")

    assert _get_image(asgi_request, other).status == 403
    later.write_bytes(png_bytes(b"later"))  # 文件后来才出现（账本未变）
    assert _get_image(asgi_request, other).status == 200


def test_output_dir_trusted_only_after_successful_generation(
    asgi_request, tmp_path_factory, monkeypatch
):
    custom = tmp_path_factory.mktemp("custom-output")
    existing = custom / "existing.png"
    existing.write_bytes(png_bytes(b"existing"))

    monkeypatch.setattr(server, "_TASK_OUTPUT_ROOTS", set())
    monkeypatch.setattr(server, "load_default_output_dir", lambda: None)
    monkeypatch.setattr(server, "load_last_output_dir", lambda: None)
    monkeypatch.setattr(server, "log_generation", lambda **kw: None)
    monkeypatch.setattr(server, "save_last_output_dir", lambda p: None)

    # 生成前：不允许读取该自定义输出目录
    assert _get_image(asgi_request, existing).status == 403

    # 生成失败：不得提前登记输出目录
    def fail_generate(**kwargs):
        raise RuntimeError("upstream boom")

    monkeypatch.setattr(server, "generate_image", fail_generate)
    failed_task = GenerationTask(
        prompt="fail", size="1024x1024", quality="low", output_dir=str(custom)
    )
    server.run_generation(failed_task)
    assert failed_task.error
    assert _get_image(asgi_request, existing).status == 403
    assert server._TASK_OUTPUT_ROOTS == set()

    # 生成成功（落盘成功）后：登记输出目录，自定义目录里的图片可读
    def ok_generate(**kwargs):
        Path(kwargs["output_path"]).write_bytes(png_bytes(b"generated"))
        return kwargs["output_path"]

    monkeypatch.setattr(server, "generate_image", ok_generate)
    ok_task = GenerationTask(
        prompt="ok", size="1024x1024", quality="low", output_dir=str(custom)
    )
    server.run_generation(ok_task)
    assert not ok_task.error
    assert len(server._TASK_OUTPUT_ROOTS) == 1
    assert _get_image(asgi_request, existing).status == 200


def test_image_route_rejects_fake_bmp_and_serves_real_bmp(asgi_request, tmp_path):
    fake = tmp_path / "fake.bmp"
    fake.write_bytes(b"BM<html><script>alert(1)</script></html>")
    resp_fake = _get_image(asgi_request, fake)
    assert resp_fake.status == 415
    assert not resp_fake.headers.get("content-type", "").startswith("image/")

    real = tmp_path / "real.bmp"
    real.write_bytes(BMP_1X1)
    resp_real = _get_image(asgi_request, real)
    assert resp_real.status == 200
    assert resp_real.headers["content-type"] == "image/bmp"
    assert resp_real.headers["x-content-type-options"] == "nosniff"
    assert resp_real.body == BMP_1X1
