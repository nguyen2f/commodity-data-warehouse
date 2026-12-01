"""Confirmed_Meanings_File: parse, render, template và áp dụng vào snapshot (CD-5).

File mặc định ``discovery/output/confirmed_meanings.json`` (Local_Only_Artifact) do
Data_Engineer tạo; module này chỉ đọc nội dung được truyền vào, không ghi file nào.

Định dạng (design, component 17)::

    {
      "format": "dwh-phase1-confirmed-meanings",
      "version": 1,
      "confirmed_by": "<tên hoặc mã Data_Engineer>",
      "confirmed_at": "2026-01-15",
      "columns": {
        "<table>.<column>": {
          "meaning": "<diễn giải nghiệp vụ>",
          "is_pii": false,
          "note": "<tùy chọn>",
          "confirmed_by": "<tùy chọn, ghi đè cấp file>",
          "confirmed_at": "<tùy chọn, YYYY-MM-DD hoặc ISO-8601>"
        }
      }
    }

Quy tắc validate (sai thì raise ``ConfirmedMeaningsError``; pipeline trả exit 2):
- ``format`` đúng chuỗi trên, ``version = 1``, ``columns`` là object; ``confirmed_by`` và
  ``confirmed_at`` cấp file bắt buộc (cấp cột ghi đè được).
- Khóa dạng ``<table>.<column>``, so khớp không phân biệt hoa thường; khóa trùng sau khi
  lower-case (hoặc trùng nguyên văn trong cùng object JSON) là lỗi.
- ``meaning`` là chuỗi; rỗng hoặc chỉ khoảng trắng nghĩa là "chưa điền".
- ``is_pii`` bắt buộc, kiểu boolean. ``confirmed_at`` parse được theo ISO-8601.
- Trường lạ bị bỏ qua và ghi vào cảnh báo.

Thông điệp lỗi chỉ gồm đường dẫn trong JSON và lý do; không bao giờ chứa giá trị
``meaning`` (hay bất kỳ giá trị nào do Data_Engineer điền).

Module thuần, không truy cập DB, không import ``connection``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date, datetime

from .models import (
    ColumnCodeMapping,
    ColumnInfo,
    ColumnMeaning,
    ConfirmedMeaningEntry,
    ConfirmedMeanings,
    DbSnapshot,
    NeedsConfirmationItem,
    RegenerationResult,
)
from .profiler import redact_pii

FORMAT_ID = "dwh-phase1-confirmed-meanings"
FORMAT_VERSION = 1

# Lý do PII khi Data_Engineer xác nhận một cột là PII (Req 13.5).
PII_REASON_CONFIRMED = "Data_Engineer xác nhận"

# Thông báo cố định cho cột có ``is_pii = false`` nhưng classifier đã đánh dấu PII (Req 13.8).
PII_UNSET_IGNORED_MESSAGE = (
    "giữ cờ PII; giá trị của cột chưa từng được thu thập; "
    "cần chạy lại khám phá (không dùng `--docs-only`) để thu thập"
)

# Placeholder mặc định của template (không phải giá trị hợp lệ: Data_Engineer phải điền).
TEMPLATE_CONFIRMED_BY = "<tên hoặc mã Data_Engineer>"
TEMPLATE_CONFIRMED_AT = "<YYYY-MM-DD>"

_TOP_FIELDS = ("format", "version", "confirmed_by", "confirmed_at", "columns")
_ENTRY_FIELDS = ("meaning", "is_pii", "note", "confirmed_by", "confirmed_at")


class ConfirmedMeaningsError(Exception):
    """Confirmed_Meanings_File sai định dạng. Thông điệp không chứa giá trị ``meaning``."""

    def __init__(self, path_in_json: str, reason: str) -> None:
        self.path_in_json = path_in_json
        self.reason = reason
        super().__init__(f"{path_in_json}: {reason}")


# ---------------------------------------------------------------------------
# Parse
# ---------------------------------------------------------------------------


class _JsonObject(dict):
    """Object JSON có ghi nhận khóa trùng nguyên văn (``json`` mặc định giữ khóa cuối)."""

    duplicate_keys: list[str]


def _pairs_hook(pairs: list[tuple[str, object]]) -> _JsonObject:
    obj = _JsonObject()
    obj.duplicate_keys = []
    for key, value in pairs:
        if key in obj and key not in obj.duplicate_keys:
            obj.duplicate_keys.append(key)
        obj[key] = value
    return obj


def _key_path(parent: str, key: str) -> str:
    return f"{parent}[{json.dumps(key, ensure_ascii=False)}]"


def _field_path(parent: str, name: str) -> str:
    return f"{parent}.{name}"


def _require_object(value: object, path: str) -> dict:
    if not isinstance(value, dict):
        raise ConfirmedMeaningsError(path, "phải là object JSON")
    dups = getattr(value, "duplicate_keys", None)
    if dups:
        raise ConfirmedMeaningsError(_key_path(path, dups[0]), "khóa bị lặp trong cùng object")
    return value


def _require_nonempty_str(value: object, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfirmedMeaningsError(path, "phải là chuỗi không rỗng")
    return value


def _is_iso8601(text: str) -> bool:
    try:
        date.fromisoformat(text)
        return True
    except ValueError:
        pass
    try:
        datetime.fromisoformat(text)
        return True
    except ValueError:
        return False


def _require_iso(value: object, path: str) -> str:
    text = _require_nonempty_str(value, path)
    if not _is_iso8601(text.strip()):
        raise ConfirmedMeaningsError(path, "không parse được theo ISO-8601 (YYYY-MM-DD hoặc ISO-8601)")
    return text


def _valid_column_key(key: str) -> bool:
    table, sep, column = key.partition(".")
    return bool(sep) and bool(table.strip()) and bool(column.strip())


def _warn_unknown(obj: dict, allowed: tuple[str, ...], path: str, warnings: list[str]) -> None:
    for name in obj:
        if name not in allowed:
            warnings.append(f"{_key_path(path, name)}: trường không được hỗ trợ, bị bỏ qua")


def parse(text: str) -> ConfirmedMeanings:
    """Parse và validate nội dung Confirmed_Meanings_File.

    Raise ``ConfirmedMeaningsError(path_in_json, reason)`` khi sai định dạng. Cảnh báo (trường
    lạ) nằm trong ``ConfirmedMeanings.warnings``.
    """
    try:
        data = json.loads(text, object_pairs_hook=_pairs_hook)
    except json.JSONDecodeError as exc:
        # Chỉ nêu vị trí, không trích nội dung.
        raise ConfirmedMeaningsError(
            "$", f"JSON không hợp lệ (dòng {exc.lineno}, cột {exc.colno})"
        ) from None

    root = _require_object(data, "$")
    warnings: list[str] = []
    _warn_unknown(root, _TOP_FIELDS, "$", warnings)

    for name in _TOP_FIELDS:
        if name not in root:
            raise ConfirmedMeaningsError(_field_path("$", name), "thiếu trường bắt buộc")

    if root["format"] != FORMAT_ID or not isinstance(root["format"], str):
        raise ConfirmedMeaningsError("$.format", f"phải bằng \"{FORMAT_ID}\"")
    version = root["version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != FORMAT_VERSION:
        raise ConfirmedMeaningsError("$.version", f"phải là số nguyên {FORMAT_VERSION}")

    file_by = _require_nonempty_str(root["confirmed_by"], "$.confirmed_by")
    file_at = _require_iso(root["confirmed_at"], "$.confirmed_at")

    columns_raw = _require_object(root["columns"], "$.columns")
    columns: dict[str, ConfirmedMeaningEntry] = {}
    original_key: dict[str, str] = {}
    for raw_key, raw_entry in columns_raw.items():
        path = _key_path("$.columns", raw_key)
        if not _valid_column_key(raw_key):
            raise ConfirmedMeaningsError(path, "khóa phải có dạng <table>.<column>")
        key = raw_key.lower()
        if key in original_key:
            raise ConfirmedMeaningsError(
                path,
                f"khóa trùng sau khi chuyển chữ thường với {json.dumps(original_key[key], ensure_ascii=False)}",
            )
        original_key[key] = raw_key

        entry = _require_object(raw_entry, path)
        _warn_unknown(entry, _ENTRY_FIELDS, path, warnings)

        if "meaning" not in entry:
            raise ConfirmedMeaningsError(_field_path(path, "meaning"), "thiếu trường bắt buộc")
        meaning = entry["meaning"]
        if not isinstance(meaning, str):
            raise ConfirmedMeaningsError(_field_path(path, "meaning"), "phải là chuỗi")

        if "is_pii" not in entry:
            raise ConfirmedMeaningsError(_field_path(path, "is_pii"), "thiếu trường bắt buộc")
        is_pii = entry["is_pii"]
        if not isinstance(is_pii, bool):
            raise ConfirmedMeaningsError(_field_path(path, "is_pii"), "phải là boolean true/false")

        note = entry.get("note")
        if note is not None and not isinstance(note, str):
            raise ConfirmedMeaningsError(_field_path(path, "note"), "phải là chuỗi hoặc null")

        by = file_by
        if "confirmed_by" in entry:
            by = _require_nonempty_str(entry["confirmed_by"], _field_path(path, "confirmed_by"))
        at = file_at
        if "confirmed_at" in entry:
            at = _require_iso(entry["confirmed_at"], _field_path(path, "confirmed_at"))

        columns[key] = ConfirmedMeaningEntry(
            meaning=meaning, is_pii=is_pii, note=note, confirmed_by=by, confirmed_at=at
        )

    return ConfirmedMeanings(
        version=version,
        confirmed_by=file_by,
        confirmed_at=file_at,
        columns=columns,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Render, template
# ---------------------------------------------------------------------------


def render(cm: ConfirmedMeanings) -> str:
    """Render thành văn bản JSON có thứ tự xác định (khóa cột sắp xếp).

    ``confirmed_by``/``confirmed_at`` cấp cột chỉ được ghi khi khác cấp file; ``note`` chỉ
    được ghi khi có giá trị. Nhờ vậy ``parse(render(cm)) == cm``.
    """
    columns: dict[str, dict[str, object]] = {}
    for key in sorted(cm.columns):
        e = cm.columns[key]
        item: dict[str, object] = {"meaning": e.meaning, "is_pii": e.is_pii}
        if e.note is not None:
            item["note"] = e.note
        if e.confirmed_by != cm.confirmed_by:
            item["confirmed_by"] = e.confirmed_by
        if e.confirmed_at != cm.confirmed_at:
            item["confirmed_at"] = e.confirmed_at
        columns[key] = item
    doc = {
        "format": FORMAT_ID,
        "version": cm.version,
        "confirmed_by": cm.confirmed_by,
        "confirmed_at": cm.confirmed_at,
        "columns": columns,
    }
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def _item_key(item: NeedsConfirmationItem | str) -> str:
    if isinstance(item, NeedsConfirmationItem):
        return f"{item.table}.{item.column}".lower()
    if isinstance(item, str):
        if not _valid_column_key(item):
            raise ValueError("khóa template phải có dạng <table>.<column>")
        return item.lower()
    raise TypeError(f"Không hỗ trợ phần tử kiểu {type(item).__name__}")


def build_template(
    items: Iterable[NeedsConfirmationItem | str],
    confirmed_by: str = TEMPLATE_CONFIRMED_BY,
    confirmed_at: str = TEMPLATE_CONFIRMED_AT,
) -> ConfirmedMeanings:
    """Template cho mọi Needs_Confirmation_Column: ``meaning = ""``, ``is_pii = false``.

    ``items`` là ``NeedsConfirmationItem`` hoặc khóa ``table.column``. Khóa được lower-case,
    bỏ trùng và sắp xếp. Giá trị mặc định ``confirmed_by``/``confirmed_at`` là placeholder,
    Data_Engineer điền khi sao chép template thành ``confirmed_meanings.json``.
    """
    keys = sorted({_item_key(i) for i in items})
    columns = {
        k: ConfirmedMeaningEntry(
            meaning="", is_pii=False, note=None, confirmed_by=confirmed_by, confirmed_at=confirmed_at
        )
        for k in keys
    }
    return ConfirmedMeanings(
        version=FORMAT_VERSION, confirmed_by=confirmed_by, confirmed_at=confirmed_at, columns=columns
    )


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def _column_index(snapshot: DbSnapshot) -> dict[str, list[tuple[str, ColumnInfo]]]:
    """``table.column`` (lower-case) -> [(tên bảng, cột)] của mọi Core_Tables trong snapshot."""
    index: dict[str, list[tuple[str, ColumnInfo]]] = {}
    for table_key in sorted(snapshot.core_tables):
        table = snapshot.core_tables[table_key]
        for col in table.columns:
            index.setdefault(f"{table.name}.{col.name}".lower(), []).append((table_key, col))
    return index


def apply(
    snapshot: DbSnapshot,
    cm: ConfirmedMeanings,
    column_codes: list[ColumnCodeMapping] | None = None,
) -> RegenerationResult:
    """Áp dụng Confirmed_Meanings_File lên ``snapshot`` (sửa tại chỗ) và trả kết quả.

    - Khóa không có bảng/cột tương ứng -> ``unknown_refs``; các khóa khác vẫn được áp dụng.
    - ``meaning`` không rỗng -> ``ColumnMeaning(source = DATA_ENGINEER)``, ``applied``;
      rỗng/chỉ khoảng trắng -> ``skipped_empty`` (cột giữ diễn giải hiện có).
    - ``is_pii = true`` -> cột thành PII_Column; xóa ``min``/``max``, ``most_common_vals``,
      ``observed_values`` (và giá trị quan sát trong ``column_codes`` nếu được truyền vào).
      Cột chưa từng là PII được ghi vào ``pii_added``.
    - ``is_pii = false`` cho cột đã là PII -> giữ cờ và lý do, ghi ``pii_unset_ignored`` và
      cảnh báo với ``PII_UNSET_IGNORED_MESSAGE``.

    Pipeline phải ghi lại ``ccp_snapshot.json`` đã redact trước khi docgen chạy (Req 13.5).
    """
    index = _column_index(snapshot)
    result = RegenerationResult(
        applied=[], skipped_empty=[], unknown_refs=[], pii_added=[],
        pii_unset_ignored=[], warnings=list(cm.warnings),
    )
    touched_tables: set[str] = set()

    for key in sorted(cm.columns):
        entry = cm.columns[key]
        targets = index.get(key.lower())
        if not targets:
            result.unknown_refs.append(key)
            continue

        if entry.meaning.strip():
            for _, col in targets:
                old_hint = col.meaning.hint if col.meaning is not None else None
                col.meaning = ColumnMeaning(
                    source="DATA_ENGINEER",
                    text=entry.meaning,
                    hint=old_hint,
                    # Như ``meanings.resolve``: thông tin không lấy từ CCP_DB nên không phải
                    # ``LIVE``; nguồn hiển thị là "Data_Engineer xác nhận".
                    source_tag="INFERRED",
                    confirmed_by=entry.confirmed_by,
                    confirmed_at=entry.confirmed_at,
                )
            result.applied.append(key)
        else:
            result.skipped_empty.append(key)

        if entry.is_pii:
            newly = False
            for table_key, col in targets:
                if not col.is_pii:
                    col.is_pii = True
                    col.pii_reason = PII_REASON_CONFIRMED
                    newly = True
                col.value_class = "PII"
                touched_tables.add(table_key)
            if newly:
                result.pii_added.append(key)
        elif any(col.is_pii for _, col in targets):
            # Req 13.8: không gỡ cờ PII của classifier.
            result.pii_unset_ignored.append(key)
            result.warnings.append(f"{key}: {PII_UNSET_IGNORED_MESSAGE}")

    for table_key in sorted(touched_tables):
        redact_pii(snapshot.core_tables[table_key])

    if column_codes is not None:
        redact_code_mappings(snapshot, column_codes)

    return result


def redact_code_mappings(snapshot: DbSnapshot, column_codes: list[ColumnCodeMapping]) -> list[str]:
    """Xóa ``observed_values``/``observed_unmapped`` của mapping trỏ tới cột PII; trả khóa đã xóa."""
    pii_keys = {
        f"{t.name}.{c.name}".lower()
        for t in snapshot.core_tables.values()
        for c in t.columns
        if c.is_pii
    }
    done: list[str] = []
    for m in column_codes:
        key = f"{m.table}.{m.column}".lower()
        if key in pii_keys:
            m.observed_values = None
            m.observed_unmapped = None
            done.append(key)
    return done
