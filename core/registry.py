#!/usr/bin/env python3
"""核心：核心资产注册表（asset registry）——全项目统一图片持久化。
画布/生成结果/晋升参考图统一登记于此，按内容 sha1 去重，永不自动清理。
原为 core/canvas.py 的一部分，现拆出以便职责单一。
"""

import errno
import hashlib
import json
import math
import os
import random
import secrets
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from core.config import DEFAULT_OUTPUT_DIR
from core.imageinfo import image_dimensions

ASSET_DIR = os.path.join(DEFAULT_OUTPUT_DIR, ".assets")

LEGACY_ASSET_DIR = os.path.join(DEFAULT_OUTPUT_DIR, ".canvas")

REGISTRY_FILE = os.path.join(ASSET_DIR, "registry.json")

REGISTRY_SCHEMA_VERSION = 2

_REGISTRY_LOCK = threading.Lock()

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

# ---------- 注册表跨进程锁协议 v1（与 dsh-imagora-desk 的 store.js 逐字对齐） ----------
REGISTRY_LOCK_NAME = "registry.json.lock"
REGISTRY_LOCK_OWNER = "imagora-py"
REGISTRY_LOCK_TTL_MS = 10_000
REGISTRY_LOCK_DEADLINE_MS = 15_000
REGISTRY_LOCK_RETRY_MIN_MS = 20
REGISTRY_LOCK_RETRY_MAX_MS = 80
REGISTRY_LOCK_STALE_GRACE_MS = 2_000

_RENAME_RETRY_ERRNOS = frozenset({errno.EPERM, errno.EACCES, errno.EBUSY})
_RENAME_RETRY_DELAYS = (0.010, 0.020, 0.030, 0.050, 0.050)
_READ_RETRY_DELAYS = (0.010, 0.020, 0.030)


class RegistryBusy(RuntimeError):
    """跨进程锁在 deadline 内未拿到（code=EREGISTRYLOCK），绝不无锁写。"""

    code = "EREGISTRYLOCK"

    def __init__(
        self, message: str = "注册表正被其他进程写入，请稍后重试（registry.json.lock）"
    ):
        super().__init__(message)


class RegistryCorruptError(RuntimeError):
    """注册表损坏或结构非法，拒绝写入以保护原文件（code=EREGISTRYCORRUPT）。"""

    code = "EREGISTRYCORRUPT"

    def __init__(self, detail: str = "结构非法"):
        super().__init__(
            f"registry.json 损坏或结构非法，已拒绝写入以保护原文件：{detail}"
        )


def registry_lock_dir() -> str:
    """跨进程锁目录：`<assetsDir>/registry.json.lock/`（imagora 的 assetsDir 即 ASSET_DIR）。"""
    return os.path.join(os.path.abspath(ASSET_DIR), REGISTRY_LOCK_NAME)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _rename_with_retry(
    src: str,
    dst: str,
    *,
    replace: bool = False,
    delays: tuple[float, ...] = _RENAME_RETRY_DELAYS,
    sleep_fn=None,
    rename_fn=None,
) -> None:
    """对 EPERM/EACCES/EBUSY 的有界重试 rename/replace（10/20/30/50/50ms 等价）。"""
    op = rename_fn or (os.replace if replace else os.rename)
    wait = sleep_fn or time.sleep
    for attempt in range(len(delays) + 1):
        try:
            op(src, dst)
            return
        except OSError as exc:
            if exc.errno not in _RENAME_RETRY_ERRNOS or attempt >= len(delays):
                raise
            wait(delays[attempt])


def _replace_with_retry(src: str, dst: str) -> None:
    _rename_with_retry(src, dst, replace=True)


def _read_text_with_retry(path: str) -> str:
    """读注册表短重试（Windows 并发紧读偶发 EPERM/EACCES/EBUSY）。"""
    for attempt in range(len(_READ_RETRY_DELAYS) + 1):
        try:
            with open(path, encoding="utf-8") as f:
                return f.read()
        except OSError as exc:
            if exc.errno not in _RENAME_RETRY_ERRNOS or attempt >= len(
                _READ_RETRY_DELAYS
            ):
                raise
            time.sleep(_READ_RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")


def _valid_lock_owner(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    version = data.get("v")
    if isinstance(version, bool) or version != 1:
        return False
    if not isinstance(data.get("owner"), str) or not data["owner"]:
        return False
    pid = data.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return False
    token = data.get("token")
    if not isinstance(token, str) or not token:
        return False
    for key in ("acquiredAt", "expiresAt"):
        value = data.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            return False
    return True


def _read_lock_owner(lock_dir: str) -> dict | None:
    try:
        with open(os.path.join(lock_dir, "owner.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if _valid_lock_owner(data) else None


def _takeover_stale_lock(
    lock_dir: str,
    token: str,
    observed: dict | None,
    *,
    now_fn,
    rename_fn,
    stale_grace_ms: float,
) -> str:
    """过期锁接管（协议步骤 ③）—— 与 desk takeoverStaleLock 同语义。"""
    stale_dir = f"{lock_dir}.stale.{token}"
    try:
        rename_fn(lock_dir, stale_dir)
    except Exception:
        return "skipped"

    def restore() -> str:
        if not os.path.exists(lock_dir):
            try:
                rename_fn(stale_dir, lock_dir)
            except Exception:
                pass
        return "restored"

    moved = _read_lock_owner(stale_dir)
    observed_token = str(observed.get("token")) if observed else ""
    if moved is not None:
        moved_token = str(moved["token"])
        if observed_token and moved_token == observed_token:
            shutil.rmtree(stale_dir, ignore_errors=True)
            return "cleared"
        # 有效 owner 但 token 不同（期间换了新主人）：不删对方锁，尽量恢复
        return restore()

    # 挪走后 owner 仍缺失/损坏：仅当 staleDir 自身 mtime 年龄 ≥ grace 才当陈旧空壳删
    try:
        stale_stat = os.stat(stale_dir)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return "skipped"
        return restore()
    if now_fn() - stale_stat.st_mtime * 1000.0 >= stale_grace_ms:
        shutil.rmtree(stale_dir, ignore_errors=True)
        return "cleared"
    return restore()


def acquire_registry_lock(
    *,
    lock_dir: str | None = None,
    owner: str | None = None,
    pid: int | None = None,
    ttl_ms: int | None = None,
    deadline_ms: float | None = None,
    retry_min_ms: float | None = None,
    retry_max_ms: float | None = None,
    stale_grace_ms: float | None = None,
    now_ms=None,
    sleep_fn=None,
    random_fn=None,
    token_fn=None,
    rename_fn=None,
) -> str:
    """获取注册表跨进程锁（协议 v1）；成功返回自己的 32 位 hex token。"""
    lock_dir = lock_dir or registry_lock_dir()
    owner_name = REGISTRY_LOCK_OWNER if owner is None else owner
    pid_value = os.getpid() if pid is None else int(pid)
    ttl = REGISTRY_LOCK_TTL_MS if ttl_ms is None else int(ttl_ms)
    deadline_ms_value = (
        float(REGISTRY_LOCK_DEADLINE_MS) if deadline_ms is None else float(deadline_ms)
    )
    retry_min = (
        float(REGISTRY_LOCK_RETRY_MIN_MS)
        if retry_min_ms is None
        else float(retry_min_ms)
    )
    retry_max = (
        float(REGISTRY_LOCK_RETRY_MAX_MS)
        if retry_max_ms is None
        else float(retry_max_ms)
    )
    stale_grace = (
        float(REGISTRY_LOCK_STALE_GRACE_MS)
        if stale_grace_ms is None
        else float(stale_grace_ms)
    )
    clock = now_ms or _now_ms
    wait = sleep_fn or time.sleep
    rnd = random_fn or random.random
    make_token = token_fn or (lambda: secrets.token_hex(16))
    rename = rename_fn or (lambda a, b: _rename_with_retry(a, b))

    token = make_token()
    deadline = float(clock()) + deadline_ms_value
    os.makedirs(os.path.dirname(lock_dir) or ".", exist_ok=True)

    while True:
        if float(clock()) >= deadline:
            raise RegistryBusy()

        # ① mkdir 原子成功 → 写 owner.json → 进入临界区
        created = False
        try:
            os.mkdir(lock_dir)
            created = True
        except FileExistsError:
            created = False
        except OSError as exc:
            if exc.errno == errno.EEXIST or os.path.exists(lock_dir):
                created = False
            else:
                raise
        if created:
            acquired_at = int(clock())
            owner_data = {
                "v": 1,
                "owner": owner_name,
                "pid": pid_value,
                "token": token,
                "acquiredAt": acquired_at,
                "expiresAt": acquired_at + ttl,
            }
            try:
                with open(
                    os.path.join(lock_dir, "owner.json"), "w", encoding="utf-8"
                ) as f:
                    json.dump(owner_data, f, ensure_ascii=False, indent=2)
            except BaseException:
                shutil.rmtree(lock_dir, ignore_errors=True)
                raise
            return token

        # ② 已存在：读 owner；有效未过期或 fresh 缺失（<grace）→ 退避重试
        try:
            dir_stat = os.stat(lock_dir)
        except FileNotFoundError:
            continue
        except OSError:
            raise
        observed = _read_lock_owner(lock_dir)
        now = float(clock())
        if observed is not None:
            live = now < float(observed["expiresAt"])
        elif not os.path.exists(lock_dir):
            continue
        else:
            live = now - dir_stat.st_mtime * 1000.0 < stale_grace

        if not live:
            # ③ 过期/陈旧：尝试接管；清掉后立刻回到 ①
            outcome = _takeover_stale_lock(
                lock_dir,
                token,
                observed,
                now_fn=clock,
                rename_fn=rename,
                stale_grace_ms=stale_grace,
            )
            if outcome == "cleared":
                continue

        # 退避 20–80ms（可注入缩短），不超过剩余 deadline
        remaining = deadline - float(clock())
        if remaining <= 0:
            raise RegistryBusy()
        span = max(0.0, retry_max - retry_min)
        jitter = retry_min + int(rnd() * (span + 1.0))
        wait(min(max(0.0, jitter), remaining) / 1000.0)


def release_registry_lock(
    token: str, *, lock_dir: str | None = None, rename_fn=None
) -> bool:
    """释放锁：先 rename 到 `.release.<token>` 再校验 owner token（防 TOCTOU）。"""
    lock_dir = lock_dir or registry_lock_dir()
    release_dir = f"{lock_dir}.release.{token}"
    rename = rename_fn or (lambda a, b: _rename_with_retry(a, b))
    try:
        rename(lock_dir, release_dir)
    except Exception:
        return False
    moved = _read_lock_owner(release_dir)
    if moved is not None and str(moved["token"]) == str(token or ""):
        shutil.rmtree(release_dir, ignore_errors=True)
        return True
    # token 不同或缺失：不删对方锁；原 lockDir 不存在时尽量 rename 回去，否则保留
    if not os.path.exists(lock_dir):
        try:
            rename(release_dir, lock_dir)
        except Exception:
            pass
    return False


@contextmanager
def registry_write_lock():
    """进程内 threading.Lock + 跨进程锁一起包裹写路径；获取成功必 try/finally 释放。"""
    with _REGISTRY_LOCK:
        token = acquire_registry_lock()
        try:
            yield token
        finally:
            release_registry_lock(token)


def _unique_tmp_path(target: str) -> str:
    return f"{target}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(6)}.tmp"


def _atomic_write_json(path: str, payload: dict) -> None:
    """唯一临时文件 + fsync + 带重试 replace；失败清理 tmp（原文件不被破坏）。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = _unique_tmp_path(path)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _write_registry_payload(entries: dict[str, dict]) -> None:
    payload = {"schemaVersion": REGISTRY_SCHEMA_VERSION, "images": entries}
    _atomic_write_json(REGISTRY_FILE, payload)


def load_registry() -> dict[str, dict]:
    """读取注册表（id -> entry）。

    v2 包装（{\"schemaVersion\", \"images\"}）与 v1 裸 dict（无版本字段的旧清单）均兼容；
    展示路径的宽容读：缺失 / 损坏 / 坏 entry 一律跳过返回 {}，不抛异常
    （变更路径必须用 load_registry_strict()，见下）。
    """
    try:
        data = json.loads(_read_text_with_retry(REGISTRY_FILE))
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict):

        def _usable(mapping: dict) -> dict[str, dict]:
            # 展示路径宽容：跳过非对象 / 连 relPath 都没有的坏 entry，避免列表/解析崩
            return {
                k: v
                for k, v in mapping.items()
                if isinstance(v, dict)
                and isinstance(v.get("relPath"), str)
                and v["relPath"]
            }

        inner = data.get("images")
        if isinstance(inner, dict):
            return _usable(inner)  # v2
        if "schemaVersion" not in data:
            return _usable(data)  # v1 裸 dict
    return {}


def _strict_entry_id(entry: object, where: str) -> str:
    if not isinstance(entry, dict):
        raise RegistryCorruptError(f"{where} 不是对象")
    raw_id = entry.get("id")
    entry_id = raw_id.strip() if isinstance(raw_id, str) else ""
    if not entry_id:
        raise RegistryCorruptError(f"{where} 缺少合法 id")
    return entry_id


def load_registry_strict() -> dict[str, dict]:
    """变更路径专用严格读（fail-closed）。

    文件不存在 → {}；JSON 损坏 / 顶层非对象 / v2 images 非对象 / 无法识别结构 /
    v2 images 或 v1 裸 dict 的 entry 非对象或缺合法 id → RegistryCorruptError；
    权限/IO 错误原样抛出（不写回、不覆盖原文件）。
    """
    try:
        raw = _read_text_with_retry(REGISTRY_FILE)
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError as exc:
        raise RegistryCorruptError(f"JSON 解析失败：{exc}") from exc
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise RegistryCorruptError(f"JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise RegistryCorruptError("顶层不是对象")
    if "images" in data:
        images = data["images"]
        if not isinstance(images, dict):
            raise RegistryCorruptError("images 不是对象")
        for key, entry in images.items():
            _strict_entry_id(entry, f"images[{key!r}]")
        return images
    if "schemaVersion" in data or "version" in data or "assets" in data:
        raise RegistryCorruptError("无法识别的注册表结构")
    for key, entry in data.items():
        _strict_entry_id(entry, f"registry[{key!r}]")
    return data


def save_registry(entries: dict[str, dict]) -> None:
    """显式整表覆盖（低层接口；进程内 + 跨进程锁、唯一 tmp + fsync + 重试 replace）。"""
    with registry_write_lock():
        _write_registry_payload(entries)


def _entry_from_src(
    img_id: str,
    src_abs: str,
    original_name: str,
    dest_name: str,
    kind: str = "canvas",
    source_key: str | None = None,
) -> dict:
    """由源文件构建注册表条目（id 为内容 sha1 前缀，relPath 相对 DEFAULT_OUTPUT_DIR 正斜杠）。

    v2 起附带可选宽高/格式（imageinfo 头部探测，失败时不带——旧字段宽兼容）；
    可选来源标签 kind（canvas/result/ref）与 sourceKey（产生它的提交 id）供追溯，
    缺省不影响旧读取器。
    """
    entry = {
        "id": img_id,
        "relPath": os.path.relpath(
            os.path.join(ASSET_DIR, dest_name), DEFAULT_OUTPUT_DIR
        ).replace("\\", "/"),
        "name": original_name or dest_name,
        "size": os.path.getsize(src_abs),
        "ext": Path(dest_name).suffix.lstrip("."),
        "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "kind": kind,
    }
    if source_key:
        entry["sourceKey"] = source_key
    dims = image_dimensions(src_abs)
    if dims:
        entry.update(
            {"width": dims["width"], "height": dims["height"], "format": dims["format"]}
        )
    return entry


def image_url(path: str) -> str:
    """构建图片可访问 URL（/api/image?path= 编码绝对路径）——全项目唯一入口

    server.py 的 /api/image 端点、画布节点 url 都走这里，改约定只改一处。
    """
    return f"/api/image?path={quote(path)}"


def register_asset(
    src_abs: str,
    original_name: str = "",
    kind: str = "canvas",
    source_key: str | None = None,
) -> dict | None:
    """复制图片进注册表并登记；同内容（同 sha1）返回已有 entry（去重：一个文件一个节点）。

    源文件不存在返回 None；目标文件名为 canv_<sha1[:12]>.<ext>。
    kind/source_key 为可选来源标签（canvas/result/ref + 提交 id），仅首次登记时写入；
    **已存在条目以首次来源为准，后续不同来源不覆盖**（内容去重语义优先）。
    返回条目附 absPath 与 url（registry 落盘不存两者，均由 relPath 可推导）。

    两阶段：锁外把源文件流式复制/哈希到唯一临时文件并算好元数据；锁内只做
    strict 读 → 去重合并 → 原子落盘，不在临界区做哈希/复制大文件。
    命中同内容已有条目时返回已有 entry 的真实 relPath/absPath 并清理本次临时文件。
    """
    if not os.path.isfile(src_abs):
        return None
    os.makedirs(ASSET_DIR, exist_ok=True)
    tmp_asset = _unique_tmp_path(os.path.join(ASSET_DIR, ".asset_tmp"))
    try:
        hasher = hashlib.sha1()
        with open(src_abs, "rb") as fin, open(tmp_asset, "wb") as fout:
            while True:
                chunk = fin.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                fout.write(chunk)
            fout.flush()
            os.fsync(fout.fileno())
        img_id = hasher.hexdigest()[:12]
        ext = Path(src_abs).suffix.lower().lstrip(".") or "png"
        dest_name = f"canv_{img_id}.{ext}"
        dest_abs = os.path.normpath(os.path.join(ASSET_DIR, dest_name))
        entry = _entry_from_src(
            img_id, src_abs, original_name, dest_name, kind, source_key
        )
        with registry_write_lock():
            entries = load_registry_strict()
            existing = entries.get(img_id)
            if existing is not None:
                rel = existing.get("relPath")
                existing_abs = (
                    os.path.normpath(os.path.join(DEFAULT_OUTPUT_DIR, rel))
                    if isinstance(rel, str) and rel
                    else ""
                )
                return {
                    **existing,
                    "absPath": existing_abs,
                    "url": image_url(existing_abs) if existing_abs else "",
                }
            os.makedirs(ASSET_DIR, exist_ok=True)
            _replace_with_retry(tmp_asset, dest_abs)
            tmp_asset = ""  # 已 rename 成资产文件，finally 不再删
            entries[img_id] = entry
            _write_registry_payload(entries)
            return {**entry, "absPath": dest_abs, "url": image_url(dest_abs)}
    finally:
        if tmp_asset:
            try:
                os.unlink(tmp_asset)
            except OSError:
                pass


def _collect_image_files(path: str) -> list[str]:
    """收集目录（递归）或单文件下的图片绝对路径；非图片返回空列表"""
    if os.path.isfile(path):
        return [path] if Path(path).suffix.lower() in IMAGE_EXTENSIONS else []
    if os.path.isdir(path):
        files = []
        for root, _dirs, names in os.walk(path):
            for name in names:
                p = os.path.join(root, name)
                if Path(p).suffix.lower() in IMAGE_EXTENSIONS:
                    files.append(p)
        return files
    return []


def import_assets(paths: list[str]) -> dict:
    """导入输出目录内的图片（目录递归 / 单文件）到画布注册表。

    每个路径必须真实存在且落在 output 根内（realpath 前缀校验防穿越）；
    校验失败的逐条记入 skipped 不抛异常。
    返回 {"imported": [entry], "skipped": [{"path", "reason"}]}
    """
    try:
        out_root = os.path.realpath(DEFAULT_OUTPUT_DIR)
    except ValueError:
        out_root = os.path.abspath(DEFAULT_OUTPUT_DIR)
    imported: list[dict] = []
    skipped: list[dict] = []
    for p in paths:
        abs_path = os.path.abspath(p)
        try:
            real = os.path.realpath(abs_path)
            inside = os.path.commonpath([real, out_root]) == out_root
        except ValueError:
            inside = False
        if not inside:
            skipped.append({"path": p, "reason": "路径不在输出目录内"})
            continue
        files = _collect_image_files(abs_path)
        if not files:
            skipped.append({"path": p, "reason": "不存在或没有图片文件"})
            continue
        for f in files:
            entry = register_asset(f, os.path.basename(f))
            if entry:
                imported.append(entry)
    return {"imported": imported, "skipped": skipped}


def _unlink_asset_for_entry(entry: object) -> None:
    """尽力删除 registry 条目指向的资产文件（调用方须已持 registry_write_lock）。"""
    try:
        rel = entry.get("relPath") if isinstance(entry, dict) else None
        if isinstance(rel, str) and rel:
            os.unlink(os.path.join(DEFAULT_OUTPUT_DIR, rel))
    except OSError:
        pass


def delete_asset(img_id: str) -> bool:
    """删除画布图片：注册表移除 + 尽力删文件（文件不存在容忍）。

    写 registry 与 best-effort unlink 在同一个 registry_write_lock 临界区内完成：
    防止「删完 registry 释放锁 → 并发重登记同内容同 id 写回文件 → 这里才 unlink」
    把新登记的文件删掉、留下 registry 指向缺失文件（与 desk removeAsset 对齐）。
    """
    with registry_write_lock():
        entries = load_registry_strict()
        entry = entries.pop(img_id, None)
        if entry is None:
            return False
        _write_registry_payload(entries)
        _unlink_asset_for_entry(entry)
    return True


def list_assets(kind: str | None = None) -> list[dict]:
    """资产全量列表，每条附 absPath 与 url（生成时 ref_paths 引用 / 显示）。

    kind 为可选来源过滤（canvas/result/ref），None 返回全部；缺 kind 的旧条目
    在精确过滤时被排除（不误判来源）。
    """
    with _REGISTRY_LOCK:
        entries = load_registry()
        images = []
        for entry in entries.values():
            if kind is not None and entry.get("kind") != kind:
                continue
            item = dict(entry)
            abs_path = os.path.normpath(
                os.path.join(DEFAULT_OUTPUT_DIR, entry["relPath"])
            )
            item["absPath"] = abs_path
            item["url"] = image_url(abs_path)
            images.append(item)
        return images


def resolve_asset(img_id: str, entries: dict | None = None) -> dict | None:
    """按 registryId 解析资产的绝对路径与 URL（单一事实来源）。

    注册表缺失或文件不存在返回 None（对应工作流加载的 missing 语义）；
    路径由 registry 相对路径实时推导，项目目录改名后仍有效。
    批量场景（如历史列表逐行解析）可传已预载的 entries（load_registry 一次），
    避免每条都读盘；不传则内部加载，行为不变（向后兼容）。
    """
    loaded = entries if entries is not None else load_registry()
    entry = loaded.get(str(img_id))
    if not entry:
        return None
    abs_path = os.path.normpath(os.path.join(DEFAULT_OUTPUT_DIR, entry["relPath"]))
    if not os.path.isfile(abs_path):
        return None
    return {"absPath": abs_path, "url": image_url(abs_path)}


def safe_ref_path_allowlist(path: str, roots: list[str]) -> str | None:
    """路径白名单校验（委托 core.pathtrust.match_roots 统一实现）"""
    from core.pathtrust import match_roots

    return match_roots(path, roots)


# ================= 注册表迁移（registry 自带，避免经由 shim 绕行） =================


def _mig_ts() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _backup_then_write(path: str, payload: dict) -> str | None:
    """备份旧文件并原子写入新 payload（调用方须已持 registry_write_lock）；
    返回备份路径（无旧文件返回 None）。失败抛 OSError。"""
    backup_path = None
    if os.path.isfile(path):
        backup_path = f"{path}.bak-{_mig_ts()}"
        shutil.copy2(path, backup_path)
    _atomic_write_json(path, payload)
    return backup_path


def detect_registry(path: str | None = None) -> dict:
    """检测注册表状态：{state: v2|v1|missing|corrupt, count, kind_missing}。

    path 默认取当前 REGISTRY_FILE；显式传任意文件路径用于迁移预检（dry-run
    时主路径 .assets/registry.json 不存在但旧目录 .canvas/registry.json
    里有 v1 清单时，调用方据此报告"待迁后升级"，避免误报 missing/noop）。
    """
    target = path or REGISTRY_FILE
    if not os.path.isfile(target):
        return {"state": "missing", "count": 0, "kind_missing": 0}
    try:
        data = json.loads(_read_text_with_retry(target))
    except (OSError, ValueError):
        return {"state": "corrupt", "count": 0, "kind_missing": 0}
    if not isinstance(data, dict):
        return {"state": "corrupt", "count": 0, "kind_missing": 0}
    if isinstance(data.get("images"), dict):
        return {
            "state": "v2",
            "count": len(data["images"]),
            "kind_missing": sum(
                1
                for e in data["images"].values()
                if not isinstance(e, dict) or "kind" not in e
            ),
        }
    if "schemaVersion" not in data:
        return {
            "state": "v1",
            "count": len(data),
            "kind_missing": sum(
                1 for e in data.values() if not isinstance(e, dict) or "kind" not in e
            ),
        }
    return {"state": "corrupt", "count": 0, "kind_missing": 0}


def _entry_with_dims(entry: dict, out_root: str) -> dict:
    """给 v1 条目补宽高/格式（文件存在且可解析时），保持其余字段原样"""
    dims = None
    rel = entry.get("relPath")
    if rel:
        abs_path = os.path.normpath(os.path.join(out_root, rel))
        if os.path.isfile(abs_path):
            dims = image_dimensions(abs_path)
    if not dims:
        return entry
    return {**entry, **dims}


def upgrade_registry(apply: bool) -> dict:
    """v1 裸清单 → v2 包装（逐条补宽高/格式）；已是 v2/缺失/损坏按状态原样报告。

    dry-run 时若主路径缺失但 LEGACY_ASSET_DIR 下有清单，返回 'pending-relocate'：
    语义是"v1/v2 待 relocate 完成后再升级/回填"——避免在 .canvas 还没搬到
    .assets 的情况下报 missing/noop 让用户误以为没东西要迁。
    """
    state = detect_registry()
    if state["state"] == "missing" and not apply:
        legacy_reg = os.path.join(LEGACY_ASSET_DIR, "registry.json")
        if os.path.isdir(LEGACY_ASSET_DIR) and os.path.isfile(legacy_reg):
            legacy_state = detect_registry(legacy_reg)
            if legacy_state["state"] in ("v1", "v2"):
                return {
                    "registry": legacy_state,
                    "action": "pending-relocate",
                    "backup": None,
                    "entries": legacy_state["count"],
                }
    if not apply:
        if state["state"] != "v1":
            return {"registry": state, "action": "none", "backup": None}
        with _REGISTRY_LOCK:
            entries = load_registry()
            upgraded = {
                i: _entry_with_dims(e, DEFAULT_OUTPUT_DIR) for i, e in entries.items()
            }
        return {
            "registry": state,
            "action": "upgrade-to-v2",
            "backup": None,
            "entries": len(upgraded),
        }
    with registry_write_lock():
        state = detect_registry()
        if state["state"] == "missing":
            return {"registry": state, "action": "none", "backup": None}
        entries = load_registry_strict()  # fail-closed：坏 JSON/坏 entry 直接抛，不覆盖
        if state["state"] != "v1":
            return {"registry": state, "action": "none", "backup": None}
        upgraded = {
            i: _entry_with_dims(e, DEFAULT_OUTPUT_DIR) for i, e in entries.items()
        }
        payload = {"schemaVersion": REGISTRY_SCHEMA_VERSION, "images": upgraded}
        backup = _backup_then_write(REGISTRY_FILE, payload)
    reloaded = load_registry()
    ok = len(reloaded) == len(upgraded)
    return {
        "registry": {"state": "v2", "count": len(reloaded)},
        "action": "upgraded-to-v2" if ok else "FAILED-VERIFY",
        "backup": backup,
        "entries": len(reloaded),
    }


def _scan_rebuild_candidates() -> list[dict]:
    """扫描 ASSET_DIR 下的 canv_* 文件生成重建候选（id/relPath/size/mtime）。"""
    candidates = []
    try:
        for name in sorted(os.listdir(ASSET_DIR)):
            if not name.startswith("canv_") or not name.endswith(
                tuple(IMAGE_EXTENSIONS)
            ):
                continue
            stem, ext = os.path.splitext(name)
            img_id = stem[len("canv_") :]
            abs_path = os.path.normpath(os.path.join(ASSET_DIR, name))
            candidates.append(
                {
                    "id": img_id,
                    "relPath": os.path.relpath(abs_path, DEFAULT_OUTPUT_DIR).replace(
                        "\\", "/"
                    ),
                    "name": name,
                    "size": os.path.getsize(abs_path),
                    "ext": ext.lstrip(".").lower(),
                    "createdAt": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(abs_path))
                    ),
                }
            )
    except OSError:
        return []
    return candidates


def rebuild_registry(apply: bool) -> dict:
    """清单缺失/损坏时按 ASSET_DIR 下的 canv_* 文件重建 v2 清单。

    这是显式的损坏恢复路径（不读旧清单、不 strict 拒绝）；apply 时把**扫描 +
    条目构造 + 备份 + 写盘整体放在 registry_write_lock 内**（罕见恢复操作，持锁
    可接受），避免扫描期间并发 register_asset 新增的条目被旧快照覆盖丢失。
    """
    if not apply:
        candidates = _scan_rebuild_candidates()
        if not candidates:
            return {"action": "nothing-to-rebuild", "restored": 0}
        return {"action": "rebuild-ready", "restored": len(candidates)}
    with registry_write_lock():
        candidates = _scan_rebuild_candidates()
        if not candidates:
            return {"action": "nothing-to-rebuild", "restored": 0}
        entries = {}
        for c in candidates:
            dims = image_dimensions(
                os.path.normpath(os.path.join(DEFAULT_OUTPUT_DIR, c["relPath"]))
            )
            entries[c["id"]] = {**c, **(dims or {})}
        if os.path.isfile(REGISTRY_FILE):
            shutil.copy2(REGISTRY_FILE, f"{REGISTRY_FILE}.bak-{_mig_ts()}")
        _write_registry_payload(entries)
    return {"action": "rebuilt", "restored": len(entries)}


def backfill_asset_meta(apply: bool) -> dict:
    """给缺可选来源标签（kind）的旧条目补 kind='canvas'（幂等、只加不改结构）。"""
    state = detect_registry()
    if not apply:
        if state.get("state") not in ("v1", "v2"):
            return {"asset_meta": state, "action": "none", "backup": None}
        missing = state.get("kind_missing", 0)
        if missing == 0:
            return {"asset_meta": state, "action": "noop", "backfilled": 0}
        return {"asset_meta": state, "action": "backfill-ready", "backfilled": missing}
    with registry_write_lock():
        state = detect_registry()
        if state.get("state") == "missing":
            return {"asset_meta": state, "action": "none", "backup": None}
        entries = load_registry_strict()  # fail-closed：坏 JSON/坏 entry 直接抛
        if state.get("state") not in ("v1", "v2"):
            return {"asset_meta": state, "action": "none", "backup": None}
        filled = 0
        for img_id, entry in entries.items():
            if isinstance(entry, dict) and "kind" not in entry:
                entries[img_id] = {**entry, "kind": "canvas"}
                filled += 1
        if filled == 0:
            return {"asset_meta": detect_registry(), "action": "noop", "backfilled": 0}
        payload = {"schemaVersion": REGISTRY_SCHEMA_VERSION, "images": entries}
        backup = _backup_then_write(REGISTRY_FILE, payload)
    reloaded = load_registry()
    ok = len(reloaded) == len(entries)
    return {
        "asset_meta": detect_registry(),
        "action": "backfilled" if ok else "FAILED-VERIFY",
        "backfilled": filled,
        "backup": backup,
    }


def relocate_asset_dir(apply: bool) -> dict:
    """存量资产目录 .canvas -> 规范名 .assets（搬文件 + 重写 registry relPath 前缀）。

    **仅限离线执行**（服务与插件停止时）：锁目录就在目标 assetsDir 内、目标此刻
    尚不存在，无法按协议先建锁；本函数只保证 registry 重写为原子写。
    """
    legacy = LEGACY_ASSET_DIR
    new = ASSET_DIR
    if os.path.isdir(new) and os.path.isfile(os.path.join(new, "registry.json")):
        return {"action": "noop", "reason": ".assets 已存在"}
    if not os.path.isdir(legacy):
        return {"action": "nothing", "reason": "旧目录 .canvas 不存在"}
    files = [n for n in sorted(os.listdir(legacy)) if n.startswith("canv_")]
    if not apply:
        return {"action": "ready", "files": len(files)}
    bak = legacy + f"-bak-{_mig_ts()}"
    if not os.path.isdir(bak):
        shutil.copytree(legacy, bak)
    reg = os.path.join(legacy, "registry.json")
    if os.path.isfile(reg):
        with open(reg, encoding="utf-8") as f:
            data = json.load(f)
        entries = (
            data.get("images")
            if isinstance(data, dict) and isinstance(data.get("images"), dict)
            else (data if isinstance(data, dict) else {})
        )
        for e in entries.values():
            if isinstance(e, dict) and isinstance(e.get("relPath"), str):
                e["relPath"] = e["relPath"].replace(".canvas/", ".assets/")
        payload = {"schemaVersion": REGISTRY_SCHEMA_VERSION, "images": entries}
        # 反例说明：relocate 搬的是整个资产目录（协议锁目录就在目标 assetsDir 内，
        # 目标此刻尚不存在），无法先按协议位置建锁；**仅限离线执行**（服务/插件已停），
        # 这里只保证 registry 重写走唯一 tmp + fsync + 重试 replace 的原子写。
        _atomic_write_json(reg, payload)
    os.replace(legacy, new)
    reloaded = load_registry()
    return {
        "action": "moved",
        "files": len(files),
        "backup": bak,
        "entries": len(reloaded),
    }


def migrate(apply: bool = False, rebuild: bool = False, backfill: bool = True) -> dict:
    """注册表一步到最新：先迁目录，再升级/重建，再回填 kind。

    顺序关键：先 relocate（.canvas->.assets 重写 relPath），旧目录不在 .assets 时升级会读到空。
    """
    report = {"relocate": relocate_asset_dir(apply)}
    if rebuild:
        report["registry"] = rebuild_registry(apply)
    else:
        report["registry"] = upgrade_registry(apply)
    report["asset_meta"] = (
        backfill_asset_meta(apply) if backfill else {"action": "skipped"}
    )
    return report
