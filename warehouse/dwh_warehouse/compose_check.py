"""Kiểm tra Compose_File (``docker-compose.yml``) mà không chạy ``docker``.

(Req 20.1, 20.2, 20.3, 20.5; design mục 12, D20.)

- ``parse_compose_text(text)`` chỉ dùng ``yaml.safe_load`` (không dựng object Python tùy ý).
- ``check_compose(doc, example_vars)`` là hàm thuần: nhận kết quả ``yaml.safe_load`` và tập tên
  biến có trong ``.env.example`` (sau bước append), trả danh sách ``ComposeFinding``.
- ``example_var_names(text)`` lấy tên biến của ``.env.example`` theo đúng quy tắc của
  ``appenders.plan_env_example`` (so theo tên trước ``=``).

Mã finding:

=========================  =====================================================================
``SERVICE_MISSING``        Thiếu ``services.postgres_dwh`` hoặc ``services.pgadmin`` (hoặc service
                           không phải mapping, hoặc tài liệu/``services`` không phải mapping).
``IMAGE_NOT_PINNED``       Một service không có ``image`` dạng chuỗi có tag; tag là ``latest``,
                           chứa biến ``$``, hoặc sai cú pháp tag. Với ``postgres_dwh``: repository
                           phải là ``postgres`` (hoặc ``.../postgres``) và tag bắt đầu bằng ``16.``.
``PORT_NOT_LOOPBACK``      Một phần tử ``ports`` (dạng ngắn hoặc dạng dài) không có IP host là IP
                           literal loopback; service dùng ``network_mode: host``; ``postgres_dwh``
                           không có đúng một ánh xạ ``127.0.0.1:5433:5432``; ``pgadmin`` không có
                           ánh xạ cổng nào.
``VOLUME_NOT_NAMED``       ``postgres_dwh`` không gắn một named volume (khai báo ở ``volumes:`` cấp
                           cao nhất) vào ``/var/lib/postgresql/data``, hoặc gắn bind mount/anonymous
                           volume vào đường dẫn đó.
``ENV_NOT_VARIABLE``       ``POSTGRES_DB``, ``POSTGRES_USER``, ``POSTGRES_PASSWORD`` (``postgres_dwh``),
                           ``PGADMIN_DEFAULT_EMAIL``, ``PGADMIN_DEFAULT_PASSWORD`` (``pgadmin``) thiếu
                           hoặc có giá trị khác dạng ``${TÊN}`` thuần.
``ENV_VAR_NOT_IN_EXAMPLE`` Một biến được tham chiếu (``${TÊN...}`` hoặc ``$TÊN``, bỏ qua ``$$``) ở bất
                           kỳ giá trị nào của file không có trong ``.env.example``.
=========================  =====================================================================

``ComposeFinding.detail`` không bao giờ chứa giá trị của biến môi trường, IP hay chuỗi cổng;
chỉ chứa mô tả quy tắc và tên biến (tên biến không phải Secret).
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Iterable, Iterator

from .appenders import _env_names

__all__ = [
    "COMPOSE_CODES",
    "ComposeFinding",
    "ComposeParseError",
    "ENV_VAR_REF_RE",
    "PGADMIN_SERVICE",
    "POSTGRES_DATA_PATH",
    "POSTGRES_PORT_MAPPING",
    "POSTGRES_SERVICE",
    "REQUIRED_ENV",
    "REQUIRED_SERVICES",
    "check_compose",
    "example_var_names",
    "parse_compose_text",
    "referenced_variables",
]

POSTGRES_SERVICE = "postgres_dwh"
PGADMIN_SERVICE = "pgadmin"
REQUIRED_SERVICES: tuple[str, ...] = (POSTGRES_SERVICE, PGADMIN_SERVICE)

POSTGRES_REPOSITORY = "postgres"
POSTGRES_MAJOR_TAG_PREFIX = "16."
POSTGRES_DATA_PATH = "/var/lib/postgresql/data"
# (host_ip, published, target) bắt buộc cho postgres_dwh, giao thức tcp hoặc bỏ trống.
POSTGRES_PORT_MAPPING: tuple[str, str, str] = ("127.0.0.1", "5433", "5432")

REQUIRED_ENV: dict[str, tuple[str, ...]] = {
    POSTGRES_SERVICE: ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"),
    PGADMIN_SERVICE: ("PGADMIN_DEFAULT_EMAIL", "PGADMIN_DEFAULT_PASSWORD"),
}

COMPOSE_CODES: tuple[str, ...] = (
    "SERVICE_MISSING",
    "IMAGE_NOT_PINNED",
    "PORT_NOT_LOOPBACK",
    "VOLUME_NOT_NAMED",
    "ENV_NOT_VARIABLE",
    "ENV_VAR_NOT_IN_EXAMPLE",
)

# Giá trị đúng dạng tham chiếu biến thuần (cùng regex với D19).
ENV_VAR_REF_RE = re.compile(r"^\$\{[A-Z_][A-Z0-9_]*\}$")

# Tag Docker: [A-Za-z0-9_][A-Za-z0-9_.-]{0,127}
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass(frozen=True, order=True)
class ComposeFinding:
    """Một vi phạm của Compose_File.

    ``service``: tên service liên quan (``""`` cho cấp tài liệu); ``key``: đường dẫn trong YAML,
    ví dụ ``services.postgres_dwh.ports[0]``; ``detail``: mô tả, không chứa giá trị.
    """

    code: str
    service: str
    key: str
    detail: str


class ComposeParseError(ValueError):
    """Compose_File không phải YAML hợp lệ. ``line``/``column`` 1-based nếu PyYAML cung cấp."""

    def __init__(self, message: str, line: int | None = None, column: int | None = None) -> None:
        super().__init__(message)
        self.line = line
        self.column = column


# ---------------------------------------------------------------------------
# Đọc YAML và .env.example
# ---------------------------------------------------------------------------


def parse_compose_text(text: str) -> object:
    """``yaml.safe_load(text)``; lỗi YAML → ``ComposeParseError`` kèm dòng/cột (không kèm nội dung)."""
    import yaml  # pyyaml==6.0.2; import muộn để check_compose thuần không phụ thuộc yaml

    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else None
        column = mark.column + 1 if mark is not None else None
        problem = getattr(exc, "problem", None) or type(exc).__name__
        raise ComposeParseError(f"YAML không hợp lệ: {problem}", line, column) from None


def example_var_names(text: str) -> frozenset[str]:
    """Tên biến (không phải comment) của nội dung ``.env.example``; cùng quy tắc với appenders."""
    return frozenset(_env_names(text))


# ---------------------------------------------------------------------------
# Hàm thuần hỗ trợ
# ---------------------------------------------------------------------------


def _is_loopback_ip(value: object) -> bool:
    if not isinstance(value, str):
        return False
    host = value.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _iter_strings(node: object, path: str) -> Iterator[tuple[str, str]]:
    """Duyệt mọi giá trị chuỗi (không duyệt khóa) của cây YAML, kèm đường dẫn."""
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _iter_strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _iter_strings(v, f"{path}[{i}]")


def referenced_variables(value: str) -> list[str]:
    """Tên biến được nội suy trong một giá trị Compose (thuần).

    Nhận ``${TÊN}``, ``${TÊN:-x}``, ``${TÊN-x}``, ``${TÊN:?x}``, ``${TÊN?x}``, ``${TÊN:+x}`` và
    ``$TÊN``. ``$$`` là ký tự ``$`` thoát, không phải tham chiếu. Trả theo thứ tự xuất hiện.
    """
    names: list[str] = []
    i, n = 0, len(value)
    while i < n:
        if value[i] != "$":
            i += 1
            continue
        if i + 1 < n and value[i + 1] == "$":
            i += 2
            continue
        if i + 1 < n and value[i + 1] == "{":
            m = _VAR_NAME_RE.match(value, i + 2)
            if m:
                names.append(m.group(0))
                i = m.end()
                continue
            i += 2
            continue
        m = _VAR_NAME_RE.match(value, i + 1)
        if m:
            names.append(m.group(0))
            i = m.end()
            continue
        i += 1
    return names


def _split_image(image: str) -> tuple[str, str | None]:
    """``(repository, tag)``; bỏ digest ``@...``; tag là phần sau ``:`` cuối cùng nằm sau ``/`` cuối."""
    ref = image.split("@", 1)[0]
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    if colon > slash:
        return ref[:colon], ref[colon + 1:]
    return ref, None


@dataclass(frozen=True)
class _Port:
    host_ip: str | None
    published: str | None
    target: str | None
    protocol: str | None
    valid: bool


def _parse_port(entry: object) -> _Port:
    if isinstance(entry, bool):
        return _Port(None, None, None, None, False)
    if isinstance(entry, int):
        # Chỉ cổng container: Docker publish ra cổng ngẫu nhiên trên mọi địa chỉ.
        return _Port(None, None, str(entry), None, True)
    if isinstance(entry, str):
        spec = entry.strip()
        protocol = None
        if "/" in spec:
            spec, protocol = spec.rsplit("/", 1)
        if spec.startswith("["):
            end = spec.find("]")
            if end < 0 or spec[end + 1:end + 2] != ":":
                return _Port(None, None, None, protocol, False)
            host_ip = spec[1:end]
            rest = spec[end + 2:].split(":")
            if len(rest) != 2:
                return _Port(host_ip, None, None, protocol, False)
            return _Port(host_ip, rest[0], rest[1], protocol, True)
        parts = spec.rsplit(":", 2)
        if len(parts) == 3:
            return _Port(parts[0], parts[1], parts[2], protocol, True)
        if len(parts) == 2:
            return _Port(None, parts[0], parts[1], protocol, True)
        return _Port(None, None, parts[0], protocol, True)
    if isinstance(entry, dict):
        def _s(v: object) -> str | None:
            if v is None or isinstance(v, bool):
                return None
            return str(v)
        host_ip = entry.get("host_ip")
        return _Port(
            host_ip if isinstance(host_ip, str) else None,
            _s(entry.get("published")),
            _s(entry.get("target")),
            _s(entry.get("protocol")),
            True,
        )
    return _Port(None, None, None, None, False)


def _env_mapping(env: object) -> dict[str, object] | None:
    """``environment`` dạng mapping hoặc danh sách ``KEY=VALUE`` → dict; sai dạng → ``None``."""
    if env is None:
        return {}
    if isinstance(env, dict):
        return {str(k): v for k, v in env.items()}
    if isinstance(env, list):
        out: dict[str, object] = {}
        for item in env:
            if not isinstance(item, str):
                return None
            key, sep, value = item.partition("=")
            out[key.strip()] = value if sep else None
        return out
    return None


def _named_volume_source(entry: object) -> tuple[str | None, str | None, str | None]:
    """``(kind, source, target)`` của một phần tử ``volumes`` của service.

    ``kind`` ∈ {``volume``, ``bind``, ``anonymous``, ``other``, ``None`` (sai dạng)}.
    """
    if isinstance(entry, str):
        spec = entry.strip()
        if _WINDOWS_DRIVE_RE.match(spec):
            # C:\x:/target[:mode] → bind
            rest = spec[2:]
            parts = rest.split(":")
            target = parts[1] if len(parts) >= 2 else None
            return "bind", spec[:2] + parts[0], target
        parts = spec.split(":")
        if len(parts) == 1:
            return "anonymous", None, parts[0]
        source, target = parts[0], parts[1]
        if source.startswith((".", "/", "~", "\\", "$")) or not _VOLUME_NAME_RE.match(source):
            return "bind", source, target
        return "volume", source, target
    if isinstance(entry, dict):
        kind = entry.get("type")
        source = entry.get("source")
        target = entry.get("target")
        target = target if isinstance(target, str) else None
        if kind == "volume":
            if isinstance(source, str) and source:
                return "volume", source, target
            return "anonymous", None, target
        if isinstance(kind, str):
            return ("bind" if kind == "bind" else "other"), source if isinstance(source, str) else None, target
        return None, None, target
    return None, None, None


def _norm_path(p: str | None) -> str | None:
    if p is None:
        return None
    p = p.strip()
    return p.rstrip("/") or "/"


# ---------------------------------------------------------------------------
# Từng quy tắc
# ---------------------------------------------------------------------------


def _check_image(name: str, svc: dict) -> list[ComposeFinding]:
    key = f"services.{name}.image"
    image = svc.get("image")
    if not isinstance(image, str) or not image.strip():
        return [ComposeFinding("IMAGE_NOT_PINNED", name, key, "service không có image dạng chuỗi")]
    repo, tag = _split_image(image.strip())
    if tag is None:
        return [ComposeFinding("IMAGE_NOT_PINNED", name, key, "image không có tag")]
    if "$" in image:
        return [ComposeFinding("IMAGE_NOT_PINNED", name, key, "image chứa biến, không cố định")]
    if not _TAG_RE.match(tag):
        return [ComposeFinding("IMAGE_NOT_PINNED", name, key, "tag sai cú pháp")]
    if tag.lower() == "latest":
        return [ComposeFinding("IMAGE_NOT_PINNED", name, key, "tag latest không cố định")]
    if name == POSTGRES_SERVICE:
        if repo.rsplit("/", 1)[-1] != POSTGRES_REPOSITORY:
            return [ComposeFinding("IMAGE_NOT_PINNED", name, key, "image không phải PostgreSQL")]
        if not tag.startswith(POSTGRES_MAJOR_TAG_PREFIX):
            return [ComposeFinding("IMAGE_NOT_PINNED", name, key, "tag không thuộc PostgreSQL major 16")]
    return []


def _check_ports(name: str, svc: dict) -> list[ComposeFinding]:
    findings: list[ComposeFinding] = []
    base = f"services.{name}"
    if svc.get("network_mode") == "host":
        findings.append(ComposeFinding("PORT_NOT_LOOPBACK", name, f"{base}.network_mode",
                                       "network_mode host bỏ qua ánh xạ cổng loopback"))
    ports = svc.get("ports")
    if ports is None:
        ports_list: list = []
    elif isinstance(ports, list):
        ports_list = ports
    else:
        findings.append(ComposeFinding("PORT_NOT_LOOPBACK", name, f"{base}.ports", "ports không phải danh sách"))
        ports_list = []

    parsed: list[_Port] = []
    for i, entry in enumerate(ports_list):
        p = _parse_port(entry)
        parsed.append(p)
        if not p.valid:
            findings.append(ComposeFinding("PORT_NOT_LOOPBACK", name, f"{base}.ports[{i}]",
                                           "ánh xạ cổng sai dạng"))
        elif not _is_loopback_ip(p.host_ip):
            findings.append(ComposeFinding("PORT_NOT_LOOPBACK", name, f"{base}.ports[{i}]",
                                           "ánh xạ cổng không gắn với IP loopback"))

    if name == POSTGRES_SERVICE:
        host_ip, published, target = POSTGRES_PORT_MAPPING
        exact = (
            len(parsed) == 1
            and parsed[0].valid
            and parsed[0].host_ip == host_ip
            and parsed[0].published == published
            and parsed[0].target == target
            and parsed[0].protocol in (None, "tcp")
        )
        if not exact:
            findings.append(ComposeFinding("PORT_NOT_LOOPBACK", name, f"{base}.ports",
                                           "cần đúng một ánh xạ loopback 5433 -> 5432"))
    elif name == PGADMIN_SERVICE and not parsed:
        findings.append(ComposeFinding("PORT_NOT_LOOPBACK", name, f"{base}.ports",
                                       "pgadmin không có ánh xạ cổng trên loopback"))
    return findings


def _check_postgres_volume(svc: dict, top_volumes: object) -> list[ComposeFinding]:
    name = POSTGRES_SERVICE
    key = f"services.{name}.volumes"
    declared = set(top_volumes.keys()) if isinstance(top_volumes, dict) else set()
    vols = svc.get("volumes")
    entries = vols if isinstance(vols, list) else []
    named_ok = False
    bad_mount = False
    for entry in entries:
        kind, source, target = _named_volume_source(entry)
        if _norm_path(target) != POSTGRES_DATA_PATH:
            continue
        if kind == "volume" and source in declared:
            named_ok = True
        else:
            bad_mount = True
    if bad_mount:
        return [ComposeFinding("VOLUME_NOT_NAMED", name, key,
                               "đường dẫn dữ liệu được gắn bằng mount không phải named volume")]
    if not named_ok:
        return [ComposeFinding("VOLUME_NOT_NAMED", name, key,
                               "thiếu named volume khai báo ở volumes cấp cao nhất cho đường dẫn dữ liệu")]
    return []


def _check_env(name: str, svc: dict) -> list[ComposeFinding]:
    findings: list[ComposeFinding] = []
    env = _env_mapping(svc.get("environment"))
    base = f"services.{name}.environment"
    if env is None:
        return [ComposeFinding("ENV_NOT_VARIABLE", name, f"{base}.{k}", "environment sai dạng")
                for k in REQUIRED_ENV[name]]
    for k in REQUIRED_ENV[name]:
        value = env.get(k)
        if k not in env:
            findings.append(ComposeFinding("ENV_NOT_VARIABLE", name, f"{base}.{k}", "thiếu biến môi trường"))
        elif not (isinstance(value, str) and ENV_VAR_REF_RE.match(value)):
            findings.append(ComposeFinding("ENV_NOT_VARIABLE", name, f"{base}.{k}",
                                           "giá trị không đúng dạng ${TÊN}"))
    return findings


def _check_example(doc: object, example_vars: frozenset[str]) -> list[ComposeFinding]:
    findings: list[ComposeFinding] = []
    seen: set[str] = set()
    for path, value in _iter_strings(doc, ""):
        for var in referenced_variables(value):
            if var in example_vars or var in seen:
                continue
            seen.add(var)
            parts = path.split(".")
            service = parts[1].split("[", 1)[0] if len(parts) > 1 and parts[0] == "services" else ""
            findings.append(ComposeFinding("ENV_VAR_NOT_IN_EXAMPLE", service, path,
                                           f"biến {var} không có trong .env.example"))
    return findings


# ---------------------------------------------------------------------------
# API chính
# ---------------------------------------------------------------------------


def check_compose(doc: object, example_vars: Iterable[str]) -> list[ComposeFinding]:
    """Kiểm tra Compose_File đã ``yaml.safe_load`` (thuần, không chạy ``docker``).

    ``example_vars``: tên biến có trong ``.env.example`` sau bước append. Trả danh sách finding
    đã sắp xếp; rỗng nghĩa là đạt.
    """
    examples = frozenset(example_vars)
    findings: list[ComposeFinding] = []

    services = doc.get("services") if isinstance(doc, dict) else None
    if not isinstance(services, dict):
        findings.extend(ComposeFinding("SERVICE_MISSING", n, f"services.{n}", "thiếu service")
                        for n in REQUIRED_SERVICES)
        findings.extend(_check_example(doc, examples))
        return sorted(findings)

    for n in REQUIRED_SERVICES:
        if not isinstance(services.get(n), dict):
            findings.append(ComposeFinding("SERVICE_MISSING", n, f"services.{n}", "thiếu service"))

    for n, svc in services.items():
        if not isinstance(svc, dict):
            continue
        name = str(n)
        findings.extend(_check_image(name, svc))
        findings.extend(_check_ports(name, svc))
        if name in REQUIRED_ENV:
            findings.extend(_check_env(name, svc))
        if name == POSTGRES_SERVICE:
            findings.extend(_check_postgres_volume(svc, doc.get("volumes")))

    findings.extend(_check_example(doc, examples))
    return sorted(findings)
