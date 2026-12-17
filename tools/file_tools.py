import json
from pathlib import Path
import shutil
from typing import Any, Sequence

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

    def __init__(self, allowed_roots: Sequence[Path]):
        self.allowed_roots = tuple(Path(root).resolve() for root in allowed_roots)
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
            if not self._is_accessible_entry(item.resolve()):
                continue
            entries.append({
                "name": item.name,
                "type": "dir" if item.is_dir() else "file",
                "size_bytes": item.stat().st_size if item.is_file() else None,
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

    def execute_organize_directory(self, directory: str) -> dict[str, Any]:
        """Move loose files into category folders and record a reversible undo manifest."""
        plan = self.plan_organize_directory(directory)
        moves = plan["moves"]
        if not moves:
            return {
                "directory": plan["directory"],
                "moved_count": 0,
                "undo_id": None,
                "message": "No loose files to organize.",
            }

        # Stage any loose file whose path equals a planned destination folder (e.g. a file named 'Other')
        dest_dirs = {Path(move["dst"]).parent for move in moves}
        staged_sources: dict[Path, Path] = {}
        applied_moves: list[dict[str, str]] = []
        try:
            for move in moves:
                src = Path(move["src"])
                if src in dest_dirs and src.is_file():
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
                    ("organize_directory", plan["directory"], json.dumps(applied_moves)),
                )
                conn.commit()
                undo_id = cursor.lastrowid
            finally:
                conn.close()
        except Exception:
            # Roll back moves on disk if either file move or DB undo logging fails
            self._rollback_staged_and_applied(applied_moves, staged_sources)
            raise

        return {
            "directory": plan["directory"],
            "moved_count": len(applied_moves),
            "undo_id": undo_id,
            "moves": applied_moves,
        }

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
