# migrate_to_s3.py 脚本分析报告

- 分析对象：`migrate_to_s3.py`（当前工作区版本，共 909 行）
- 分析日期：2026-12-02
- 适用场景：消费对象清单 `.list`，把 OpenStack Swift 中的对象批量迁移到 S3 兼容存储

---

## 1. 执行摘要（给客户的结论）

**一句话结论：本脚本是一个"源端只读、目标端写入"的迁移工具。它没有任何删除命令，不会删除 Swift 源对象，也不会删除 S3 目标对象；但它会以流式上传方式向 S3 写入对象，如果目标端已存在同名 key，会被覆盖。**

核心事实：

1. **源端 Swift 完全只读**：只调用 `swift download --output -`，把对象内容读到标准输出，不修改、不删除源对象。
2. **S3 目标端只写不删**：只调用 `s5cmd pipe`（上传）和 `s5cmd head`（读取元数据校验），**没有调用 `s5cmd rm`、没有 S3 DeleteObject、也没有 `sync --delete`**。
3. **脚本没有任何删除数据的行为**：
   - 无 HTTP `DELETE` 调用；
   - 无 `os.remove`、`os.unlink`、`shutil.rmtree`；
   - 本地日志和汇总文件都以追加模式（`"a"`）打开，不清空、不删除。
4. **重点注意：存在目标端"覆盖写"风险，不是删除但可能造成目标旧数据被替换。**
   - `s5cmd pipe s3://<bucket>/<object>` 是上传操作；
   - 如果目标 bucket 中已经存在同名 key，上传会覆盖原有对象内容；
   - 脚本不做目标端存在性检查、不做前缀隔离、不做去重；
   - `.list` 中重复的对象名、或并行任务中同名对象，会多次写入同一个 key，最终结果是后完成的写入生效，结果具有不确定性。
5. **中断时只终止子进程，不删除数据**：收到 SIGINT/SIGTERM 后，脚本通过 `SIGKILL` 终止正在运行的 `swift`/`s5cmd` 子进程；这是进程操作，不是数据删除。但中断可能留下未完成的上传，脚本不会清理，需要人工或 S3 生命周期规则处理。

### 删除与覆盖风险总览

| 检查项 | 结论 | 说明 |
|---|---|---|
| 删除 Swift 源对象 | 不存在 | 只调用 `swift download`，只读 |
| 删除 S3 目标对象 | 不存在 | 无 `s5cmd rm`、无 S3 删除 API |
| 清空 S3 目标 bucket | 不存在 | 没有 mirror/sync/delete 逻辑 |
| 删除本地文件 | 不存在 | 无 `os.remove`/`os.unlink`/`rmtree` |
| 清空本地日志或汇总 | 不存在 | 均以追加模式打开 |
| **覆盖 S3 同名对象** | **存在（重点）** | `s5cmd pipe` 上传会覆盖同名 key |
| 中断时终止子进程 | 存在 | `SIGKILL` 进程组，不是数据删除 |
| 中断留下未完成上传 | 可能 | 脚本不清理，需人工处理 |

> 【重点标注】**脚本不存在删除数据行为。** 但迁移本身会向 S3 写入并可能覆盖同名对象，客户必须把目标 bucket/prefix 当作"可写、可覆盖"的区域来管理。

---

## 2. 脚本是做什么的

### 2.1 输入

| 输入 | 说明 |
|---|---|
| `--list` | 输入清单文件，UTF-8 JSONL，通常由 `swift_api_pull_objects_optimized.py` 生成 |
| `--container` | Swift 源容器名 |
| `--bucket` | 目标 S3 bucket 名 |
| `--parallel` | 并发数，默认 10，合法范围 1..256，非法值回退默认 |
| `--swift-cmd` | Swift 命令 base（含认证参数），脚本会在后面追加 `download` 动词 |
| `--s5cmd-cmd` | s5cmd 命令 base（含 endpoint 参数），脚本会在后面追加 `pipe` 或 `head` |
| `--summary` | 汇总输出路径：以 `/` 结尾视为目录，生成 `summary-<run_id>.jsonl`；否则视为文件前缀，生成 `<prefix>-<run_id>.jsonl` |
| `--log` | 运行日志路径，父目录自动创建 |

### 2.2 单对象迁移方式

脚本对 `.list` 中每个对象执行流式管道：

```text
swift download --output - <container> <object>
        │  （标准输出：对象原始字节）
        ▼
s5cmd pipe s3://<bucket>/<object>
```

上传完成后，再执行：

```text
s5cmd head s3://<bucket>/<object>
```

用 `head` 返回的 `size` 和 `etag` 与 `.list` 中的 `bytes` 和 `hash` 校验，并把结果写入 JSONL 汇总文件和运行日志。

### 2.3 输出

| 输出 | 写入方式 | 说明 |
|---|---|---|
| 运行日志 | 追加（`"a"`） | 同时写 stderr 和 `--log` 指定文件；线程安全 |
| 对象汇总 JSONL | 追加（`"a"`） | 每个对象一行；运行结束追加一行 `summary`；文件名包含唯一 `run_id` |
| S3 对象 | 上传（覆盖写） | 通过 `s5cmd pipe` 写入目标 bucket |
| 本地目录 | 创建 | `ensure_parent_dir` 自动创建日志/汇总的父目录 |

### 2.4 脚本不做什么

- 不删除 Swift 源对象；
- 不删除 S3 目标对象；
- 不做目标端同步删除（没有 `sync --delete`）；
- 不读取历史汇总跳过已完成对象——**每次运行都是全量重传**；
- 不自动重试：每个对象单次运行只尝试一次，失败即写入终态；
- 不设置 Content-Type（由 s5cmd 自行推断，可能与源不一致）；
- 不去重：`.list` 中重复的 `name` 各行独立迁移；
- 不校验 Content-Type，只校验目标 `size` 和 `etag`。

---

## 3. 总体运行流程图

### 3.1 Mermaid 流程图

```mermaid
flowchart TD
    A["启动 migrate_to_s3.py<br/>传入 list、container、bucket、parallel<br/>swift-cmd、s5cmd-cmd、summary、log"] --> B["parse_args 解析参数"]
    B --> C["clamp_parallel 并发数钳制"]
    C --> D["shlex.split 解析 swift/s5cmd 命令 base"]
    D --> E{"命令与 .list 是否有效？"}
    E -- "否" --> E1["报错并退出<br/>退出码 2"]
    E -- "是" --> F["make_run_id 生成运行 ID<br/>resolve_summary_path 确定汇总路径"]
    F --> G["ensure_parent_dir 创建父目录<br/>Logger 与 Summarizer 以追加模式打开"]
    G --> H["注册 SIGINT/SIGTERM 处理<br/>创建取消事件 cancel_event"]
    H --> I["run_workers 启动 parallel 个 worker 线程"]
    I --> J["主线程逐行读取 .list<br/>解析为 ListRow 或 ListError"]
    J --> K["放入有界队列<br/>队列满则等待（背压）"]
    K --> L["worker 从队列取任务"]
    L --> M{"任务类型"}
    M -- "ListRow 合法对象" --> N["process_object<br/>下载 → 管道上传 → head 校验"]
    M -- "ListError 错误行" --> O["process_error<br/>生成 list_error 记录"]
    N --> P["Summarizer.write_object<br/>追加一条对象 JSONL"]
    O --> P
    P --> Q["Logger 写运行日志"]
    Q --> R{".list 是否还有下一行？"}
    R -- "是" --> J
    R -- "否" --> S["放入哨兵<br/>等待所有 worker 退出"]
    S --> T["write_summary 追加汇总行<br/>关闭日志与汇总文件"]
    T --> U{"是否存在失败对象或写入错误？"}
    U -- "是" --> U1["退出码 1"]
    U -- "否" --> U2["退出码 0<br/>读取 .list 异常时为 2"]
```

### 3.2 文字版流程

1. **解析参数**：`parse_args()` 通过 argparse 读取全部必需参数；参数缺失或格式错误时 argparse 直接返回退出码 2。
2. **并发钳制**：`clamp_parallel()` 把 `--parallel` 限制在 1..256；非法值回退默认值 10。
3. **解析外部命令**：`shlex.split()` 把 `--swift-cmd` 和 `--s5cmd-cmd` 拆成参数数组；解析失败或为空返回退出码 2。
4. **检查清单文件**：`--list` 不存在返回退出码 2。
5. **准备输出**：`make_run_id()` 生成含 UTC 时间和随机后缀的运行 ID；`resolve_summary_path()` 确定汇总文件路径；`ensure_parent_dir()` 创建父目录；`Logger` 和 `Summarizer` 以追加模式打开文件。
6. **注册信号处理**：收到 SIGINT/SIGTERM 时设置取消事件，停止继续派发任务，并终止正在传输的子进程。
7. **启动 worker**：`run_workers()` 启动恰好 `parallel` 个 daemon 线程，从有界队列取任务。
8. **主线程派发**：`iter_list_rows()` 流式逐行读取 `.list`，空行跳过，合法行/错误行放入队列；队列满时主线程等待（背压），防止内存无限增长。
9. **worker 处理**：
   - 合法对象：`process_object()` 执行下载→上传→head 校验；
   - 错误行：`process_error()` 生成 `list_error` 记录；
   - 每条记录由 `Summarizer.write_object()` 追加到汇总文件，并写日志。
10. **收尾**：主线程放入哨兵，等待所有 worker 退出；`write_summary()` 追加运行汇总行；关闭文件。
11. **退出码**：存在失败对象或汇总写入失败返回 1；读取 `.list` 异常返回 2；全部成功返回 0。

### 3.3 数据流向简图

```mermaid
flowchart LR
    L[".list 对象清单"] --> P["migrate_to_s3.py"]
    S["Swift 源容器"] -- "swift download（只读）" --> P
    P -- "流式字节（管道）" --> T["S3 目标 bucket"]
    P -- "s5cmd head（只读校验）" --> T
    P -- "追加" --> J["运行日志文件"]
    P -- "追加" --> U["JSONL 汇总文件"]
```

---

## 4. 单对象迁移流程图

### 4.1 Mermaid 流程图

```mermaid
flowchart TD
    A["process_object 开始"] --> B["transfer_object<br/>构造并启动 swift download --output -"]
    B --> C["启动 s5cmd pipe s3://bucket/key"]
    C --> D["StderrDrain 线程<br/>持续排空两个子进程的 stderr"]
    D --> E["按 1 MiB 块循环搬运字节<br/>swift stdout → s5cmd stdin"]
    E --> F{"是否取消或管道断开？"}
    F -- "收到取消信号" --> F1["status 标记为 upload_failed<br/>杀掉两个子进程组"]
    F -- "管道断开" --> F2["status 标记为待定<br/>杀掉两个子进程组"]
    F -- "正常读完" --> G["关闭 s5cmd stdin<br/>等待两个子进程退出"]
    F1 --> G
    F2 --> G
    G --> H{"子进程退出码"}
    H -- "swift 非 0" --> H1["download_failed"]
    H -- "s5cmd 非 0" --> H2["upload_failed"]
    H -- "两者均为 0" --> I["run_head<br/>执行 s5cmd head"]
    I --> J{"head 是否成功且输出合法 JSON？"}
    J -- "否" --> J1["head_failed"]
    J -- "是" --> K{"etag 字段是否存在？"}
    K -- "否" --> K1["head_failed"]
    K -- "是" --> L{"目标 size 是否等于清单 bytes？"}
    L -- "否" --> L1["size_mismatch"]
    L -- "是" --> M{"etag 是否为分片格式？"}
    M -- "是" --> M1["multipart_unverifiable<br/>内容未校验，不计失败"]
    M -- "否" --> N{"etag 是否等于清单 hash？"}
    N -- "否" --> N1["hash_mismatch"]
    N -- "是" --> O["success"]
    H1 --> P["生成汇总记录<br/>name/status/hash/etag/head/error/duration"]
    H2 --> P
    J1 --> P
    K1 --> P
    L1 --> P
    M1 --> P
    N1 --> P
    O --> P
    P --> Q["Summarizer 追加 JSONL<br/>worker 写日志"]
```

### 4.2 文字版流程

1. `process_object()` 调用 `transfer_object()`。
2. `transfer_object()` 构造并启动两个子进程：
   - `swift download --output - <container> <object>`，标准输出作为数据源；
   - `s5cmd pipe s3://<bucket>/<object>`，标准输入作为数据接收端。
3. 为两个子进程各启动一个 `StderrDrain` 线程，持续读取 stderr，防止缓冲区写满导致子进程阻塞；每个 stderr 最多保留前 4096 字节用于错误记录。
4. 在 Python 层按固定 1 MiB 块循环搬运字节，不一次性读入整个对象，控制内存占用。
5. 搬运过程中检查取消事件；收到取消信号则终止两个子进程组。
6. 关闭 s5cmd 的 stdin，等待两个子进程退出，并等待 stderr 线程结束。
7. 按"源头优先"规则判定：
   - `swift` 非零 → `download_failed`；
   - 否则 `s5cmd` 非零 → `upload_failed`；
   - 两者均为 0 → 进入 head 校验。
8. `run_head()` 执行 `s5cmd head`，要求退出码为 0 且输出合法 JSON 对象；否则 `head_failed`。
9. `head_missing_fields()` 检查 `etag` 是否存在；缺失则 `head_failed`。
10. `decide_status()` 按固定优先级判定：
    - 目标 `size` 缺失按 0 处理；非整数或不等于清单 `bytes` → `size_mismatch`；
    - `etag` 匹配"十六进制-数字"分片格式 → `multipart_unverifiable`（不计失败，但内容未校验）；
    - `etag` 不是字符串或与清单 `hash` 不一致 → `hash_mismatch`；
    - 否则 → `success`。
11. 生成汇总记录，由 worker 追加写入 JSONL 并写日志。

---

## 5. 函数详解

### 5.1 日志与通用工具

| 函数/类 | 作用（通俗说明） | 数据影响 |
|---|---|---|
| `sanitize_log(value)` | 把日志内容转义成安全的单行文本：转义反斜杠、换行、回车、制表符、C0/C1 控制字符、DEL、零宽字符、BOM、方向控制字符，防止终端转义注入和日志伪造。 | 只生成字符串 |
| `Logger` 类 | 线程安全的日志器：同时写 stderr 和日志文件，使用同一把锁避免多线程日志交错；文件以追加模式打开；`info`/`warn`/`error` 写不同级别；`close` 关闭文件。 | **日志文件只追加**，不清空、不删除 |
| `Logger.__init__(path)` | 保存锁；如果路径非空，以 `"a"` 追加模式打开日志文件。 | 创建或追加日志文件 |
| `Logger._write(level, message)` | 拼接 UTC 时间、级别和转义后的消息，写 stderr 与日志文件并刷新。 | 追加日志 |
| `Logger.info/warn/error(message)` | 分别写 INFO/WARN/ERROR 级别日志。 | 追加日志 |
| `Logger.close()` | 线程安全地关闭日志文件。 | 关闭文件句柄 |
| `_utc_now_iso()` | 返回当前 UTC 时间，格式 `YYYY-MM-DDTHH:MM:SSZ`。 | 纯计算 |
| `make_error(stage, exit_code, snippet)` | 生成统一错误字典：`stage`（失败阶段）、`exit_code`、`stderr_snippet`（stderr 片段）。 | 纯数据结构 |
| `_kill_group(proc)` | 终止一个子进程所在的进程组，优先 `SIGKILL`；失败时回退 `proc.kill()`。用于取消或管道断开时避免子进程卡住。 | **只终止进程，不删除数据** |
| `_Cancelled` 异常类 | 内部使用的取消信号异常，用于中断字节搬运循环。 | 无 |

### 5.2 参数解析与路径

| 函数 | 作用（通俗说明） | 数据影响 |
|---|---|---|
| `parse_args(argv)` | 用 argparse 定义并解析全部命令行参数：`--list`、`--container`、`--bucket`、`--parallel`、`--swift-cmd`、`--s5cmd-cmd`、`--summary`、`--log`；必填参数缺失时退出码 2。 | 只读参数 |
| `clamp_parallel(value)` | 把并发数限制在 1..256；`None`、非整数或越界时回退默认值 10。 | 纯计算 |
| `make_run_id()` | 生成运行 ID：UTC 时间戳 + 6 位随机十六进制后缀，用于区分每次运行。 | 纯计算 |
| `resolve_summary_path(summary_arg, run_id)` | 决定汇总文件路径：参数以 `/` 结尾视为目录，生成 `<dir>/summary-<run_id>.jsonl`；否则视为文件前缀，生成 `<prefix>-<run_id>.jsonl`。 | 纯字符串处理 |
| `ensure_parent_dir(path)` | 确保目标文件的父目录存在；不存在则用 `os.makedirs(..., exist_ok=True)` 创建。 | **只创建目录，不删除** |

### 5.3 汇总文件

| 方法 | 作用（通俗说明） | 数据影响 |
|---|---|---|
| `Summarizer.__init__(path, run_id, bucket)` | 以 `"a"` 追加模式打开汇总文件；保存运行 ID、bucket；初始化计数器：成功、失败、分片未校验、写入错误。 | 创建或追加汇总文件 |
| `Summarizer.write_object(record)` | 为对象记录补充 `run_id` 和 `record_type`，按固定字段顺序序列化为一行 JSON 并追加；线程安全；成功写盘返回 True；失败增加 `write_error` 计数并返回 False。 | **只追加，不覆盖、不删除** |
| `Summarizer.write_summary()` | 追加一行运行汇总：总数、成功数、失败数、分片未校验数；返回统计结果。 | 追加汇总行 |
| `Summarizer.close()` | 关闭汇总文件。 | 关闭文件句柄 |

### 5.4 `.list` 解析

| 函数/类 | 作用（通俗说明） | 数据影响 |
|---|---|---|
| `ListRow` 类 | 表示一条合法对象记录，保存 `name`、`hash`、`bytes`、`line_no`。 | 内存对象 |
| `ListError` 类 | 表示一条错误记录，保存行号、原始名称、错误原因。 | 内存对象 |
| `parse_list_line(raw_line, line_no)` | 解析一行 `.list`：空行返回 `None`；非法 JSON、非对象、`name` 为空、`hash` 非字符串、`bytes` 非整数或为负数，返回 `ListError`；合法返回 `ListRow`。 | 纯解析 |
| `iter_list_rows(list_path)` | 以二进制流式逐行读取 `.list`，逐行调用 `parse_list_line`，产出 `ListRow`/`ListError`；空行不产出。 | **只读清单文件** |

### 5.5 命令构造

| 函数 | 作用（通俗说明） | 数据影响 |
|---|---|---|
| `build_swift_argv(swift_base_argv, container, name)` | 在 Swift 命令 base 后追加 `download --output - <container> <name>`，得到完整下载命令。 | 纯字符串拼接 |
| `build_pipe_argv(s5cmd_base_argv, bucket, name)` | 在 s5cmd 命令 base 后追加 `pipe s3://<bucket>/<name>`，得到流式上传命令。 | 纯字符串拼接 |
| `build_head_argv(s5cmd_base_argv, bucket, name)` | 在 s5cmd 命令 base 后追加 `head s3://<bucket>/<name>`，得到元数据查询命令。 | 纯字符串拼接 |

### 5.6 stderr 排空线程

| 方法 | 作用（通俗说明） | 数据影响 |
|---|---|---|
| `StderrDrain.__init__(stream)` | 保存子进程的 stderr 流；初始化最多 4096 字节的缓冲区和截断标记。 | 无 |
| `StderrDrain.run()` | 持续读取 stderr 直到流结束，防止子进程因为 stderr 缓冲区写满而阻塞；只保留前 4096 字节，超出标记截断；结束时关闭流。 | 只读子进程输出 |
| `StderrDrain.text()` | 把缓冲区按 UTF-8 解码（非法字节替换），如果发生截断则追加 `...<truncated>`。 | 纯数据处理 |

### 5.7 单对象迁移

| 函数 | 作用（通俗说明） | 数据影响 |
|---|---|---|
| `transfer_object(row, container, bucket, swift_base_argv, s5cmd_base_argv, cancel_event)` | 单对象完整传输：启动 `swift download` 和 `s5cmd pipe` 两个子进程，按 1 MiB 块搬运字节，处理取消和管道断开，等待退出码并返回状态。成功返回内部标记 `__piped__`，由调用方继续做 head 校验；失败返回 `download_failed`/`upload_failed` 及错误信息。 | **读取 Swift 源对象；写入 S3 目标对象（覆盖同名 key）** |
| `process_object(row, ctx)` | 处理一条合法对象记录：先 `transfer_object` 管道传输；如果成功，再执行 `run_head` 并校验，最终生成包含 `name`、`container`、`bucket`、`status`、`list_hash`、`after_etag`、`head`、`duration_ms`、`error` 的汇总记录。 | 读取源、写入目标、追加汇总 |

### 5.8 head 校验

| 函数 | 作用（通俗说明） | 数据影响 |
|---|---|---|
| `run_head(s5cmd_base_argv, bucket, name)` | 执行 `s5cmd head`，读取并解析目标对象元数据；命令非零退出或输出不是合法 JSON 对象时返回失败；成功返回 `(True, head, None)`。 | **只读目标对象元数据** |
| `decide_status(row, head)` | 按固定优先级判定对象状态：`size_mismatch` → `multipart_unverifiable` → `hash_mismatch` → `success`；0 字节对象的 `size` 缺失按 0 处理。返回 `(status, after_etag, error)`。 | 纯判定 |
| `head_missing_fields(head)` | 检查 head 结果是否缺少必要字段；当前只把缺失或为空的 `etag` 判为缺失，`size` 缺失不判缺失（按 0 处理）。返回缺失说明或 `None`。 | 纯校验 |

### 5.9 错误记录与调度

| 函数/类 | 作用（通俗说明） | 数据影响 |
|---|---|---|
| `process_error(error_row, ctx)` | 为一条 `.list` 错误行生成 `list_error` 汇总记录，错误信息包含行号和原因。 | 只生成记录 |
| `Context` 类 | 保存 worker 共享的上下文：容器名、bucket、Swift/s5cmd 命令 base、取消事件。 | 无 |
| `run_workers(ctx, row_queue, summarizer, logger, parallel)` | 启动恰好 `parallel` 个 daemon worker 线程消费队列；收到哨兵时退出；取消后跳过新任务；对每条记录写汇总和日志；最后调用 `task_done()`。返回线程列表和哨兵对象。 | 写汇总、写日志 |
| `main(argv=None)` | 程序入口：解析参数、钳制并发、拆分命令、校验输入、生成运行 ID、准备日志/汇总、注册信号、启动 worker、流式派发 `.list`、等待收尾、写汇总、计算退出码。 | 读清单；写 S3；追加日志/汇总；不删除文件 |

---

## 6. 删除与写入行为专项审计

### 6.1 外部命令审计

| 位置 | 外部命令 | 作用 | 对数据的影响 | 是否删除数据 |
|---|---|---|---|---|
| `transfer_object()` | `swift download --output -` | 从 Swift 读取对象到 stdout | 只读源对象 | 否 |
| `transfer_object()` | `s5cmd pipe s3://bucket/key` | 把流式字节上传到 S3 | **写入/覆盖目标同名对象** | 否（是覆盖写，不是删除） |
| `run_head()` | `s5cmd head s3://bucket/key` | 读取目标对象元数据 | 只读目标 | 否 |

脚本没有调用：

- `swift delete`；
- `s5cmd rm`；
- `s5cmd sync --delete`；
- 任何 S3 DeleteObject / DeleteObjects API；
- 任何容器删除操作。

### 6.2 本地文件操作审计

| 位置 | 操作 | 作用对象 | 性质 | 是否删除数据 |
|---|---|---|---|---|
| `Logger.__init__` | `open(path, "a")` | 运行日志 | 追加打开 | 否 |
| `Summarizer.__init__` | `open(path, "a")` | 汇总 JSONL | 追加打开 | 否 |
| `ensure_parent_dir` | `os.makedirs(..., exist_ok=True)` | 日志/汇总父目录 | 创建目录 | 否 |
| `_kill_group` | `os.killpg` / `proc.kill` | 子进程 | 终止进程 | 否 |
| 全脚本 | 无 `os.remove` | — | — | — |
| 全脚本 | 无 `os.unlink` | — | — | — |
| 全脚本 | 无 `shutil.rmtree` | — | — | — |
| 全脚本 | 无 `open(..., "w")` | — | — | — |

【重点】**脚本唯一的"删除类"操作是终止子进程（SIGKILL），不是删除文件或对象。** 本地日志/汇总只追加，不覆盖、不清空；S3 目标端只上传，不删除。

### 6.3 覆盖写风险详解

这是本脚本最需要客户关注的数据风险，虽然它不是"删除"：

| 场景 | 可能后果 | 说明 |
|---|---|---|
| 目标 bucket 已存在同名对象 | 原有对象被新上传内容替换 | `s5cmd pipe` 是上传写入；S3 对象写入是覆盖语义 |
| `.list` 中有重复对象名 | 同一 key 被多次写入 | 脚本不去重，重复行各自迁移 |
| 并行任务包含同名对象 | 多个 worker 同时写同一个 key | 最终由后完成的写入生效，结果不确定 |
| 多个迁移任务写同一 bucket/prefix | 互相覆盖 | 脚本没有目标端锁或冲突检测 |
| 对象名带前导 `/` 或 `//` | 生成不同的 S3 key，但不会删除已有对象 | 脚本保持 Swift name 到 S3 key 的 1:1 映射 |
| 中断时上传进行到一半 | 可能留下未完成上传/未完成分片 | 脚本不清理；单次 PUT 通常不会提交半截对象，分片上传需生命周期规则清理 |

**覆盖写不是删除，但对客户来说，效果上可能意味着"目标端旧数据被替换"。** 建议：

1. 使用专用的目标 bucket 或专用 prefix，不要与已有业务数据混用；
2. 迁移前确认目标对象是否允许被覆盖；
3. 保留源端 Swift 数据，直到迁移校验完成；
4. 如果目标端已有重要数据，迁移前做备份或版本控制（如 S3 版本化）；
5. 确保 `.list` 无重复对象名，避免同一 key 被并发写入。

### 6.4 中断行为说明

收到 SIGINT/SIGTERM 后：

- `cancel_event` 被设置，主线程停止继续派发新对象；
- 正在传输的对象会被检查取消事件，然后杀掉 `swift`/`s5cmd` 子进程组；
- 已经被 worker 从队列取出但还没开始处理的任务会被跳过，不写汇总；
- 已完成的对象记录保留在汇总文件中；
- **脚本不会删除任何已上传的对象，也不会回滚已写入的目标数据**；
- 如果此前没有失败记录，中断后退出码可能仍为 0，因此中断后必须检查汇总和日志，确认迁移是否完整。

---

## 7. 状态判定、汇总与退出码

### 7.1 对象状态

| 状态 | 含义 | 是否计失败 |
|---|---|---|
| `success` | 目标 size 与清单一致，etag 与清单 hash 一致 | 否 |
| `download_failed` | Swift 下载失败、命令不存在、传输异常 | 是 |
| `upload_failed` | s5cmd 上传失败、管道断开、被取消 | 是 |
| `head_failed` | `s5cmd head` 失败、输出非法、缺少 etag | 是 |
| `size_mismatch` | 目标 size 缺失为非 0、非法或与清单 bytes 不一致 | 是 |
| `hash_mismatch` | etag 不是字符串，或与清单 hash 不一致 | 是 |
| `multipart_unverifiable` | etag 为 `十六进制-数字` 分片格式，内容无法用单一 etag 校验 | 否（但内容未验证） |
| `list_error` | `.list` 某一行解析失败 | 是 |

说明：`multipart_unverifiable` 不计失败，但会单独统计并给出告警；它表示"上传可能成功，但内容完整性未被校验"。

### 7.2 汇总文件

每个对象写入一行 JSON，字段顺序固定：

```text
run_id, record_type, name, container, bucket, status,
list_hash, after_etag, head, duration_ms, error
```

运行结束追加一行 `summary`：

```text
run_id, record_type, bucket, total, ok, fail, multipart
```

汇总写入失败会增加 `write_error` 计数，并让最终退出码变为 1。

### 7.3 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 没有失败对象，且清单读取正常 |
| 1 | 存在失败对象（`download_failed`、`upload_failed`、`head_failed`、`size_mismatch`、`hash_mismatch`、`list_error` 等），或汇总写入失败 |
| 2 | 参数错误、命令解析失败/为空、`.list` 不存在，或读取 `.list` 异常 |

---

## 8. 并发、信号与已知局限

### 8.1 并发模型

- `--parallel` 个 worker 线程，每个 worker 独立执行一个对象迁移；
- 队列上限为 `parallel * 2`，防止主线程读入过快导致内存膨胀；
- 每个 worker 可能同时持有 `swift` 和 `s5cmd` 两个子进程；
- 并发过大可能先撞网络/CPU 瓶颈，或触发文件描述符上限（`ulimit -n`，EMFILE）；
- 同一容器不要并发运行多个迁移实例，否则同名对象可能互相覆盖。

### 8.2 已知局限与风险提示

| 局限 | 影响 | 建议 |
|---|---|---|
| 目标端覆盖写 | 同名对象被替换 | 使用专用 bucket/prefix，确认可覆盖，保留源端 |
| 不去重 | 重复对象被多次上传 | 上游 `.list` 去重；下游检查汇总重复 |
| 无自动重试 | 单次失败即终态 | 查看汇总后整批重跑；脚本总是全量重传 |
| 不读历史汇总 | 无法增量续传 | 需要增量时自行拆分 `.list` |
| Content-Type 不显式设置 | 目标类型可能与源不同 | 上游或迁移后自行修正 |
| hash 是历史值 | 源对象变更后可能误报 `hash_mismatch` | 迁移前重新拉取清单，或人工核查 |
| 含 `*` 或 `?` 的对象名 | s5cmd 因 glob 字符拒绝，导致 `upload_failed` | 上游规避此类 key |
| 密码放在命令 base | `ps`/argv 可能看到密码 | 使用受控环境、临时凭证或凭据代理 |
| 中断后可能留下未完成上传 | 目标端存在不完整数据/分片 | 迁移后核查汇总；配置 S3 生命周期清理分片 |
| 中断退出码可能为 0 | 误以为迁移完整 | 检查汇总的 total/ok/fail 和日志 |

### 8.3 安全设计

- 日志统一转义控制字符和不可见字符，防止终端转义注入；
- stderr 只保留前 4096 字节，避免大量错误输出拖垮程序；
- 子进程使用独立会话（`start_new_session=True`），取消时可以整组终止；
- 传输按固定 1 MiB 块搬运，避免一次性读入整个对象；
- 汇总和日志使用线程锁，避免多线程写乱；
- 密码和 token 不会写入日志（但注意命令 base 会出现在进程 argv 中，脚本头部已有提示）。

---

## 9. 总结

`migrate_to_s3.py` 的职责是：**读取 `.list` 对象清单，用 `swift download` 从源端流式读取对象，用 `s5cmd pipe` 写入目标 S3，再用 `s5cmd head` 校验 size/etag，并输出日志和 JSONL 汇总。**

从数据安全角度看：

- **不存在删除数据行为。** 没有 Swift/S3 删除 API，没有本地文件删除，没有清空/截断操作；日志和汇总只追加。
- **源端 Swift 完全只读。** 只有 `swift download`，不会修改或删除源对象。
- **目标端 S3 只写不删，但会覆盖同名 key。** 这是迁移工具的正常写入行为，也是客户最需要关注的风险点；请使用专用目标区域、确认覆盖策略、保留源数据并核查汇总。
- **中断只终止进程，不删除数据，也不回滚。** 中断后应检查汇总完整性，必要时重新运行（全量重传）。

**最终结论：脚本不存在删除数据行为；可以安全用于迁移，但必须把目标 S3 视为"可覆盖写入"区域，并做好迁移前确认与迁移后校验。**
