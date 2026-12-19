from datetime import datetime
import json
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
            for move in moves:
                src = Path(move["src"])
                if (src in dest_dirs or src in dst_paths) and src.is_file() and src not in staged_sources:
                    staged = _unique_destination(src.with_name(f".brady_stage_{src.name}"), set())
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

    def execute_organize_directory(self, directory: str) -> dict[str, Any]:
        """Move loose files into extension category folders and record a reversible undo manifest."""
        plan = self.plan_organize_directory(directory)
        return self._apply_moves_with_undo(plan["directory"], plan["moves"], action_type="organize_directory")

    @staticmethod
    def _extract_file_preview(item: Path, max_chars: int = 1200) -> str:
        ext = item.suffix.lower()
        try:
            if ext in {".txt", ".md", ".csv", ".json", ".log"}:
                return item.read_text(encoding="utf-8", errors="ignore")[:max_chars]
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
                if token in haystack:
                    score += 3
                for hint_key, hints in keyword_hints.items():
                    if hint_key in token:
                        score += sum(2 for h in hints if h in haystack)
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
            while desired in reserved or (desired.exists() and desired not in {c[2] for c in candidates}):
                idx_extra = len(reserved) + 1
                desired = target / f"{new_stem}_{idx_extra}{item.suffix}"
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
