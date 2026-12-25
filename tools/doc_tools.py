from pathlib import Path
import re
from typing import Any, Callable

from core.safety import redact_secrets
from tools.file_tools import FileToolkit


_CELL_REF_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?([1-9][0-9]*)$")
_COL_LETTER_RE = re.compile(r"^[A-Za-z]{1,3}$")


def _coerce_cell_value(val: Any) -> Any:
    if val is None or isinstance(val, (int, float, bool)):
        return val
    return str(val)


def _read_header_map(ws) -> tuple[list[str], dict[str, int]]:
    """Read row-1 column headers and map normalized lowercase names to 1-based column indices."""
    headers: list[str] = []
    header_map: dict[str, int] = {}
    if ws.max_row >= 1:
        for col_idx in range(1, ws.max_column + 1):
            raw = ws.cell(row=1, column=col_idx).value
            name = "" if raw is None else str(raw).strip()
            headers.append(name)
            if name and name.lower() not in header_map:
                header_map[name.lower()] = col_idx
    return headers, header_map


def _find_next_empty_row(ws) -> int:
    """Find the row immediately after the last non-empty row (avoids blank-row drift)."""
    for row_idx in range(ws.max_row, 0, -1):
        for col_idx in range(1, ws.max_column + 1):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is not None and str(val).strip() != "":
                return row_idx + 1
    return 1


def _resolve_excel_column(
    ws,
    column_spec: str | int,
    header_map: dict[str, int],
    headers: list[str],
    allow_create: bool = False,
) -> tuple[int, str]:
    """
    Resolve a column header name, Excel column letter ('A', 'B', ...), or 1-based column index.
    Fails loudly with available header names rather than silently writing into the wrong column.
    """
    from openpyxl.utils import column_index_from_string, get_column_letter

    if isinstance(column_spec, bool):
        raise ValueError("column cannot be a boolean.")
    if isinstance(column_spec, int):
        if column_spec < 1 or column_spec > 16384:
            raise ValueError(f"Column index {column_spec} is out of valid Excel range (1..16384).")
        label = headers[column_spec - 1] if column_spec <= len(headers) and headers[column_spec - 1] else get_column_letter(column_spec)
        return column_spec, label

    clean = str(column_spec or "").strip()
    if not clean:
        raise ValueError("Column name or letter cannot be empty.")

    # 1. Exact case-insensitive match against existing row-1 header names first
    lowered = clean.lower()
    if lowered in header_map:
        idx = header_map[lowered]
        return idx, headers[idx - 1]

    # 2. Match explicit 'Column B' / 'col B' or valid Excel column letter within reasonable bounds
    col_match = re.match(r"^(?:col(?:umn)?\s+)?([A-Za-z]{1,3})$", clean, flags=re.IGNORECASE)
    if col_match:
        letters = col_match.group(1).upper()
        explicit_prefix = clean.lower().startswith("col")
        idx = column_index_from_string(letters)
        # Prevent typos like 'ID', 'NO', 'SKU', 'QTY', 'TAX' from silently mapping to far columns
        has_headers = bool(header_map)
        if explicit_prefix or len(letters) == 1 or (has_headers and idx <= ws.max_column):
            if idx <= 16384:
                label = headers[idx - 1] if idx <= len(headers) and headers[idx - 1] else letters
                return idx, label

    if allow_create:
        next_col = max(ws.max_column, len(headers)) + 1 if header_map else (len(headers) + 1)
        ws.cell(row=1, column=next_col, value=clean)
        while len(headers) < next_col - 1:
            headers.append("")
        headers.append(clean)
        header_map[lowered] = next_col
        return next_col, clean

    available = [h for h in headers if h]
    raise ValueError(
        f"Column '{clean}' was not found on sheet '{ws.title}'. "
        f"Available headers: {available or '(none)'}. "
        "Pass an exact header name, column letter (e.g. 'A', 'B'), or create_missing_columns=True."
    )


class DocToolkit:
    """Path-jailed structured document reader & writer (PDF + OCR fallback, Word, Excel, PowerPoint)."""

    def __init__(
        self,
        file_toolkit: FileToolkit,
        vision_reader: Callable[[bytes, str, str], str] | None = None,
    ):
        self.file_toolkit = file_toolkit
        self.vision_reader = vision_reader

    def extract_document_text(
        self,
        path: str,
        max_pages: int = 12,
        max_chars: int = 12000,
    ) -> dict[str, Any]:
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not (1 <= max_pages <= 100):
            raise ValueError("max_pages must be an integer between 1 and 100.")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not (100 <= max_chars <= 50000):
            raise ValueError("max_chars must be an integer between 100 and 50000.")

        target = self.file_toolkit.resolve_safe_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"Document not found: '{target}'.")

        ext = target.suffix.lower()
        chunks: list[str] = []
        count_units = 0

        if ext == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(str(target))
            total = len(reader.pages)
            count_units = total
            for idx, page in enumerate(reader.pages[:max_pages], start=1):
                txt = (page.extract_text() or "").strip()
                if txt:
                    chunks.append(f"--- Page {idx}/{total} ---\n{txt}")
                elif self.vision_reader is not None and idx <= 3:
                    # Scanned PDF page with embedded images -> extract via Vision/OCR
                    for img in (getattr(page, "images", None) or [])[:2]:
                        img_data = getattr(img, "data", b"")
                        if not img_data:
                            continue
                        ext_img = Path(getattr(img, "name", "page.png")).suffix.lower()
                        mime = "image/jpeg" if ext_img in {".jpg", ".jpeg"} else "image/png"
                        ocr_txt = self.vision_reader(
                            img_data,
                            mime,
                            "Transcribe all readable invoice numbers, dates, totals, headings, and text concisely.",
                        )
                        if ocr_txt and ocr_txt.strip():
                            chunks.append(f"--- Page {idx}/{total} (OCR) ---\n{ocr_txt.strip()}")
        elif ext in {".docx"}:
            import docx

            doc = docx.Document(str(target))
            for para in doc.paragraphs:
                if para.text.strip():
                    chunks.append(para.text.strip())
            for table in doc.tables:
                for row in table.rows:
                    vals = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                    if any(vals):
                        chunks.append(" | ".join(vals))
            count_units = len(doc.paragraphs) + len(doc.tables)
        elif ext in {".xlsx", ".xlsm"}:
            import openpyxl

            wb = openpyxl.load_workbook(str(target), data_only=True, read_only=True)
            try:
                count_units = len(wb.sheetnames)
                for sheet_name in wb.sheetnames[:max_pages]:
                    ws = wb[sheet_name]
                    sheet_lines = [f"--- Sheet: {sheet_name} ---"]
                    for row_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                        if row_idx > 250:
                            sheet_lines.append("...[SHEET ROWS TRUNCATED]")
                            break
                        if any(cell is not None and str(cell).strip() for cell in row):
                            sheet_lines.append(
                                " | ".join("" if cell is None else str(cell) for cell in row)
                            )
                    chunks.append("\n".join(sheet_lines))
            finally:
                wb.close()
        elif ext == ".pptx":
            from pptx import Presentation

            prs = Presentation(str(target))
            count_units = len(prs.slides)
            for idx, slide in enumerate(prs.slides, start=1):
                if idx > max_pages:
                    break
                slide_parts = [f"--- Slide {idx}/{count_units} ---"]
                for shape in slide.shapes:
                    if getattr(shape, "has_text_frame", False):
                        txt = shape.text_frame.text.strip()
                        if txt:
                            slide_parts.append(txt)
                    if getattr(shape, "has_table", False):
                        for row in shape.table.rows:
                            vals = [cell.text.strip() for cell in row.cells]
                            if any(vals):
                                slide_parts.append(" | ".join(vals))
                chunks.append("\n".join(slide_parts))
        elif ext in {".txt", ".md", ".csv", ".json", ".log"}:
            res = self.file_toolkit.read_file(str(target), max_chars=max_chars)
            return {
                "path": res["path"],
                "format": ext.lstrip("."),
                "units": 1,
                "truncated": res["truncated"],
                "content": res["content"],
            }
        else:
            raise ValueError(
                f"Unsupported document format '{ext}'. Supported: .pdf, .docx, .xlsx, .pptx, .csv, .txt, .md"
            )

        safe_text = redact_secrets("\n\n".join(chunks))
        truncated = len(safe_text) > max_chars
        if truncated:
            safe_text = safe_text[:max_chars] + "\n...[TRUNCATED]"
        return {
            "path": str(target),
            "format": ext.lstrip("."),
            "units": count_units,
            "truncated": truncated,
            "content": safe_text,
        }

    def append_excel_rows(
        self,
        path: str,
        rows: list[Any],
        sheet_name: str | None = None,
        column_headers: list[str] | None = None,
        create_missing_columns: bool = False,
    ) -> dict[str, Any]:
        """
        Append 1 to 200 rows into an Excel workbook (.xlsx).
        Supports:
        - list of dicts mapping header names or column letters -> values (exact column alignment)
        - list of lists with column_headers=[...] mapping each value to its named column
        - plain positional list of lists (appends starting at column A)
        """
        if not isinstance(rows, list) or not (1 <= len(rows) <= 200):
            raise ValueError("rows must contain between 1 and 200 row entries.")
        target = self.file_toolkit.resolve_safe_path(path)
        if target.suffix.lower() != ".xlsx":
            raise ValueError("Only .xlsx workbooks are supported for append_excel_rows.")

        import openpyxl
        from openpyxl.utils import get_column_letter

        if target.exists():
            wb = openpyxl.load_workbook(str(target))
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            wb = openpyxl.Workbook()

        try:
            clean_sheet = sheet_name.strip() if isinstance(sheet_name, str) and sheet_name.strip() else None
            if clean_sheet:
                ws = wb[clean_sheet] if clean_sheet in wb.sheetnames else wb.create_sheet(title=clean_sheet)
            else:
                ws = wb.active

            headers, header_map = _read_header_map(ws)
            has_dict_rows = any(isinstance(r, dict) for r in rows)
            clean_col_headers: list[str] | None = None
            if column_headers is not None:
                if not isinstance(column_headers, list) or not column_headers:
                    raise ValueError("column_headers must be a non-empty list of column names or letters.")
                clean_col_headers = [str(h or "").strip() for h in column_headers]
                if any(not h for h in clean_col_headers):
                    raise ValueError("column_headers entries cannot be empty.")

            # If writing by column names into an empty sheet, seed row 1 with those headers first
            if not header_map and (has_dict_rows or clean_col_headers):
                seed_headers: list[str] = []
                if clean_col_headers:
                    for h in clean_col_headers:
                        if h and h not in seed_headers:
                            seed_headers.append(h)
                else:
                    for r in rows:
                        if isinstance(r, dict):
                            for k in r.keys():
                                ks = str(k or "").strip()
                                if ks and ks not in seed_headers:
                                    seed_headers.append(ks)
                if seed_headers and _find_next_empty_row(ws) == 1:
                    for col_idx, name in enumerate(seed_headers, start=1):
                        ws.cell(row=1, column=col_idx, value=name)
                    headers, header_map = _read_header_map(ws)

            row_numbers: list[int] = []
            cells_written: list[dict[str, Any]] = []

            if has_dict_rows or clean_col_headers:
                next_row = _find_next_empty_row(ws)
                for row in rows:
                    if isinstance(row, dict):
                        pairs = [(k, v) for k, v in row.items()]
                    elif isinstance(row, (list, tuple)) and clean_col_headers is not None:
                        if len(row) > len(clean_col_headers):
                            raise ValueError(
                                f"Row has {len(row)} values, exceeding {len(clean_col_headers)} column_headers."
                            )
                        pairs = [(clean_col_headers[i], row[i]) for i in range(len(row))]
                    else:
                        raise ValueError("Each row must be a dict or a list matching column_headers.")

                    # Validate all target columns before writing this row
                    resolved_pairs: list[tuple[int, str, Any]] = []
                    for col_spec, raw_val in pairs:
                        col_idx, col_label = _resolve_excel_column(
                            ws,
                            col_spec,
                            header_map,
                            headers,
                            allow_create=bool(create_missing_columns),
                        )
                        resolved_pairs.append((col_idx, col_label, _coerce_cell_value(raw_val)))

                    if resolved_pairs:
                        target_row = next_row
                        next_row += 1
                        row_numbers.append(target_row)
                    else:
                        target_row = next_row
                    for col_idx, col_label, val in resolved_pairs:
                        ws.cell(row=target_row, column=col_idx, value=val)
                        if len(cells_written) < 100:
                            cells_written.append({
                                "cell": f"{get_column_letter(col_idx)}{target_row}",
                                "row": target_row,
                                "column": col_label,
                                "value": val,
                            })
            else:
                next_row = _find_next_empty_row(ws)
                for row in rows:
                    if not isinstance(row, (list, tuple)):
                        raise ValueError("Each item in rows must be a list of cell values.")
                    target_row = next_row
                    next_row += 1
                    row_numbers.append(target_row)
                    for col_idx, raw_val in enumerate(row, start=1):
                        val = _coerce_cell_value(raw_val)
                        ws.cell(row=target_row, column=col_idx, value=val)
                        if len(cells_written) < 100:
                            col_label = (
                                headers[col_idx - 1]
                                if col_idx <= len(headers) and headers[col_idx - 1]
                                else get_column_letter(col_idx)
                            )
                            cells_written.append({
                                "cell": f"{get_column_letter(col_idx)}{target_row}",
                                "row": target_row,
                                "column": col_label,
                                "value": val,
                            })

            tmp_target = target.with_name(f".{target.stem}.brady_tmp{target.suffix}")
            try:
                wb.save(str(tmp_target))
                tmp_target.replace(target)
            except PermissionError as err:
                try:
                    tmp_target.unlink(missing_ok=True)
                except OSError:
                    pass
                raise PermissionError(
                    f"Cannot save '{target.name}' because it appears to be open in Excel or locked. Close it and retry."
                ) from err
            return {
                "path": str(target),
                "sheet": ws.title,
                "headers": [h for h in headers if h],
                "appended_rows": len(rows),
                "row_numbers": row_numbers,
                "total_rows": ws.max_row,
                "cells_written": cells_written,
            }
        finally:
            wb.close()

    def write_excel_cells(
        self,
        path: str,
        updates: list[dict[str, Any]],
        sheet_name: str | None = None,
        create_missing_columns: bool = False,
    ) -> dict[str, Any]:
        """
        Write or update specific Excel cells by exact A1 coordinate (e.g. {'cell': 'D3', 'value': 'Paid'})
        or by row + column header/letter (e.g. {'row': 3, 'column': 'Status', 'value': 'Paid'}).
        """
        if not isinstance(updates, list) or not (1 <= len(updates) <= 500):
            raise ValueError("updates must contain between 1 and 500 cell update objects.")
        target = self.file_toolkit.resolve_safe_path(path)
        if target.suffix.lower() != ".xlsx":
            raise ValueError("Only .xlsx workbooks are supported for write_excel_cells.")

        import openpyxl
        from openpyxl.utils import column_index_from_string, get_column_letter

        if target.exists():
            wb = openpyxl.load_workbook(str(target))
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            wb = openpyxl.Workbook()

        try:
            clean_sheet = sheet_name.strip() if isinstance(sheet_name, str) and sheet_name.strip() else None
            if clean_sheet:
                if clean_sheet not in wb.sheetnames:
                    raise ValueError(
                        f"Sheet '{clean_sheet}' not found in '{target.name}'. Available sheets: {wb.sheetnames}."
                    )
                ws = wb[clean_sheet]
            else:
                ws = wb.active

            headers, header_map = _read_header_map(ws)
            cells_written: list[dict[str, Any]] = []

            for entry in updates:
                if not isinstance(entry, dict):
                    raise ValueError("Each cell update must be an object with 'cell' or ('row' and 'column').")
                val = _coerce_cell_value(entry.get("value"))
                cell_ref = str(entry.get("cell") or "").strip()
                if cell_ref:
                    m = _CELL_REF_RE.fullmatch(cell_ref)
                    if not m:
                        raise ValueError(f"Invalid Excel cell reference '{cell_ref}'. Expected e.g. 'B2' or 'D10'.")
                    col_idx = column_index_from_string(m.group(1).upper())
                    row_idx = int(m.group(2))
                    if col_idx > 16384 or row_idx > 1048576:
                        raise ValueError(f"Cell reference '{cell_ref}' is out of Excel bounds.")
                    col_label = (
                        headers[col_idx - 1]
                        if col_idx <= len(headers) and headers[col_idx - 1]
                        else get_column_letter(col_idx)
                    )
                else:
                    row_raw = entry.get("row")
                    if isinstance(row_raw, bool) or not isinstance(row_raw, int) or row_raw < 1 or row_raw > 1048576:
                        raise ValueError("row must be an integer >= 1 when 'cell' is omitted.")
                    row_idx = row_raw
                    col_spec = entry.get("column")
                    if col_spec is None or (isinstance(col_spec, str) and not col_spec.strip()):
                        raise ValueError("column (header name or letter) is required when 'cell' is omitted.")
                    col_idx, col_label = _resolve_excel_column(
                        ws,
                        col_spec,
                        header_map,
                        headers,
                        allow_create=bool(create_missing_columns),
                    )

                ws.cell(row=row_idx, column=col_idx, value=val)
                if len(cells_written) < 100:
                    cells_written.append({
                        "cell": f"{get_column_letter(col_idx)}{row_idx}",
                        "row": row_idx,
                        "column": col_label,
                        "value": val,
                    })

            wb.save(str(target))
            return {
                "path": str(target),
                "sheet": ws.title,
                "headers": [h for h in headers if h],
                "updated_count": len(updates),
                "cells_written": cells_written,
            }
        finally:
            wb.close()

    def create_slide_table(
        self,
        path: str,
        title: str,
        headers: list[str],
        rows: list[list[Any]],
    ) -> dict[str, Any]:
        """Add a presentation slide with a clean comparison table into a .pptx deck."""
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Slide title cannot be empty.")
        if not isinstance(headers, list) or not (1 <= len(headers) <= 12):
            raise ValueError("headers must contain 1 to 12 column names.")
        if not isinstance(rows, list) or len(rows) > 30:
            raise ValueError("rows must be a list of up to 30 data rows.")

        target = self.file_toolkit.resolve_safe_path(path)
        if target.suffix.lower() != ".pptx":
            raise ValueError("Only .pptx presentations are supported for create_slide_table.")

        from pptx import Presentation
        from pptx.util import Inches, Pt

        if target.exists():
            prs = Presentation(str(target))
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            prs = Presentation()

        layout = prs.slide_layouts[5] if len(prs.slide_layouts) > 5 else prs.slide_layouts[-1]
        slide = prs.slides.add_slide(layout)
        if slide.shapes.title is not None:
            slide.shapes.title.text = title.strip()

        n_rows = 1 + len(rows)
        n_cols = len(headers)
        table_shape = slide.shapes.add_table(
            n_rows,
            n_cols,
            Inches(0.6),
            Inches(1.5),
            Inches(8.8),
            Inches(min(5.2, 0.55 * n_rows + 0.3)),
        )
        table = table_shape.table
        for col_idx, col_name in enumerate(headers):
            cell = table.cell(0, col_idx)
            cell.text = str(col_name)
            for p in cell.text_frame.paragraphs:
                for run in p.runs:
                    run.font.bold = True
                    run.font.size = Pt(12)

        for r_idx, row in enumerate(rows, start=1):
            for c_idx in range(n_cols):
                val = row[c_idx] if isinstance(row, (list, tuple)) and c_idx < len(row) else ""
                cell = table.cell(r_idx, c_idx)
                cell.text = "" if val is None else str(val)
                for p in cell.text_frame.paragraphs:
                    for run in p.runs:
                        run.font.size = Pt(11)

        prs.save(str(target))
        return {
            "path": str(target),
            "slide_number": len(prs.slides),
            "title": title.strip(),
            "rows_written": len(rows),
            "cols_written": n_cols,
        }

    def append_docx_notes(
        self,
        path: str,
        heading: str,
        bullets: list[str],
    ) -> dict[str, Any]:
        """Append a heading and bullet list cleanly into a permitted .docx Word document."""
        if not isinstance(heading, str) or not heading.strip():
            raise ValueError("heading cannot be empty.")
        if not isinstance(bullets, list) or not (1 <= len(bullets) <= 50):
            raise ValueError("bullets must list between 1 and 50 non-empty items.")

        target = self.file_toolkit.resolve_safe_path(path)
        if target.suffix.lower() != ".docx":
            raise ValueError("Only .docx documents are supported for append_docx_notes.")

        import docx

        if target.exists():
            doc = docx.Document(str(target))
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            doc = docx.Document()

        doc.add_heading(heading.strip(), level=2)
        added = 0
        for item in bullets:
            clean = str(item or "").strip()
            if clean:
                doc.add_paragraph(clean, style="List Bullet")
                added += 1
        doc.save(str(target))
        return {
            "path": str(target),
            "heading": heading.strip(),
            "bullets_added": added,
        }
