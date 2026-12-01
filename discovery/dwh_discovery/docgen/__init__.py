"""Sinh 4 Discovery_Docs từ ``DiscoveryModel`` (design component 20; Req 14.2, 21.1).

``render_all(model)`` là hàm thuần: trả ``{tên file: nội dung Markdown}`` với đúng 4 key bằng
``artifact_writer.DOC_NAMES`` theo cùng thứ tự. Hàm không ghi file; pipeline ghi từng tài liệu
qua ``ArtifactWriter.write_doc`` (chỉ ``docs/<DOC_NAMES>``, không đụng ``docs/.gitkeep``).

Package không import ``psycopg2`` (dùng được ở chế độ ``--docs-only``). Các module renderer được
import trong ``render_all`` để ``import dwh_discovery.docgen.markdown`` không kéo theo chúng.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from ..artifact_writer import DOC_NAMES

if TYPE_CHECKING:
    from ..models import DiscoveryModel

__all__ = ["DOC_NAMES", "render_all"]


def _renderers() -> dict[str, Callable[["DiscoveryModel"], str]]:
    """``DOC_NAME`` của từng module renderer → hàm ``render``."""
    from . import data_dictionary_doc, discovery_doc, project_plan_doc, source_schema_doc

    modules = (discovery_doc, source_schema_doc, data_dictionary_doc, project_plan_doc)
    return {m.DOC_NAME: m.render for m in modules}


def render_all(model: "DiscoveryModel") -> dict[str, str]:
    """Nội dung 4 Discovery_Docs; key và thứ tự đúng bằng ``DOC_NAMES``.

    Raise ``RuntimeError`` nếu tập ``DOC_NAME`` của các renderer lệch khỏi ``DOC_NAMES``
    (lỗi cấu hình mã nguồn, không phụ thuộc dữ liệu).
    """
    renderers = _renderers()
    if set(renderers) != set(DOC_NAMES) or len(renderers) != len(DOC_NAMES):
        raise RuntimeError(
            f"renderer docgen {sorted(renderers)} không khớp DOC_NAMES {list(DOC_NAMES)}"
        )
    return {name: renderers[name](model) for name in DOC_NAMES}
