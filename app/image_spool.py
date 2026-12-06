"""Durable local image spool with atomic NAS synchronization."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from settings import (
    configured_timezone,
    image_spool_limits,
    image_storage_status,
    resolve_image_spool_dir,
)
from store import ImageMetadataStore, LockedJsonDictStore, ScheduleStore

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
SYNC_CLAIM_STALE_SECONDS = 5 * 60


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_bytes(directory: str, filename: str, payload: bytes) -> str:
    """Write bytes in the destination directory and expose them with one rename."""
    os.makedirs(directory, exist_ok=True)
    final_path = os.path.join(directory, os.path.basename(filename))
    fd, temp_path = tempfile.mkstemp(
        dir=directory,
        prefix=f".{os.path.basename(filename)}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(payload)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temp_path, final_path)
        return final_path
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


class ImageSpool:
    """Persist generated originals locally until NAS copy and registration finish."""

    def __init__(self, data_dir: str, gallery_dir: str, config: Optional[dict] = None):
        self.data_dir = os.path.abspath(os.path.expanduser(data_dir))
        self.gallery_dir = os.path.abspath(os.path.expanduser(gallery_dir))
        self.config = config or {}
        self.spool_dir = resolve_image_spool_dir(self.config, self.data_dir)
        self.queue_store = LockedJsonDictStore(
            os.path.join(self.data_dir, "image_spool_pending.json"),
            os.path.join(self.data_dir, ".image_spool_pending.lock"),
        )
        self._last_nas_warn_at: float = 0.0
        self._last_nas_warn_error: str = ""

    def storage_status(self, incoming_bytes: int = 0) -> tuple[bool, str]:
        try:
            os.makedirs(self.spool_dir, exist_ok=True)
        except OSError as exc:
            return False, f"cannot prepare local image spool: {exc}"
        if not os.path.isdir(self.spool_dir) or not os.access(self.spool_dir, os.R_OK | os.W_OK):
            return False, f"local image spool is not readable and writable: {self.spool_dir}"
        max_bytes, min_free_bytes = image_spool_limits(self.config)
        pending_bytes = self.pending_bytes()
        if pending_bytes + max(0, int(incoming_bytes or 0)) > max_bytes:
            return False, f"local image spool capacity exceeded: {pending_bytes}/{max_bytes} bytes"
        try:
            free_bytes = shutil.disk_usage(self.spool_dir).free
        except OSError as exc:
            return False, f"cannot inspect local image spool disk space: {exc}"
        if free_bytes - max(0, int(incoming_bytes or 0)) < min_free_bytes:
            return False, f"local image spool disk space is low: {free_bytes} bytes free"
        return True, ""

    def pending(self) -> dict:
        return self.queue_store.load()

    def pending_bytes(self) -> int:
        return sum(
            max(0, int(record.get("size_bytes") or 0))
            for record in self.queue_store.load().values()
            if isinstance(record, dict)
        )

    def summary(self) -> dict:
        pending = self.queue_store.load()
        ready, error = self.storage_status()
        return {
            "status": "ok" if ready else "unavailable",
            "path": self.spool_dir,
            "pending_count": len(pending),
            "pending_bytes": sum(
                max(0, int(record.get("size_bytes") or 0))
                for record in pending.values()
                if isinstance(record, dict)
            ),
            "message": error,
        }

    def has_pending(self, filename: str) -> bool:
        return os.path.basename(str(filename or "")) in self.queue_store.load()

    def pending_record(self, filename: str) -> dict:
        record = self.queue_store.load().get(os.path.basename(str(filename or "")))
        return dict(record) if isinstance(record, dict) else {}

    def enqueue(self, local_path: str, filename: str, entry: dict) -> dict:
        filename = os.path.basename(str(filename or ""))
        local_path = os.path.abspath(os.path.expanduser(local_path))
        if not filename or not os.path.isfile(local_path):
            raise FileNotFoundError(local_path or filename)
        size_bytes = os.path.getsize(local_path)
        os.makedirs(self.spool_dir, exist_ok=True)
        checksum = _sha256(local_path)
        now_text = datetime.now(configured_timezone(self.config)).isoformat()
        record = {
            "filename": filename,
            "local_path": local_path,
            "gallery_dir": self.gallery_dir,
            "size_bytes": size_bytes,
            "sha256": checksum,
            "created_at": now_text,
            "updated_at": now_text,
            "status": "pending",
            "attempts": 0,
            "last_error": "",
            "entry": dict(entry or {}),
        }

        def _merge(queue):
            existing = queue.get(filename)
            if isinstance(existing, dict):
                record["created_at"] = existing.get("created_at") or record["created_at"]
                record["attempts"] = int(existing.get("attempts") or 0)
            queue[filename] = record
            return queue

        self.queue_store.update(_merge)
        pending_entry = dict(record["entry"])
        pending_entry.update({
            "image_filename": filename,
            "image_path": f"/images/{filename}",
            "status": pending_entry.get("status") or "ok",
            "storage_status": "pending_local_sync",
            "storage_updated_at": now_text,
        })

        def _register_pending(data):
            current = data.get(filename)
            if isinstance(current, dict):
                pending_entry.update(current)
                pending_entry["storage_status"] = "pending_local_sync"
                pending_entry["storage_updated_at"] = now_text
            data[filename] = pending_entry
            return data

        ScheduleStore(self.data_dir).update(_register_pending)
        return record

    def update_entry(self, filename: str, patch: dict) -> None:
        filename = os.path.basename(str(filename or ""))
        if not filename or not isinstance(patch, dict):
            return

        def _update(queue):
            record = queue.get(filename)
            if isinstance(record, dict):
                entry = record.get("entry")
                entry = dict(entry) if isinstance(entry, dict) else {}
                entry.update(patch)
                record["entry"] = entry
                record["updated_at"] = datetime.now(configured_timezone(self.config)).isoformat()
            return queue

        self.queue_store.update(_update)

    def discard(self, filename: str, *, remove_local: bool = False) -> bool:
        """Remove a queued item when its gallery artifact is deleted or replaced."""
        filename = os.path.basename(str(filename or ""))
        removed = {}

        def _remove(queue):
            nonlocal removed
            record = queue.pop(filename, None)
            if isinstance(record, dict):
                removed = dict(record)
            return queue

        self.queue_store.update(_remove)
        if remove_local and removed:
            local_path = os.path.abspath(str(removed.get("local_path") or ""))
            try:
                if local_path and os.path.commonpath([self.spool_dir, local_path]) == self.spool_dir:
                    os.unlink(local_path)
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                logger.warning("Cannot remove discarded spool image %s: %s", local_path, exc)
        return bool(removed)

    def _claim(self, filename: str) -> dict:
        claimed = {}
        now = time.time()

        def _claim_record(queue):
            nonlocal claimed
            record = queue.get(filename)
            if not isinstance(record, dict):
                return queue
            if record.get("status") == "syncing":
                claimed_at = float(record.get("claimed_at") or 0)
                if claimed_at and now - claimed_at < SYNC_CLAIM_STALE_SECONDS:
                    return queue
            record["status"] = "syncing"
            record["claimed_at"] = now
            record["attempts"] = int(record.get("attempts") or 0) + 1
            record["updated_at"] = datetime.now(configured_timezone(self.config)).isoformat()
            claimed = dict(record)
            queue[filename] = record
            return queue

        self.queue_store.update(_claim_record)
        return claimed

    def _release(self, filename: str, error: str) -> None:
        def _release_record(queue):
            record = queue.get(filename)
            if isinstance(record, dict):
                record["status"] = "pending"
                record["last_error"] = str(error or "sync_failed")[:800]
                record["updated_at"] = datetime.now(configured_timezone(self.config)).isoformat()
                record.pop("claimed_at", None)
            return queue

        self.queue_store.update(_release_record)

    @staticmethod
    def _copy_atomic(source: str, destination: str, checksum: str = "") -> None:
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        if os.path.isfile(destination):
            if not checksum or _sha256(destination) == checksum:
                return
        fd, temp_path = tempfile.mkstemp(
            dir=os.path.dirname(destination),
            prefix=f".{os.path.basename(destination)}.",
            suffix=".tmp",
        )
        try:
            with open(source, "rb") as input_file, os.fdopen(fd, "wb") as output_file:
                shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
                output_file.flush()
                os.fsync(output_file.fileno())
            if checksum and _sha256(temp_path) != checksum:
                raise OSError("copied image checksum mismatch")
            os.replace(temp_path, destination)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    def _register(self, filename: str, entry: dict) -> None:
        payload = dict(entry or {})

        def _merge(data):
            for key, existing in list(data.items()):
                if key == filename or not isinstance(existing, dict):
                    continue
                if existing.get("image_filename") == filename:
                    del data[key]
            current = data.get(filename)
            if isinstance(current, dict):
                payload.update(current)
            payload["image_filename"] = filename
            payload["image_path"] = f"/images/{filename}"
            payload["storage_status"] = "synced"
            payload["storage_updated_at"] = datetime.now(configured_timezone(self.config)).isoformat()
            payload.pop("storage_error", None)
            data[filename] = payload
            return data

        ScheduleStore(self.data_dir).update(_merge)

    def sync_one(self, filename: str) -> Optional[dict]:
        filename = os.path.basename(str(filename or ""))
        record = self._claim(filename)
        if not record:
            return None
        source = str(record.get("local_path") or "")
        destination = os.path.join(self.gallery_dir, filename)
        try:
            ready, error = image_storage_status(self.config, self.gallery_dir)
            if not ready:
                raise OSError(error)
            if not os.path.isfile(source):
                if os.path.isfile(destination) and (
                    not record.get("sha256") or _sha256(destination) == record.get("sha256")
                ):
                    pass
                else:
                    raise FileNotFoundError(source)
            else:
                self._copy_atomic(source, destination, str(record.get("sha256") or ""))
            self._register(filename, record.get("entry") or {})

            def _remove(queue):
                queue.pop(filename, None)
                return queue

            self.queue_store.update(_remove)
            if os.path.abspath(source) != os.path.abspath(destination):
                try:
                    os.unlink(source)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logger.warning("Cannot remove synced spool image %s: %s", source, exc)
            completed = dict(record)
            completed["destination"] = destination
            completed["status"] = "synced"
            logger.info("Local image spool synced: %s", filename)
            return completed
        except Exception as exc:
            err_text = str(exc)
            self._release(filename, err_text)
            now_mono = time.monotonic()
            if err_text != self._last_nas_warn_error or (now_mono - self._last_nas_warn_at) >= 600:
                self._last_nas_warn_error = err_text
                self._last_nas_warn_at = now_mono
                logger.warning("Local image spool waiting for NAS: %s (%s)", filename, exc)
            else:
                logger.debug("Local image spool still waiting for NAS: %s (%s)", filename, exc)
            return None

    def sync_pending(self, limit: int = 20) -> list[dict]:
        completed = []
        queue = self.queue_store.load()
        candidates = []
        for filename, record in queue.items():
            if not isinstance(record, dict):
                continue
            entry = record.get("entry")
            entry = entry if isinstance(entry, dict) else {}
            if entry.get("delivery_status") in {"pending", "sending"}:
                continue
            candidates.append(filename)
        for filename in candidates[:max(1, int(limit or 1))]:
            result = self.sync_one(filename)
            if result:
                completed.append(result)
        return completed

    def recover_orphans(self, *, min_age_seconds: float = 0.0) -> int:
        """Queue local files left between atomic save and queue registration."""
        ready, _error = self.storage_status()
        if not ready:
            return 0
        queued = set(self.queue_store.load())
        metadata = ImageMetadataStore(self.data_dir).load()
        recovered = 0
        now_ts = time.time()
        for path in sorted(Path(self.spool_dir).iterdir()):
            if not path.is_file() or path.suffix.lower() not in IMAGE_EXTENSIONS or path.name in queued:
                continue
            try:
                file_mtime = path.stat().st_mtime
            except OSError:
                continue
            if min_age_seconds > 0 and (now_ts - file_mtime) < min_age_seconds:
                continue
            meta = metadata.get(path.name)
            meta = meta if isinstance(meta, dict) else {}
            if meta.get("precise_edit") is True:
                continue
            created_at = int(meta.get("created_at") or file_mtime)
            created = datetime.fromtimestamp(created_at, configured_timezone(self.config))
            slot_match = re.match(r"schedule_(\d{2})(\d{2})(?:_|\.)", path.name)
            schedule_time = f"{slot_match.group(1)}:{slot_match.group(2)}" if slot_match else ""
            source = str(meta.get("source") or ("cron" if slot_match else "custom"))
            entry = {
                "id": path.name,
                "date": created.date().isoformat(),
                "time": schedule_time or created.strftime("%H:%M"),
                "schedule_time": schedule_time,
                "image_filename": path.name,
                "image_path": f"/images/{path.name}",
                "prompt": str(meta.get("prompt") or ""),
                "caption": str(meta.get("caption") or ""),
                "model_name": str(meta.get("model_name") or meta.get("model") or ""),
                "base_style": str(meta.get("base_style") or ""),
                "source": source,
                "status": "ok",
                "storage_status": "pending_local_sync",
                "recovered_from_spool": True,
            }
            if source == "cron":
                entry.update({
                    "delivery_status": "pending",
                    "delivery_updated_at": created.isoformat(),
                })
            self.enqueue(str(path), path.name, entry)
            recovered += 1
        if recovered:
            logger.warning("Recovered %s orphaned local spool image(s)", recovered)
        return recovered
