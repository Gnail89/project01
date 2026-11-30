#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量迁移 OpenStack Swift 对象到 S3 兼容集群。

消费 swift_api_pull_objects_optimized.py 生成的 .list（UTF-8 JSONL 对象清单），
对每个对象执行流式管道迁移：

    swift download --output - <container> <object>  |  s5cmd pipe s3://<bucket>/<object>

随后用 s5cmd head 取新对象元数据做 etag/size 校验，并把每个对象的结果与
运行统计写入 JSONL 汇总文件，同时写运行日志。

要求 Python 3.7+（仅用标准库，无第三方依赖）。

用法示例::

    python3 migrate_to_s3.py \\
      --list objects.list --container my-container --bucket my-bucket \\
      --parallel 10 \\
      --swift-cmd "swift -V 2 --os-region-name=regionTwo -A https://os/auth/v3 -U user -K 'PASS'" \\
      --s5cmd-cmd "./s5cmd --endpoint-url http://s3:9000" \\
      --log  ./run/logs/run.log \\
      --summary ./run/summaries/

    # --summary 以 / 结尾视为目录，生成 <dir>/summary-<run_id>.jsonl；
    # 否则视为文件前缀，生成 <prefix>-<run_id>.jsonl。

安全提示：Swift 密码若以 `-K 'PASS'` 形式放进命令 base，会出现在进程 argv 中
（`ps` 可见）。请自行控制运行环境与权限；本工具不做隐藏。

已知局限 / 注意事项：
  - Content-Type 不显式设置：不使用 .list.content_type；s5cmd pipe 会自行推断
    （文本→text/plain，二进制→application/octet-stream），不保证与源一致。
  - 含 `*` 或 `?` 的 object key：s5cmd pipe 会因 glob 字符直接拒绝（upload_failed）；
    此类 key 需在上游规避。`[ ]` 与空格/中文/括号正常。
  - object key 不规范化：Swift name 到 S3 key 保持 1:1（含前导 /、//、./ 等），
    不改变语义。
  - 不去重：.list 中重复 name 各行独立迁移；并行下同名会并发覆盖写同一 key
    （最后一次赢，可能交错）。建议上游尽量保证 .list 无重复。
  - hash_mismatch 语义：head.etag 与 .list.hash 不一致。.list.hash 是历史值，
    若源对象已变更而清单过期也会报此状态，本工具无法区分，需人工核查。
  - 无自动重试：单次运行每对象只尝试一次，失败即终态写入汇总；重跑请整批重传
    （本工具总是全量重传，不读历史汇总跳过）。
  - s5cmd glob 字符：目标 key 含 * 或 ? 会被 s5cmd pipe 拒绝（glob 字符），导致
    upload_failed；空格/中文/括号/[ ] 正常，无需额外 URL 编码。
  - 吞吐与调优：每 worker 在 Python 层搬运字节，parallel 过大可能先撞网络/CPU 或
    触发 ulimit -n 的 fd 上限（EMFILE）；建议观测吞吐后再调 --parallel 与块大小。

真机验证结论（2026-11，s5cmd v2.3.0 + 本地 S3 兼容服务 + 真实文件源）：
  - s5cmd pipe：stdin 原始字节直写，无额外标志；成功 0/失败非零；
  - s5cmd head：字段 key/content_type/last_modified/size/storage_class/etag/metadata，
    etag 为纯 MD5；0 字节对象省略 size（本工具按 0 处理）；
  - 6/16MiB 单流仍单次 PUT（etag 非 <hex>-N），multipart_unverifiable 极少触发；
  - content_type 由 s5cmd 推断，不保证与源一致。
真实 Swift 服务端与生产 S3 的大对象/吞吐行为建议在上线灰度环境复核。

行为契约详见 openspec/changes/swift-to-s3-batch-migrate 下的 spec/design。
"""

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import queue
import time
import uuid

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_PARALLEL = 10
MAX_PARALLEL = 256
MIN_PARALLEL = 1
QUEUE_FACTOR = 2            # 队列上限 = parallel * QUEUE_FACTOR
CHUNK_SIZE = 1024 * 1024    # 1 MiB 固定块大小
STDERR_SNIPPET_BYTES = 4096  # error.stderr_snippet 截断上限（字节）
RUN_ID_RANDOM_HEX = 6        # run_id 随机后缀位数

# 计失败的 status 集合（multipart_unverifiable 不计失败）
FAIL_STATUSES = frozenset([
    "download_failed",
    "upload_failed",
    "head_failed",
    "size_mismatch",
    "hash_mismatch",
    "list_error",
])

# 需要多字节转义的额外码位（零宽 / BOM / 方向控制等）
_EXTRA_ESCAPE_CODEPOINTS = {
    0x00AD,  # soft hyphen
    0x200B, 0x200C, 0x200D, 0x200E, 0x200F,  # zero-width / direction marks
    0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
    0x2060, 0x2066, 0x2067, 0x2068, 0x2069,
    0xFEFF,  # BOM
}


# ---------------------------------------------------------------------------
# 日志与转义
# ---------------------------------------------------------------------------

def sanitize_log(value):
    """把任意字符串转义成安全的单行可打印文本，防止终端转义与日志注入。

    - C0 控制字符、DEL、换行等一律转成 \\xNN / \\n / \\r / \\t。
    - C1 控制字符、双向/零宽/BOM 等额外码位转成 \\uNNNN。
    - 反斜杠本身转义为 \\\\ 以免歧义。
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    out = []
    for ch in value:
        cp = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif cp < 0x20 or cp == 0x7F:  # C0 / DEL
            out.append("\\x%02x" % cp)
        elif 0x80 <= cp <= 0x9F:  # C1
            out.append("\\u%04x" % cp)
        elif cp in _EXTRA_ESCAPE_CODEPOINTS:
            out.append("\\u%04x" % cp)
        else:
            out.append(ch)
    return "".join(out)


class Logger(object):
    """线程安全的日志写到 stderr 与日志文件（同一把锁）。"""

    def __init__(self, path):
        self._lock = threading.Lock()
        self._fh = None
        if path:
            self._fh = open(path, "a", encoding="utf-8")

    def _write(self, level, message):
        line = "%s %-5s %s" % (_utc_now_iso(), level, sanitize_log(message))
        with self._lock:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
            if self._fh is not None:
                self._fh.write(sanitize_log(line) + "\n")
                self._fh.flush()

    def info(self, message):
        self._write("INFO", message)

    def warn(self, message):
        self._write("WARN", message)

    def error(self, message):
        self._write("ERROR", message)

    def close(self):
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                finally:
                    self._fh = None


def _utc_now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------
# 汇总理（线程安全 JSONL）
# ---------------------------------------------------------------------------

class Summarizer(object):
    """线程安全地把每对象一行 JSON 追加到汇总文件，运行结束追加 summary 行。"""

    def __init__(self, path, run_id, bucket):
        self._lock = threading.Lock()
        self._fh = open(path, "a", encoding="utf-8")
        self.run_id = run_id
        self.bucket = bucket
        self.counters = {"ok": 0, "fail": 0, "multipart": 0, "write_error": 0}

    def write_object(self, record):
        """写一行对象记录；成功写盘返回 True，失败记一次 write_error 并返回 False。"""
        record["run_id"] = self.run_id
        record["record_type"] = "object"
        # 固定字段顺序（便于人读与 grep）；不存在的键补 null。
        ordered = {
            "run_id": record.get("run_id"),
            "record_type": "object",
            "name": record.get("name"),
            "container": record.get("container"),
            "bucket": record.get("bucket", self.bucket),
            "status": record.get("status"),
            "list_hash": record.get("list_hash"),
            "after_etag": record.get("after_etag"),
            "head": record.get("head"),
            "duration_ms": record.get("duration_ms", 0),
            "error": record.get("error"),
        }
        status = ordered["status"]
        try:
            with self._lock:
                self._fh.write(json.dumps(ordered, ensure_ascii=False) + "\n")
                self._fh.flush()
                if status == "success":
                    self.counters["ok"] += 1
                elif status == "multipart_unverifiable":
                    self.counters["multipart"] += 1
                else:
                    self.counters["fail"] += 1
            return True
        except Exception:
            with self._lock:
                self.counters["write_error"] += 1
            return False

    def write_summary(self):
        ok = self.counters["ok"]
        fail = self.counters["fail"]
        mp = self.counters["multipart"]
        total = ok + fail + mp
        line = {
            "run_id": self.run_id,
            "record_type": "summary",
            "bucket": self.bucket,
            "total": total,
            "ok": ok,
            "fail": fail,
            "multipart": mp,
        }
        with self._lock:
            try:
                self._fh.write(json.dumps(line, ensure_ascii=False) + "\n")
                self._fh.flush()
            except Exception:
                pass
        return total, ok, fail, mp

    def close(self):
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                finally:
                    self._fh = None


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------

def parse_args(argv):
    p = argparse.ArgumentParser(
        description="批量迁移 OpenStack Swift 对象到 S3 兼容集群（流式管道）。",
        epilog="安全提示：Swift 密码放进命令 base（如 -K 'PASS'）会出现在进程 argv 中（ps 可见）。",
    )
    p.add_argument("--list", required=True, help="输入 .list 文件（UTF-8 JSONL）。")
    p.add_argument("--container", required=True, help="Swift 源容器名。")
    p.add_argument("--bucket", required=True, help="目标 S3 bucket 名。")
    p.add_argument(
        "--parallel", type=int, default=DEFAULT_PARALLEL,
        help="并发数（默认 %d，非法值回退默认）。" % DEFAULT_PARALLEL,
    )
    p.add_argument("--swift-cmd", required=True,
                   help="Swift 命令 base（含各环境参数），动词由脚本固定追加。")
    p.add_argument("--s5cmd-cmd", required=True,
                   help="s5cmd 命令 base（含各环境参数），动词由脚本固定追加。")
    p.add_argument("--summary", required=True,
                   help="汇总路径：以 / 结尾视为目录(生成 summary-<run_id>.jsonl)，否则视为文件前缀(<prefix>-<run_id>.jsonl)。")
    p.add_argument("--log", required=True,
                   help="日志文件路径（父目录自动创建）。")
    return p.parse_args(argv)


def clamp_parallel(value):
    if value is None:
        return DEFAULT_PARALLEL
    try:
        v = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PARALLEL
    if v < MIN_PARALLEL or v > MAX_PARALLEL:
        return DEFAULT_PARALLEL
    return v


def make_run_id():
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    suffix = uuid.uuid4().hex[:RUN_ID_RANDOM_HEX]
    return "%s-%s" % (ts, suffix)


def resolve_summary_path(summary_arg, run_id):
    if summary_arg.endswith("/"):
        return os.path.join(summary_arg, "summary-%s.jsonl" % run_id)
    return "%s-%s.jsonl" % (summary_arg, run_id)


def ensure_parent_dir(path):
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)


# ---------------------------------------------------------------------------
# .list 解析
# ---------------------------------------------------------------------------

class ListRow(object):
    __slots__ = ("name", "hash", "bytes", "line_no")

    def __init__(self, name, hash_value, bytes_value, line_no):
        self.name = name
        self.hash = hash_value
        self.bytes = bytes_value
        self.line_no = line_no


class ListError(object):
    __slots__ = ("line_no", "raw_name", "reason")

    def __init__(self, line_no, raw_name, reason):
        self.line_no = line_no
        self.raw_name = raw_name
        self.reason = reason


def parse_list_line(raw_line, line_no):
    """解析一行 .list。

    返回：
      - None            : 空行（跳过，不写汇总）
      - ListRow         : 合法对象行
      - ListError       : 错误行
    """
    text = raw_line.decode("utf-8", errors="replace")
    stripped = text.strip()
    if stripped == "":
        return None
    try:
        obj = json.loads(stripped)
    except Exception as exc:
        return ListError(line_no, "", "invalid JSON: %s" % exc)
    if not isinstance(obj, dict):
        return ListError(line_no, "", "not a JSON object")

    name = obj.get("name")
    hash_value = obj.get("hash")
    bytes_value = obj.get("bytes")

    raw_name = name if isinstance(name, str) else ""

    if not isinstance(name, str) or name == "":
        return ListError(line_no, raw_name, "empty name")
    if not isinstance(hash_value, str):
        return ListError(line_no, raw_name, "hash not a string")
    if isinstance(bytes_value, bool) or not isinstance(bytes_value, int):
        return ListError(line_no, raw_name, "bytes not an integer")
    if bytes_value < 0:
        return ListError(line_no, raw_name, "bytes negative")

    return ListRow(name, hash_value, bytes_value, line_no)


def iter_list_rows(list_path):
    """流式逐行解析 .list，yield ListRow / ListError（空行不 yield）。"""
    with open(list_path, "rb") as fh:
        line_no = 0
        for raw_line in fh:
            line_no += 1
            # 去掉行尾换行，避免影响空行判断（保留其它字节原样交给 JSON 解析）。
            item = parse_list_line(raw_line, line_no)
            if item is not None:
                yield item


# ---------------------------------------------------------------------------
# 命令构造
# ---------------------------------------------------------------------------

def build_swift_argv(swift_base_argv, container, name):
    return list(swift_base_argv) + ["download", "--output", "-", container, name]


def build_pipe_argv(s5cmd_base_argv, bucket, name):
    return list(s5cmd_base_argv) + ["pipe", "s3://%s/%s" % (bucket, name)]


def build_head_argv(s5cmd_base_argv, bucket, name):
    return list(s5cmd_base_argv) + ["head", "s3://%s/%s" % (bucket, name)]


# ---------------------------------------------------------------------------
# stderr 排空线程
# ---------------------------------------------------------------------------

class StderrDrain(threading.Thread):
    """持续读取一个管道的 stderr，防止缓冲写满阻塞；截断保留前若干字节。"""

    def __init__(self, stream):
        super().__init__(daemon=True)
        self._stream = stream
        self._buf = bytearray()
        self._truncated = False

    def run(self):
        stream = self._stream
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                if not self._truncated:
                    remaining = STDERR_SNIPPET_BYTES - len(self._buf)
                    if len(chunk) <= remaining:
                        self._buf.extend(chunk)
                    else:
                        self._buf.extend(chunk[:remaining])
                        self._truncated = True
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def text(self):
        data = bytes(self._buf).decode("utf-8", errors="replace")
        if self._truncated:
            data += "...<truncated>"
        return data


def make_error(stage, exit_code, snippet):
    return {"stage": stage, "exit_code": exit_code, "stderr_snippet": snippet}


# ---------------------------------------------------------------------------
# 单对象迁移
# ---------------------------------------------------------------------------

def _kill_group(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def transfer_object(row, container, bucket, swift_base_argv, s5cmd_base_argv,
                    cancel_event):
    """完成单对象的 下载→管道→上传，返回 (status, after_etag, head, error, duration_ms)。

    成功（swift 与 s5cmd 均 0）返回 ("__piped__", None, None, None, ms)，
    由调用方继续做 head 校验；失败返回具体失败 status。
    """
    start = time.time()
    swift_proc = None
    s5cmd_proc = None
    swift_thread = None
    s5cmd_thread = None
    status = None
    error = None

    swift_argv = build_swift_argv(swift_base_argv, container, row.name)
    s5cmd_argv = build_pipe_argv(s5cmd_base_argv, bucket, row.name)

    try:
        swift_proc = subprocess.Popen(
            swift_argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        swift_thread = StderrDrain(swift_proc.stderr)
        swift_thread.start()

        s5cmd_proc = subprocess.Popen(
            s5cmd_argv,
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        s5cmd_thread = StderrDrain(s5cmd_proc.stderr)
        s5cmd_thread.start()

        # 搬运字节：固定块大小，绝不无参 read() 全吞。
        write_stdin = s5cmd_proc.stdin
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise _Cancelled()
                chunk = swift_proc.stdout.read(CHUNK_SIZE)
                if not chunk:
                    break
                write_stdin.write(chunk)
                write_stdin.flush()
        except _Cancelled:
            status = "upload_failed"
        except (BrokenPipeError, OSError):
            # 下游早退（s5cmd 挂了）或读端异常：进入统一收敛，由退出码裁定。
            status = "__broken_pipe__"
        finally:
            try:
                write_stdin.close()
            except Exception:
                pass

        # 先 close stdin，再 wait 两个子进程。
        if status == "__broken_pipe__" or status == "upload_failed":
            # 任一子进程可能仍存活，整组杀掉避免卡在 wait。
            _kill_group(swift_proc)
            _kill_group(s5cmd_proc)

        swift_rc = swift_proc.wait()
        s5cmd_rc = s5cmd_proc.wait()

        # wait 之后再 join stderr 线程，确保最后几行不丢。
        if swift_thread is not None:
            swift_thread.join()
        if s5cmd_thread is not None:
            s5cmd_thread.join()

        swift_text = swift_thread.text() if swift_thread else ""
        s5cmd_text = s5cmd_thread.text() if s5cmd_thread else ""

        if status == "upload_failed":  # 被取消
            error = make_error("s5cmd", s5cmd_rc, s5cmd_text)
        else:
            # 源头优先：swift 非零 → download_failed（即便 s5cmd 也非零）。
            if swift_rc != 0:
                status = "download_failed"
                error = make_error("swift", swift_rc, swift_text)
            elif s5cmd_rc != 0:
                status = "upload_failed"
                error = make_error("s5cmd", s5cmd_rc, s5cmd_text)
            else:
                status = "__piped__"

    except FileNotFoundError as exc:
        status = "download_failed"
        error = make_error("swift", None, "command not found: %s" % exc)
    except Exception as exc:
        status = "download_failed"
        error = make_error("swift", None, "unexpected: %s" % exc)
    finally:
        # 兜底：确保子进程与管道都回收。
        for proc in (swift_proc, s5cmd_proc):
            if proc is not None:
                try:
                    if proc.poll() is None:
                        _kill_group(proc)
                        proc.wait()
                except Exception:
                    pass
        if swift_thread is not None and swift_thread.is_alive():
            swift_thread.join()
        if s5cmd_thread is not None and s5cmd_thread.is_alive():
            s5cmd_thread.join()
        for proc in (swift_proc, s5cmd_proc):
            if proc is not None:
                for stream in (proc.stdout, proc.stdin):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass

    duration_ms = int((time.time() - start) * 1000)
    return status, None, None, error, duration_ms


class _Cancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# head 校验
# ---------------------------------------------------------------------------

_MULTIPART_RE = re.compile(r"^[0-9a-fA-F]+-\d+$")


def run_head(s5cmd_base_argv, bucket, name):
    """执行 s5cmd head，返回 (ok, head_dict_or_none, error_or_none)。"""
    argv = build_head_argv(s5cmd_base_argv, bucket, name)
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return False, None, make_error("head", None, "command not found: %s" % exc)

    drain = StderrDrain(proc.stderr)
    drain.start()
    try:
        out = proc.stdout.read()
    finally:
        rc = proc.wait()
        drain.join()
        try:
            proc.stdout.close()
        except Exception:
            pass

    stderr_text = drain.text()
    if rc != 0:
        return False, None, make_error("head", rc, stderr_text)
    try:
        head = json.loads(out.decode("utf-8", errors="replace"))
    except Exception as exc:
        return False, None, make_error("head", rc, "invalid JSON: %s; %s" % (exc, stderr_text))
    if not isinstance(head, dict):
        return False, None, make_error("head", rc, "head output not a JSON object")

    return True, head, None


def decide_status(row, head):
    """按固定优先级判定 status：head_failed→size_mismatch→multipart→hash_mismatch→success。

    head 已确认可用（非零/非法/缺字段由 run_head + 调用方先处理）。
    返回 (status, after_etag, error)。
    """
    etag = head.get("etag")
    # 真实 s5cmd head 对 0 字节对象会省略 size 字段（视作 0）。
    if "size" in head and head.get("size") is not None:
        size = head.get("size")
    else:
        size = 0
    try:
        size_int = int(size)
    except (TypeError, ValueError):
        size_int = None

    # 2. size 不符
    if size_int is None or size_int != row.bytes:
        return "size_mismatch", etag, None
    # 3. 分片
    if isinstance(etag, str) and _MULTIPART_RE.match(etag):
        return "multipart_unverifiable", etag, None
    # 4. hash 不符
    if not isinstance(etag, str) or etag != row.hash:
        return "hash_mismatch", etag, None
    # 5. success
    return "success", etag, None


def head_missing_fields(head):
    """head 成功但缺 etag 视为 head_failed。返回缺失说明或 None。

    注：真实 s5cmd head 对 0 字节对象会省略 size 字段，故 size 缺失不判 head_failed
    （在 decide_status 中按 0 处理）。
    """
    missing = []
    if "etag" not in head or head.get("etag") in (None, ""):
        missing.append("etag")
    return missing or None


# ---------------------------------------------------------------------------
# worker 主流程
# ---------------------------------------------------------------------------

def process_object(row, ctx):
    """处理一个合法 ListRow，返回汇总记录 dict。"""
    # 先做 swift→s5cmd 管道。
    status, _ae, _hd, error, duration_ms = transfer_object(
        row, ctx.container, ctx.bucket,
        ctx.swift_base_argv, ctx.s5cmd_base_argv, ctx.cancel_event,
    )

    head_obj = None
    after_etag = None

    if status == "__piped__":
        ok, head, herr = run_head(ctx.s5cmd_base_argv, ctx.bucket, row.name)
        if not ok:
            status = "head_failed"
            error = herr
        else:
            missing = head_missing_fields(head)
            if missing:
                status = "head_failed"
                error = make_error("head", 0, "missing field(s): %s" % ",".join(missing))
            else:
                head_obj = head
                status, after_etag, derr = decide_status(row, head)
                if derr is not None:
                    error = derr

    record = {
        "name": row.name,
        "container": ctx.container,
        "bucket": ctx.bucket,
        "status": status,
        "list_hash": row.hash,
        "after_etag": after_etag,
        "head": head_obj,
        "duration_ms": duration_ms,
        "error": error,
    }
    return record


def process_error(error_row, ctx):
    record = {
        "name": error_row.raw_name,
        "container": ctx.container,
        "bucket": ctx.bucket,
        "status": "list_error",
        "list_hash": None,
        "after_etag": None,
        "head": None,
        "duration_ms": 0,
        "error": make_error("list", None, "line %d: %s" % (error_row.line_no, error_row.reason)),
    }
    return record


# ---------------------------------------------------------------------------
# 调度上下文
# ---------------------------------------------------------------------------

class Context(object):
    def __init__(self, args, swift_base_argv, s5cmd_base_argv, cancel_event):
        self.container = args.container
        self.bucket = args.bucket
        self.swift_base_argv = swift_base_argv
        self.s5cmd_base_argv = s5cmd_base_argv
        self.cancel_event = cancel_event


def run_workers(ctx, row_queue, summarizer, logger, parallel):
    """起恰好 parallel 个 worker 线程消费队列，直到哨兵。"""
    sentinel = object()

    def worker():
        while True:
            item = row_queue.get()
            try:
                if item is sentinel:
                    return
                if ctx.cancel_event.is_set():
                    continue
                if isinstance(item, ListError):
                    record = process_error(item, ctx)
                else:
                    record = process_object(item, ctx)
                ok = summarizer.write_object(record)
                if ok:
                    if record["status"] == "success":
                        logger.info('name="%s" status=success duration_ms=%d'
                                    % (record["name"], record["duration_ms"]))
                    elif record["status"] == "multipart_unverifiable":
                        logger.warn('name="%s" status=multipart_unverifiable duration_ms=%d'
                                    % (record["name"], record["duration_ms"]))
                    elif record["status"] == "list_error":
                        logger.error('line=%s stage=list name="%s" status=list_error'
                                     % (record["error"]["stderr_snippet"], record["name"]))
                    else:
                        logger.warn('name="%s" status=%s duration_ms=%d'
                                    % (record["name"], record["status"], record["duration_ms"]))
                else:
                    logger.error('name="%s" summary_write_failed status=%s'
                                 % (record["name"], record["status"]))
            finally:
                row_queue.task_done()

    threads = []
    for _ in range(parallel):
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        threads.append(t)
    return threads, sentinel


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    args = parse_args(argv)

    parallel = clamp_parallel(args.parallel)

    # 命令 base 解析（缺失/空由 argparse 的 required 保证；此处处理空串）。
    try:
        swift_base_argv = shlex.split(args.swift_cmd)
        s5cmd_base_argv = shlex.split(args.s5cmd_cmd)
    except ValueError as exc:
        sys.stderr.write("命令解析失败: %s\n" % exc)
        return 2
    if not swift_base_argv:
        sys.stderr.write("--swift-cmd 为空\n")
        return 2
    if not s5cmd_base_argv:
        sys.stderr.write("--s5cmd-cmd 为空\n")
        return 2

    if not os.path.isfile(args.list):
        sys.stderr.write(".list 文件不存在: %s\n" % args.list)
        return 2

    run_id = make_run_id()
    summary_path = resolve_summary_path(args.summary, run_id)
    ensure_parent_dir(summary_path)
    ensure_parent_dir(args.log)

    logger = Logger(args.log)
    summarizer = Summarizer(summary_path, run_id, args.bucket)

    logger.info("run_id=%s container=%s bucket=%s parallel=%d summary=%s"
                % (run_id, args.container, args.bucket, parallel, summary_path))

    cancel_event = threading.Event()

    def handle_signal(signum, frame):
        if not cancel_event.is_set():
            logger.warn("received signal %d, stopping dispatch and terminating in-flight" % signum)
        cancel_event.set()

    prev_int = signal.signal(signal.SIGINT, handle_signal)
    prev_term = signal.signal(signal.SIGTERM, handle_signal)

    row_queue = queue.Queue(maxsize=parallel * QUEUE_FACTOR)
    ctx = Context(args, swift_base_argv, s5cmd_base_argv, cancel_event)

    threads, sentinel = run_workers(ctx, row_queue, summarizer, logger, parallel)

    exit_code = 0
    try:
        for item in iter_list_rows(args.list):
            if cancel_event.is_set():
                break
            while True:
                if cancel_event.is_set():
                    break
                try:
                    row_queue.put(item, timeout=0.5)
                    break
                except queue.Full:
                    continue
            if cancel_event.is_set():
                break
    except Exception as exc:
        logger.error("read .list failed: %s" % exc)
        exit_code = 2
    finally:
        # 放 parallel 个哨兵，让 worker 退出。
        for _ in range(parallel):
            while True:
                try:
                    row_queue.put(sentinel, timeout=0.5)
                    break
                except queue.Full:
                    if all(not t.is_alive() for t in threads):
                        break
                    continue
        for t in threads:
            t.join()

    total, ok, fail, mp = summarizer.write_summary()
    summarizer.close()

    if mp > 0:
        logger.warn("%d objects multipart_unverifiable (content not verified)" % mp)
    if summarizer.counters.get("write_error", 0) > 0:
        fail += summarizer.counters["write_error"]
        exit_code = 1

    logger.info("done total=%d ok=%d fail=%d multipart=%d exit=%d"
                % (total, ok, fail, mp, (1 if fail > 0 else exit_code)))
    logger.close()

    # 退出码：任一计失败对象或 list 已全 0 才 0。
    if fail > 0:
        return 1
    if exit_code != 0:
        return exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main())
