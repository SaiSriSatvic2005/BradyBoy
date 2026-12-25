from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any, Callable, Sequence

from core.safety import FORBIDDEN_PATH_TOKENS, redact_secrets
from memory.database import get_connection


EXTENSION_CATEGORIES = {
    ".pdf": "Documents",
    ".doc": "Documents",
    ".docx": "Documents",
    ".txt": "Documents",
    ".md": "Documents",
    ".csv": "Documents",
    ".xlsx": "Documents",
    ".pptx": "Documents",
    ".png": "Images",
    ".jpg": "Images",
    ".jpeg": "Images",
    ".gif": "Images",
    ".webp": "Images",
    ".svg": "Images",
    ".py": "Code",
    ".js": "Code",
    ".ts": "Code",
    ".dart": "Code",
    ".json": "Code",
    ".sql": "Code",
    ".html": "Code",
    ".css": "Code",
    ".zip": "Archives",
    ".tar": "Archives",
    ".gz": "Archives",
    ".rar": "Archives",
    ".7z": "Archives",
    ".mp3": "Media",
    ".wav": "Media",
    ".mp4": "Media",
    ".mkv": "Media",
}

MAX_READ_BYTES = 512 * 1024  # 512 KB cap for safe text reads


_PROTECTED_OS_WRITE_PREFIXES = (
    "\\windows",
    "\\program files",
    "\\program files (x86)",
    "\\programdata",
    "\\$recycle.bin",
    "\\system volume information",
)


def _is_protected_os_write_dir(resolved: Path) -> bool:
    """Prevent destructive moves/renames inside core Windows OS directories even with all-drives access."""
    s = str(resolved).lower().rstrip("\\/")
    # Strip Windows extended-length path prefixes (\\?\ or \\?\UNC\)
    if s.startswith("\\\\?\\unc\\"):
        s = "\\\\" + s[8:]
    elif s.startswith("\\\\?\\"):
        s = s[4:]
    # Drop drive prefix (e.g. "c:") so check applies uniformly
    if len(s) >= 2 and s[1] == ":":
        s = s[2:]
    if not s:
        return True  # Block organizing bare drive roots like C:\ or D:\
    return any(s == p or s.startswith(p + "\\") for p in _PROTECTED_OS_WRITE_PREFIXES)


def _is_forbidden_path(resolved: Path) -> bool:
    lowered = str(resolved).lower()
    for token in FORBIDDEN_PATH_TOKENS:
        if token in lowered:
            return True
    parts = {part.lower() for part in resolved.parts}
    return ".git" in parts or ".venv" in parts


def _unique_destination(dest: Path, reserved: set[Path]) -> Path:
    candidate = dest
    counter = 1
    while candidate.exists() or candidate in reserved:
        candidate = dest.with_name(f"{dest.stem}_{counter}{dest.suffix}")
        counter += 1
    reserved.add(candidate)
    return candidate


class FileToolkit:
    """Path-jailed file operations with secret redaction, dry-run preview, and undo logs."""

    def __init__(
        self,
        allowed_roots: Sequence[Path],
        smart_classifier: Callable[[Path, str], str] | None = None,
    ):
        self.allowed_roots = tuple(Path(root).resolve() for root in allowed_roots)
        self.smart_classifier = smart_classifier
        if not self.allowed_roots:
            raise ValueError("At least one allowed root directory must be configured.")

    def _is_within_allowed_roots(self, resolved: Path) -> bool:
        return any(resolved.is_relative_to(root) for root in self.allowed_roots)

    def _is_accessible_entry(self, resolved: Path) -> bool:
        return self._is_within_allowed_roots(resolved) and not _is_forbidden_path(resolved)

    def resolve_safe_path(self, raw_path: str) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("Path cannot be empty.")

        candidate = Path(raw_path.strip())
        if not candidate.is_absolute():
            candidate = self.allowed_roots[0] / candidate

        resolved = candidate.resolve()

        if not self._is_within_allowed_roots(resolved):
            raise PermissionError(
                f"Path '{resolved}' is outside permitted directories."
            )

        if _is_forbidden_path(resolved):
            raise PermissionError(
                f"Access to protected path '{resolved.name}' is forbidden."
            )

        return resolved

    def list_directory(self, directory: str = ".") -> dict[str, Any]:
        target = self.resolve_safe_path(directory)
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: '{target}'.")

        entries = []
        for item in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            try:
                resolved_item = item.resolve()
                if not self._is_accessible_entry(resolved_item):
                    continue
                is_dir = item.is_dir()
                size_bytes = item.stat().st_size if item.is_file() else None
            except OSError:
                continue
            entries.append({
                "name": item.name,
                "type": "dir" if is_dir else "file",
                "size_bytes": size_bytes,
            })

        return {"directory": str(target), "entries": entries}

    def read_file(self, path: str, max_chars: int = 8000) -> dict[str, Any]:
        if max_chars <= 0:
            raise ValueError("max_chars must be positive.")
        target = self.resolve_safe_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: '{target}'.")
        if target.stat().st_size > MAX_READ_BYTES:
            raise ValueError(f"File '{target.name}' exceeds {MAX_READ_BYTES} byte limit.")

        try:
            raw_text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ValueError(
                f"File '{target.name}' is binary or not UTF-8 encoded and cannot be read as plain text."
            ) from error
        safe_text = redact_secrets(raw_text)
        truncated = len(safe_text) > max_chars
        if truncated:
            safe_text = safe_text[:max_chars] + "\n...[TRUNCATED]"

        return {
            "path": str(target),
            "truncated": truncated,
            "content": safe_text,
        }

    def plan_organize_directory(self, directory: str) -> dict[str, Any]:
        """Dry-run preview: plan file categorization without modifying anything on disk."""
        target = self.resolve_safe_path(directory)
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: '{target}'.")

        moves: list[dict[str, str]] = []
        reserved: set[Path] = set()

        for item in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if not item.is_file() or not self._is_accessible_entry(item.resolve()):
                continue
            category = EXTENSION_CATEGORIES.get(item.suffix.lower(), "Other")
            dest_dir = target / category
            dest_path = _unique_destination(dest_dir / item.name, reserved)
            moves.append({
                "src": str(item),
                "dst": str(dest_path),
                "category": category,
            })

        return {
            "directory": str(target),
            "total_moves": len(moves),
            "moves": moves,
        }

    @staticmethod
    def _rollback_staged_and_applied(
        applied_moves: list[dict[str, str]],
        staged_sources: dict[Path, Path],
    ) -> None:
        for move in reversed(applied_moves):
            dst = Path(move["dst"])
            if dst.exists():
                shutil.move(str(dst), move["src"])
        for orig_src, staged_path in staged_sources.items():
            if staged_path.exists() and not orig_src.exists():
                shutil.move(str(staged_path), str(orig_src))

    def _apply_moves_with_undo(
        self,
        target_dir: str,
        moves: list[dict[str, str]],
        action_type: str,
    ) -> dict[str, Any]:
        """Atomically execute planned file moves/renames with two-phase collision staging and SQLite undo."""
        if not moves:
            return {
                "directory": target_dir,
                "moved_count": 0,
                "undo_id": None,
                "message": "No files to process.",
            }
        target_resolved = Path(target_dir).resolve()
        if _is_protected_os_write_dir(target_resolved):
            raise PermissionError(
                f"Modifying files inside protected system or drive-root directory '{target_resolved}' is blocked."
            )

        dest_dirs = {Path(move["dst"]).parent for move in moves}
        dst_paths = {Path(move["dst"]) for move in moves}
        staged_sources: dict[Path, Path] = {}
        applied_moves: list[dict[str, str]] = []
        try:
            # Stage any source whose path conflicts with a destination folder OR another planned destination filename
            stage_root = target_resolved / ".brady_stage_tmp"
            for move in moves:
                src = Path(move["src"])
                if (src in dest_dirs or src in dst_paths) and src.is_file() and src not in staged_sources:
                    stage_root.mkdir(parents=True, exist_ok=True)
                    staged = _unique_destination(stage_root / src.name, set())
                    shutil.move(str(src), str(staged))
                    staged_sources[src] = staged

            for move in moves:
                orig_src = Path(move["src"])
                actual_src = staged_sources.get(orig_src, orig_src)
                dst = Path(move["dst"])
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(actual_src), str(dst))
                staged_sources.pop(orig_src, None)
                applied_moves.append(move)

            conn = get_connection()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO undo_logs (action_type, target_dir, manifest_json)
                    VALUES (?, ?, ?)
                    """,
                    (action_type, target_dir, json.dumps(applied_moves)),
                )
                conn.commit()
                undo_id = cursor.lastrowid
            finally:
                conn.close()
        except Exception:
            self._rollback_staged_and_applied(applied_moves, staged_sources)
            raise

        return {
            "directory": target_dir,
            "moved_count": len(applied_moves),
            "undo_id": undo_id,
            "moves": applied_moves,
        }

    def search_files(
        self,
        directory: str,
        query: str,
        *,
        max_results: int = 25,
        max_depth: int = 4,
    ) -> dict[str, Any]:
        """Recursively search filenames (and small text previews) inside a permitted directory."""
        clean_q = (query or "").strip().lower()
        if not clean_q:
            raise ValueError("Search query cannot be empty.")
        target = self.resolve_safe_path(directory)
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: '{target}'.")

        cap = max(1, min(100, int(max_results)))
        matches: list[dict[str, Any]] = []
        queue: list[tuple[Path, int]] = [(target, 0)]
        skip_dirs = {".git", ".venv", "node_modules", "__pycache__", ".dart_tool", "build"}
        while queue and len(matches) < cap:
            cur, depth = queue.pop(0)
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        if len(matches) >= cap:
                            break
                        if entry.name in skip_dirs:
                            continue
                        try:
                            full = Path(entry.path).resolve()
                            if not self._is_accessible_entry(full):
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if depth < max_depth:
                                    queue.append((full, depth + 1))
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            if clean_q in entry.name.lower():
                                matches.append({"path": str(full), "match": "filename", "size_bytes": entry.stat().st_size})
                                continue
                            if full.suffix.lower() in {".txt", ".md", ".csv", ".json", ".py", ".log"} and entry.stat().st_size <= 256_000:
                                with open(full, "r", encoding="utf-8", errors="ignore") as fh:
                                    snippet = fh.read(4096)
                                if clean_q in snippet.lower():
                                    matches.append({"path": str(full), "match": "content", "size_bytes": entry.stat().st_size})
                        except OSError:
                            continue
            except OSError:
                continue
        return {"directory": str(target), "query": query.strip(), "matches": matches}

    def list_undo_history(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return recent reversible file undo log entries."""
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT id, action_type, target_dir, created_at
                FROM undo_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, min(50, int(limit))),),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def execute_organize_directory(self, directory: str) -> dict[str, Any]:
        """Move loose files into extension category folders and record a reversible undo manifest."""
        plan = self.plan_organize_directory(directory)
        return self._apply_moves_with_undo(plan["directory"], plan["moves"], action_type="organize_directory")

    @staticmethod
    def _extract_file_preview(item: Path, max_chars: int = 1200) -> str:
        ext = item.suffix.lower()
        try:
            if ext in {".txt", ".md", ".csv", ".json", ".log"}:
                with open(item, "r", encoding="utf-8", errors="ignore") as fh:
                    return fh.read(max_chars)
            if ext == ".pdf":
                from pypdf import PdfReader

                reader = PdfReader(str(item))
                return "\n".join((p.extract_text() or "") for p in reader.pages[:2])[:max_chars]
            if ext == ".docx":
                import docx

                doc = docx.Document(str(item))
                return "\n".join(p.text for p in doc.paragraphs[:15])[:max_chars]
        except Exception:
            pass
        return ""

    @staticmethod
    def _score_category_match(item: Path, preview: str, categories: list[str]) -> str:
        haystack = f"{item.name} {preview}".lower()
        ext = item.suffix.lower()
        keyword_hints: dict[str, tuple[str, ...]] = {
            "receipt": ("receipt", "invoice", "subtotal", "tax", "total due", "payment", "bill to", "order #"),
            "invoice": ("invoice", "receipt", "subtotal", "tax", "bill to", "amount due"),
            "contract": ("contract", "agreement", "nda", "clause", "hereby", "party", "signature", "terms"),
            "legal": ("contract", "agreement", "nda", "terms", "liability", "witnesseth"),
            "design": ("screenshot", "figma", "mockup", "wireframe", "logo", "banner", "thumbnail", "render"),
            "asset": ("screenshot", "sprite", "texture", "icon", "banner", "photo", "clip"),
            "photo": ("img_", "dsc", "pxl_", "screenshot", "camera"),
            "finance": ("bank", "statement", "tax", "balance", "ledger", "expense"),
            "report": ("summary", "quarterly", "metrics", "analysis", "report"),
        }
        best_cat = None
        best_score = 0
        for cat in categories:
            cat_l = cat.lower()
            score = 0
            for token in re.findall(r"[a-z0-9]+", cat_l):
                if re.search(r"\b" + re.escape(token) + r"\b", haystack):
                    score += 3
                for hint_key, hints in keyword_hints.items():
                    if hint_key in token:
                        score += sum(2 for h in hints if re.search(r"\b" + re.escape(h) + r"\b", haystack))
            if ext in {".png", ".jpg", ".jpeg", ".webp", ".svg", ".psd", ".fig"} and any(
                w in cat_l for w in ("design", "asset", "image", "photo", "media")
            ):
                score += 3
            if score > best_score:
                best_score = score
                best_cat = cat
        return best_cat or "Other"

    def plan_smart_organize(
        self,
        directory: str,
        categories: list[str],
        classifier: Callable[[Path, str], str] | None = None,
    ) -> dict[str, Any]:
        """Dry-run content-aware folder organizer into custom user categories."""
        if not isinstance(categories, list) or not (1 <= len(categories) <= 12):
            raise ValueError("categories must list between 1 and 12 folder names.")
        clean_cats: list[str] = []
        for raw in categories:
            name = re.sub(r'[<>:"/\\|?*]', "", str(raw or "").strip()).strip(". ")
            if not name or ".." in name or _is_forbidden_path(Path(name)):
                raise ValueError(f"Unsafe or empty category folder name: '{raw}'.")
            clean_cats.append(name)

        target = self.resolve_safe_path(directory)
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: '{target}'.")

        moves: list[dict[str, str]] = []
        reserved: set[Path] = set()
        active_classifier = classifier or self.smart_classifier
        for item in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if not item.is_file() or not self._is_accessible_entry(item.resolve()):
                continue
            preview = self._extract_file_preview(item)
            chosen = ""
            if active_classifier is not None:
                try:
                    cand = str(active_classifier(item, preview) or "").strip()
                    if cand in clean_cats:
                        chosen = cand
                except Exception:
                    chosen = ""
            if not chosen:
                chosen = self._score_category_match(item, preview, clean_cats)
            dest_path = _unique_destination((target / chosen) / item.name, reserved)
            moves.append({
                "src": str(item),
                "dst": str(dest_path),
                "category": chosen,
                "reason": "content_preview" if preview else "filename_and_type",
            })

        return {
            "directory": str(target),
            "categories": clean_cats,
            "total_moves": len(moves),
            "moves": moves,
        }

    def execute_smart_organize(
        self,
        directory: str,
        categories: list[str],
        classifier: Callable[[Path, str], str] | None = None,
    ) -> dict[str, Any]:
        """Sort loose files into custom content-based folders with full undo logging."""
        plan = self.plan_smart_organize(directory, categories=categories, classifier=classifier)
        return self._apply_moves_with_undo(plan["directory"], plan["moves"], action_type="smart_organize")

    @staticmethod
    def _capture_timestamp(item: Path) -> datetime:
        ext = item.suffix.lower()
        if ext in {".jpg", ".jpeg", ".tiff", ".webp", ".png"}:
            try:
                from PIL import Image

                with Image.open(item) as im:
                    exif = im.getexif()
                    raw_dt = exif.get(36867) or exif.get(306)
                    if isinstance(raw_dt, str) and len(raw_dt) >= 10:
                        return datetime.strptime(raw_dt[:19], "%Y:%m:%d %H:%M:%S")
            except Exception:
                pass
        elif ext in {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}:
            try:
                import av

                with av.open(str(item)) as container:
                    raw_ct = str(container.metadata.get("creation_time") or "").strip()
                    if raw_ct:
                        clean_ct = raw_ct.replace("Z", "+00:00")
                        parsed = datetime.fromisoformat(clean_ct)
                        if parsed.tzinfo is not None:
                            parsed = parsed.astimezone().replace(tzinfo=None)
                        return parsed
            except Exception:
                pass
        return datetime.fromtimestamp(item.stat().st_mtime)

    def plan_batch_rename(
        self,
        directory: str,
        label: str = "Asset",
        start_index: int = 1,
        extensions: list[str] | None = None,
    ) -> dict[str, Any]:
        """Preview chronological YYYY-MM-DD_Label_01 batch renaming inside a permitted folder."""
        if isinstance(start_index, bool) or not isinstance(start_index, int) or start_index < 0:
            raise ValueError("start_index must be a non-negative integer.")
        safe_label = re.sub(r"[^A-Za-z0-9_-]+", "_", str(label or "Asset").strip()).strip("_") or "Asset"
        ext_filter = (
            {("." + e.strip().lstrip(".").lower()) for e in extensions if str(e).strip()}
            if extensions
            else None
        )

        target = self.resolve_safe_path(directory)
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: '{target}'.")

        candidates: list[tuple[datetime, str, Path]] = []
        for item in target.iterdir():
            if not item.is_file() or not self._is_accessible_entry(item.resolve()):
                continue
            if ext_filter is not None and item.suffix.lower() not in ext_filter:
                continue
            candidates.append((self._capture_timestamp(item), item.name.lower(), item))

        candidates.sort(key=lambda row: (row[0], row[1]))
        candidate_paths = {c[2] for c in candidates}
        moves: list[dict[str, str]] = []
        reserved: set[Path] = set()
        pad_width = max(2, len(str(start_index + len(candidates))))
        for idx, (ts, _name, item) in enumerate(candidates, start=start_index):
            new_stem = f"{ts.strftime('%Y-%m-%d')}_{safe_label}_{idx:0{pad_width}d}"
            desired = target / f"{new_stem}{item.suffix}"
            if desired == item:
                reserved.add(desired)
                continue
            # Allow naming into another candidate's old slot cleanly via _apply_moves_with_undo two-phase staging
            suffix = 1
            while desired in reserved or (desired.exists() and desired not in candidate_paths):
                desired = target / f"{new_stem}_{suffix}{item.suffix}"
                suffix += 1
            reserved.add(desired)
            moves.append({
                "src": str(item),
                "dst": str(desired),
                "category": "rename",
            })

        return {
            "directory": str(target),
            "label": safe_label,
            "total_renames": len(moves),
            "moves": moves,
        }

    def execute_batch_rename(
        self,
        directory: str,
        label: str = "Asset",
        start_index: int = 1,
        extensions: list[str] | None = None,
    ) -> dict[str, Any]:
        """Execute chronological batch rename safely with full reversible undo log."""
        plan = self.plan_batch_rename(
            directory=directory,
            label=label,
            start_index=start_index,
            extensions=extensions,
        )
        return self._apply_moves_with_undo(plan["directory"], plan["moves"], action_type="batch_rename")

    def undo_file_action(self, undo_id: int | None = None) -> dict[str, Any]:
        """Revert a previous file organization batch back to original paths."""
        conn = get_connection()
        try:
            if undo_id is None:
                row = conn.execute(
                    """
                    SELECT id, target_dir, manifest_json
                    FROM undo_logs
                    WHERE status = 'applied'
                    ORDER BY id DESC
                    LIMIT 1
                    """
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT id, target_dir, manifest_json
                    FROM undo_logs
                    WHERE id = ? AND status = 'applied'
                    """,
                    (undo_id,),
                ).fetchone()

            if row is None:
                return {"success": False, "message": "No applied file action found to undo."}

            moves = json.loads(row["manifest_json"])
            target_root = self.resolve_safe_path(row["target_dir"])
            reverted_count = 0

            for move in reversed(moves):
                src = self.resolve_safe_path(move["src"])
                dst = self.resolve_safe_path(move["dst"])
                if not src.is_relative_to(target_root) or not dst.is_relative_to(target_root):
                    raise PermissionError("Undo manifest contains paths outside target directory.")
                if dst.exists():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    safe_restore = _unique_destination(src, set())
                    shutil.move(str(dst), str(safe_restore))
                    reverted_count += 1
                    # Clean up empty category directory inside target_root
                    if dst.parent != target_root and dst.parent.is_dir():
                        try:
                            dst.parent.rmdir()
                        except OSError:
                            pass

            conn.execute(
                """
                UPDATE undo_logs
                SET status = 'reverted', reverted_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (row["id"],),
            )
            conn.commit()
            return {
                "success": True,
                "undo_id": row["id"],
                "reverted_count": reverted_count,
            }
        finally:
            conn.close()

    def analyze_disk_usage(
        self,
        directory: str = ".",
        max_depth: int = 2,
        top_n: int = 15,
        max_files: int = 50000,
    ) -> dict[str, Any]:
        """Fast read-only disk bloat analyzer returning top folders, largest files, and extension totals."""
        target = self.resolve_safe_path(directory)
        if not target.is_dir():
            raise ValueError(f"Directory does not exist: '{target}'.")
        depth_cap = max(1, min(6, int(max_depth)))
        top_cap = max(1, min(50, int(top_n)))
        file_cap = max(100, min(200000, int(max_files)))

        total_bytes = 0
        scanned_files = 0
        skipped = 0
        truncated = False
        ext_bytes: dict[str, int] = {}
        folder_bytes: dict[str, int] = {}
        largest: list[tuple[int, str]] = []

        root_parts = len(target.parts)
        for cur_root, dirs, files in os.walk(target, topdown=True):
            cur_path = Path(cur_root)
            rel_depth = len(cur_path.parts) - root_parts
            # Skip forbidden folders and hidden heavy virtual envs
            dirs[:] = [
                d for d in dirs
                if not d.lower() in {".git", ".venv", "__pycache__", "node_modules"}
                and self._is_accessible_entry(cur_path / d)
            ]
            if rel_depth >= depth_cap:
                dirs[:] = []

            for fname in files:
                if scanned_files >= file_cap:
                    truncated = True
                    break
                fpath = cur_path / fname
                try:
                    if not self._is_accessible_entry(fpath) or fpath.is_symlink():
                        skipped += 1
                        continue
                    size = int(fpath.stat().st_size)
                except OSError:
                    skipped += 1
                    continue
                scanned_files += 1
                total_bytes += size
                ext = fpath.suffix.lower() or "(no ext)"
                ext_bytes[ext] = ext_bytes.get(ext, 0) + size
                # Attribute bytes to immediate top-level child folder (or root)
                if rel_depth == 0:
                    bucket = "(root files)"
                else:
                    bucket = fpath.parts[root_parts]
                folder_bytes[bucket] = folder_bytes.get(bucket, 0) + size
                largest.append((size, str(fpath)))
            if truncated:
                break

        largest.sort(key=lambda item: item[0], reverse=True)
        top_folders = [
            {"name": k, "bytes": v, "mb": round(v / (1024 * 1024), 2)}
            for k, v in sorted(folder_bytes.items(), key=lambda kv: kv[1], reverse=True)[:top_cap]
        ]
        top_extensions = [
            {"extension": k, "bytes": v, "mb": round(v / (1024 * 1024), 2)}
            for k, v in sorted(ext_bytes.items(), key=lambda kv: kv[1], reverse=True)[:top_cap]
        ]
        top_files = [
            {"path": p, "bytes": s, "mb": round(s / (1024 * 1024), 2)}
            for s, p in largest[:top_cap]
        ]
        return {
            "directory": str(target),
            "scanned_files": scanned_files,
            "skipped_entries": skipped,
            "truncated": truncated,
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / (1024 * 1024), 2),
            "top_folders": top_folders,
            "top_extensions": top_extensions,
            "largest_files": top_files,
        }

    def find_duplicate_files(
        self,
        directory: str = ".",
        min_bytes: int = 1024,
        max_groups: int = 25,
        max_files: int = 25000,
    ) -> dict[str, Any]:
        """Find exact duplicate files safely using size grouping -> partial SHA-256 -> full SHA-256."""
        import hashlib

        target = self.resolve_safe_path(directory)
        if not target.is_dir():
            raise ValueError(f"Directory does not exist: '{target}'.")
        min_sz = max(1, int(min_bytes))
        group_cap = max(1, min(100, int(max_groups)))
        file_cap = max(100, min(100000, int(max_files)))
        chunk_sz = 65536

        def _partial_hash(path: Path, size: int) -> str:
            h = hashlib.sha256()
            with path.open("rb") as fh:
                h.update(fh.read(chunk_sz))
                if size > chunk_sz * 2:
                    fh.seek(max(0, size - chunk_sz))
                    h.update(fh.read(chunk_sz))
            return h.hexdigest()

        def _full_hash(path: Path) -> str:
            h = hashlib.sha256()
            with path.open("rb") as fh:
                while True:
                    block = fh.read(262144)
                    if not block:
                        break
                    h.update(block)
            return h.hexdigest()

        by_size: dict[int, list[Path]] = {}
        scanned = 0
        truncated = False
        for cur_root, dirs, files in os.walk(target, topdown=True):
            cur_path = Path(cur_root)
            dirs[:] = [
                d for d in dirs
                if d.lower() not in {".git", ".venv", "__pycache__", "node_modules"}
                and self._is_accessible_entry(cur_path / d)
            ]
            for fname in files:
                if scanned >= file_cap:
                    truncated = True
                    break
                fpath = cur_path / fname
                try:
                    if not self._is_accessible_entry(fpath) or fpath.is_symlink():
                        continue
                    size = int(fpath.stat().st_size)
                except OSError:
                    continue
                scanned += 1
                if size >= min_sz:
                    by_size.setdefault(size, []).append(fpath)
            if truncated:
                break

        groups: list[dict[str, Any]] = []
        wasted_bytes = 0
        for size, paths in sorted(by_size.items(), key=lambda kv: kv[0], reverse=True):
            if len(paths) < 2:
                continue
            by_partial: dict[str, list[Path]] = {}
            for p in paths:
                try:
                    ph = _partial_hash(p, size)
                except OSError:
                    continue
                by_partial.setdefault(ph, []).append(p)
            for p_paths in by_partial.values():
                if len(p_paths) < 2:
                    continue
                by_full: dict[str, list[Path]] = {}
                for p in p_paths:
                    try:
                        fh = _full_hash(p)
                    except OSError:
                        continue
                    by_full.setdefault(fh, []).append(p)
                for digest, dup_paths in by_full.items():
                    if len(dup_paths) < 2:
                        continue
                    reclaim = size * (len(dup_paths) - 1)
                    wasted_bytes += reclaim
                    groups.append({
                        "sha256": digest[:16],
                        "size_bytes": size,
                        "size_mb": round(size / (1024 * 1024), 2),
                        "reclaimable_bytes": reclaim,
                        "reclaimable_mb": round(reclaim / (1024 * 1024), 2),
                        "files": [str(p) for p in sorted(dup_paths)],
                    })

        groups.sort(key=lambda g: g["reclaimable_bytes"], reverse=True)
        return {
            "directory": str(target),
            "scanned_files": scanned,
            "truncated": truncated,
            "duplicate_group_count": len(groups),
            "total_reclaimable_bytes": wasted_bytes,
            "total_reclaimable_mb": round(wasted_bytes / (1024 * 1024), 2),
            "groups": groups[:group_cap],
        }
