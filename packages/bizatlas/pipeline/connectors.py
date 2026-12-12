from __future__ import annotations

import csv
import json
import math
import os
import re
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol, cast, runtime_checkable
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

import httpx

from bizatlas.net.guard import OutboundURLRejected, validate_outbound_url
from bizatlas.pipeline.errors import (
    RetryableSourceError,
    SchemaDriftError,
    SourceError,
)
from bizatlas.pipeline.models import Page, PageRequest, RecordType
from bizatlas.pipeline.sources import SourceSpec

DEFAULT_UPDATED_FIELDS = (
    "updated_at",
    "updatedAt",
    "update_time",
    "modified_at",
    "change_time",
    "changeTime",
    "更新时间",
    "修改时间",
)
_RECORD_FIELDS = ("records", "items", "results", "data")
_MISSING = object()
_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "api-key",
        "apikey",
        "x-auth-token",
        "x-access-token",
    }
)
_DYNAMIC_HEADER = re.compile(r"\$\{[^}]+\}|\{\{[^}]+\}\}")


@runtime_checkable
class SourceConnector(Protocol):
    def read_page(self, request: PageRequest) -> Page:
        """读取一页原始记录。"""
        ...


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, bool) or value is None:
        return None

    dt: datetime
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min)
    elif isinstance(value, (int, float)):
        if float(value).is_integer() and re.fullmatch(r"\d{8}", str(int(value))):
            try:
                dt = datetime.strptime(str(int(value)), "%Y%m%d")
            except ValueError:
                return None
        else:
            parsed = _datetime_from_epoch(value)
            if parsed is None:
                return None
            dt = parsed
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"\d{8}", text):
            try:
                dt = datetime.strptime(text, "%Y%m%d")
            except ValueError:
                return None
        elif re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", text):
            parsed = _datetime_from_epoch(float(text))
            if parsed is None:
                return None
            dt = parsed
        else:
            chinese = re.fullmatch(
                r"(\d{4})年(\d{1,2})月(\d{1,2})日?(.*)", text
            )
            if chinese:
                year, month, day, tail = chinese.groups()
                text = f"{int(year):04d}-{int(month):02d}-{int(day):02d}{tail}"
                text = (
                    text.replace("时", ":")
                    .replace("分", ":")
                    .replace("秒", "")
                )
            elif re.match(r"^\d{4}/\d{1,2}/\d{1,2}", text):
                text = text.replace("/", "-")
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(text)
            except ValueError:
                return None
    else:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _datetime_from_epoch(value: int | float) -> datetime | None:
    try:
        number = float(value)
        if not math.isfinite(number):
            return None
        # 当代毫秒时间戳为 13 位，秒时间戳为 10 位。
        if abs(number) >= 100_000_000_000:
            number /= 1000
        return datetime.fromtimestamp(number, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def parse_timestamp(value: Any) -> str | None:
    """将常见时间表示转换为 UTC ISO；无法解析时返回 None。"""
    dt = _parse_datetime(value)
    return dt.isoformat() if dt is not None else None


def _field_names(fields: Iterable[str] | None) -> tuple[str, ...]:
    if fields is None:
        return DEFAULT_UPDATED_FIELDS
    if isinstance(fields, str):
        fields = (fields,)
    return tuple(dict.fromkeys(str(field) for field in fields if str(field).strip()))


def _record_datetime(
    record: dict[str, Any], fields: tuple[str, ...]
) -> datetime | None:
    for field in fields:
        if field not in record:
            continue
        parsed = _parse_datetime(record[field])
        if parsed is not None:
            return parsed
    return None


def records_watermark(
    records: Iterable[dict[str, Any]], fields: Iterable[str] | None = None
) -> str | None:
    """返回各记录有效更新时间的最大值，忽略无法解析的时间。"""
    names = _field_names(fields)
    values = [
        parsed
        for record in records
        if isinstance(record, dict)
        for parsed in (_record_datetime(record, names),)
        if parsed is not None
    ]
    return max(values).isoformat() if values else None


def _ensure_records(value: Any, *, context: str = "records") -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise SchemaDriftError(f"{context} 必须是列表")
    for index, record in enumerate(value):
        if not isinstance(record, dict):
            raise SchemaDriftError(f"{context}[{index}] 必须是对象")
    return cast(list[dict[str, Any]], value)


def _request_limit(request: PageRequest) -> int:
    if isinstance(request.limit, bool) or not isinstance(request.limit, int):
        raise SourceError("分页 limit 必须是正整数")
    if request.limit <= 0:
        raise SourceError("分页 limit 必须是正整数")
    return request.limit


def _decode_cursor(cursor: str | None, key: str, default: int = 0) -> int:
    if not cursor:
        return default
    try:
        value = json.loads(cursor)
    except (TypeError, json.JSONDecodeError) as exc:
        raise SchemaDriftError("分页游标不是有效 JSON") from exc
    if not isinstance(value, dict):
        raise SchemaDriftError("分页游标必须是 JSON 对象")
    position = value.get(key)
    if isinstance(position, bool) or not isinstance(position, int) or position < 0:
        raise SchemaDriftError(f"分页游标缺少非负整数 {key}")
    return position


def _encode_cursor(key: str, value: int) -> str:
    return json.dumps({key: value}, separators=(",", ":"))


def _window_bounds(request: PageRequest) -> tuple[datetime | None, datetime | None]:
    result: list[datetime | None] = []
    for name, raw in (("since", request.since), ("until", request.until)):
        if raw is None:
            result.append(None)
            continue
        parsed = _parse_datetime(raw)
        if parsed is None:
            raise SourceError(f"无法解析时间过滤条件 {name}")
        result.append(parsed)
    return result[0], result[1]


def _record_in_window(
    record: dict[str, Any],
    since: datetime | None,
    until: datetime | None,
    fields: tuple[str, ...],
) -> bool:
    """单条记录是否落在时间窗口内。时间缺失或损坏的交由质量层隔离，不在此丢弃。"""
    changed_at = _record_datetime(record, fields)
    if changed_at is None:
        return True
    if since is not None and changed_at < since:
        return False
    if until is not None and changed_at > until:
        return False
    return True


def _filter_records(
    records: list[dict[str, Any]],
    request: PageRequest,
    fields: tuple[str, ...],
) -> list[dict[str, Any]]:
    since, until = _window_bounds(request)
    if since is None and until is None:
        return records
    return [
        record for record in records if _record_in_window(record, since, until, fields)
    ]


def _options_for(spec: SourceSpec, record_type: str | RecordType) -> tuple[dict[str, Any], dict[str, Any]]:
    dataset = spec.dataset(record_type)
    nested = dataset.get("options") or {}
    if not isinstance(nested, dict):
        raise SchemaDriftError("dataset.options 必须是对象")
    options = dict(spec.options)
    options.update(nested)
    options.update({key: value for key, value in dataset.items() if key != "options"})
    return dataset, options


class _BaseConnector:
    def __init__(self, spec: SourceSpec, record_type: str | RecordType) -> None:
        self.spec = spec
        self.record_type = RecordType(record_type).value
        self.dataset, self.options = _options_for(spec, record_type)

    @property
    def _updated_fields(self) -> tuple[str, ...]:
        configured = self.options.get("updated_fields")
        if configured is None:
            custom: tuple[str, ...] = ()
        else:
            custom = _field_names(configured)
        return tuple(dict.fromkeys((*custom, *DEFAULT_UPDATED_FIELDS)))

    def _file_path(self) -> Path:
        raw_path = self.options.get("path")
        if raw_path is None or not str(raw_path).strip():
            raise SchemaDriftError(f"数据源 {self.spec.id} 未配置文件 path")
        path = Path(str(raw_path).strip())
        return path if path.is_absolute() else Path(self.spec.base_dir) / path

    def _filtered(
        self, records: list[dict[str, Any]], request: PageRequest
    ) -> list[dict[str, Any]]:
        return _filter_records(records, request, self._updated_fields)

    def _watermark(self, records: list[dict[str, Any]]) -> str | None:
        return records_watermark(records, self._updated_fields)


class JSONFileConnector(_BaseConnector):
    def _load_root(self) -> Any:
        path = self._file_path()
        try:
            with path.open(encoding="utf-8-sig") as file:
                return json.load(file)
        except FileNotFoundError as exc:
            raise RetryableSourceError(
                f"JSON 数据文件不存在: {path}", detail=str(exc)
            ) from exc
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise SchemaDriftError(f"JSON 数据文件无法解析: {path}") from exc
        except OSError as exc:
            raise RetryableSourceError(
                f"JSON 数据文件读取失败: {path}", detail=str(exc)
            ) from exc

    def _select_dataset(self, root: Any) -> Any:
        if isinstance(root, dict) and self.record_type in root:
            return root[self.record_type]
        return root

    def _normal_records(self, root: Any) -> list[dict[str, Any]]:
        data = self._select_dataset(root)
        if isinstance(data, list):
            return _ensure_records(data)
        if isinstance(data, dict):
            for key in _RECORD_FIELDS:
                if key in data:
                    return _ensure_records(data[key], context=key)
        raise SchemaDriftError("JSON 根结构必须包含记录列表")

    def _explicit_pages(self, root: Any) -> list[list[dict[str, Any]]] | None:
        data = self._select_dataset(root)
        if not isinstance(data, dict) or "pages" not in data:
            return None
        raw_pages = data["pages"]
        if not isinstance(raw_pages, list):
            raise SchemaDriftError("pages 必须是列表")
        pages: list[list[dict[str, Any]]] = []
        for index, page in enumerate(raw_pages):
            if not isinstance(page, dict):
                raise SchemaDriftError(f"pages[{index}] 必须是对象")
            for key in ("records", "items", "data"):
                if key in page:
                    pages.append(
                        _ensure_records(page[key], context=f"pages[{index}].{key}")
                    )
                    break
            else:
                raise SchemaDriftError(f"pages[{index}] 缺少记录列表")
        return pages

    def read_page(self, request: PageRequest) -> Page:
        limit = _request_limit(request)
        root = self._load_root()
        pages = self._explicit_pages(root)
        if pages is not None:
            number = _decode_cursor(request.cursor, "page")
            raw = pages[number] if number < len(pages) else []
            records = self._filtered(raw, request)
            next_cursor = (
                _encode_cursor("page", number + 1)
                if number + 1 < len(pages)
                else None
            )
            return Page(
                records=records,
                next_cursor=next_cursor,
                watermark=self._watermark(records),
            )

        all_records = self._filtered(self._normal_records(root), request)
        offset = _decode_cursor(request.cursor, "offset")
        records = all_records[offset : offset + limit]
        next_offset = offset + len(records)
        next_cursor = (
            _encode_cursor("offset", next_offset)
            if next_offset < len(all_records)
            else None
        )
        return Page(
            records=records,
            next_cursor=next_cursor,
            watermark=self._watermark(records),
        )


def _xml_local(tag: str) -> str:
    """去掉命名空间前缀，业务字段名不该被 {@uri} 污染。"""
    return tag.rsplit("}", 1)[-1]


def _xml_value(element: ET.Element) -> Any:
    children = list(element)
    text = (element.text or "").strip()
    if not children:
        attributes = {_xml_local(key): value for key, value in element.attrib.items()}
        if not attributes:
            return text
        if text:
            attributes["#text"] = text
        return attributes
    node: dict[str, Any] = {_xml_local(key): value for key, value in element.attrib.items()}
    for child in children:
        key = _xml_local(child.tag)
        value = _xml_value(child)
        if key in node:
            if not isinstance(node[key], list):
                node[key] = [node[key]]
            node[key].append(value)
        else:
            node[key] = value
    return node


_XML_ITEM_TAGS = frozenset({"record", "item", "entry", "row"})
_XML_CONTAINER_TAGS = frozenset({"records", "items", "entries", "rows", "data"})


def _xml_unwrap_records(value: Any) -> Any:
    """<records><record>…</record></records> 这类包裹摊平成列表。

    单条记录时同名子元素不会变成列表，这里统一成「一条也是列表」，结构不随条数变化。
    容器常带元数据（``<records total="2">``），所以不看「是否只有一个键」；但 ``data``
    这类键在业务文档里也可能是分节（``<data><company>…``），只有里面确实是记录项时才摊平。
    """
    if isinstance(value, list):
        return value
    if not isinstance(value, dict):
        return value
    for key, inner in value.items():
        tag = key.lower()
        if tag in _XML_ITEM_TAGS:
            if isinstance(inner, list):
                return inner
            if isinstance(inner, dict):
                return [inner]
        if tag in _XML_CONTAINER_TAGS:
            if isinstance(inner, list) and all(isinstance(item, dict) for item in inner):
                return inner
            if (
                isinstance(inner, dict)
                and inner
                and all(item.lower() in _XML_ITEM_TAGS for item in inner)
            ):
                return _xml_unwrap_records(inner)
    return value


_XML_WRAPPER_TAGS = frozenset({"data", "response", "result", "payload", "root", "body"})


def _xml_record_layout(path: Path) -> tuple[str, list[str]] | None:
    """读到第一条记录项就停，返回 (根标签, 记录项之前的祖先链)。

    只为了判断「这份文档能不能顺序读」，不读整份：一条记录都不存在的文档返回 None。
    """
    ancestors: list[str] = []
    root: str | None = None
    for event, elem in ET.iterparse(str(path), events=("start", "end")):
        tag = _xml_local(elem.tag).lower()
        if event == "start":
            root = tag if root is None else root
            ancestors.append(tag)
            continue
        ancestors.pop()
        if tag in _XML_ITEM_TAGS and root is not None:
            return root, list(ancestors)
    return None


def _xml_item_parents_within(path: Path, allowed: frozenset[str]) -> bool:
    """所有记录项是否都挂在 allowed 容器下。遇到第一个越界父标签就停。"""
    ancestors: list[str] = []
    for event, elem in ET.iterparse(str(path), events=("start", "end")):
        tag = _xml_local(elem.tag).lower()
        if event == "start":
            ancestors.append(tag)
            continue
        ancestors.pop()
        if tag not in _XML_ITEM_TAGS or any(
            name in _XML_ITEM_TAGS for name in ancestors[1:]
        ):
            continue
        parent = ancestors[-1] if ancestors else ""
        if parent not in allowed:
            return False
    return True


def _iter_xml_items(path: Path):
    """逐条产出记录项，产出即从树上摘掉，内存不随条数增长。

    只认「祖先里没有别的记录项」的那种条目，避免把记录内部嵌套的 ``<item>`` 当记录。
    """
    root_elem: ET.Element | None = None
    ancestors: list[str] = []
    since_clear = 0
    for event, elem in ET.iterparse(str(path), events=("start", "end")):
        tag = _xml_local(elem.tag).lower()
        if event == "start":
            if root_elem is None:
                root_elem = elem
            ancestors.append(tag)
            continue
        ancestors.pop()
        if tag in _XML_ITEM_TAGS and not any(
            name in _XML_ITEM_TAGS for name in ancestors[1:]
        ):
            yield _xml_value(elem)
            elem.clear()
            since_clear += 1
            if since_clear >= 500 and root_elem is not None:
                # 已产出的条目不必再挂在树上；清根即可让整棵树不随条数增长。
                root_elem.clear()
                since_clear = 0


def _xml_unwrap_document(mapping: Any) -> Any:
    """<response><data>…</data></response> 这类外层信封解掉，只留业务内容。

    但「data」本身也可能是记录列表键，所以只有它的值是对象（而非列表）时才当信封。
    """
    for _ in range(3):
        if not isinstance(mapping, dict) or len(mapping) != 1:
            break
        key, inner = next(iter(mapping.items()))
        if key.lower() in _XML_WRAPPER_TAGS and isinstance(inner, dict):
            mapping = inner
            continue
        break
    return mapping


class XMLFileConnector(JSONFileConnector):
    """XML 快照按 JSON 同构读入：子元素成字段，同名子元素成列表，属性并入字段。

    工商、涉诉、招投标数据常见 XML 交付，标准化环节本来就吃字符串，这里只做结构映射。

    记录型文档顺序流读（``iterparse`` 逐条吐、读完即丢），不再整份进内存：
    35 MB 快照整份解析峰值要多占 240–455 MB，且首屏要等全量解析完。分页游标是同
    「过滤后第几条」，同一次运行内复用打开的流，翻页近乎零成本；恢复时重扫到游标。
    结构不是「记录列表」的文档（多节混排、pages 分块）退回全量解析。
    """

    #: 回退全量解析时的文件上限。超过就明确报错，而不是静默吃掉内存。
    FULL_PARSE_LIMIT = 64 * 1024 * 1024

    def __init__(self, spec: SourceSpec, record_type: str | RecordType) -> None:
        super().__init__(spec, record_type)
        self._stream: Any = None
        self._stream_buffer: list[dict[str, Any]] = []
        self._stream_offset = 0
        self._stream_done = False
        self._stream_ok: bool | None = None
        # 同一页可能被重试（提交失败/游标冲突后重放）。流只能前进，所以把
        # 上一页原样留一份，请求的偏移与它相同就直接返回，不再推进流。
        self._last_page: tuple[int, list[dict[str, Any]], str | None, str | None] | None = None

    def _load_root(self) -> Any:
        path = self._file_path()
        size = path.stat().st_size if path.exists() else 0
        if size > self.FULL_PARSE_LIMIT:
            raise SchemaDriftError(
                f"XML 数据文件 {size // 1024 // 1024} MB 超出整份解析上限 "
                f"{self.FULL_PARSE_LIMIT // 1024 // 1024} MB，请转成 JSONL/CSV 分文件交付"
            )
        try:
            text = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError as exc:
            raise RetryableSourceError(
                f"XML 数据文件不存在: {path}", detail=str(exc)
            ) from exc
        except OSError as exc:
            raise RetryableSourceError(
                f"XML 数据文件读取失败: {path}", detail=str(exc)
            ) from exc
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise SchemaDriftError(f"XML 数据文件无法解析: {path}") from exc
        mapping = _xml_unwrap_document(_xml_unwrap_records(_xml_value(root)))
        if isinstance(mapping, dict):
            # 分节文档 <data><financial><item>…</item></financial></data>：每节内层也摊平
            for key, value in list(mapping.items()):
                mapping[key] = _xml_unwrap_records(value)
        return mapping

    # —— 顺序流读 ——

    def read_page(self, request: PageRequest) -> Page:
        path = self._file_path()
        if not path.exists():
            raise RetryableSourceError(f"XML 数据文件不存在: {path}", detail="missing file")
        if not self._can_stream(path):
            return super().read_page(request)
        limit = _request_limit(request)
        offset = _decode_cursor(request.cursor, "offset")
        if self._last_page and self._last_page[0] == offset:
            _, cached, cached_cursor, cached_watermark = self._last_page
            return Page(
                records=list(cached),
                next_cursor=cached_cursor,
                watermark=cached_watermark,
            )
        if self._stream is None or self._stream_offset != offset:
            self._restart_stream(path, offset, request)
        records = self._take(limit, request)
        # 游标推进到本页末尾：下一页偏移与流位置一致才复用打开的流，
        # 否则每页都会从头重扫（400 页 × 20 万条）。
        self._stream_offset = offset + len(records)
        next_cursor = (
            _encode_cursor("offset", offset + len(records))
            if records and (self._stream_buffer or not self._stream_done)
            else None
        )
        watermark = self._watermark(records)
        self._last_page = (offset, list(records), next_cursor, watermark)
        return Page(records=records, next_cursor=next_cursor, watermark=watermark)

    def _can_stream(self, path: Path) -> bool:
        if self._stream_ok is not None:
            return self._stream_ok
        try:
            layout = _xml_record_layout(path)
            if layout is None:
                self._stream_ok = False
                return False
            root, ancestors = layout
            middle = [
                name
                for name in ancestors
                if name != root and name not in _XML_WRAPPER_TAGS
            ]
            if not middle:
                # 记录项直接挂在根或根下的容器元素（<records><record>）：就是记录列表。
                self._stream_ok = True
            elif len(middle) == 1 and middle[0] == self.record_type.lower():
                # 单节文档（<data><financial><item>）：要确认没有并列的其它节，
                # 否则顺序读会把别的记录类型混进来。
                allowed = _XML_CONTAINER_TAGS | {self.record_type.lower()}
                self._stream_ok = _xml_item_parents_within(path, allowed)
            else:
                self._stream_ok = False
        except ET.ParseError as exc:
            raise SchemaDriftError(f"XML 数据文件无法解析: {path}") from exc
        return self._stream_ok

    def _restart_stream(self, path: Path, offset: int, request: PageRequest) -> None:
        self._close_stream()
        iterator = _iter_xml_items(path)
        since, until = _window_bounds(request)
        fields = self._updated_fields
        skipped = 0
        try:
            while skipped < offset:
                record = next(iterator, _MISSING)
                if record is _MISSING:
                    self._stream_done = True
                    break
                if _record_in_window(record, since, until, fields):
                    skipped += 1
        except ET.ParseError as exc:
            raise SchemaDriftError(f"XML 数据文件无法解析: {path}") from exc
        self._stream = iterator
        self._stream_offset = offset
        self._stream_buffer = []
        if self._stream_done:
            self._stream = None

    def _take(self, limit: int, request: PageRequest) -> list[dict[str, Any]]:
        since, until = _window_bounds(request)
        fields = self._updated_fields
        records = self._stream_buffer[:limit]
        del self._stream_buffer[: len(records)]
        while len(records) < limit and not self._stream_done:
            if self._stream is None:
                self._stream_done = True
                break
            try:
                record = next(self._stream, _MISSING)
            except ET.ParseError as exc:
                self._close_stream()
                raise SchemaDriftError(f"XML 数据文件无法解析: {self._file_path()}") from exc
            if record is _MISSING:
                self._stream_done = True
                self._stream = None
                break
            if _record_in_window(record, since, until, fields):
                records.append(record)
        if not self._stream_done:
            self._prefetch(request)
        return records

    def _prefetch(self, request: PageRequest) -> None:
        """多备一条：判断「还有没有下一页」时不推进游标，下一页直接从这里取。"""
        if self._stream_buffer or self._stream_done:
            return
        since, until = _window_bounds(request)
        fields = self._updated_fields
        while True:
            try:
                record = next(self._stream, _MISSING)
            except ET.ParseError as exc:
                self._close_stream()
                raise SchemaDriftError(f"XML 数据文件无法解析: {self._file_path()}") from exc
            if record is _MISSING:
                self._stream_done = True
                self._stream = None
                return
            if _record_in_window(record, since, until, fields):
                self._stream_buffer.append(record)
                return

    def _close_stream(self) -> None:
        close = getattr(self._stream, "close", None)
        if callable(close):
            close()
        self._stream = None
        self._stream_buffer = []
        self._stream_done = False
        self._stream_offset = 0


class CSVFileConnector(_BaseConnector):
    def _load_records(self) -> list[dict[str, Any]]:
        path = self._file_path()
        try:
            with path.open(encoding="utf-8-sig", newline="") as file:
                reader = csv.DictReader(file, strict=True)
                return _ensure_records(list(reader))
        except FileNotFoundError as exc:
            raise RetryableSourceError(
                f"CSV 数据文件不存在: {path}", detail=str(exc)
            ) from exc
        except (csv.Error, UnicodeError) as exc:
            raise SchemaDriftError(f"CSV 数据文件无法解析: {path}") from exc
        except OSError as exc:
            raise RetryableSourceError(
                f"CSV 数据文件读取失败: {path}", detail=str(exc)
            ) from exc

    def read_page(self, request: PageRequest) -> Page:
        limit = _request_limit(request)
        all_records = self._filtered(self._load_records(), request)
        offset = _decode_cursor(request.cursor, "offset")
        records = all_records[offset : offset + limit]
        next_offset = offset + len(records)
        next_cursor = (
            _encode_cursor("offset", next_offset)
            if next_offset < len(all_records)
            else None
        )
        return Page(
            records=records,
            next_cursor=next_cursor,
            watermark=self._watermark(records),
        )


def _extract_path(payload: Any, path: str) -> Any:
    if not path:
        return payload
    current = payload
    for part in path.split("."):
        if isinstance(current, dict):
            if part not in current:
                return _MISSING
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            if index >= len(current):
                return _MISSING
            current = current[index]
        else:
            return _MISSING
    return current


def _static_header_name(name: str) -> bool:
    lowered = name.strip().lower()
    return lowered in _SENSITIVE_HEADERS or any(
        marker in lowered
        for marker in ("token", "secret", "password", "credential", "api-key", "apikey")
    )


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _optional_bool(value: Any, *, name: str) -> bool | None:
    if value is _MISSING or value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no", ""}:
            return False
    raise SchemaDriftError(f"{name} 必须是布尔值")


def _optional_int(value: Any, *, name: str) -> int | None:
    if value is _MISSING or value is None or value == "":
        return None
    if isinstance(value, bool):
        raise SchemaDriftError(f"{name} 必须是非负整数")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"\+?\d+", value.strip()):
        parsed = int(value)
    else:
        raise SchemaDriftError(f"{name} 必须是非负整数")
    if parsed < 0:
        raise SchemaDriftError(f"{name} 必须是非负整数")
    return parsed


class HTTPJSONConnector(_BaseConnector):
    def __init__(
        self,
        spec: SourceSpec,
        record_type: str | RecordType,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(spec, record_type)
        self.transport = transport

    def _url(self) -> str:
        if self.options.get("path") is None or not str(self.options["path"]).strip():
            raise SchemaDriftError(f"数据源 {self.spec.id} 的 HTTP 数据集必须配置 path")
        endpoint = str(self.options.get("url") or self.options["path"]).strip()
        parts = urlsplit(endpoint)
        if parts.scheme or parts.netloc:
            return endpoint
        base_url = str(self.options.get("base_url") or "").strip()
        if not base_url:
            raise SchemaDriftError("相对 HTTP path 必须配置 options.base_url")
        return urljoin(base_url.rstrip("/") + "/", endpoint.lstrip("/"))

    def _timeout(self) -> float:
        raw = self.options.get(
            "timeout", self.options.get("timeout_seconds", self.spec.timeout_seconds)
        )
        try:
            timeout = float(raw)
        except (TypeError, ValueError) as exc:
            raise SourceError("HTTP timeout 必须是正数") from exc
        if not math.isfinite(timeout) or timeout <= 0:
            raise SourceError("HTTP timeout 必须是正数")
        return timeout

    def _headers(self) -> dict[str, str]:
        raw_headers = self.options.get("headers") or {}
        raw_secret_headers = self.options.get("headers_env") or {}
        if not isinstance(raw_headers, dict) or not isinstance(raw_secret_headers, dict):
            raise SourceError("headers 与 headers_env 必须是对象")

        headers: dict[str, str] = {}
        for raw_name, value in raw_headers.items():
            name = str(raw_name).strip()
            if not name or _static_header_name(name):
                raise SourceError("静态 headers 只允许非敏感公开请求头")
            if not isinstance(value, (str, int, float)) or isinstance(value, bool):
                raise SourceError(f"公开请求头 {name} 必须使用静态标量值")
            text = str(value)
            if _DYNAMIC_HEADER.search(text):
                raise SourceError(f"公开请求头 {name} 不得使用动态模板")
            headers[name] = text

        for raw_name, raw_env_name in raw_secret_headers.items():
            name = str(raw_name).strip()
            env_name = str(raw_env_name).strip()
            if not name or not env_name:
                raise SourceError("headers_env 必须映射请求头名称与环境变量名称")
            value = os.environ.get(env_name)
            if not value:
                raise SourceError(f"secret 请求头 {name} 对应的环境变量未配置")
            headers[name] = value
        return headers

    @staticmethod
    def _param(options: dict[str, Any], name: str, default: str) -> str:
        value = options.get(name, default)
        return "" if value is None else str(value).strip()

    def _query(self, request: PageRequest, pagination: str, limit: int) -> tuple[dict[str, Any], int]:
        params: dict[str, Any] = {}
        position = 0
        page_size_param = self._param(self.options, "page_size_param", "page_size")
        if pagination == "page":
            initial_page = 1
            raw_initial = self.options.get("initial_page", self.options.get("page_start", 1))
            if isinstance(raw_initial, bool):
                raise SourceError("initial_page 必须是非负整数")
            try:
                initial_page = int(raw_initial)
            except (TypeError, ValueError) as exc:
                raise SourceError("initial_page 必须是非负整数") from exc
            if initial_page < 0:
                raise SourceError("initial_page 必须是非负整数")
            position = _decode_cursor(request.cursor, "page", initial_page)
            page_param = self._param(self.options, "page_param", "page")
            if page_param:
                params[page_param] = position
            if page_size_param:
                params[page_size_param] = limit
        elif pagination == "offset":
            position = _decode_cursor(request.cursor, "offset")
            offset_param = self._param(self.options, "offset_param", "offset")
            if offset_param:
                params[offset_param] = position
            if page_size_param:
                params[page_size_param] = limit
        else:
            cursor_param = self._param(self.options, "cursor_param", "cursor")
            if request.cursor and cursor_param:
                params[cursor_param] = request.cursor
            if "page_size_param" in self.options and page_size_param:
                params[page_size_param] = limit

        for name, value in (("since", request.since), ("until", request.until)):
            param = self._param(self.options, f"{name}_param", name)
            if value is not None and param:
                params[param] = value
        return params, position

    def read_page(self, request: PageRequest) -> Page:
        limit = _request_limit(request)
        pagination = str(self.options.get("pagination", "page")).strip().lower()
        if pagination not in {"page", "offset", "cursor"}:
            raise SourceError("pagination 仅支持 page、offset、cursor")
        url = self._url()
        params, position = self._query(request, pagination, limit)
        try:
            validate_outbound_url(url)
        except OutboundURLRejected as exc:
            raise SourceError("数据源 URL 未通过出站安全校验", detail=str(exc)) from exc

        try:
            with httpx.Client(
                timeout=self._timeout(),
                transport=self.transport,
                follow_redirects=False,
            ) as client:
                response = client.get(url, params=params, headers=self._headers())
        except httpx.HTTPError as exc:
            raise RetryableSourceError(
                "HTTP 数据源请求超时或网络错误", detail=str(exc)
            ) from exc

        status = response.status_code
        if status in {408, 425, 429} or 500 <= status <= 599:
            raise RetryableSourceError(
                f"HTTP 数据源暂时不可用（{status}）",
                retry_after=_retry_after_seconds(response) if status == 429 else None,
            )
        if status < 200 or status >= 300:
            raise SourceError(f"HTTP 数据源请求失败（{status}）")

        try:
            payload = response.json()
        except (ValueError, UnicodeError) as exc:
            raise SchemaDriftError("HTTP 数据源响应不是有效 JSON") from exc

        records_path = str(self.options.get("records_path", "records") or "")
        raw_records = _extract_path(payload, records_path)
        if raw_records is _MISSING:
            raise SchemaDriftError(f"HTTP 响应缺少 records_path: {records_path or '<root>'}")
        raw_records = _ensure_records(raw_records, context="HTTP records")
        records = self._filtered(raw_records, request)

        has_more_path = str(self.options.get("has_more_path", "") or "")
        total_path = str(self.options.get("total_path", "") or "")
        has_more = _optional_bool(
            _extract_path(payload, has_more_path) if has_more_path else _MISSING,
            name="has_more",
        )
        total = _optional_int(
            _extract_path(payload, total_path) if total_path else _MISSING,
            name="total",
        )

        next_cursor: str | None = None
        if raw_records:
            if pagination == "cursor":
                next_path = str(self.options.get("next_cursor_path", "") or "")
                candidate = (
                    _extract_path(payload, next_path) if next_path else _MISSING
                )
                if (
                    has_more is not False
                    and candidate is not _MISSING
                    and candidate is not None
                    and str(candidate)
                ):
                    next_cursor = str(candidate)
            else:
                if has_more is not None:
                    more = has_more
                elif total is not None:
                    if pagination == "page":
                        initial_page = int(
                            self.options.get("initial_page", self.options.get("page_start", 1))
                        )
                        consumed = (position - initial_page) * limit + len(raw_records)
                    else:
                        consumed = position + len(raw_records)
                    more = consumed < total
                else:
                    more = len(raw_records) >= limit
                if more:
                    key = "page" if pagination == "page" else "offset"
                    step = 1 if pagination == "page" else len(raw_records)
                    next_cursor = _encode_cursor(key, position + step)

        watermark: str | None = None
        watermark_path = str(self.options.get("watermark_path", "") or "")
        if watermark_path:
            raw_watermark = _extract_path(payload, watermark_path)
            if raw_watermark is not _MISSING and raw_watermark is not None:
                watermark = parse_timestamp(raw_watermark)
                if watermark is None and str(raw_watermark).strip():
                    watermark = str(raw_watermark).strip()
        if watermark is None:
            watermark = self._watermark(records)

        return Page(records=records, next_cursor=next_cursor, watermark=watermark)


def build_connector(
    spec: SourceSpec,
    record_type: str | RecordType,
    *,
    transport: httpx.BaseTransport | None = None,
) -> SourceConnector:
    if spec.adapter == "json_file":
        return JSONFileConnector(spec, record_type)
    if spec.adapter == "csv_file":
        return CSVFileConnector(spec, record_type)
    if spec.adapter == "xml_file":
        return XMLFileConnector(spec, record_type)
    if spec.adapter == "http_json":
        return HTTPJSONConnector(spec, record_type, transport=transport)
    raise SourceError(f"未知数据源 adapter: {spec.adapter!r}")


__all__ = [
    "CSVFileConnector",
    "HTTPJSONConnector",
    "JSONFileConnector",
    "SourceConnector",
    "XMLFileConnector",
    "build_connector",
    "parse_timestamp",
    "records_watermark",
]
