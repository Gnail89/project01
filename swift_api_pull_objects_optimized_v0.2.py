#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# swift_api_pull_objects_optimized.py — Swift 2.2 (OpenStack Object Storage)
# 对象清单拉取脚本（安全加固版，.list 与 .marker 均以 UTF-8 原样输出）。
#
# 用法:
#   swift_api_pull_objects_optimized.py <container_list_file>
#
# 容器列表文件:
#   - UTF-8 文本，每行一个容器名（行尾 CR/LF 会被去除，行内空白保留）
#   - 空行与“行首 #”注释行忽略；重复容器名按首次出现顺序去重
#   - 因行首 # 表示注释，无法通过本文件指定以 # 开头的容器名
#
# 输出（每个容器两个文件，位于当前工作目录；文件名可能经过安全映射）:
#   <basename>.list   — JSONL；每行仅含 name, hash, bytes, content_type,
#                       last_modified 五个字段，顺序固定；多余字段丢弃。
#                       使用 ensure_ascii=False，文件以 UTF-8 编码写出；非 ASCII
#                       字符（含双向/零宽/BOM）原样保存，仅 JSON 必需字符
#                       （" \ 及 0x00..0x1f 控制字符）转义，JSON 解码后恢复
#                       原始对象名。整页序列化成功后一次追加并 fsync，但不是
#                       原子追加：极端磁盘错误下可能留下半行。
#   <basename>.marker — 单行 JSON；原子覆盖写入（临时文件 + os.replace）。
#                       与 .list 相同，以 UTF-8 原样写出（ensure_ascii=False）。
#                       {"marker":"<最后对象名>","updated_at":"<UTC ISO8601>",
#                        "limit":N,"count":N}
#                       marker 为原始对象名（未 URL 编码），续传前再编码；
#                       count 为本页条数，不是累计条数；空页不更新。
#
# 文件名安全映射:
#   - 容器名本身是安全文件基名时原样使用；
#   - 否则用 quote(name, safe="") 生成 ASCII 基名；超长则截断并追加
#     SHA-256 前缀；若仍不安全（如尾随点）或与安全名冲突，再用哈希消歧；
#   - 映射结果会写入 stderr；输出文件名为 <basename>.list / .marker。
#   - 映射名只保证本次运行内唯一、安全；容器列表增删可能改变“不安全名”的
#     映射结果。跨运行续传请保持列表不变，或尽量使用本身安全的容器名。
#
# 【BREAKING】输出格式与旧版纯文本不兼容。文件按“任务周期”由调用方管理:
#   - 开始全新任务前: 清空 <basename>.list 并移除 <basename>.marker
#   - 同一任务周期内（含中断后重启续传）: 两者保留
#   - 脚本不删除、不主动清空输出文件；.list 只追加，.marker 只读取和
#     原子覆盖。脚本会读取 .marker 作为断点。
#   - 续传前检查一致性：.marker 有效时 .list 必须存在且非空，否则拒绝续传
#     并报错，避免生成缺失前半部分的清单；.list 非空但无有效 .marker 时会
#     告警并从容器起始位置重新拉取（可能产生重复记录）。
#
# 语义与一致性:
#   - 平铺列举：请求不带 delimiter/path，因此不会出现 {"subdir": ...}。
#   - at-least-once：先追加 .list，再原子更新 .marker。若两步之间崩溃，
#     重启后会重新拉取上一页，.list 可能出现重复记录；下游应按 name 去重。
#   - 严格校验 Swift 2.2 JSON 字段类型、名称长度/UTF-8/NUL、页内名称严格
#     递增、有 marker 时首条必须大于 marker；任一不满足则整页判失败并重试，
#     绝不静默丢弃对象。
#   - 只有空页（或 204）才表示列举结束；非空短页会继续翻页，避免服务端
#     container_listing_limit 低于 SWIFT_LIMIT 时提前结束而漏拉。
#   - 续传一致性见上方“任务周期”说明；不满足时该容器失败码为 1。
#   - 同一容器请勿并发运行多个实例（脚本不提供跨进程锁）。
#   - 若下游把 .list/.marker 行内嵌到 HTML/JavaScript，请另行转义
#     <、>、&（JSON 本身合法，但 json.dumps 不转义这些字符；两者均为
#     UTF-8 原样）。
#
# 需要环境变量（必需，缺一即报错退出）:
#   SWIFT_TENANT_NAME  SWIFT_USER_NAME  SWIFT_PASS  SWIFT_ACCOUNT_ID  SWIFT_AUTH_URL
#   说明: SWIFT_ACCOUNT_ID 为兼容旧部署保留为必需，但当前实现不参与认证或
#   URL 构造（Keystone v2 的租户信息由 tenantName 与 auth_url 决定）。
# 可选环境变量:
#   SWIFT_STORAGE_URL     对象存储 URL; 缺省时从认证响应 serviceCatalog 提取。
#                         必须为 http/https，不允许 userinfo/query/fragment。
#   SWIFT_LIMIT           每页对象数（默认 10000）。非数字、<=0 或 >10000
#                         均回退到 10000（limit=0 会让服务端返回 0 条并导致
#                         客户端空转，故禁止）。结束条件为空页（或 204），
#                         非空短页会继续翻页，因此服务端把
#                         container_listing_limit 调低也不会漏拉，只是每页
#                         条数以服务端上限为准。
#   SWIFT_RETRIES         网络/非认证类错误重试次数（默认 3，按页重置，
#                         钳制 0..100；总尝试次数 = 该值 + 1）。
#   SWIFT_AUTH_RETRIES    连续认证失败上限（默认 3，每次认证序列重置，
#                         钳制 0..100；达到该值即放弃，0 表示首次失败即放弃）。
#   SWIFT_PAGE_AUTH_RETRIES  单页 401/403 上限（默认 3，按页重置，钳制
#                         0..100；达到该值即放弃，0 表示不重认证）。
#   SWIFT_TIMEOUT         连接/读取超时秒数（默认 60；<=0 回退 60，>3600
#                         钳制到 3600）。
#
# 安全限制:
#   - 单次 HTTP 响应体超过 128 MiB 即拒绝（最多读取 128 MiB + 1 字节判定）。
#   - 认证 token 只接受可见 ASCII 且长度 <= 8192 字节；认证失败不记录响应体。
#   - 日志统一转义 C0/C1/DEL、换行、双向控制、零宽、BOM、孤立代理项等，
#     防止终端转义/日志注入。
#   - 网络/协议错误会记录异常类型和截断后的消息（仍经转义），便于排障；
#     不记录认证响应体或 token。
#   - 容器名在 URL 中整体百分号编码；对象 marker 用 quote(marker, safe="")
#     编码一次，Swift 2.2 的 parse_qsl 会解码一次。
#   - serviceCatalog 返回的 storage_url 被视为认证服务的可信输出；如需固定，
#     请设置 SWIFT_STORAGE_URL。HTTP 明文 URL 会给出告警。
#   - 请在受信任的工作目录运行；.list 以追加方式打开，会跟随已有符号链接。
#
# Swift 2.2 源码校对依据:
#   - constraints.py: MAX_OBJECT_NAME_LENGTH=1024, CONTAINER_LISTING_LIMIT=10000,
#     MAX_CONTAINER_NAME_LENGTH=256; check_utf8() 拒绝 NUL/非 UTF-8。
#   - container/server.py: JSON listing 的 name 为原始名（非 URL 编码）；
#     limit=0 被接受并返回 0 条；JSON 空列表为 200 + []（plain 可能 204）。
#   - container/backend.py: marker 经 utf8encode 后使用 SQL name > ?，
#     ORDER BY name；合法 UTF-8 的码点序与 UTF-8 字节序一致。严格递增校验
#     依赖目标后端的排序规则与字节序一致；如使用非二进制 collation 的后端，
#     请先在目标环境验证，否则可能整页判失败。
#   - common/swob.py: params 用 parse_qsl(QUERY_STRING, True) 解码 marker。
#   - proxy/controllers/container.py: 容器名长度 256 检查；容器名不能含 /。
#
# 容器失败码（仅日志 code=）:
#   1 = 网络/协议/JSON 重试耗尽、输出写入失败，或本地 .list/.marker
#       状态不一致（如 .marker 有效但 .list 缺失/为空）
#   2 = 认证永久失败
#   3 = 单页 401/403 达上限
#   4 = 404（容器不存在或无权访问）
#
# 退出码:
#   0 = 全部容器成功（含容器列表为空/全注释空行）
#   1 = 至少一个容器失败 / 缺失或非法环境变量 / 容器列表文件读取失败 /
#       容器名非法 / 输出写入失败
#   2 = 用法错误（参数数不等于 1）
#
# 依赖: Python 3.7+（使用 sys.stderr.reconfigure、datetime.timezone.utc、
#       os.replace、dict 插入顺序保证字段顺序）。

import datetime
import hashlib
import http.client
import json
import os
import socket
import sys
import tempfile
import time
import unicodedata
from urllib.parse import quote, urlsplit

CONTAINER_LISTING_LIMIT = 10000  # Swift 2.2 constraints.CONTAINER_LISTING_LIMIT
MAX_OBJECT_NAME_LENGTH = 1024    # Swift 2.2 constraints.MAX_OBJECT_NAME_LENGTH
MAX_CONTAINER_NAME_LENGTH = 256  # Swift 2.2 constraints.MAX_CONTAINER_NAME_LENGTH
MAX_FIELD_BYTES = 8192           # 与 Swift 2.2 constraints.MAX_HEADER_SIZE 对齐
MAX_MARKER_FILE_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 128 * 1024 * 1024
MAX_BASENAME_BYTES = 240
MAX_INT64 = 2 ** 63 - 1
MAX_TOKEN_BYTES = 8192
RETRY_SLEEP_SECONDS = 1

LIST_FIELDS = ("name", "hash", "bytes", "content_type", "last_modified")

REQUIRED_ENV_VARS = (
    "SWIFT_TENANT_NAME",
    "SWIFT_USER_NAME",
    "SWIFT_PASS",
    "SWIFT_ACCOUNT_ID",
    "SWIFT_AUTH_URL",
)

WINDOWS_RESERVED_STEMS = frozenset(
    ["CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$"]
    + ["COM%d" % i for i in range(1, 10)]
    + ["LPT%d" % i for i in range(1, 10)]
)


def sanitize_log(value, max_chars=512):
    """把任意值转成单行、不可执行终端转义的安全日志文本。"""
    if not isinstance(value, str):
        value = str(value)
    if len(value) > max_chars:
        value = value[:max_chars] + "...[truncated]"
    out = []
    for ch in value:
        code = ord(ch)
        category = unicodedata.category(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif category in ("Cc", "Cf", "Cs", "Zl", "Zp"):
            if code <= 0xFF:
                out.append("\\x%02x" % code)
            elif code <= 0xFFFF:
                out.append("\\u%04x" % code)
            else:
                out.append("\\U%08x" % code)
        else:
            out.append(ch)
    return "".join(out)


def log(message):
    """写 stderr；日志失败绝不影响主流程。"""
    text = sanitize_log(message)
    stream = sys.stderr
    if stream is None:
        return
    try:
        print(text, file=stream, flush=True)
    except (UnicodeError, OSError, ValueError):
        try:
            stream.write(
                text.encode("ascii", "backslashreplace").decode("ascii") + "\n")
            stream.flush()
        except Exception:
            pass


def configure_stderr():
    """让 stderr 在编码不兼容时使用反斜杠转义，而不是抛异常。"""
    try:
        sys.stderr.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError, OSError):
        pass


def to_int(value, default):
    """数字字符串转 int；非数字或类型不支持时返回 default。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def clamp_int(value, default, minimum, maximum):
    n = to_int(value, default)
    if n < minimum:
        return minimum
    if n > maximum:
        return maximum
    return n


def parse_http_url(url, allow_query):
    """校验并解析 HTTP(S) URL；非法时抛 ValueError。

    拒绝: 非 http/https、缺少主机、userinfo、fragment、不允许的 query、
    非法端口、空白/控制字符、非 ASCII path/query。
    """
    if not isinstance(url, str) or not url:
        raise ValueError("URL 为空或不是字符串")
    try:
        url.encode("utf-8")
    except UnicodeError:
        raise ValueError("URL 含无法编码的字符")
    for ch in url:
        if ord(ch) <= 0x20 or ord(ch) == 0x7f:
            raise ValueError("URL 含空白或控制字符")

    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
        username = parts.username
        password = parts.password
    except ValueError as exc:
        raise ValueError("URL 解析失败: %s" % exc)

    if parts.scheme not in ("http", "https"):
        raise ValueError("URL scheme 必须为 http 或 https")
    if not host:
        raise ValueError("URL 缺少主机名")
    if username is not None or password is not None:
        raise ValueError("URL 不允许包含用户名/密码")
    if parts.fragment:
        raise ValueError("URL 不允许包含 fragment")
    if not allow_query and parts.query:
        raise ValueError("该 URL 不允许包含 query")
    if port is not None and (port <= 0 or port > 65535):
        raise ValueError("URL 端口非法")
    if any(ord(ch) > 0x7e for ch in (parts.path or "") + (parts.query or "")):
        raise ValueError("URL 的 path/query 必须为 ASCII（非 ASCII 请百分号编码）")
    return parts


def load_config():
    """读取环境变量并做校验与钳制。成功返回 dict；失败返回 None。"""
    missing = [v for v in REQUIRED_ENV_VARS if not os.environ.get(v)]
    if missing:
        for v in missing:
            log("错误: 缺少必需环境变量 %s" % v)
        log("为避免失败，所有必需环境变量必须非空：%s" % " ".join(REQUIRED_ENV_VARS))
        return None

    try:
        auth_parts = parse_http_url(
            os.environ.get("SWIFT_AUTH_URL"), allow_query=True)
    except ValueError as exc:
        log("错误: SWIFT_AUTH_URL 无效（%s）" % exc)
        return None
    if auth_parts.scheme == "http":
        log("告警: SWIFT_AUTH_URL 使用明文 HTTP，凭证可能被窃听。")

    storage_url = os.environ.get("SWIFT_STORAGE_URL") or None
    if storage_url is not None:
        try:
            storage_parts = parse_http_url(storage_url, allow_query=False)
        except ValueError as exc:
            log("错误: SWIFT_STORAGE_URL 无效（%s）" % exc)
            return None
        if storage_parts.scheme == "http":
            log("告警: SWIFT_STORAGE_URL 使用明文 HTTP，token 可能被窃听。")

    raw_limit = os.environ.get("SWIFT_LIMIT")
    limit = to_int(raw_limit, CONTAINER_LISTING_LIMIT)
    if limit <= 0 or limit > CONTAINER_LISTING_LIMIT:
        if raw_limit is not None:
            log("告警: SWIFT_LIMIT=%s 超出 1..%d，使用 %d。"
                % (raw_limit, CONTAINER_LISTING_LIMIT,
                   CONTAINER_LISTING_LIMIT))
        limit = CONTAINER_LISTING_LIMIT

    timeout = to_int(os.environ.get("SWIFT_TIMEOUT"), 60)
    if timeout <= 0:
        timeout = 60
    elif timeout > 3600:
        timeout = 3600

    return {
        "tenant_name": os.environ.get("SWIFT_TENANT_NAME"),
        "user_name": os.environ.get("SWIFT_USER_NAME"),
        "password": os.environ.get("SWIFT_PASS"),
        "account_id": os.environ.get("SWIFT_ACCOUNT_ID"),
        "auth_url": os.environ.get("SWIFT_AUTH_URL"),
        "storage_url": storage_url,
        "limit": limit,
        "retries": clamp_int(os.environ.get("SWIFT_RETRIES"), 3, 0, 100),
        "auth_retries": clamp_int(
            os.environ.get("SWIFT_AUTH_RETRIES"), 3, 0, 100),
        "page_auth_retries": clamp_int(
            os.environ.get("SWIFT_PAGE_AUTH_RETRIES"), 3, 0, 100),
        "timeout": timeout,
    }


def list_containers(path):
    """读取容器列表：跳过空行与行首 # 注释，按首次出现去重，保持顺序。"""
    if not os.path.isfile(path):
        log("错误: 容器列表文件不存在: %s" % path)
        return False, []
    names = []
    seen = set()
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            for raw in fh:
                name = raw.rstrip("\n").rstrip("\r")
                if not name or name.startswith("#"):
                    continue
                if name not in seen:
                    seen.add(name)
                    names.append(name)
    except (OSError, UnicodeError) as exc:
        log("错误: 读取容器列表文件失败（%s）: %s"
            % (type(exc).__name__, exc))
        return False, []
    return True, names


def request(cfg, method, url, headers=None, body=None):
    """发送 HTTP(S) 请求，返回 (status:int 或 "NET_ERROR", body:str 或 None)。

    任何 HTTP 状态码都正常返回；网络、协议、解码、URL 或头部异常返回
    ("NET_ERROR", None)，由调用方决定重试。响应体超过上限也按网络错误处理。
    """
    try:
        parts = parse_http_url(url, allow_query=True)
    except ValueError as exc:
        log("网络/协议错误（URL 校验失败: %s）" % exc)
        return "NET_ERROR", None

    host = parts.hostname
    if not host:
        log("网络/协议错误（URL 缺少主机名）")
        return "NET_ERROR", None
    try:
        port = parts.port
    except ValueError as exc:
        log("网络/协议错误（URL 端口无效: %s）" % exc)
        return "NET_ERROR", None

    connect_host = host
    if any(ord(ch) > 127 for ch in connect_host):
        try:
            connect_host = connect_host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            log("网络/协议错误（主机名 IDNA 编码失败: %s）"
                % type(exc).__name__)
            return "NET_ERROR", None

    path = parts.path or "/"
    if parts.query:
        path = path + "?" + parts.query

    request_headers = dict(headers or {})
    if not any(k.lower() == "host" for k in request_headers):
        host_header = connect_host
        if ":" in host_header:
            host_header = "[%s]" % host_header
        if port is not None:
            host_header = "%s:%d" % (host_header, port)
        request_headers["Host"] = host_header
    if not any(k.lower() == "accept-encoding" for k in request_headers):
        request_headers["Accept-Encoding"] = "identity"

    if isinstance(body, str):
        body = body.encode("utf-8")

    conn = None
    try:
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(
                connect_host, port=port, timeout=cfg["timeout"])
        else:
            conn = http.client.HTTPConnection(
                connect_host, port=port, timeout=cfg["timeout"])
        conn.request(method, path, body=body, headers=request_headers)
        resp = conn.getresponse()
        status = resp.status
        data = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            log("错误: HTTP 响应体超过 %d 字节上限，按网络错误处理。"
                % MAX_RESPONSE_BYTES)
            return "NET_ERROR", None
        return status, data.decode("utf-8")
    except (socket.timeout, http.client.HTTPException, OSError,
            ValueError, TypeError) as exc:
        log("网络/协议错误（%s: %s）"
            % (type(exc).__name__, str(exc)[:200]))
        return "NET_ERROR", None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _reject_json_constant(value):
    raise ValueError("非法 JSON 常量 %s" % value)


def strict_json_loads(text):
    """解析 JSON，拒绝 NaN/Infinity，返回 (data, error)。"""
    if not isinstance(text, str):
        return None, "响应体不是字符串"
    try:
        return json.loads(text, parse_constant=_reject_json_constant), None
    except (ValueError, TypeError, RecursionError) as exc:
        return None, sanitize_log(str(exc), 200)


def validate_object_name(name):
    """按 Swift 2.2 约束校验对象名；合法返回 None，否则返回原因。"""
    if not isinstance(name, str) or not name:
        return "必须是非空字符串"
    try:
        encoded = name.encode("utf-8")
    except UnicodeError:
        return "不是合法 UTF-8"
    if "\x00" in name:
        return "包含 NUL"
    if len(encoded) > MAX_OBJECT_NAME_LENGTH:
        return "超过 %d 字节" % MAX_OBJECT_NAME_LENGTH
    return None


def utf8_length(value):
    """返回 UTF-8 字节数；含孤立代理项等无法编码时返回 -1。"""
    try:
        return len(value.encode("utf-8"))
    except UnicodeError:
        return -1


def parse_objects(body, limit, marker):
    """严格解析 JSON 对象列表，返回 (entries, error)。

    只保留五个原生字段；任何字段类型/长度/名称顺序不符合 Swift 2.2 约束
    都使整页失败，绝不静默跳过对象。合法 UTF-8 的 Python 码点序与 Swift
    的 UTF-8 字节序一致，因此页内严格递增检查与后端 ORDER BY name 对齐。
    """
    data, err = strict_json_loads(body)
    if err is not None:
        return None, "JSON 解析失败: %s" % err
    if not isinstance(data, list):
        return None, "顶层不是 JSON 数组"
    if len(data) > limit:
        return None, "返回 %d 条，超过 limit=%d" % (len(data), limit)

    entries = []
    prev_name = marker if marker else None
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            return None, "第 %d 条不是 JSON 对象" % index

        name = item.get("name")
        name_err = validate_object_name(name)
        if name_err:
            return None, "第 %d 条 name 无效: %s" % (index, name_err)
        if prev_name is not None and name <= prev_name:
            if marker and index == 0:
                return None, "首条 name 未大于 marker（服务端可能忽略了 marker）"
            return None, "第 %d 条 name 未严格递增" % index

        hash_value = item.get("hash")
        if not isinstance(hash_value, str):
            return None, "第 %d 条 hash 不是字符串" % index
        hash_len = utf8_length(hash_value)
        if hash_len < 0 or hash_len > MAX_FIELD_BYTES:
            return None, "第 %d 条 hash 长度非法" % index

        bytes_value = item.get("bytes")
        if isinstance(bytes_value, bool) or not isinstance(bytes_value, int):
            return None, "第 %d 条 bytes 不是整数" % index
        if bytes_value < 0 or bytes_value > MAX_INT64:
            return None, "第 %d 条 bytes 超出 0..%d" % (index, MAX_INT64)

        content_type = item.get("content_type")
        if not isinstance(content_type, str):
            return None, "第 %d 条 content_type 不是字符串" % index
        content_type_len = utf8_length(content_type)
        if content_type_len < 0 or content_type_len > MAX_FIELD_BYTES:
            return None, "第 %d 条 content_type 长度非法" % index

        last_modified = item.get("last_modified")
        if not isinstance(last_modified, str):
            return None, "第 %d 条 last_modified 不是字符串" % index
        last_modified_len = utf8_length(last_modified)
        if last_modified_len < 0 or last_modified_len > MAX_FIELD_BYTES:
            return None, "第 %d 条 last_modified 长度非法" % index

        entries.append({
            "name": name,
            "hash": hash_value,
            "bytes": bytes_value,
            "content_type": content_type,
            "last_modified": last_modified,
        })
        prev_name = name
    return entries, None


def serialize_list_entry(entry):
    """把一条记录序列化为 .list 的一行（UTF-8 JSON，非 ASCII 字符原样）。"""
    ordered = {key: entry[key] for key in LIST_FIELDS}
    return json.dumps(
        ordered,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


def serialize_marker(marker, limit, count):
    """构造 .marker 的单行 JSON（UTF-8 JSON；UTC ISO8601；count 为本页条数）。"""
    payload = {
        "marker": marker,
        "updated_at": datetime.datetime.now(
            datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": limit,
        "count": count,
    }
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


def read_marker(marker_file):
    """读取 .marker 断点，返回合法对象名；无有效断点返回空字符串。

    文件不存在、为空、超过 64 KiB、JSON 非法、marker 字段不是合法对象名
    时均按无断点处理（从容器起始位置开始，可能重复已有 .list 记录）。
    """
    try:
        if not os.path.isfile(marker_file):
            return ""
        size = os.path.getsize(marker_file)
        if size == 0:
            return ""
        if size > MAX_MARKER_FILE_BYTES:
            log("告警: marker 文件 %s 超过 %d 字节，忽略并从容器起始位置开始"
                "（可能重复已有记录）。" % (marker_file, MAX_MARKER_FILE_BYTES))
            return ""
        with open(marker_file, "r", encoding="utf-8-sig") as fh:
            raw = fh.read(MAX_MARKER_FILE_BYTES + 1)
    except (OSError, UnicodeError) as exc:
        log("告警: 读取 marker 失败（%s），从容器起始位置开始"
            "（可能重复已有记录）。" % type(exc).__name__)
        return ""
    if len(raw) > MAX_MARKER_FILE_BYTES:
        log("告警: marker 文件读取超过 %d 字节，忽略。"
            % MAX_MARKER_FILE_BYTES)
        return ""

    data, err = strict_json_loads(raw)
    if err is not None:
        log("告警: marker JSON 无效（%s），从容器起始位置开始"
            "（可能重复已有记录）。" % err)
        return ""
    if not isinstance(data, dict):
        log("告警: marker 顶层不是对象，从容器起始位置开始"
            "（可能重复已有记录）。")
        return ""
    marker = data.get("marker")
    name_err = validate_object_name(marker)
    if name_err:
        log("告警: marker 字段无效（%s），从容器起始位置开始"
            "（可能重复已有记录）。" % name_err)
        return ""
    return marker


def local_file_nonempty(path):
    """文件存在且非空时返回 True；无法读取时返回 False。"""
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def check_resume_state(list_file):
    """检查有断点时 .list 是否存在且非空；正常返回 None，否则返回原因。"""
    try:
        if not os.path.isfile(list_file):
            return "%s 不存在" % list_file
        size = os.path.getsize(list_file)
    except OSError as exc:
        return "无法读取 %s（%s）" % (list_file, type(exc).__name__)
    if size == 0:
        return "%s 为空" % list_file
    return None


def fsync_directory(path):
    """尽力 fsync 目录，确保新建/重命名目录项落盘；失败忽略。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def write_list_page(list_file, entries):
    """整页先序列化，再一次追加并 fsync；失败返回 False。"""
    try:
        payload = "".join(
            serialize_list_entry(entry) + "\n" for entry in entries)
    except (KeyError, TypeError, ValueError) as exc:
        log("错误: 序列化 .list 记录失败（%s）。" % type(exc).__name__)
        return False

    try:
        needs_newline = False
        if os.path.exists(list_file) and os.path.getsize(list_file) > 0:
            with open(list_file, "rb") as fh:
                fh.seek(-1, os.SEEK_END)
                needs_newline = fh.read(1) != b"\n"
        if needs_newline:
            log("告警: %s 末尾缺少换行，追加换行以隔离可能的不完整记录。"
                % list_file)
            payload = "\n" + payload

        with open(list_file, "a", encoding="utf-8", newline="\n") as fh:
            written = fh.write(payload)
            if written != len(payload):
                raise OSError("写入字符数不足")
            fh.flush()
            os.fsync(fh.fileno())
    except (OSError, UnicodeError, ValueError) as exc:
        log("错误: 写入 %s 失败（%s）。"
            % (list_file, type(exc).__name__))
        return False

    try:
        directory = os.path.dirname(os.path.abspath(list_file)) or "."
    except OSError:
        return True
    fsync_directory(directory)
    return True


def write_marker_atomic(marker_file, marker, limit, count):
    """用临时文件 + os.replace 原子覆盖 .marker；失败返回 False。"""
    try:
        payload = serialize_marker(marker, limit, count) + "\n"
    except (KeyError, TypeError, ValueError) as exc:
        log("错误: 序列化 .marker 失败（%s）。" % type(exc).__name__)
        return False

    try:
        directory = os.path.dirname(os.path.abspath(marker_file)) or "."
    except OSError as exc:
        log("错误: 解析 %s 的目录失败（%s）。"
            % (marker_file, type(exc).__name__))
        return False

    fd = None
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=".swift-marker-", suffix=".tmp", dir=directory)
        try:
            mode = os.stat(marker_file).st_mode & 0o777
        except OSError:
            current_umask = os.umask(0)
            os.umask(current_umask)
            mode = 0o666 & ~current_umask
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass

        fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        fd = None
        with fh:
            written = fh.write(payload)
            if written != len(payload):
                raise OSError("写入字符数不足")
            fh.flush()
            os.fsync(fh.fileno())

        os.replace(tmp_path, marker_file)
        tmp_path = None
        fsync_directory(directory)
    except (OSError, ValueError) as exc:
        log("错误: 原子写入 %s 失败（%s）。"
            % (marker_file, type(exc).__name__))
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return True


def validate_container_name(name):
    """按 Swift 2.2 约束校验容器名；合法返回 None，否则返回原因。"""
    if not isinstance(name, str) or not name:
        return "必须是非空字符串"
    try:
        encoded = name.encode("utf-8")
    except UnicodeError:
        return "不是合法 UTF-8"
    if "\x00" in name:
        return "包含 NUL"
    if "/" in name:
        return "包含 /"
    if name in (".", ".."):
        return "不能是 . 或 .."
    if len(encoded) > MAX_CONTAINER_NAME_LENGTH:
        return "超过 %d 字节" % MAX_CONTAINER_NAME_LENGTH
    return None


def name_digest(name):
    """容器名对应的 SHA-256 十六进制摘要（孤立代理项也能稳定处理）。"""
    try:
        data = name.encode("utf-8")
    except UnicodeError:
        data = name.encode("utf-8", "surrogatepass")
    return hashlib.sha256(data).hexdigest()


def is_safe_filename(name):
    """判断能否直接作为输出文件基名（跨 Linux/Windows 保守判断）。"""
    if not isinstance(name, str) or not name:
        return False
    if name in (".", ".."):
        return False
    try:
        encoded = name.encode("utf-8")
    except UnicodeError:
        return False
    if len(encoded) > MAX_BASENAME_BYTES:
        return False
    if name[-1] == "." or unicodedata.category(name[-1]) == "Zs":
        return False
    stem = name.split(".", 1)[0].upper()
    if stem in WINDOWS_RESERVED_STEMS:
        return False
    for ch in name:
        if ch in '/\\<>:"|?*':
            return False
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp"):
            return False
    return True


def preferred_basename(name):
    """返回 (首选基名, 是否经过映射)。"""
    if is_safe_filename(name):
        return name, False
    try:
        encoded = quote(name, safe="")
    except UnicodeError:
        encoded = ""
    if is_safe_filename(encoded):
        return encoded, True

    digest = name_digest(name)[:16]
    budget = MAX_BASENAME_BYTES - len(digest) - 1
    prefix = encoded[:budget] if budget > 0 else ""
    if not prefix:
        prefix = "obj"
    candidate = prefix + "~" + digest
    if not is_safe_filename(candidate):
        candidate = "obj~" + name_digest(name)
    return candidate, True


def assign_output_basenames(names):
    """为所有容器分配唯一、稳定、安全的输出文件基名。

    先预留所有“原样安全”的基名，再处理映射名，避免映射名抢占安全名。
    冲突时用容器名 SHA-256 前缀消歧；结果与输入顺序基本无关。
    """
    names = list(names)
    preferred = {}
    used = set()
    for name in names:
        base, mapped = preferred_basename(name)
        preferred[name] = (base, mapped)
        if not mapped:
            used.add(base)

    result = {}
    for name in names:
        if name in result:
            continue
        base, mapped = preferred[name]
        if not mapped:
            result[name] = base
            continue

        candidate = base
        if candidate in used:
            digest = name_digest(name)
            for length in (16, 32, 64):
                budget = MAX_BASENAME_BYTES - length - 1
                prefix = base[:budget] if budget > 0 else ""
                if not prefix:
                    prefix = "obj"
                candidate = prefix + "~" + digest[:length]
                if candidate not in used:
                    break
            else:
                candidate = "obj~" + digest
                while candidate in used:
                    candidate += "~"
        if not is_safe_filename(candidate):
            candidate = "obj~" + name_digest(name)
            while candidate in used:
                candidate += "~"
        used.add(candidate)
        result[name] = candidate
    return result


def auth(cfg, storage_url):
    """Keystone v2.0 认证。成功返回 (token, storage_url)；失败 (None, None)。"""
    payload = json.dumps({
        "auth": {
            "tenantName": cfg["tenant_name"],
            "passwordCredentials": {
                "username": cfg["user_name"],
                "password": cfg["password"],
            },
        }
    }, ensure_ascii=True, allow_nan=False, separators=(",", ":"))

    status, body = request(
        cfg,
        "POST",
        cfg["auth_url"],
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        body=payload,
    )
    if status == "NET_ERROR":
        log("认证失败（网络/协议错误）")
        return None, None
    if status not in (200, 201):
        log("认证失败（HTTP %d）" % status)
        return None, None

    data, err = strict_json_loads(body)
    if err is not None:
        log("认证失败（响应 JSON 解析失败: %s）" % err)
        return None, None
    if not isinstance(data, dict):
        log("认证失败（响应顶层不是对象）")
        return None, None
    access = data.get("access")
    if not isinstance(access, dict):
        log("认证失败（缺少 access 对象）")
        return None, None
    token_obj = access.get("token")
    if not isinstance(token_obj, dict):
        log("认证失败（缺少 token 对象）")
        return None, None
    token = token_obj.get("id")
    if not isinstance(token, str) or not token:
        log("认证失败（缺少 token id）")
        return None, None
    try:
        token_bytes = token.encode("utf-8")
    except UnicodeError:
        log("认证失败（token 不是合法 UTF-8）")
        return None, None
    if len(token_bytes) > MAX_TOKEN_BYTES:
        log("认证失败（token 过长）")
        return None, None
    if any(ord(ch) < 0x21 or ord(ch) > 0x7e for ch in token):
        log("认证失败（token 含非可见 ASCII 字符）")
        return None, None

    if storage_url is not None:
        try:
            parse_http_url(storage_url, allow_query=False)
        except ValueError as exc:
            log("认证失败（storage_url 无效: %s）" % exc)
            return None, None
        return token, storage_url

    catalog = access.get("serviceCatalog") or []
    if not isinstance(catalog, list):
        log("认证失败（serviceCatalog 不是数组）")
        return None, None

    for service in catalog:
        if not isinstance(service, dict) or service.get("type") != "object-store":
            continue
        endpoints = service.get("endpoints") or []
        if not isinstance(endpoints, list):
            continue
        for endpoint in endpoints:
            if not isinstance(endpoint, dict):
                continue
            for key in ("publicURL", "internalURL"):
                candidate = endpoint.get(key)
                if not candidate:
                    continue
                try:
                    candidate_parts = parse_http_url(
                        candidate, allow_query=False)
                except ValueError as exc:
                    log("告警: 跳过无效的 object-store endpoint（%s）" % exc)
                    continue
                if candidate_parts.scheme == "http":
                    log("告警: serviceCatalog 返回明文 HTTP storage_url，"
                        "token 可能被窃听。")
                return token, candidate

    log("认证失败（未找到可用的 object-store storage_url）")
    return None, None


def auth_with_retries(cfg, storage_url, container_name):
    """认证并在失败时重试；返回 (token, storage_url, auth_failures)。"""
    auth_failures = 0
    while True:
        token, new_storage_url = auth(cfg, storage_url)
        if token is not None:
            return token, new_storage_url, 0
        auth_failures += 1
        if auth_failures >= cfg["auth_retries"]:
            log("容器 %s: 连续认证失败 %d 次达上限，跳过该容器。"
                % (container_name, auth_failures))
            return None, storage_url, auth_failures
        time.sleep(RETRY_SLEEP_SECONDS)


def build_page_url(storage_url, container_name, limit, marker):
    """构造 JSON 平铺列举 URL；容器名与 marker 各百分号编码一次。"""
    url = "%s/%s?format=json&limit=%d" % (
        storage_url.rstrip("/"),
        quote(container_name, safe=""),
        limit,
    )
    if marker:
        url += "&marker=" + quote(marker, safe="")
    return url


def pull_container(cfg, name, basename):
    """拉取单个容器。返回 0 成功 | 1 重试/写入/本地状态失败 | 2 认证失败 | 3 授权拒绝 | 4 404。"""
    list_file = basename + ".list"
    marker_file = basename + ".marker"
    configured_storage_url = cfg["storage_url"]

    limit = cfg["limit"]
    if (isinstance(limit, bool) or not isinstance(limit, int)
            or limit <= 0 or limit > CONTAINER_LISTING_LIMIT):
        limit = CONTAINER_LISTING_LIMIT

    log("开始处理容器: %s" % name)

    marker = read_marker(marker_file)
    if marker:
        resume_error = check_resume_state(list_file)
        if resume_error is not None:
            log("错误: 容器 %s: .marker 有效但 %s；拒绝从中间续传，"
                "以免 .list 缺失前半部分。请恢复 .list 或删除 .marker 后重试。"
                % (name, resume_error))
            return 1
        log("容器 %s: 从断点继续: %s" % (name, marker))
    elif local_file_nonempty(list_file):
        log("告警: 容器 %s: .list 非空但无有效 .marker，将从容器起始位置"
            "重新拉取（可能重复已有记录）。" % name)

    token, storage_url, _ = auth_with_retries(
        cfg, configured_storage_url, name)
    if token is None:
        return 2

    pulled = 0
    while True:
        hand = 0
        page_401 = 0

        while True:
            page_url = build_page_url(
                storage_url, name, limit, marker)
            status, body = request(
                cfg, "GET", page_url, headers={"X-Auth-Token": token})

            if status == "NET_ERROR":
                if hand >= cfg["retries"]:
                    log("容器 %s: 网络/协议错误重试耗尽，跳过该容器。" % name)
                    return 1
                hand += 1
                time.sleep(RETRY_SLEEP_SECONDS)
                continue

            if status == 200:
                entries, err = parse_objects(body, limit, marker)
                if entries is None:
                    if hand >= cfg["retries"]:
                        log("容器 %s: HTTP 200 但响应无效（%s），"
                            "重试耗尽，跳过该容器。" % (name, err))
                        return 1
                    hand += 1
                    time.sleep(RETRY_SLEEP_SECONDS)
                    continue

                count = len(entries)
                if count == 0:
                    log("容器 %s: 拉取完成（本次写入 %d 条）。"
                        % (name, pulled))
                    return 0

                if not write_list_page(list_file, entries):
                    return 1
                new_marker = entries[-1]["name"]
                if not write_marker_atomic(
                        marker_file, new_marker, limit, count):
                    return 1
                marker = new_marker
                pulled += count
                break

            if status == 204:
                log("容器 %s: 收到 204，视为正常到底（本次写入 %d 条）。"
                    % (name, pulled))
                return 0

            if status in (401, 403):
                page_401 += 1
                if page_401 >= cfg["page_auth_retries"]:
                    log("容器 %s: 本页连续收到 %d 次 HTTP %d，达上限 %d，"
                        "跳过该容器。"
                        % (name, page_401, status,
                           cfg["page_auth_retries"]))
                    return 3
                token, storage_url, _ = auth_with_retries(
                    cfg, configured_storage_url, name)
                if token is None:
                    return 2
                time.sleep(RETRY_SLEEP_SECONDS)
                continue

            if status == 404:
                log("容器 %s: 收到 404（容器不存在或无权访问），"
                    "跳过该容器。" % name)
                return 4

            if hand >= cfg["retries"]:
                log("容器 %s: HTTP %d 重试耗尽，跳过该容器。"
                    % (name, status))
                return 1
            hand += 1
            time.sleep(RETRY_SLEEP_SECONDS)


def main(argv):
    configure_stderr()

    if len(argv) != 1:
        log("用法: %s <container_list_file>" % sys.argv[0])
        return 2

    cfg = load_config()
    if cfg is None:
        return 1

    ok, containers = list_containers(argv[0])
    if not ok:
        return 1

    if not containers:
        log("容器列表为空或全部为注释/空行，未处理任何容器。")
        return 0

    had_failure = False
    valid = []
    for name in containers:
        err = validate_container_name(name)
        if err:
            log("容器名无效（%s）: %s" % (err, name))
            had_failure = True
            continue
        valid.append(name)

    if not valid:
        log("没有可处理的容器。")
        return 1

    try:
        basenames = assign_output_basenames(valid)
    except Exception as exc:
        log("错误: 生成输出文件名失败（%s）。" % type(exc).__name__)
        return 1

    for name in valid:
        basename = basenames[name]
        if basename != name:
            log("容器名映射: %s -> %s（输出 %s.list / %s.marker）"
                % (name, basename, basename, basename))

    for name in valid:
        try:
            rc = pull_container(cfg, name, basenames[name])
        except Exception as exc:
            log("容器 %s 发生未预期异常（%s），跳过。"
                % (name, type(exc).__name__))
            had_failure = True
            continue
        if rc != 0:
            log("容器 %s 失败（code=%d）。" % (name, rc))
            had_failure = True

    if had_failure:
        log("存在容器处理失败，返回非零退出码。")
        return 1
    log("全部容器处理完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
