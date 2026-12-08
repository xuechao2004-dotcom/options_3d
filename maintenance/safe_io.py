# -*- coding: utf-8 -*-
"""
工作台安全写入与每日归档工具
================================

提供两个稳定入口：

1. atomic_save_json(filepath, data, validator)
   - 先写同目录 .tmp 文件
   - 校验非空、无 NaN/Inf、关键字段存在
   - 校验通过后 os.replace 原子替换
   - 校验失败保留旧文件，并追加 logs/data_error.log

2. archive_daily_data(day=None, retain_days=90, archive_root=None)
   - 归档当日核心数据到 data/archive/YYYY-MM/YYYY-MM-DD/
   - 生成 manifest.json（文件清单、大小、SHA256）
   - 自动清理超过 retain_days 的旧归档

命令行：
    python maintenance/safe_io.py archive
    python maintenance/safe_io.py archive --date 2026-12-07 --retain-days 90
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta
from numbers import Real
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
SURFACE_DIR = BASE_DIR / "surface_snapshots"
LOG_DIR = BASE_DIR / "logs"
ERROR_LOG = LOG_DIR / "data_error.log"
DEFAULT_ARCHIVE_ROOT = BASE_DIR / "data" / "archive"

_PATH_LOCKS: Dict[str, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _path_lock(filepath: Path) -> threading.Lock:
    key = str(filepath.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _log_error(filepath: Path, reason: str, data: Any = None) -> None:
    """记录数据校验/写入失败，日志写入失败不得影响主流程。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        preview = ""
        if data is not None:
            try:
                preview = json.dumps(data, ensure_ascii=False, default=str)[:600]
            except Exception:
                preview = repr(data)[:600]
        line = (
            f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
            f"file={filepath} reason={reason}"
            + (f" preview={preview}" if preview else "")
            + "\n"
        )
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def log_data_error(filepath: Any, reason: str, data: Any = None) -> None:
    """公开入口：记录数据写入/校验失败到 logs/data_error.log。

    写日志本身失败不得影响主流程（落盘失败已通过返回值暴露给调用方）。
    供 flow_bridge / commodity_vix 等热路径在非原子追加写失败时复用同一日志口径。
    """
    _log_error(Path(filepath), reason, data)


def _is_empty(data: Any) -> bool:
    if data is None:
        return True
    if isinstance(data, (str, bytes, bytearray, list, tuple, dict, set)):
        return len(data) == 0
    return False


def _find_non_finite(obj: Any, path: str = "$") -> Optional[str]:
    """递归查找 NaN / +Inf / -Inf，返回首个路径。"""
    if isinstance(obj, bool) or obj is None or isinstance(obj, (str, bytes)):
        return None
    if isinstance(obj, Real):
        try:
            if not math.isfinite(float(obj)):
                return path
        except (TypeError, ValueError, OverflowError):
            return path
        return None
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            found = _find_non_finite(v, f"{path}.{k}")
            if found:
                return found
        return None
    if isinstance(obj, (list, tuple, set)):
        for i, v in enumerate(obj):
            found = _find_non_finite(v, f"{path}[{i}]")
            if found:
                return found
        return None
    return None


def _run_validator(validator: Optional[Callable[[Any], Any]], data: Any) -> Tuple[bool, str]:
    if validator is None:
        return True, ""
    try:
        result = validator(data)
    except Exception as exc:
        return False, f"validator raised: {exc}"
    if isinstance(result, tuple):
        ok = bool(result[0]) if result else False
        reason = str(result[1]) if len(result) > 1 and result[1] else ""
        return ok, reason or ("" if ok else "validator returned False")
    ok = bool(result)
    return ok, "" if ok else "validator returned False"


def make_validator(
    required_keys: Sequence[str] = (),
    min_count: Optional[int] = None,
) -> Callable[[Any], Tuple[bool, str]]:
    """构造常用校验器：关键字段存在 + 最小条目数。"""

    def _validator(data: Any) -> Tuple[bool, str]:
        if required_keys:
            if not isinstance(data, Mapping):
                return False, "top-level is not an object"
            missing = [str(k) for k in required_keys if k not in data]
            if missing:
                return False, f"missing required keys: {missing}"
        if min_count is not None:
            try:
                count = len(data)  # type: ignore[arg-type]
            except Exception:
                count = None
            if count is None or count < min_count:
                return False, f"item count {count} < min_count {min_count}"
        return True, ""

    return _validator


# ---------------------------------------------------------------------------
# 原子写入
# ---------------------------------------------------------------------------

def atomic_save_json(
    filepath: Any,
    data: Any,
    validator: Optional[Callable[[Any], Any]] = None,
    *,
    indent: Optional[int] = 2,
    ensure_ascii: bool = False,
) -> bool:
    """
    安全写入 JSON 文件。

    参数：
        filepath: 目标文件路径（str / Path）
        data: 待写入的 Python 对象
        validator: 可选校验器，返回 bool 或 (bool, reason)，也可抛异常
        indent: JSON 缩进，None 表示紧凑输出
        ensure_ascii: 是否转义非 ASCII 字符

    返回：
        True 表示已成功原子替换；False 表示校验/写入失败，旧文件保持不变。
    """
    path = Path(filepath)
    parent = path.parent
    tmp_path: Optional[Path] = None

    def _fail(reason: str) -> bool:
        _log_error(path, reason, data)
        if tmp_path is not None:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass
        return False

    try:
        parent.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return _fail(f"cannot create parent directory: {exc}")

    with _path_lock(path):
        # 1. 非空校验
        if _is_empty(data):
            return _fail("data is empty (None / empty string / empty collection)")

        # 2. NaN / Inf 校验
        bad_path = _find_non_finite(data)
        if bad_path:
            return _fail(f"non-finite number at {bad_path}")

        # 3. 序列化（allow_nan=False 作为第二道防线）
        try:
            text = json.dumps(data, ensure_ascii=ensure_ascii, indent=indent, allow_nan=False)
        except (TypeError, ValueError, OverflowError) as exc:
            return _fail(f"json serialization failed: {exc}")

        # 4. 业务校验器（关键字段等）
        ok, reason = _run_validator(validator, data)
        if not ok:
            return _fail(f"validator rejected data: {reason or 'unknown reason'}")

        # 5. 写临时文件并落盘
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
        except Exception as exc:
            return _fail(f"write tmp file failed: {exc}")

        # 6. 回读校验，确保临时文件可被完整解析
        try:
            with open(tmp_path, "r", encoding="utf-8") as f:
                json.load(f)
        except Exception as exc:
            return _fail(f"tmp file round-trip parse failed: {exc}")

        # 7. 原子替换
        try:
            os.replace(str(tmp_path), str(path))
        except Exception as exc:
            return _fail(f"atomic replace failed: {exc}")

        tmp_path = None
        return True


def atomic_save_bytes(filepath: Any, payload: bytes) -> bool:
    """安全写入二进制文件（如 .json.gz 历史期权归档）。

    与 atomic_save_json 相同的原子替换语义；字节为空或写入失败时保留旧文件。
    """
    path = Path(filepath)
    parent = path.parent
    tmp_path: Optional[Path] = None
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        _log_error(path, f"cannot create parent directory: {exc}")
        return False

    if not isinstance(payload, (bytes, bytearray)) or not payload:
        _log_error(path, "bytes payload is empty")
        return False

    with _path_lock(path):
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(str(tmp_path), str(path))
            tmp_path = None
            return True
        except Exception as exc:
            _log_error(path, f"atomic write bytes failed: {exc}")
            if tmp_path is not None:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except Exception:
                    pass
            return False


def atomic_save_text(filepath: Any, text: str, *, encoding: str = "utf-8") -> bool:
    """安全写入纯文本文件（如 .js / .jsonl / 日志）。

    与 atomic_save_json 相同的原子替换语义：写同目录临时文件 -> fsync ->
    os.replace；失败时保留旧文件并写 logs/data_error.log。
    """
    path = Path(filepath)
    parent = path.parent
    tmp_path: Optional[Path] = None
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        _log_error(path, f"cannot create parent directory: {exc}")
        return False

    with _path_lock(path):
        if not isinstance(text, str) or not text:
            _log_error(path, "text is empty")
            return False
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding=encoding, newline="\n") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(str(tmp_path), str(path))
            tmp_path = None
            return True
        except Exception as exc:
            _log_error(path, f"atomic write text failed: {exc}")
            if tmp_path is not None:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except Exception:
                    pass
            return False


# ---------------------------------------------------------------------------
# 每日归档
# ---------------------------------------------------------------------------

def _default_archive_day() -> date:
    """默认归档“最近已完成收盘归档”的交易日，避免凌晨把未完成的夜盘数据归档。"""
    today = date.today()
    if (SURFACE_DIR / f".eod_{today.strftime('%Y%m%d')}.done").exists():
        return today
    candidates: List[date] = []
    if SURFACE_DIR.is_dir():
        for marker in SURFACE_DIR.glob(".eod_*.done"):
            text = marker.name.replace(".eod_", "").replace(".done", "")
            try:
                d = datetime.strptime(text, "%Y%m%d").date()
            except ValueError:
                continue
            if d <= today:
                candidates.append(d)
    return max(candidates) if candidates else today


def _coerce_day(day: Any) -> date:
    if day is None:
        return _default_archive_day()
    if isinstance(day, datetime):
        return day.date()
    if isinstance(day, date):
        return day
    text = str(day).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"invalid day: {day!r} (expected YYYY-MM-DD or YYYYMMDD)")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _archive_targets(day: date) -> List[Tuple[Path, str]]:
    """返回 (源文件, 归档内相对路径) 列表；仅包含当天可用的核心数据。"""
    compact = day.strftime("%Y%m%d")
    iso = day.isoformat()

    targets: List[Tuple[Path, str]] = []

    # 1. 当日全品种曲面快照
    snap_dir = BASE_DIR / "surface_snapshots"
    if snap_dir.is_dir():
        for src in sorted(snap_dir.glob(f"*_{compact}.json")):
            targets.append((src, f"surface_snapshots/{src.name}"))
        marker = snap_dir / f".eod_{compact}.done"
        if marker.is_file():
            targets.append((marker, f"surface_snapshots/{marker.name}"))

    # 2. 资金流：当日分时缓存 + 日度汇总
    for name in (f"flow_cache_{compact}.json", f"flow_daily_{compact}.json"):
        src = BASE_DIR / name
        if src.is_file():
            targets.append((src, f"flow/{name}"))

    # 3. VIX：当日逐笔快照 + 最新载荷
    vix_dir = BASE_DIR / "vix_snapshots"
    for src in (vix_dir / f"{iso}.jsonl", vix_dir / "latest_payload.json"):
        if src.is_file():
            targets.append((src, f"vix/{src.name}"))

    # 4. 情绪快照
    senti_dir = BASE_DIR / "sentiment_snapshots"
    for src in (senti_dir / f"sentiment_{compact}.jsonl", senti_dir / f"{iso}.jsonl"):
        if src.is_file():
            targets.append((src, f"sentiment/{src.name}"))

    # 5. 期限结构 / 仓单前端数据资产
    ts_dir = BASE_DIR / "data" / "ts"
    for name in (
        "snapshots.js",
        "wr.js",
        "basis.js",
        "analysis.js",
        "delivery_match.js",
        "meta.json",
        "health.json",
        "overrides.json",
    ):
        src = ts_dir / name
        if src.is_file():
            targets.append((src, f"ts/{name}"))

    # 6. 仓单原始逐行缓存（用于重建 wr.js）
    wr_dir = ts_dir / "wr"
    for name in ("receipt.jsonl", "delivery.jsonl", "efp.jsonl", "manifest.json"):
        src = wr_dir / name
        if src.is_file():
            targets.append((src, f"ts/wr/{name}"))

    return targets


def _prune_archives(archive_root: Path, retain_days: int, today: date) -> List[str]:
    """删除超过保留期的归档目录，返回已删除目录列表。"""
    pruned: List[str] = []
    if retain_days < 0 or not archive_root.is_dir():
        return pruned

    cutoff = today - timedelta(days=retain_days)
    for month_dir in sorted(archive_root.iterdir()):
        if not month_dir.is_dir():
            continue
        for day_dir in sorted(month_dir.iterdir()):
            if not day_dir.is_dir():
                continue
            try:
                folder_day = datetime.strptime(day_dir.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if folder_day < cutoff:
                try:
                    shutil.rmtree(day_dir)
                    pruned.append(str(day_dir))
                except Exception as exc:
                    _log_error(day_dir, f"prune archive failed: {exc}")
        # 清理空月份目录
        try:
            if month_dir.is_dir() and not any(month_dir.iterdir()):
                month_dir.rmdir()
        except Exception:
            pass
    return pruned


def archive_daily_data(
    day: Any = None,
    retain_days: int = 90,
    archive_root: Any = None,
) -> Dict[str, Any]:
    """
    归档每日核心数据到 data/archive/YYYY-MM/YYYY-MM-DD/。

    参数：
        day: date / datetime / "YYYY-MM-DD" / "YYYYMMDD"，默认最近已完成收盘归档日
        retain_days: 保留天数，默认 90
        archive_root: 自定义归档根目录，默认 data/archive

    返回：
        {
          "ok": bool,
          "day": "YYYY-MM-DD",
          "archiveDir": "...",
          "fileCount": int,
          "totalBytes": int,
          "files": [...],
          "missing": [...],
          "errors": [...],
          "pruned": [...],
          "retainDays": int,
        }
    """
    target_day = _coerce_day(day)
    root = Path(archive_root) if archive_root else DEFAULT_ARCHIVE_ROOT
    dest_dir = root / target_day.strftime("%Y-%m") / target_day.isoformat()
    dest_dir.mkdir(parents=True, exist_ok=True)

    targets = _archive_targets(target_day)
    files: List[Dict[str, Any]] = []
    missing: List[str] = []
    errors: List[str] = []

    if not targets:
        missing.append(
            f"no archive source found for {target_day.isoformat()} "
            f"(surface_snapshots/flow_daily/vix/sentiment/ts)"
        )

    for src, rel in targets:
        dst = dest_dir / rel
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            size = dst.stat().st_size
            files.append(
                {
                    "path": rel,
                    "source": str(src),
                    "bytes": size,
                    "sha256": _sha256(dst),
                }
            )
        except Exception as exc:
            errors.append(f"{rel}: {exc}")
            _log_error(dst, f"archive copy failed: {exc}")

    total_bytes = sum(item["bytes"] for item in files)
    archive_ok = bool(files) and not errors
    manifest = {
        "ok": archive_ok,
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "day": target_day.isoformat(),
        "archiveDir": str(dest_dir),
        "fileCount": len(files),
        "totalBytes": total_bytes,
        "retainDays": int(retain_days),
        "files": files,
        "missing": missing,
        "errors": errors,
    }
    manifest_path = dest_dir / "manifest.json"
    manifest_ok = atomic_save_json(
        manifest_path,
        manifest,
        validator=make_validator(required_keys=("generatedAt", "day", "files")),
    )
    if not manifest_ok:
        errors.append("manifest.json write failed")

    pruned = _prune_archives(root, int(retain_days), target_day)

    return {
        "ok": bool(files) and not errors and manifest_ok,
        "day": target_day.isoformat(),        "archiveDir": str(dest_dir),
        "fileCount": len(files),
        "totalBytes": total_bytes,
        "files": files,
        "missing": missing,
        "errors": errors,
        "pruned": pruned,
        "retainDays": int(retain_days),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _configure_stdout() -> None:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdout()
    parser = argparse.ArgumentParser(description="工作台安全写入与每日归档工具")
    sub = parser.add_subparsers(dest="command")

    archive_parser = sub.add_parser("archive", help="归档指定交易日（默认今天）的核心数据")
    archive_parser.add_argument("--date", default="", help="YYYY-MM-DD 或 YYYYMMDD，默认最近已完成收盘归档日")
    archive_parser.add_argument("--retain-days", type=int, default=90, help="归档保留天数，默认 90")
    archive_parser.add_argument("--archive-root", default="", help="自定义归档根目录")

    args = parser.parse_args(argv)
    if args.command != "archive":
        parser.print_help()
        return 2

    result = archive_daily_data(
        day=args.date or None,
        retain_days=args.retain_days,
        archive_root=args.archive_root or None,
    )
    summary = {
        "ok": result.get("ok"),
        "day": result.get("day"),
        "archiveDir": result.get("archiveDir"),
        "fileCount": result.get("fileCount"),
        "totalMB": round((result.get("totalBytes") or 0) / 1024 / 1024, 2),
        "missing": result.get("missing") or [],
        "errors": result.get("errors") or [],
        "pruned": result.get("pruned") or [],
        "retainDays": result.get("retainDays"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
