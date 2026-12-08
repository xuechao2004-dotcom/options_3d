# -*- coding: utf-8 -*-
"""盘后冷备份：SQLite 真相源 + 投顾留档 + 当日核心快照。

用法：
    python maintenance/backup_assets.py
    python maintenance/backup_assets.py --date 2026-12-07
    python maintenance/backup_assets.py --retain-days 14 --json-out logs/backup_20261207.json

产物：
    backups/YYYYMMDD/ts_snapshots_YYYYMMDD.zip
    backups/YYYYMMDD/advisor_archive_YYYYMMDD.zip
    backups/YYYYMMDD/option_hist_YYYYMMDD.zip
    backups/YYYYMMDD/surface_hist_YYYYMMDD.zip
    backups/YYYYMMDD/core_snapshots_YYYYMMDD.zip
    backups/YYYYMMDD/manifest.json

说明：
- SQLite 使用官方 backup API 生成一致性副本，避免直接复制 WAL 造成半事务；
- 超过 retain-days 的 YYYYMMDD 目录自动清理；
- 不备份 feishu_config.json 等密钥文件。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
MAINT_DIR = BASE_DIR / "maintenance"
if str(MAINT_DIR) not in sys.path:
    sys.path.insert(0, str(MAINT_DIR))

from safe_io import atomic_save_json  # noqa: E402

BACKUP_ROOT = BASE_DIR / "backups"
TS_DB = BASE_DIR / "data" / "ts" / "ts_snapshots.sqlite3"
ADVISOR_DB = BASE_DIR / "data" / "advisor_archive.db"
OPT_DB = BASE_DIR / "data" / "ts" / "option_hist.sqlite3"
SURFACE_DIR = BASE_DIR / "surface_snapshots"
SURFACE_HIST_DIR = BASE_DIR / "surface_hist"
TS_DIR = BASE_DIR / "data" / "ts"
VIX_DIR = BASE_DIR / "vix_snapshots"
SENTI_DIR = BASE_DIR / "sentiment_snapshots"


def _parse_day(value: Optional[str]) -> date:
    if not value:
        return date.today()
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"非法日期: {value!r}")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sqlite_backup(src: Path, dst: Path) -> None:
    """使用 sqlite3 backup API 生成一致性副本。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=30)
    target = sqlite3.connect(str(dst))
    try:
        source.backup(target)
        target.commit()
    finally:
        target.close()
        source.close()


def _zip_files(zip_path: Path, files: Sequence[Tuple[Path, str]]) -> Dict[str, object]:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    added: List[dict] = []
    tmp = zip_path.with_name(f".{zip_path.name}.{os.getpid()}.tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for src, arcname in files:
            if not src.is_file():
                continue
            zf.write(src, arcname)
            added.append({
                "arcname": arcname,
                "source": str(src),
                "bytes": src.stat().st_size,
                "sha256": _sha256(src),
            })
    os.replace(tmp, zip_path)
    return {
        "zip": str(zip_path),
        "zipBytes": zip_path.stat().st_size,
        "files": added,
    }


def _core_snapshot_files(day: date) -> List[Tuple[Path, str]]:
    compact = day.strftime("%Y%m%d")
    iso = day.isoformat()
    files: List[Tuple[Path, str]] = []
    if SURFACE_DIR.is_dir():
        for p in sorted(SURFACE_DIR.glob(f"*_{compact}.json")):
            files.append((p, f"surface_snapshots/{p.name}"))
    for name in ("snapshots.js", "analysis.js", "wr.js", "meta.json", "health.json"):
        p = TS_DIR / name
        if p.is_file():
            files.append((p, f"ts/{name}"))
    for name in (f"flow_daily_{compact}.json",):
        p = BASE_DIR / name
        if p.is_file():
            files.append((p, f"flow/{name}"))
    for p in (VIX_DIR / f"{iso}.jsonl", VIX_DIR / "latest_payload.json"):
        if p.is_file():
            files.append((p, f"vix/{p.name}"))
    for p in (SENTI_DIR / f"sentiment_{compact}.jsonl", SENTI_DIR / f"{iso}.jsonl"):
        if p.is_file():
            files.append((p, f"sentiment/{p.name}"))
    return files


def _prune_backups(root: Path, retain_days: int, today: date) -> List[str]:
    pruned: List[str] = []
    if retain_days < 0 or not root.is_dir():
        return pruned
    cutoff = today - timedelta(days=retain_days)
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        try:
            folder_day = datetime.strptime(d.name, "%Y%m%d").date()
        except ValueError:
            continue
        if folder_day < cutoff:
            try:
                shutil.rmtree(d)
                pruned.append(str(d))
            except Exception:
                pass
    return pruned


def backup(day: date, retain_days: int = 14) -> dict:
    dest = BACKUP_ROOT / day.strftime("%Y%m%d")
    dest.mkdir(parents=True, exist_ok=True)
    tmp_dir = dest / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    manifest: Dict[str, object] = {
        "ok": True,
        "date": day.isoformat(),
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "retainDays": retain_days,
        "archives": [],
        "missing": [],
    }
    errors: List[str] = []

    # 1) ts_snapshots.sqlite3
    if TS_DB.is_file():
        tmp_db = tmp_dir / "ts_snapshots.sqlite3"
        try:
            _sqlite_backup(TS_DB, tmp_db)
            info = _zip_files(dest / f"ts_snapshots_{day.strftime('%Y%m%d')}.zip",
                              [(tmp_db, "ts_snapshots.sqlite3")])
            info["name"] = "ts_snapshots"
            manifest["archives"].append(info)
        except Exception as exc:
            errors.append(f"ts_snapshots: {type(exc).__name__}: {exc}")
        finally:
            try:
                tmp_db.unlink(missing_ok=True)
            except Exception:
                pass
    else:
        manifest["missing"].append(str(TS_DB))

    # 2) advisor_archive.db
    if ADVISOR_DB.is_file():
        tmp_db = tmp_dir / "advisor_archive.db"
        try:
            _sqlite_backup(ADVISOR_DB, tmp_db)
            info = _zip_files(dest / f"advisor_archive_{day.strftime('%Y%m%d')}.zip",
                              [(tmp_db, "advisor_archive.db")])
            info["name"] = "advisor_archive"
            manifest["archives"].append(info)
        except Exception as exc:
            errors.append(f"advisor_archive: {type(exc).__name__}: {exc}")
        finally:
            try:
                tmp_db.unlink(missing_ok=True)
            except Exception:
                pass
    else:
        manifest["missing"].append(str(ADVISOR_DB))

    # 3) option_hist.sqlite3（历史期权 SSOT：contract_meta / iv_daily / build_status）
    if OPT_DB.is_file():
        tmp_db = tmp_dir / "option_hist.sqlite3"
        try:
            _sqlite_backup(OPT_DB, tmp_db)
            info = _zip_files(dest / f"option_hist_{day.strftime('%Y%m%d')}.zip",
                              [(tmp_db, "option_hist.sqlite3")])
            info["name"] = "option_hist"
            manifest["archives"].append(info)
        except Exception as exc:
            errors.append(f"option_hist: {type(exc).__name__}: {exc}")
        finally:
            try:
                tmp_db.unlink(missing_ok=True)
            except Exception:
                pass
    else:
        manifest["missing"].append(str(OPT_DB))

    # 4) 当日历史期权曲面（surface_hist/YYYYMMDD，通常 ~2MB）
    hist_day_dir = SURFACE_HIST_DIR / day.strftime("%Y%m%d")
    hist_files = sorted(hist_day_dir.glob("*.json")) if hist_day_dir.is_dir() else []
    if hist_files:
        try:
            info = _zip_files(
                dest / f"surface_hist_{day.strftime('%Y%m%d')}.zip",
                [(p, f"surface_hist/{day.strftime('%Y%m%d')}/{p.name}") for p in hist_files],
            )
            info["name"] = "surface_hist"
            manifest["archives"].append(info)
        except Exception as exc:
            errors.append(f"surface_hist: {type(exc).__name__}: {exc}")
    else:
        manifest["missing"].append(f"surface_hist:{day.isoformat()}")

    # 5) 当日核心快照
    core_files = _core_snapshot_files(day)
    if core_files:
        try:
            info = _zip_files(dest / f"core_snapshots_{day.strftime('%Y%m%d')}.zip", core_files)
            info["name"] = "core_snapshots"
            manifest["archives"].append(info)
        except Exception as exc:
            errors.append(f"core_snapshots: {type(exc).__name__}: {exc}")
    else:
        manifest["missing"].append(f"core_snapshots:{day.isoformat()}")

    try:
        tmp_dir.rmdir()
    except OSError:
        pass

    pruned = _prune_backups(BACKUP_ROOT, retain_days, day)
    manifest["pruned"] = pruned
    manifest["errors"] = errors
    manifest["ok"] = bool(manifest["archives"]) and not errors
    atomic_save_json(dest / "manifest.json", manifest)
    return manifest


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="盘后冷备份")
    parser.add_argument("--date", default="", help="YYYY-MM-DD / YYYYMMDD，默认今天")
    parser.add_argument("--retain-days", type=int, default=14)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    day = _parse_day(args.date or None)
    print("=" * 78)
    print("  盘后冷备份")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} · {day.isoformat()} → {BACKUP_ROOT}")
    print("=" * 78)
    manifest = backup(day, max(0, int(args.retain_days)))
    print(json.dumps({
        "ok": manifest.get("ok"),
        "date": manifest.get("date"),
        "archives": [
            {"name": a.get("name"), "zipMB": round((a.get("zipBytes") or 0) / 1024 / 1024, 2),
             "files": len(a.get("files") or [])}
            for a in (manifest.get("archives") or [])
        ],
        "missing": manifest.get("missing"),
        "pruned": manifest.get("pruned"),
        "errors": manifest.get("errors"),
    }, ensure_ascii=False, indent=2))
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if manifest.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
