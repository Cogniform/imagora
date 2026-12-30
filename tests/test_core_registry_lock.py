#!/usr/bin/env python3
"""core/registry.py 跨进程锁协议 v1 / fail-closed / 原子写 / 去重路径修复测试。

协议与 dsh-imagora-desk 的 store.js 逐字对齐：
- 锁目录 `<assetsDir>/registry.json.lock/`，owner.json 字段固定，TTL 10s/deadline 15s/退避 20–80ms/STALE_GRACE 2s；
- 释放先 rename 到 `.release.<token>` 再校验 owner（防 TOCTOU）；
- 写路径 fail-closed（load_registry_strict），展示读保持宽容；
- 唯一 tmp + fsync + 重试 replace；并发真实子进程不丢条目。
"""

from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from core import registry
from tests.image_bytes import PNG_1X1


def _lock_dir() -> Path:
    return Path(registry.registry_lock_dir())


def _write_owner(
    lock_dir: Path,
    *,
    token: str,
    owner: str = "desk-node",
    pid: int = 12345,
    acquired_at: int | None = None,
    expires_at: int | None = None,
) -> dict:
    lock_dir.mkdir(parents=True, exist_ok=True)
    now = int(time.time() * 1000)
    data = {
        "v": 1,
        "owner": owner,
        "pid": pid,
        "token": token,
        "acquiredAt": now if acquired_at is None else acquired_at,
        "expiresAt": now + registry.REGISTRY_LOCK_TTL_MS
        if expires_at is None
        else expires_at,
    }
    (lock_dir / "owner.json").write_text(json.dumps(data), encoding="utf-8")
    return data


def _lock_siblings() -> list[Path]:
    parent = _lock_dir().parent
    if not parent.exists():
        return []
    return sorted(parent.glob("registry.json.lock*"))


# ------------------------------------------------------------ 锁协议 v1


def test_lock_acquire_owner_fields_and_release_cleanup():
    lock_dir = _lock_dir()
    assert not lock_dir.exists()

    token = registry.acquire_registry_lock()
    assert re.fullmatch(r"[0-9a-f]{32}", token)
    owner = json.loads((lock_dir / "owner.json").read_text(encoding="utf-8"))
    assert owner["v"] == 1
    assert owner["owner"] == "imagora-py"
    assert owner["pid"] == os.getpid()
    assert owner["token"] == token
    assert isinstance(owner["acquiredAt"], int)
    assert isinstance(owner["expiresAt"], int)
    assert owner["expiresAt"] - owner["acquiredAt"] == 10_000

    assert registry.release_registry_lock(token) is True
    assert not lock_dir.exists()
    assert registry.release_registry_lock(token) is False  # 重复释放静默 false


def test_lock_busy_deadline_raises_explicit_error():
    lock_dir = _lock_dir()
    clock = [1_000_000.0]
    _write_owner(lock_dir, token="a" * 32, expires_at=int(clock[0]) + 5_000)

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds * 1000

    with pytest.raises(registry.RegistryBusy) as ei:
        registry.acquire_registry_lock(
            now_ms=lambda: clock[0],
            sleep_fn=fake_sleep,
            deadline_ms=200,
            retry_min_ms=20,
            retry_max_ms=20,
            random_fn=lambda: 0.0,
            token_fn=lambda: "b" * 32,
        )
    assert ei.value.code == "EREGISTRYLOCK"
    assert "注册表正被其他进程写入，请稍后重试（registry.json.lock）" in str(ei.value)
    assert registry._read_lock_owner(str(lock_dir))["token"] == "a" * 32
    assert [p.name for p in _lock_siblings()] == ["registry.json.lock"]


def test_lock_takes_over_expired_owner():
    lock_dir = _lock_dir()
    clock = [1_000_000.0]
    _write_owner(lock_dir, token="a" * 32, expires_at=int(clock[0]) - 1)

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds * 1000

    token = registry.acquire_registry_lock(
        now_ms=lambda: clock[0],
        sleep_fn=fake_sleep,
        token_fn=lambda: "b" * 32,
        random_fn=lambda: 0.0,
    )
    assert token == "b" * 32
    owner = registry._read_lock_owner(str(lock_dir))
    assert owner is not None and owner["token"] == "b" * 32
    assert owner["owner"] == "imagora-py"
    assert [p.name for p in _lock_siblings()] == ["registry.json.lock"]
    assert registry.release_registry_lock(token) is True


def test_lock_does_not_steal_fresh_unowned_lock():
    lock_dir = _lock_dir()
    lock_dir.mkdir(parents=True)
    assert not (lock_dir / "owner.json").exists()
    clock = [os.stat(lock_dir).st_mtime * 1000.0 + 10.0]

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds * 1000

    with pytest.raises(registry.RegistryBusy):
        registry.acquire_registry_lock(
            now_ms=lambda: clock[0],
            sleep_fn=fake_sleep,
            deadline_ms=150,
            retry_min_ms=10,
            retry_max_ms=10,
            random_fn=lambda: 0.0,
            token_fn=lambda: "c" * 32,
        )
    assert lock_dir.is_dir()
    assert not (lock_dir / "owner.json").exists()  # 没有误删/覆盖新主人正在写的锁
    assert [p.name for p in _lock_siblings()] == ["registry.json.lock"]


def test_lock_takes_over_expired_half_written_owner():
    lock_dir = _lock_dir()
    lock_dir.mkdir(parents=True)
    (lock_dir / "owner.json").write_text("{broken", encoding="utf-8")
    old = time.time() - 10
    os.utime(lock_dir, (old, old))

    token = registry.acquire_registry_lock(
        token_fn=lambda: "d" * 32, deadline_ms=1000, retry_min_ms=10, retry_max_ms=10
    )
    assert token == "d" * 32
    owner = registry._read_lock_owner(str(lock_dir))
    assert owner is not None and owner["token"] == "d" * 32
    assert [p.name for p in _lock_siblings()] == ["registry.json.lock"]
    assert registry.release_registry_lock(token) is True


def test_lock_takeover_token_mismatch_restores_without_deleting():
    lock_dir = _lock_dir()
    clock = [1_000_000.0]
    _write_owner(lock_dir, token="a" * 32, expires_at=int(clock[0]) - 1)
    my_token = "b" * 32
    newer = {
        "v": 1,
        "owner": "desk-node",
        "pid": 999,
        "token": "e" * 32,
        "acquiredAt": int(clock[0]),
        "expiresAt": int(clock[0]) + 5_000,
    }

    def racing_rename(src: str, dst: str) -> None:
        os.rename(src, dst)
        if src == str(lock_dir) and dst == str(lock_dir) + f".stale.{my_token}":
            # 模拟观察后、挪走前锁换了新主人：挪走目录里的 owner token 不同
            (Path(dst) / "owner.json").write_text(json.dumps(newer), encoding="utf-8")

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds * 1000

    with pytest.raises(registry.RegistryBusy):
        registry.acquire_registry_lock(
            now_ms=lambda: clock[0],
            sleep_fn=fake_sleep,
            deadline_ms=120,
            retry_min_ms=20,
            retry_max_ms=20,
            random_fn=lambda: 0.0,
            token_fn=lambda: my_token,
            rename_fn=racing_rename,
        )
    owner = registry._read_lock_owner(str(lock_dir))
    assert owner is not None and owner["token"] == "e" * 32  # 没有删对方锁
    assert [p.name for p in _lock_siblings()] == ["registry.json.lock"]


def test_lock_takeover_fresh_unowned_stale_dir_not_deleted():
    """staleDir 无合法 owner 且 mtime 仍新鲜（<2s）→ 不删、尽量恢复、超时报忙。"""
    lock_dir = _lock_dir()
    lock_dir.mkdir(parents=True)
    (lock_dir / "owner.json").write_text("{broken", encoding="utf-8")
    old = time.time() - 10
    os.utime(lock_dir, (old, old))

    def rename_refreshing_mtime(src: str, dst: str) -> None:
        os.rename(src, dst)
        os.utime(dst, None)  # 挪走后 staleDir 看起来像刚 mkdir 的新锁

    with pytest.raises(registry.RegistryBusy):
        registry.acquire_registry_lock(
            deadline_ms=120,
            retry_min_ms=10,
            retry_max_ms=10,
            random_fn=lambda: 0.0,
            token_fn=lambda: "f" * 32,
            rename_fn=rename_refreshing_mtime,
        )
    assert lock_dir.is_dir()  # 已恢复回来，没有被当空壳删掉
    assert (lock_dir / "owner.json").read_text(encoding="utf-8") == "{broken"
    assert [p.name for p in _lock_siblings()] == ["registry.json.lock"]


def test_release_token_mismatch_does_not_delete_and_restores():
    lock_dir = _lock_dir()
    _write_owner(lock_dir, token="f" * 32)

    assert registry.release_registry_lock("0" * 32) is False
    assert lock_dir.is_dir()
    owner = registry._read_lock_owner(str(lock_dir))
    assert owner is not None and owner["token"] == "f" * 32
    assert [p.name for p in _lock_siblings()] == ["registry.json.lock"]


def test_release_toctou_competing_new_lock_is_not_deleted():
    # 场景 A：释放自己的锁，rename 后新主人立即建了新 lockDir → 只删 release 目录，不动新锁
    token = registry.acquire_registry_lock(token_fn=lambda: "1" * 32)
    lock_dir = _lock_dir()
    release_dir = Path(f"{lock_dir}.release.{token}")

    def racing_rename(src: str, dst: str) -> None:
        os.rename(src, dst)
        if dst == str(release_dir):
            os.mkdir(lock_dir)
            _write_owner(lock_dir, token="2" * 32)

    assert registry.release_registry_lock(token, rename_fn=racing_rename) is True
    assert not release_dir.exists()
    new_owner = registry._read_lock_owner(str(lock_dir))
    assert new_owner is not None and new_owner["token"] == "2" * 32

    # 场景 B：拿错 token 去释放别人的锁，rename 后又出现新主人 → 不删、不恢复、保留 release 目录
    my_wrong = "9" * 32
    wrong_release = Path(f"{lock_dir}.release.{my_wrong}")

    def racing_rename_wrong(src: str, dst: str) -> None:
        os.rename(src, dst)
        if dst == str(wrong_release):
            os.mkdir(lock_dir)
            _write_owner(lock_dir, token="3" * 32)

    assert (
        registry.release_registry_lock(my_wrong, rename_fn=racing_rename_wrong) is False
    )
    assert lock_dir.is_dir()
    holder = registry._read_lock_owner(str(lock_dir))
    assert holder is not None and holder["token"] == "3" * 32
    assert wrong_release.is_dir()  # 不删不属于自己的 release 目录
    kept = registry._read_lock_owner(str(wrong_release))
    assert kept is not None and kept["token"] == "2" * 32


def test_rename_with_retry_bounded_on_transient_errors():
    calls: list[tuple[str, str]] = []
    sleeps: list[float] = []

    def flaky(src: str, dst: str) -> None:
        calls.append((src, dst))
        if len(calls) <= 2:
            raise PermissionError(errno.EACCES, "busy")

    registry._rename_with_retry("a", "b", sleep_fn=sleeps.append, rename_fn=flaky)
    assert len(calls) == 3
    assert sleeps == [0.010, 0.020]

    calls2: list[int] = []
    sleeps2: list[float] = []

    def always_busy(src: str, dst: str) -> None:
        calls2.append(1)
        raise OSError(errno.EBUSY, "busy")

    with pytest.raises(OSError):
        registry._rename_with_retry(
            "a", "b", sleep_fn=sleeps2.append, rename_fn=always_busy
        )
    assert len(calls2) == 6  # 最多 delays.length + 1 次尝试
    assert sleeps2 == [0.010, 0.020, 0.030, 0.050, 0.050]


def test_replace_with_retry_retries_permission_error(tmp_path, monkeypatch):
    src = tmp_path / "src.json"
    dst = tmp_path / "dst.json"
    src.write_text("new", encoding="utf-8")
    attempts: list[int] = []
    sleeps: list[float] = []
    real_replace = os.replace

    def flaky_replace(a: str, b: str) -> None:
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError(errno.EPERM, "transient lock")
        real_replace(a, b)

    monkeypatch.setattr(registry.os, "replace", flaky_replace)
    registry._rename_with_retry(
        str(src), str(dst), replace=True, sleep_fn=sleeps.append
    )
    assert dst.read_text(encoding="utf-8") == "new"
    assert len(attempts) == 3
    assert sleeps == [0.010, 0.020]


# ------------------------------------------------------------ fail-closed


CORRUPT_PAYLOADS: list[tuple[str, bytes]] = [
    ("invalid_json", b"{broken"),
    ("invalid_utf8", b"\xff\xfe\x00bad"),
    ("top_level_list", b"[]"),
    ("top_level_null", b"null"),
    ("top_level_string", b'"text"'),
    ("v2_images_list", json.dumps({"schemaVersion": 2, "images": []}).encode()),
    ("v2_no_images", json.dumps({"schemaVersion": 2}).encode()),
    ("unknown_wrapper", json.dumps({"version": 1, "assets": []}).encode()),
    (
        "v2_entry_string",
        json.dumps({"schemaVersion": 2, "images": {"a": "oops"}}).encode(),
    ),
    (
        "v2_entry_list",
        json.dumps({"schemaVersion": 2, "images": {"a": []}}).encode(),
    ),
    (
        "v2_entry_null",
        json.dumps({"schemaVersion": 2, "images": {"a": None}}).encode(),
    ),
    (
        "v2_entry_missing_id",
        json.dumps(
            {"schemaVersion": 2, "images": {"a": {"relPath": "x.png"}}}
        ).encode(),
    ),
    (
        "v2_entry_empty_id",
        json.dumps(
            {"schemaVersion": 2, "images": {"a": {"id": "  ", "relPath": "x.png"}}}
        ).encode(),
    ),
    (
        "v2_entry_int_id",
        json.dumps(
            {"schemaVersion": 2, "images": {"a": {"id": 123, "relPath": "x.png"}}}
        ).encode(),
    ),
    ("v1_entry_string", json.dumps({"a": "oops"}).encode()),
    ("v1_entry_missing_id", json.dumps({"a": {"relPath": "x.png"}}).encode()),
    ("v1_entry_empty_id", json.dumps({"a": {"id": ""}}).encode()),
]


def test_fail_closed_write_paths_preserve_corrupt_registry(tmp_path):
    reg_file = Path(registry.REGISTRY_FILE)
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    src = tmp_path / "src_corrupt.png"
    src.write_bytes(PNG_1X1)

    for name, payload in CORRUPT_PAYLOADS:
        reg_file.write_bytes(payload)

        # 展示读保持宽容，不抛异常
        registry.load_registry()
        registry.list_assets()
        assert registry.resolve_asset("anything") is None

        with pytest.raises(registry.RegistryCorruptError) as ei:
            registry.load_registry_strict()
        assert ei.value.code == "EREGISTRYCORRUPT", name

        with pytest.raises(registry.RegistryCorruptError):
            registry.register_asset(str(src), "src.png")
        assert reg_file.read_bytes() == payload, name
        assert sorted(p.name for p in Path(registry.ASSET_DIR).iterdir()) == [
            "registry.json"
        ], name
        assert not _lock_dir().exists(), name
        assert _lock_siblings() == [], name

        with pytest.raises(registry.RegistryCorruptError):
            registry.delete_asset("anything")
        assert reg_file.read_bytes() == payload, name
        assert sorted(p.name for p in Path(registry.ASSET_DIR).iterdir()) == [
            "registry.json"
        ], name
        assert not _lock_dir().exists(), name
        assert _lock_siblings() == [], name

        with pytest.raises(registry.RegistryCorruptError):
            registry.backfill_asset_meta(apply=True)
        assert reg_file.read_bytes() == payload, name
        assert sorted(p.name for p in Path(registry.ASSET_DIR).iterdir()) == [
            "registry.json"
        ], name
        assert not _lock_dir().exists(), name
        assert _lock_siblings() == [], name

        with pytest.raises(registry.RegistryCorruptError):
            registry.upgrade_registry(apply=True)
        assert reg_file.read_bytes() == payload, name
        assert sorted(p.name for p in Path(registry.ASSET_DIR).iterdir()) == [
            "registry.json"
        ], name
        assert not _lock_dir().exists(), name
        assert _lock_siblings() == [], name


def test_load_registry_strict_accepts_missing_and_valid_shapes(tmp_path):
    reg_file = Path(registry.REGISTRY_FILE)
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    assert registry.load_registry_strict() == {}

    v2 = {
        "schemaVersion": 2,
        "images": {"abc": {"id": "abc", "relPath": ".canvas/canv_abc.png"}},
    }
    reg_file.write_text(json.dumps(v2), encoding="utf-8")
    assert registry.load_registry_strict() == v2["images"]

    v1 = {"abc": {"id": "abc", "relPath": ".canvas/canv_abc.png"}}
    reg_file.write_text(json.dumps(v1), encoding="utf-8")
    assert registry.load_registry_strict() == v1


# ------------------------------------------------------------ 去重路径 / 原子写 / 并发


def test_register_same_content_different_suffix_returns_real_existing_path(tmp_path):
    first_src = tmp_path / "a.png"
    first_src.write_bytes(PNG_1X1 + b"dedupe-suffix")
    e1 = registry.register_asset(str(first_src), "a.png")
    assert e1 is not None
    assert Path(e1["absPath"]).is_file()

    second_src = tmp_path / "b.jpg"
    second_src.write_bytes(PNG_1X1 + b"dedupe-suffix")
    e2 = registry.register_asset(str(second_src), "b.jpg")
    assert e2 is not None
    assert e2["id"] == e1["id"]
    assert e2["relPath"] == e1["relPath"]
    assert e2["relPath"].endswith(".png")
    assert e2["absPath"] == e1["absPath"]
    assert Path(e2["absPath"]).is_file()
    assert e2["url"] == registry.image_url(e1["absPath"])

    files = list(Path(registry.ASSET_DIR).glob(f"canv_{e1['id']}*"))
    assert len(files) == 1 and files[0].suffix == ".png"
    assert not list(Path(registry.ASSET_DIR).glob("*.tmp"))
    assert not _lock_dir().exists()


def test_atomic_registry_write_failure_cleans_unique_tmp(tmp_path, monkeypatch):
    src = tmp_path / "a.png"
    src.write_bytes(PNG_1X1 + b"atomic-fail")
    entry = registry.register_asset(str(src), "a.png")
    assert entry is not None
    reg_file = Path(registry.REGISTRY_FILE)
    before = reg_file.read_bytes()

    seen: list[tuple[str, str]] = []

    def fail_replace(src_path: str, dst_path: str) -> None:
        seen.append((src_path, dst_path))
        raise OSError(errno.EIO, "disk full")

    monkeypatch.setattr(registry, "_replace_with_retry", fail_replace)
    with pytest.raises(OSError):
        registry.save_registry({"x": {"id": "x", "relPath": ".canvas/x.png"}})
    assert seen and seen[0][1] == str(reg_file)
    assert reg_file.read_bytes() == before
    assert not list(Path(registry.ASSET_DIR).glob("*.tmp"))
    assert not _lock_dir().exists()


def test_register_asset_three_real_python_processes_no_lost_updates(tmp_path):
    repo_root = str(Path(__file__).resolve().parent.parent)
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "root = Path(sys.argv[1]); assets = sys.argv[2]; reg = sys.argv[3]\n"
        "worker = int(sys.argv[4]); count = int(sys.argv[5])\n"
        "sys.path.insert(0, sys.argv[6])\n"
        "from core import registry\n"
        "registry.ASSET_DIR = assets\n"
        "registry.REGISTRY_FILE = reg\n"
        "registry.DEFAULT_OUTPUT_DIR = str(root)\n"
        "src_dir = root / 'src'; src_dir.mkdir(parents=True, exist_ok=True)\n"
        "prefix = bytes([137, 80, 78, 71, 13, 10, 26, 10])\n"
        "for i in range(count):\n"
        "    p = src_dir / f'w{worker}_{i}.png'\n"
        "    p.write_bytes(prefix + f'worker-{worker}-image-{i}'.encode())\n"
        "    entry = registry.register_asset(str(p), p.name)\n"
        "    if entry is None: raise SystemExit(2)\n"
    )
    assets = str(Path(registry.ASSET_DIR))
    reg = str(Path(registry.REGISTRY_FILE))
    workers, per_worker = 3, 6
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                script,
                str(tmp_path),
                assets,
                reg,
                str(worker),
                str(per_worker),
                repo_root,
            ],
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for worker in range(workers)
    ]
    for proc in procs:
        _out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err.decode("utf-8", "replace")

    entries = registry.load_registry()
    assert len(entries) == workers * per_worker
    assert len({e["id"] for e in entries.values()}) == workers * per_worker
    assert not _lock_dir().exists()
    assert _lock_siblings() == []
    assert not list(Path(registry.ASSET_DIR).glob("*.tmp"))
    for entry in entries.values():
        assert Path(registry.DEFAULT_OUTPUT_DIR, entry["relPath"]).is_file()


def test_rebuild_holds_lock_so_concurrent_register_is_not_lost(tmp_path, monkeypatch):
    assets = Path(registry.ASSET_DIR)
    reg_file = Path(registry.REGISTRY_FILE)
    assets.mkdir(parents=True, exist_ok=True)
    reg_file.write_text("{broken", encoding="utf-8")  # 损坏恢复入口仍可工作
    existing = assets / "canv_old123.png"
    existing.write_bytes(PNG_1X1 + b"existing-rebuild")

    scan_started = threading.Event()
    release_scan = threading.Event()
    register_prepared = threading.Event()
    real_scan = registry._scan_rebuild_candidates
    real_entry_from_src = registry._entry_from_src

    def slow_scan():
        scan_started.set()
        assert release_scan.wait(10), "scan release timeout"
        return real_scan()

    def observed_entry_from_src(*args, **kwargs):
        register_prepared.set()
        return real_entry_from_src(*args, **kwargs)

    monkeypatch.setattr(registry, "_scan_rebuild_candidates", slow_scan)
    monkeypatch.setattr(registry, "_entry_from_src", observed_entry_from_src)

    rebuild_result: dict = {}

    def run_rebuild() -> None:
        rebuild_result.update(registry.rebuild_registry(apply=True))

    rebuild_thread = threading.Thread(target=run_rebuild)
    rebuild_thread.start()
    assert scan_started.wait(10), "rebuild did not enter scan"

    src = tmp_path / "new.png"
    src.write_bytes(PNG_1X1 + b"concurrent-register")
    reg_result: dict = {}

    def run_register() -> None:
        reg_result["entry"] = registry.register_asset(str(src), "new.png")

    register_thread = threading.Thread(target=run_register)
    register_thread.start()
    assert register_prepared.wait(10), "register did not prepare"
    release_scan.set()
    rebuild_thread.join(10)
    register_thread.join(10)
    assert not rebuild_thread.is_alive() and not register_thread.is_alive()
    assert rebuild_result == {"action": "rebuilt", "restored": 1}

    entry = reg_result["entry"]
    assert entry is not None
    entries = registry.load_registry()
    assert {"old123", entry["id"]} <= set(entries)
    assert existing.is_file()
    assert Path(entry["absPath"]).is_file()


def test_delete_holds_lock_through_unlink_so_concurrent_register_keeps_file(
    tmp_path, monkeypatch
):
    content = PNG_1X1 + b"delete-register-race"
    src = tmp_path / "same.png"
    src.write_bytes(content)
    first = registry.register_asset(str(src), "same.png")
    assert first is not None
    img_id = first["id"]
    original_abs = Path(first["absPath"])
    assert original_abs.is_file()

    unlink_started = threading.Event()
    release_unlink = threading.Event()
    register_prepared = threading.Event()
    real_unlink_asset = registry._unlink_asset_for_entry
    real_entry_from_src = registry._entry_from_src

    def slow_unlink(entry) -> None:
        unlink_started.set()
        assert release_unlink.wait(10), "unlink release timeout"
        real_unlink_asset(entry)

    def observed_entry_from_src(*args, **kwargs):
        register_prepared.set()
        return real_entry_from_src(*args, **kwargs)

    monkeypatch.setattr(registry, "_unlink_asset_for_entry", slow_unlink)
    monkeypatch.setattr(registry, "_entry_from_src", observed_entry_from_src)

    delete_result: dict = {}

    def run_delete() -> None:
        delete_result["ok"] = registry.delete_asset(img_id)

    delete_thread = threading.Thread(target=run_delete)
    delete_thread.start()
    assert unlink_started.wait(10), "delete did not reach unlink"

    # delete 已写盘移除条目且仍持锁（unlink 被阻塞）；并发重登记同内容同后缀
    src2 = tmp_path / "same2.png"
    src2.write_bytes(content)
    reg_result: dict = {}

    def run_register() -> None:
        reg_result["entry"] = registry.register_asset(str(src2), "same2.png")

    register_thread = threading.Thread(target=run_register)
    register_thread.start()
    assert register_prepared.wait(10), "register did not prepare"
    release_unlink.set()
    delete_thread.join(10)
    register_thread.join(10)
    assert not delete_thread.is_alive() and not register_thread.is_alive()
    assert delete_result.get("ok") is True

    entry2 = reg_result["entry"]
    assert entry2 is not None and entry2["id"] == img_id
    entries = registry.load_registry()
    assert img_id in entries
    final_abs = Path(registry.DEFAULT_OUTPUT_DIR) / entries[img_id]["relPath"]
    assert final_abs.is_file()  # 新登记文件未被 delete 的 unlink 误删
    assert final_abs.read_bytes() == content
