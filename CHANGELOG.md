# Changelog

语义化版本；格式遵循 [Keep a Changelog](https://keepachangelog.com/)。
协议事实的权威表述在 [`AGENTS.md`](AGENTS.md) 硬约束 1，本文只记变更。

## [Unreleased]

### Fixed — egress-agent 接口名 bind 解析 + 探针静态 resolver（egress-agent 0.7.0a1，2026-12-13）

one6 电信桶把 `bind_source` 从写死的 IP 换成接口名 `wlan0`（跟随 DHCP 漂移）后，
数据面和健康探针同时坏掉：

- `local_addr_for()` 把接口名原样交给 aiohttp 的 `local_addr`，而 aiohttp 只接受
  IP，每条 CONNECT 都报 `OSError: bind on address ('wlan0', 0): try again`
  → `ClientConnectorError`。现在先经 `SIOCGIFADDR` 解析成 IP；解析不到才原样返回，
  让调用方看到真实 bind 错误而不是被吞掉。
- 探针的域名解析也会被 source pin 影响：systemd-resolved 的 `127.0.0.53` 桩只应答
  回环来源的查询，带 pin 的 `getaddrinfo` 必失败。新增 `resolve_pinned()`：先不加
  pin 解析，再把数字地址交给 TCP 连接。
- 探针原打算「按 IP 建连 + 改写 URL」，那样 TLS 证书名不再匹配；改用
  `TCPConnector(server_hostname=...)` 又在该 aiohttp 版本上不存在（`TypeError`），
  直接把探针循环打死，`healthz` 恒为 `ready:false`。改为 `_StaticResolver` 把预解析
  结果喂给 aiohttp，URL 保持原域名，Host/SNI/证书校验全部正常。

实测 one6 `:10007` `healthz` `ready:true` 且 `egress_ip` 与数据面一致；egress-agent
76 passed + ruff + mypy 全绿。

### Removed — 彻底删除两层跨厂商兜底链（0.8.54，2026-11-26）

owner 要求「整顿、简化逻辑」，把两套跨厂商兜底全部清除，主链失败**直接回错误给
客户端**：

- **`upstreams/failover.py` 的 `FailoverAdapter`**（进程内）：包装主链，出口级
  故障（`ConnectionError` 或 429/5xx）时改投 `ZEN_FALLBACK_BASE_URL`（proxy_ms），
  带熔断窗口、日预算、模型改写、事故级留痕（`PRODUCTION INCIDENT`）。整个文件删除。
- **`edge/` 子系统**（双容器入口层）：`zen-gw-edge` 在首字节前把请求改投 proxy_ms，
  `EDGE_FALLBACK_*`。整个目录（`app`/`config`/`policy`/`__main__`）删除。

**为什么删**：两层都把逻辑搞复杂，且都把「兜底模型返回的 200」混进主链观测，无法
归因——2026-11-23 的上下文边界实验就差点据此得出错误结论。

**行为变化**：

- 主链失败直接回错误给客户端（客户端自行重试或换模型）。
- 出口池内部的多出口容错**保留**（cordon / 换 IP / 同一上游的兄弟桶重试）——那是
  同一上游的多出口容错，不是跨厂商备份模型。
- 池全灭时 `PoolDownError` 由 `dispatch` 翻成可重试 `503 egress_pool_down`。

**清理面**：`config.py`（`zen_fallback_*` 字段 + `_api_base`）、`upstreams/__init__.py`
（`build_adapter`）、`routes/_pipeline.py`（删 `with_fallback_note`/`fallback_log_fields`，
加 `PoolDownError` 分支）、`routes/_render.py`（删 fallback headers/note）、三个协议
路由、`insights/`（metrics/diagnose/render/`__init__` 去掉所有 fallback 指标与规则）、
`logsetup.py`（删 `fallback*`/`route` 字段）、`models.py`（`/healthz` 简化）、
`deploy/ecs/{compose.yml,env.example,README.md}`（改单容器）、脚本与测试。
`ZEN_FALLBACK_*` / `EDGE_FALLBACK_*` 环境变量、`/healthz` 的 `fallback` 块、
`fallback_*` JSONL 事件、`route=primary|fallback` 日志字段全部移除。

### Docs — deepseek-v4.1-flash-free 真实上下文重测（2026-11-26）

活体实测推翻了「200K 窗口」这个标称值，并记录了客户端真实压缩点：

- 官方 opencode CLI 的自动压缩点 = **170K**（本机 `opencode.db` 里 5 次
  `reason=auto` 压缩，压缩前 prompt 全部落在 166,976–169,962，即
  `200,000 × 0.85`）。
- 上游真实接受量远高于 200K，且**门不是 token 门**：中文 339,088 tok /
  ASCII 727,378 tok 均 200，英文散文 291,836 tok 就撞顶。边界按内容体积估算，
  完全确定性。
- 旧的 `at most 32000 prompt tokens` 文案已不存在，现为上游原文
  `... more tokens than this model's maximum context length allows ...`。

详见 `docs/MODEL_PROFILE.md` §14。探针与数据在
`scripts_local/ds_ctx_probe_20261126.py` / `ds_ctx_20261126_summary.json`。

### Fixed — 等响应头时被取消，bun 子进程既不 kill 也不 reap（0.8.53，2026-11-25）

`BunTransport.post()` 只在等 META 行处捕获 `TimeoutError`/`OSError`。
`CancelledError` 不在其中，于是这条路径上的取消直接穿出函数：

- 子进程继续跑，stdout/stderr 无人读取，把**出口那一跳**一直占着，
  直到 forward.ts 自己的 300s `AbortController` 到点（实测：取消后
  `killed=False`、`returncode=None`）；
- 客户端断连正好最容易落在这一段——等上游首字节是全请求最慢的窗口。

改为把 META 解析也挪进 `try`，用 `except BaseException` 兜底：
协议故障与 `CancelledError` 一律先 `_terminate()`（kill + 有界 reap）再
原样抛出。真实子进程端到端验证：取消后 `/proc/<pid>` 已消失（非僵尸）。

回归测试 `test_cancelled_header_wait_kills_the_forwarder`（回滚即复现
`assert proc.killed` 失败）。

### Fixed — 同名工具重复声明时反向映射只剩最后一个别名（0.8.52，2026-11-25）

0.8.51 让别名避开已占用名字，消除了重名，但反向映射仍由 `{原名: 别名}` 的字典
倒推——客户端把同一个内置名**声明两次**时，第二次覆盖第一次的条目，于是别名虽然
唯一（`client_bash` / `client_bash_2`），却只有最后一个是可还原的：

```
names:   ['client_bash', 'client_bash_2']
restore: {'client_bash_2': 'bash'}     # client_bash 不可还原
```

模型调 `client_bash`，网关原样交给客户端——一个它从没声明过的名字，调用被丢弃。

改为单独记录 `(原名, 别名)` 列表，反向映射从**列表**构建，每个别名都登记；
历史 `tool_calls` 的改写仍以**首个**声明为准（同名调用无法归属到某一次声明）。
回归测试 `test_every_renamed_declaration_is_restorable`（回滚即复现
`restore == {'client_bash_2': 'bash'}`）。

### Fixed — 工具名改写撞上客户端已有的 `client_*` 名字（0.8.51，2026-11-25）

形状门要求内置工具名齐全，所以客户端自己的 `bash` 会被改名为 `client_bash`。
别名是**固定**的，于是客户端**同时**声明 `bash` 和 `client_bash` 时，两个工具
都叫 `client_bash`：

- 上游收到重名工具，无法区分（实际执行哪一个取决于上游实现）；
- 更糟的是反向映射 `client_bash -> bash` 把**客户端自己那个 `client_bash`**
  的调用也改写成 `bash`——模型要调 A 工具，客户端执行的是 B 工具。

改为在取名时避开**所有已占用的名字**（内置集 + 客户端全部工具名），冲突时
确定性递增：`client_bash` → `client_bash_2` → `client_bash_3`。反向映射只登记
真正的别名，客户端原名不受影响。

回归测试 `test_rename_avoids_a_name_the_client_already_uses`、
`test_rename_steps_past_several_taken_aliases`（回滚到固定别名即复现
`['client_bash','client_bash','client_bash_2']`）。

### Fixed — Anthropic 路由交错工具调用丢参数（0.8.50，2026-11-25）

`/v1/messages` 的流式转换器同时只能开一个 content block（Anthropic 协议如此），
但代码让**每个**工具调用都实时开块：第二个工具调用开始时关闭第一个块，而第一个
调用的**后续参数分片**仍按自己的 `block_index` 发出——发给了已经关闭的块。
实测交错 `read`+`grep`：block 0 只收到 `{"pa` 就被关闭，剩下的 `th":"x"}` 落进
死块，客户端拼出的工具参数被截断，工具跑不起来。

原注释把这称为「最不丢数据的做法」，实际是**丢数据**。

改为：**只有第一个工具调用实时流式**（块保持打开），其余调用缓冲到流末尾一次性
完整发出。Anthropic SDK 按 `index` 累加，缓冲不改变客户端看到的最终内容。顺带
修掉一个相关问题——收尾时遍历的是未排序的 `dict.values()`，多工具调用的块顺序
可能颠倒，现按 `index` 排序。

回归测试 `test_stream_anthropic_interleaved_tool_args_are_not_lost`（断言每个
delta 都落在**打开中**的块上，且每个调用的参数都能解析；回滚到旧逻辑即失败）。

### Fixed — 掩码正则遇到转义引号会产出非法 JSON（0.8.49，2026-11-25）

`sse_mask` 的取值模式写成 `[^"]*`，它**不认转义**：值里出现 `\"` 时正则会停在
转义内的那个引号上，改写结果变成
`"model":"public-model"quote\" inside"` —— **非法 JSON**，客户端解析整个 chunk
失败（不是掩码失效，是直接坏帧）。`delta.name` 用的是同一族模式，而那是厂商
目录里的自由文本展示名，完全可能带引号。

改为 `(?:[^"\\]|\\.)*`（真正的 JSON 字符串体），四个模式统一。回归测试
`test_rewrite_sse_line_handles_escaped_quotes`（4 个取值）与
`test_rewrite_sse_line_handles_escaped_quotes_in_leaked_name`；回滚到旧正则即
复现 `JSONDecodeError`。同时确认真实工具名（如 `read`）仍不被误删。

### Fixed — `[DONE]` 无尾换行时会重复（0.8.47 回归，同日修）

0.8.46/47 改为扣留 `[DONE]` 后，**流在 `data: [DONE]` 处结束且没有尾随换行**
时，终止符留在残余缓冲里被原样发出，末尾又补一个规范终止符——一条响应两个
`[DONE]`，正是 0.8.46 所修 bug 的镜像。回归测试
`test_exactly_one_done_however_the_upstream_ends` 覆盖四种结尾形态（`\n\n` /
`\n` / 无换行 / 根本没有 `[DONE]`）。

### Fixed — 中继用字节正则读 id，漏读后自造第二个 id（0.8.48，2026-11-25）

**这才是 id 分裂的真正源头**，0.8.45 的 `pin_stream_id()` 只是在下游把症状按住。
`StreamRelay.scan_line()` 用两条字节正则（`"id":"..."` / `"model":"..."`）从 chunk
里取字段，有两个独立缺陷：

1. **只认紧凑 JSON**。正则要求冒号后紧跟引号，而任何标准编码器（Python 的
   `json.dumps`、兜底链 `proxy_wb` 的重新序列化）都写 `"id": "..."`——**中间有空格**。
   匹配静默失败 → `last_id` 为空 → 合成的 usage 帧退回全新
   `chatcmpl-zen-<hex>`，**同一条响应里出现第二个 completion id**，正是让 opencode
   中止的违规。`model` 同样匹配失败并以 `""` 发出（生产抓包可见 `"model": ""`）。
2. **`search` 取行内第一个匹配**，而 `proxy_wb` 的 `normalizeFrame` 把顶层 `id`
   放在 `choices` **之后**。带 tool_calls 的 chunk 因此把
   `delta.tool_calls[].id`（调用 id）当成了 completion id。

改为**解析一次 JSON**，从对象上读 `id` / `model` / `usage` / `finish_reason` /
delta 计价，两个缺陷从构造上消失。解析本来就在带 `usage` 或 `delta` 的行上发生
（几乎是每一行），因此没有新增开销；解析失败的行仍走原来的保守字节扫描。

回归测试 `test_synthesised_frame_reuses_id_from_spaced_json`、
`test_tool_call_id_is_never_mistaken_for_the_completion_id`（均验证过：回滚到旧
逻辑即失败，且精确复现 `chatcmpl-zen-*` 额外 id）。

### Fixed — 扣留 `[DONE]` 时不得丢弃其后的内容（0.8.47，2026-11-25）

0.8.46 的收尾过于激进：中继一旦看到 `[DONE]` 就丢弃后面**所有**行。合规上游不会
在终止符后发内容，但真出现时那是**静默截断答案**——比顺序异常严重得多。现改为
只扣留 `[DONE]` 这一行**连同它自己的空行分隔符**，其后内容照常转发，终止符仍由
网关最后统一发出；正常路径保持**字节精确**（原有 3 条「原样透传」断言全绿）。

回归测试 `test_content_after_upstream_done_is_not_dropped`。

### Fixed — `[DONE]` 之后又追加事件（0.8.46，2026-11-25）

同一天在同一处（`upstreams/openai_http.py:StreamRelay`）发现的**同族**协议违规：
中继把上游的 `data: [DONE]` 原样转发出去之后，才继续追加自己合成的
truncation / usage 帧——于是**终止符不再是流的最后一个事件**。严格客户端
（opencode）对此的反应与 id 分裂相同：判协议违规、中止整轮。

兜底链**每一次**回答都会命中：`proxy_wb` 不回流式 usage 帧，而网关在
「没有 usage 且能估算 prompt」时会补一帧 `estimated: true`（这是 0.8.35 的
有意行为，客户端才看得见上下文占用）。主链不受影响，因为 Zen 自己会带 usage
帧——生产 `:3113` 实测 3/3 次 `[DONE]` 都在最后，符合预期。

改法：中继改为**逐行**再发送（不再原样转发整个 chunk），`[DONE]` 被**扣留**，
由网关在合成帧之后统一作为最后一个事件发出。字节保真不受影响——每一行都用
原来的分隔换行再发出去。

回归测试 `tests/test_zen_direct.py::test_done_is_always_the_last_event_even_when_upstream_sends_it`。

### Fixed — 同一 SSE 流内 completion id 分裂（0.8.45，2026-11-25）

opencode 经 `:3113` 报 `Invalid oc3113/openai-compatible-chat stream event`，
整轮 turn 失败。根因不在主链，而在**兜底链**：`proxy_wb` 的流式中继会在中途
换号重试（`sse.go` 明确写着「不同流分裂的帧允许各自 id」），于是**同一个 200 OK
SSE 响应体里出现两个 `chatcmpl-*` id**。OpenAI 线协议要求一条响应的所有 chunk
共用同一个 `id`，严格客户端（opencode）据此判定协议违规并中止。

实测（2026-11-25，生产 `:3113`，14 次请求）：**8 次（57%）响应含两个不同 id**；
同一时间窗兜底占 27/135 ≈ 20% 请求。直连 `:3114` 与主链 `zen-direct` 的流都是
单 id，只有经过 `:3113` 兜底拼接的流会分裂——所以修复放在网关出口。

新增 `sse_mask.pin_stream_id()`：**首个出现的 id 胜出**，其后每个 chunk 的顶层
`id` 重写为它；`[DONE]`、注释行与非 JSON 行原样透传，内容/顺序/终止帧零改动。
实现上刻意**解析 JSON 而非字节正则**——chunk 里还有
`choices[].delta.tool_calls[].id`（客户端下一轮要回传的调用 id），用正则改会把
工具调用改坏。`routes/_render.py:streaming()` 统一包一层，三条协议路由
（chat / responses / anthropic）一次覆盖。

回归测试 `tests/test_stream_id_pinning.py`（8 条，含真实分裂样本、tool_call id
不被改、跨 TCP 分包、非 JSON 行透传、提前 aclose 释放上游）。

### Changed — 429 只剩一条规则，闸门全部删除（0.8.44，2026-11-25）

用户要求「代码再次精简，把计算 token 与请求次数的判断闸门也取消，只做日志记录
即可……改成获取到的上游发来的内容里如果有 429 和距离 8:00 的时间戳，两者都存在
的时候再触发换 IP」。0.8.43 已经把「每窗口 5 次换 IP」删掉，这次把剩下的三层
「第二猜测」一并删除——它们都在对 `Retry-After` 已经明说的事实再猜一次。

**唯一的 429 规则**（`egress/models.py:is_window_reset_429`）：
`Retry-After` 落在下一次 08:00 Asia/Shanghai（±1h 容差）→ 真配额，cordon
`ZEN_EGRESS_CORDON_S` 并让设备侧换 IP；其余一切 429（无 header / 短 header /
指向别处）→ 瞬时限额，只降权几秒、重试**同一地址**，不 cordon、不换 IP。
依据：199 条带时间戳的生产 429 全部落在 08:00–08:58 CST，另 2 条无 header；
同一地址在「日配额」判决后 1s/4s/8s 就又 200。

**删除的东西**

1. **请求数 / token 闸门**。`EgressCounters` 不再有 `hard_quota`、
   `should_rotate_on_429`、`should_rotate_on_free_tier`、`triggered`、
   `hard_rotate_min_interval_s`；`record()` 跨过预算只写一行 INFO
   （`egress window budget crossed (observation only)`），绝不轮换。理由：上游
   不按请求条数计量（2026-10-28 实测 166 条即烧穿一个 IP 的日额度），token 数
   又是我们自己的估算、上游从不回报——两个量都无法验证也无法标定，用它们做
   闸门只会得到 0.8.42 那种「每桶 14 个请求重启一次光猫」的事故。
   `ZEN_EGRESS_ROTATION` / `ZEN_EGRESS_TOKEN_ROTATION` 保留但**只剩日志作用**；
   `/admin/egresses` 的 `counters` 块不再输出 `threshold` / `token_budget`。
2. **共享池阵发判别** `free_quota_burst`（0.8.34 引入）与 `cordon_shortened`
   事件。多桶同时 429 只说明多个地址同时用完，处置本来就一样；给它单独发明一种
   45s 判决只是把真实的换 IP 需求推迟。
3. **新地址豁免** `fresh_address()` / `egress_ip_changed_at` /
   `burst_verdicts`（0.8.42 引入）。`served_on_ip` 保留，但只作账本归因
   （cordon 行里的 `served_on_ip`），不再参与任何判断。
4. **配置项** `ZEN_ROTATE_ON_HARD_429`、`ZEN_QUOTA_CORDON_MAX_S`、
   `ZEN_QUOTA_BURST_WINDOW_S`、`ZEN_QUOTA_BURST_CORDON_S`
   （字段、env 解析、启动告警全部删除）。

**保留的两个风暴闸**（都在 `egress/rotate.py`，语义按结果分开）：
`ROTATION_MIN_INTERVAL_S`（默认 1800s）——**成功**换 IP 后的静默下限（实测新地址
落地 7 秒后又 429，2026-11-24 16:44）；`ROTATION_RETRY_COOLDOWN_S`（默认 900s）
——**失败**后的定时器重试节奏。二者合并为一个判据 `_dial_too_fresh()`：
`request_rotation(paced=True)` 走它，`paced=False`（`on_deadlock` 的池子全灭
刷新、以及定时器重试本身）绕过它。**仍然没有每窗口次数上限。**

**顺带修掉**：`egress-agent` 的 CLI 在 Python 3.14 上**完全无法启动**——
`--config`/`--log-level` 用 `default=argparse.SUPPRESS` 却在 help 里写
`%(default)s`，3.14 起 argparse 对缺失的 `default` 键抛
`ValueError: badly formed help string`（此前静默渲染成 `SUPPRESS`）。8 个 CLI
测试因此一直红着。help 文案改成不带 `%(default)s`。

**文档同步**：AGENTS.md「429 归因红线」（新增 2026-11-25 定稿段，旧段标注已被
覆盖）、ARCHITECTURE §出口池、OPERATIONS §4.1/§4.2.1、EGRESS_OBSERVABILITY 事件
表、`deploy/ecs/env.example`。新增/重写回归覆盖两条判据的两侧、闸门只观测不轮换、
两个风暴闸的边界、以及池子全灭绕过静默下限。

### Fixed — 429 判决与轮换配额把池子锁死，网关彻底不可用（0.8.43，2026-11-25）

用户报 `all free-tier egress buckets are unusable`，同一批 IP 上官方 OpenCode
桌面端（2.0.22）却能正常对话。实测定性如下。

**排除项（都做过对照，均不是原因）**：传输栈与 body 形状没问题——用网关完全
相同的字节（bun + 同 headers + 同 body 渲染）经三个桶的 agent 直连上游，全部
200；ECS 本机（全新 IP，从未服务过 Zen）连打 30 次全 200、第 39 次才首次 429。
UA 版本（1.19.5 vs 2.0.22）与 `x-opencode-project`（`global` vs 随机 40-hex）
做 2×2 对照，都无判别力。

**真因一：`Retry-After` 声明的 8.5 小时是假的。** 182 条 429 里 180 条带
`Retry-After`（指向次日 08:00，约 30,000s），旧代码据此判「日配额耗尽」并
bench 到明天。但账本显示：同一个桶在「日配额」判决后**同一地址**再次 200 的
间隔，最短 1 秒 / 4 秒 / 8 秒（n=63，中位 611s）。按 IP/UTC 日的额度不可能
在 1 秒后自愈。三个桶每小时各有 50+ 次 200 与 50+ 次 429 并存，也印证是阵发。

**真因二：换 IP 的每窗口 5 次配额让池子无法自愈。** 三个桶当天各自用满
5 次轮换后，`pool_exhausted` 的换 IP 请求全部被 `rotation cap reached` 拒绝。
于是「bench 到明天」+「换不了 IP」= 永久死锁，只能人工 `POST /admin/egress/rotate`
才恢复。**该配额已彻底删除**——它无法区分「ONT 坏了」和「上游拒绝每个地址」，
而池子全灭时唯一的出路就是继续换 IP。保留的风暴闸只有
`ROTATION_RETRY_COOLDOWN_S`（失败重试冷却）与 `HARD_ROTATE_MIN_INTERVAL_S`
（同桶硬 429 轮换下限）。

**429 判据（owner 规则，2026-11-25）**：带指向窗口重置的 `Retry-After`
（> 3600s）才是真额度耗尽，cordon 该地址并请求换 IP；没有该时间戳（缺失或
很短）是瞬时限额，只降权几秒后重试，**不 cordon、不重启光猫**。旧代码把
「header 缺失」也算日配额，会把在途丢失的 header 变成整日 bench。

改动：删除 `MAX_ROTATIONS_PER_WINDOW` 及三处 cap 检查、`force` 参数；
`EgressCounters.hard_quota(None)` 由 `True` 改为 `False`；池子的 429 分支按上式
重写（瞬时→降权、阵发→45s 静默、日配额→capped cordon + 换 IP）。
新增回归：`test_pool_exhausted_refresh_is_never_refused_by_an_attempt_count`、
`test_deadlock_escalates_even_when_the_window_reset_is_hours_away`、
`test_trigger_path_is_not_capped`、`test_headerless_429_is_demoted_not_cordoned_or_rotated`。

### Fixed — 网关「突然很慢」：轮换阈值把每个桶每 14 个请求重启一次（0.8.42，2026-11-24）

线上症状：用户报「网关非常慢，跟两个小时前无法比」。实测结论分三层，只有第三层
是代码 BUG，但它把前两层放大了。

**第一层（非 BUG）：用户自己的会话变大了。** 当日 166 条生产请求的厂商账单
usage：prompt tokens 中位数 91,766（08:00 时 2,609，09:00 时 152,653，59 倍）。
按 prompt 规模分组的延迟：0k→TTFB p50 3,698ms；40k→5,166ms；80k→7,971ms；
120k→8,553ms；160k→9,137ms。延迟曲线完全由 prompt 规模解释。

**第二层（非 BUG）：网关自身开销可忽略。** 固定 360KB body 的 8 轮交叉对照：
经网关 3,902–10,870ms vs 直连上游 4,023–11,059ms，网关只多约 0.6s。预处理
全链路 ~55ms（json.loads 0.9 / render_prompt 0.7 / build_body 1.1 /
json.dumps 1.8 / token 估算 51.1 / build_headers 0.0）。

**第三层（真 BUG）：轮换阈值把池子打成了筛子。** `ZEN_EGRESS_TOKEN_ROTATION`
当时是 1.2M，而实测每请求计费 prompt tokens 均值 84,597 —— **每桶约 14 个请求
就重启一次光猫**。单次换 IP 实测 77–128 秒（中位 116s），期间该桶退出选择。
当日 08:06–09:15 三桶累计离线 1265 秒（cc9 610s / mobile 477s / telecom 178s），
流量全压到剩下的桶，`ZEN_EGRESS_MAX_INFLIGHT=2` 之后开始排队。08:06–08:09
两分钟内三桶同时下线，08:09:43 即出现 `fallback_engaged: primary timeout`。

**根因与修复**

1. **计费口径错了一个量**。`zen.client` 之前把 `applied.estimated_input` 盖到
   租约上，那是 opencode 自己的 `chars/4`，与厂商账单不是同一个量（低 ~2.7 倍，
   且不含网关注入的 marker prompt 与工具目录）。新增
   `model_profile.estimate_billed_tokens()`（`BILLED_TOKEN_SCALE = 0.795`，
   由「估算 104,083 vs 厂商 82,747」标定），改由它产出预算输入。
2. **新 IP 上的硬 429 被误判成日配额耗尽**。2026-11-24 08:06:20–08:06:42：
   cc9 轮换到 `112.83.208.252`，**22 秒后在这条全新地址的第一个请求上**硬 429，
   被判 `free_quota_exhausted` 并**再重启一次光猫**；mobile 21 秒后重复同一形状。
   一个零成功请求的地址不可能烧穿按 IP/UTC 日的额度。`EgressState` 新增
   `served_on_ip` / `egress_ip_changed_at`，`fresh_address()` 要求三个条件同时
   成立（地址已知、池子**亲眼见过**它被签发、零成功请求），命中时判
   `free_quota_burst`（45s 静默）而非日配额。同一 IP 重拨回来不算新地址。
   该判定仍会在 `QUOTA_BURST_ESCALATE_AFTER` 次后升级——否则桶会每 45 秒重试
   同一地址永不换 IP（活锁），升级由 `ZEN_EGRESS_ROTATE_MIN_INTERVAL_S` 与
   每窗口上限封顶，不会变成 2026-10-25 的重启风暴。
3. **同机双桶在 ONT 轮换时一起判死**。`owin10-mobile`(`:10001`) 与
   `owin10-telecom`(`:10002`) 是同一台 Windows 盒子的两条上行。实测 6 次轮换：
   每次 mobile 轮换后 31/32/34/51 秒 telecom 必然 `probe_failed`，反之 44 秒；
   cc9 的轮换从不波及邻居。新增 `EgressSpec.device`（默认取 agent URL 的
   主机名、忽略端口，`ZEN_EGRESS_DEVICES` 可覆盖），`mark_rotating` 按设备
   成组标记，轮换期间邻居的探针失败不再判成自身故障。此前每次轮换白丢 2/3
   个运营商桶约 80–100 秒。
4. **配置回退**。生产 `env.list` 的 `ZEN_EGRESS_ROTATION` 500→30、
   `ZEN_EGRESS_TOKEN_ROTATION` 9.5M→1.2M 是 0.8.41 部署时误改，已改回并
   在 `deploy/ecs/env.example` 写明标定依据（含 71.5% prompt-cache 命中的口径提醒）。

新增回归：新地址上的硬 429 判 burst 而非日配额、该判定仍会升级（防活锁）、
一次成功请求即恢复日配额读法、未知地址不算新地址、同 IP 重拨不算新地址、
同设备成组轮换、轮换期间邻居探针失败不算故障。

### Fixed — 出口池无法自愈：429 死锁、死腿判健康、兜底预算被烧光（0.8.41，2026-11-24）

线上症状：`zen request failed: TypeError: ECONNRESET` → HTTP 502。排查后是四条
独立缺陷叠成一次长时间停机，单看每一条都不像「超大 BUG」。

**现场（ECS `proxy_uni_next_oc`，2026-11-24）**：三个运营商桶
`owin10-telecom` / `cc9` / `owin10-mobile` 在 07:27 的 3 秒内先后硬 429
（`Retry-After`≈60000s）；07:27:26 同一份 header/body 经 `esp32-bucket` 拿到 200，
说明 body/session/形状门都通过，429 是**按出口 IP 计的真配额**。此后：

- 三桶被 `free_quota_exhausted` cordon 600s，**不换 IP**；到期重试、又 429、
  再 600s，等间隔循环一个多小时（06:16/06:27/06:37/06:47/06:57/07:09/07:27）。
- `esp32-bucket` 成为唯一候选，而它的 agent 上报 `wrong_network: true`
  （MiFi 挂在非预期 SSID），却因为 `ready`/`egress_probe_ok` 均为 true 被判**健康**。
  当天它累计 288 次 transport 失败、16 次成功。
- 每次失败都转付费兜底 `proxy_ms`，06:04–07:34 烧到 `150/150`；此后全部请求 502。

**根因与修复**

1. **429 永不触发换 IP（死锁）**。`ZEN_ROTATE_ON_HARD_429` 生产为 `false`
   （仓库 `deploy/ecs/env.example` 已标定为 `true`），429 只 cordon、不换 IP。
   新增 `ReleaseObserver.on_deadlock`：当一个配额判决让池子**没有可用桶**时，
   由池主动请求设备侧重拨 IP。该路径**不受** `ZEN_ROTATE_ON_HARD_429` 约束——
   那个开关回答的是「是否每个硬 429 都要重启光猫」，而池子全灭是另一个问题。
   重拨对象是**所有被 per-IP 判决 bench 的桶**（只换最后一个，其余桶会在自己的
   cordon 到期后带着旧 IP 回来，把池子再烧一遍）。acquire 路径新增
   `EgressPool.request_recovery()`，覆盖「请求之间池子变黑、没有 release 事件」的窗口。
2. **死腿被判健康**。`egress/pool._probe_one` 现在把 `wrong_network: true` 当硬失败
   （与 agent 不可达同级），并给出独立探针原因 `wrong_network=true`——它和
   `ready=false` 的处置完全不同（设备重新联网 vs. 修 agent），报表要能分开归组。
3. **兜底预算被池子全灭烧光**。`PoolExhausted.exhausted` 区分「本请求把 walk 用完」
   与「整个池子没有可用桶」；后者在 `zen.client` 转成 `PoolDownError`，由
   `FailoverAdapter` 直接回**可重试 503**（`code=egress_pool_down`），**不计费**。
   付费兜底的额度留给真正的单请求失败。
4. **配置漂移**。生产 `env.list` 与 `deploy/ecs/env.example` 四处不一致：
   `ZEN_ROTATE_ON_HARD_429` false/true、`ZEN_EGRESS_TOKEN_ROTATION` 9.5M/1.2M、
   `ZEN_EGRESS_ROTATION` 500/30、`ZEN_EGRESS_LAST_RESORT` 设/未设。
   阈值 8 倍意味着阈值触发器**永远先被硬 429 抢先**，等于不存在。
   `app._warn_about_unrecoverable_pool` 在启动时对这类组合逐条告警
   （无轮换配置 / 429 不换 IP / 阈值不可达 / last-resort 桶），不再静默降级。

**顺带修掉的测试缺陷**：`test_request_rotation_enforces_the_cap_on_every_trigger`
缺 `@respx.mock`，mock 从未生效，请求打到真实 DNS（`a`）后在本机挂到超时——
这条失败被长期记作「1 个既有失败除外」。补上装饰器后 592 passed。

新增回归：`wrong_network` 判健康与探针原因、最后一个配额判决触发 escalation、
acquire 侧恢复请求、walk 用尽不等于池子全灭、`on_deadlock` 不受开关约束、
`on_deadlock` 续租全部被 bench 的桶、池子全灭不计费且不触发 hold。

### Changed — 模型参数与上游目录逐项对齐（0.8.40，2026-11-23）

用户要求「必须按它原来的样子反代，不得改变它原有的参数」。据此把网关侧
`model_profile` 与 agent 侧 `opencode.json` 一起按当天匿名目录（`Bearer public`
GET `/inference/v1/models`，12 个免费 id）逐项校对：

- **`big-pickle` 两处都写错了**：目录是 context 200,000 / input 160,000，而
  profile 与 opencode.json 都写着 262,139 / 261,000（来自一次池探测的最大值）。
  opencode 用目录值算压缩点（`160000 - 24000 = 136000`），网关报更大的数会让
  客户端以为还有余量却撞上游 400。两处都改为目录值。
- **免费清单当日变动**：`glm-5.3-flash-free` / `minimax-m3.1-flash-free` /
  `longcat-2.5-free` / `inkling-2-small-free` 已下架，删除其 profile；
  新增 `tidepool-alpha-free`(1M/131k)、`qwen4-max-free`(1M/262k)、
  `jev-1.13-free`(64k，目录未给 output，用 CLI 兜底 32k)。
- agent 侧 `opencode.json` 的 12 个模型 `limit` 全部按目录重写（含 input
  字段），并补上新增的三个 id。
- 测试：`test_big_pickle_limits_match_the_published_catalogue`、
  `test_the_2026_11_23_catalogue_additions_are_transcribed_verbatim`、
  `test_delisted_free_ids_have_no_profile`；profile 集合断言改为当日 12 个。
  581 passed（1 个既有失败除外），ruff / mypy 全绿。
- 验收：ECS `zen-gw:0.8.40`；网关 `/v1/models` 免费 id 12 个；`deepseek` /
  `hy4` / `qwen4` 均 `adapter=zen-direct` 200；opencode 桌面端以新参数重启后
  `big-pickle` / `qwen4-max-free` / `tidepool-alpha-free` 全部 succeeded，
  300,000 字符单条消息在 `hy4-flash-free` 与 `big-pickle` 上均返回 ok。

### Changed — 思考档位默认原样透传（0.8.39，2026-11-23）

同一批「网关不得改客户端参数」的收尾：`ZEN_REASONING_POLICY` 默认由 `max`
改为 `client`。

- 旧默认下，模型档案未声明该档位时网关会丢弃客户端送来的 `reasoning_effort`
  / `thinking` / `reasoning` 等字段。实测上游并不校验档位：`hy4-flash-free`
  只声明 `none/high`，但 `low`/`medium` 均 200；`big-pickle` 未声明任何档位，
  `low` 也 200。
- 改后网关对思考控制不做任何判断，`max`/`off` 仅留作诊断。
- 同批部署验证（ECS `zen-gw:0.8.38` + env 更新）：241,531 字符 →
  `deepseek-v4.1-flash-free` 200（56,440 prompt tokens）；1,200,000 字符 →
  `hy4-flash-free` 200（269,310 prompt tokens）；opencode 桌面端发送
  270,000/630,000 字符单条消息均 `succeeded`，未触发压缩。

### Changed — 网关不再做任何入站限制：撤掉 94.2K 字符门与输出预算注入（0.8.38，2026-11-23）

用户报告：opencode 自带 `deepseek-v4.1-flash-free` 正常，换成本网关同模型就 400
「at most 32000 prompt tokens are accepted」。

- **根因**：`policy.py` 对四个免费 id 强制
  `round(chars * 0.33966) <= 32000`（94,200 字符），并复述一句上游从不存在的
  「32000 prompt tokens」上限。该常量来自 2026-11-17/18 一次高密度内容的二分，
  不是厂商限制。
- **反证**（厂商自带客户端，不经过本网关）：opencode 桌面版内置 `opencode`
  provider 的会话 `ses_e0d3252b…` 把上下文跑到 **169,767 prompt tokens**（~90 轮
  全 200），随后在 169,767 → 19,432 之间自动压缩（200K × 85% = 170K，正是
  opencode `calculateCeiling`）。本网关却拒 241,531 字符的请求。
- **改法**：`ZEN_CONTEXT_GUARD` 默认 `0`、`ZEN_OUTPUT_BUDGET` 默认 `off`；
  所有 profile 的 `limits.prompt_chars` 置 0（`GATE_*` 常量保留给探针与旧日志
  阅读）。限额（最大上下文、压缩点、最大输入、输出预算）全部归 **agent**。
- 测试：`test_the_character_gate_is_retired_from_every_profile`、
  `test_a_large_prompt_is_forwarded_by_default`、`test_guard_is_off_by_default`、
  `test_off_mode_is_the_default`；输出预算相关用例改为显式传
  `output_budget_mode="mirror"`。28/28 `test_zen_policy.py` 通过，全套
  581 passed（1 个既有失败 `test_request_rotation_enforces_the_cap_on_every_trigger`
  与本次改动无关，已用 `git stash` 对照确认）。
- 文档：`docs/MODEL_PROFILE.md` §4 重写、§11 标注作废；`deploy/ecs/env.example`
  默认值改为 `ZEN_CONTEXT_GUARD=0` / `ZEN_OUTPUT_BUDGET=off`。

### Changed — `ZEN_TOOLS_MODE=minimal` 注入空 schema 的全量 builtin 名（0.8.37，2026-11-18）

DSH 会话中途工具定义膨胀（实测 21K→59K chars）叠加 40–64K chars 的会话上下文，
加上网关注入的 captured 工具 21–25K chars，单请求 99.4–107.3K chars 撞 94.2K
字符门。DSH 的 400-overflow 压缩在跑（capture 实证：50K 撞门→压到 38K→200），
但压缩幅度常常不足（52K→48.9K 仍超；一次压缩后反而 55.7K），重试耗尽即整轮失败。

- `minimal` 模式重新定义：注入全部 12 个 builtin **名字** + 空 schema（每项
  ~110 chars）。形状门只数名字（严格子集 429，2026-10-29 实测），schema 内容
  从不校验（AGENTS.md §1「4 真名 + 空 schema 亦 200」）。
- 效果：注入部分 25,332 → ~1,350 chars，**省 ~24K prompt chars**。DSH 场景
  tools 42,737 → ~18.7K，messages 预算 51.5K → ~75.5K chars——实测会话
  （38–62K messages）不再撞门。
- `full`（默认）与 `captured2` 不变；ECS 生产切 `minimal`。
- 防御：注入名的 distinct 数 < min(len(builtins), 4) 时回退 captured 子集。
- rename_collisions 语义不变：client 重名工具仍先改名让位，minimal 在其后
  补全全部 builtin 名（防止子集 429）。

### Fixed — 本地 400 的文案不再复读不可达的 170000 压缩点（0.8.36，2026-11-18）

用户拿到 `This model's maximum context length is 200000 tokens ... the client
compacts below 170000 tokens`，问是网关拼的还是上游发的。**是网关发的**：文案
逐字复刻上游（opencode 靠 `code=context_length_exceeded` 起 overflow 压缩），但
"compacts below 170000" 对免费层是**不可达的建议**——真实门只有 32000 prompt
tokens，客户端照着 170000 设阈值就永远压不下来。

- 判别手段（写进 `AGENTS.md` 硬约束 1）：本地 2–4 ms、日志带
  `error: context_length_exceeded: ...`；上游 4xx 走 `_raw_relay_body` 原样
  透传，秒级且 `error` 为空。
- `ContextOverflow` 增 `prompt_chars` / `gate_chars` / `tool_chars`；字符门命中时
  `compaction_ceiling` 渲染成 `min(ceiling, input_limit)`（32000，可达），并在原
  句后追加 `[proxy_opencode]` 段：总字符、tools 字符、messages 字符、至少该删
  多少字符，并明确"工具定义也计入额度"。
- 原句前缀一字未改，`code` 仍是 `context_length_exceeded`。

实测约束（2026-11-18 会话取证）：DSH 46 个工具占 38,913 chars，单个 tool 结果
最大 49,933 chars，单步最大新增 51,509 chars —— 免费层 94,200 chars 的门扣掉
工具只剩 55,287 chars，一次大文件读取就能打穿。这类负载只能走 hy4（1.28M chars）。

### Fixed — 流式作答补齐 usage；免费层的字符门在本地就拦（0.8.35，2026-11-18）

用户报两件事：「DSH 里 token 数一直是 0」「deepseek 一用就触发上下文压缩，然后
挂掉」。两件都是量纲/协议问题，证据在下面。

- **流式回答上游根本不发 usage。** `stream_options.include_usage` 已经强制写进
  上游 body（`zen/body.py`），但 2026-11-18 实测同一请求：非流式正常返回
  `prompt_tokens: 62,807`，流式只给 8 个内容 chunk + 终止 `finish_reason`，没有
  任何 `choices: []` 的 usage 帧。凡是从 usage 读上下文的客户端（DSH 的
  `token-meter` 就是）只能永远读到 0，也就永远看不见自己离门还有多远。
  `StreamRelay` 现在在终止帧之后补一帧 OpenAI 形状的 usage（`choices: []`、
  `estimated: true`）：prompt 侧走 `estimate_upstream_tokens`（CJK 0.70 tok/char、
  ASCII 0.28，对 11-17 的 71,238 与 11-18 的 62,807 两次实测分别差 -8.5%/+3.8%），
  completion 侧按流内实际生成字符数折算。上游真给了 usage 时一律不合成。
- **免费层的 prompt 门是字符门。** `round(chars * 0.33966) <= 32000`，与模型、
  语言、内容类型都无关：92,675 chars 过、94,442 拒，四个 id 完全同门（11-17 与
  11-18 两次二分一致）。旧 guard 拿 opencode 的 `chars/4` 去比 200,000 token
  窗口，等于放行 8.5 倍，必然打到上游 400 再吃一次出口租约。`Limits.prompt_chars`
  记实测字符上限（94,200），`apply_request_policy` 先按字符判，超了就用上游原文
  措辞（`at most 32000 prompt tokens ... about N prompt tokens`）本地拒绝。
  `input_limit_override` 调的是 token 窗，抬不开这道物理门。

客户端侧配套（不在本仓库）：DSH 的 `compaction-basic` 用 chars/4 估算，bundle
默认阈值落在 102,464 估算 tokens（~409,000 chars），远在天边，所以只会在 400
之后走 overflow 压缩；而 overflow 的摘要请求要带 46 个工具定义（38,913 chars）
+ 待摘要历史，同样超门，压缩于是必然失败。DSH 侧已按 23,000 估算 tokens
（~92,000 chars，门内 2.5%）重新定阈值，保留 4,000。

### Fixed — 共享池阵发节流不再被误判为日配额：一次 3 秒抖动不再变成 10 分钟全池停机（0.8.34，2026-11-17）

用户报「三桶都没怎么用，却被告知额度耗尽」。账本证据：2026-11-17
15:49:10-13 UTC，`cc9` / `owin10-mobile` / `owin10-telecom`（三个不同运营商）
在 **3 秒内**一起硬 429，`Retry-After` 全指向 UTC0（29448-29450s）；随后
`15:49:21` **同一个** `owin10-telecom` 就成功应答并把 cordon 解除——真正的
日配额耗尽不可能 8 秒自愈。

根因在 `EgressPool.release()` 的 `http_429` 硬分支：判据只有
`Retry-After > HARD_QUOTA_RETRY_AFTER_S(3600)` 或缺失，命中即无条件
`free_quota_exhausted` + cordon `ZEN_QUOTA_CORDON_MAX_S`（600s）。这正是
AGENTS.md §1 判据修正里记的「共享池维度阵发节流」会伪造的形状。三个桶同时
被 bench 后，`acquire()` 在 0.8.22 语义下对 cordon 桶零可达 → 全池静默 600s
→ 每个请求拿到合成 429（`all_egress_cordoned`），客户端读作「免费额度用完了」。

- 新增共享池阵发判别：`>= 2` 个**不同**桶在 `ZEN_QUOTA_BURST_WINDOW_S`
  （默认 10s）内硬 429 ⇒ 判 `free_quota_burst`，静默
  `ZEN_QUOTA_BURST_CORDON_S`（默认 45s，CLI 级复测节奏，不触发 0.8.18 那条
  「高频撞击把 IP 钉在 429」）而非 600s。独立 per-IP 耗尽不可能同时命中多个
  运营商，这是唯一可靠的判据。
- 回溯纠正：burst 判决时，把窗口内已被判 `free_quota_exhausted` 的桶一并缩短
  到同一短窗口（`_shorten_burst_cordons`，账本新增 `cordon_shortened` 事件），
  否则第一个桶仍要白等 600s。
- 防抖升级：同一桶连续 `QUOTA_BURST_ESCALATE_AFTER`（2）次 burst 判决后，
  即使多桶同窗也回到日配额 600s —— 真耗尽时不再每 45s 免费撞击上游。
  任一 200 归零计数（`EgressState.burst_verdicts`）。
- `free_quota_burst` 计入 `_SUCCESS_LIFTABLE_CORDON_REASONS`（200 即解除），
  但**不**计入 `_IP_SCOPED_CORDON_REASONS`：阵发是共享池维度，换 IP 不该洗白。
- 日志与账本措辞分离：burst 走 WARNING
  `egress cordoned: shared-pool burst throttle (short silence)`，不再冒用
  `upstream daily quota exhausted` 的 ERROR（那条文案是把排障引向配额的主因）。
- 新增配置 `ZEN_QUOTA_BURST_WINDOW_S=10` / `ZEN_QUOTA_BURST_CORDON_S=45`
  （`config.py` + `deploy/ecs/env.example`）。

回归测试：`test_shared_pool_burst_is_not_a_daily_quota_verdict`、
`test_isolated_hard_429_keeps_the_daily_bench`、
`test_burst_escalates_to_the_daily_bench_when_it_keeps_happening`、
`test_burst_verdict_is_liftable_by_a_completed_request`。

### Added — hy4-flash-free 模型档案 + 实测参数（0.8.33，2026-11-17）

上游 2026-11-16 新增免费模型 `hy4-flash-free`（canonical `tencent/hy4-flash`），
ECS 每日同步已自动纳入快照/`.env`，网关纯透传无需改代码即可调用（chat 冒烟
200，`billing_source=free`，E2E 三件套全绿）。

- `model_profile` 补录 hy4：context 1,048,576 / input 983,040 / output 65,536，
  reasoning efforts `(none, high)`，attachment ✓（`none` 仅客户端可选，默认推理开）。
- `tests/test_model_profile.py`：覆盖集合加 hy4（保留已下架的 minimax 供在飞客户端），
  新增 hy4 参数/efforts 专项测试。
- `docs/MODEL_PROFILE.md` §9 表格加行、新增 §12：实测 hy4 **不走**旧模型 94.4K chars
  的 `32000-about` 估算门，直接撞真实 1,048,576-token 窗口——自然中文 1,281,215
  chars→867,947 tok 通过，1,290,595 chars 拒；4-byte U+20000 94,009 chars→384,264 tok。
- 新探测脚本 `scripts_local/hy4_ctx_probe.py` / `hy4_ctx_upper.py` 与逐发 JSON 证据。

### Removed — 别名层彻底删除，模型 ID 完全透传（0.8.32，2026-11-17）

**owner 决策：没有付费模型一说**。历史上的
`deepseek-ai/deepseek-v4.1-flash → big-pickle` 伪装别名是错的——它让下游 agent
以为在调 DeepSeek，实际拿到的是 big-pickle。全部清除，任何模型 id 原样透传。

- `config.DEFAULT_PUBLIC_MODELS` 改为空元组（不再是那条别名）。空catalogue下
  `ModelRegistry` 直接进纯透传：`resolve()`/`public_id()` 是恒等函数。
- `ZenDirectAdapter._zen_model()`：删掉 `PUBLIC_MODELS` 分支。保留的只有
  opencode 同款的 provider 前缀剥离（上游目录服务裸 ID，`opencode/x` 回 401）
  与显式 `ZEN_MODEL_MAP` 覆盖。
- `/v1/models` 在透传模式下直接透传上游目录（不再只列一条别名）。
  `/v1/models_cus` 语义不变（仍列 relay 目录）。
- `new_call()`：空 `model` 仍本地 400 `model_required`——空串透传只会换来上游
  一句含糊报错。除此之外**不再有 404 `model_not_found`**：网关不判断某个 id
  "是否存在"，交给上游。
- `ZEN_FREE_MODELS_FILE` 的语义收窄：仍供 `/v1/models_cus` 与免费判定使用，
  **不再是可请求 id 的白名单**。
- 部署侧：ECS `deploy/ecs/.env` 的 `PUBLIC_MODELS` 清空（原值即那条别名）。
- 文档：ARCHITECTURE §5、ACCESS §1、MODEL_PROFILE §11 同步。

### Added — 免费层估算器门实测 + hermes 四模型精细化配置（0.8.31，2026-11-16）

**发现一道此前未记录的上游门**：免费层对单请求另设 `at most 32000 prompt
tokens`，其估算器固定 `round(chars * 0.339)`（与内容语言无关，三组独立阶梯
实测 0.3380/0.3342/0.3387）→ **约 94.4K chars 即硬顶**，远早于模型窗口。
`docs/MODEL_PROFILE.md` 新增 §11 完整记录。

- **修正 §9 的读法**：368K / 1,000,000「通过」是在不撞估算门的前提下用高密度
  内容测出的 usage 值，属测量技巧，**不是可用容量**。本轮用 U+20000/U+2A700
  （真实 4.09~4.21 tok/char vs 估算 0.339）复现：deepseek 384,470 /
  big-pickle 384,468 / minimax 384,468 / glm 384,179（全部 200，usage 回读）。
  常规中文 64,124 chars → 200，96,209 chars → 400。
- **`scripts/configure_hermes_zenedge.py`**（新增）：为 ECS hermes 生成/校准
  zenedge provider 与 model_overrides 两块（4 个免费模型、能力位、64000 硬下限、
  `--dry-run`）。顺带修掉原配置两处硬伤：默认模型用的是付费裸 ID
  `deepseek-ai/deepseek-v4.1-flash`（必 401）、`model_overrides` 里
  `deepseek-v4.1-flash` 因 YAML 未加引号被解析成 `deepseek-v4: 1-flash`。
- **压缩参数**：`compression.threshold_tokens` 保持空——它是全局绝对上限，
  会连坐 msagg(262K)/nv(1M)；per-model `model_thresholds` 显式写 0.75
  （<512K 窗口的引擎 raise-only 下限）。
- **E2E**：ECS hermes 对四模型全量验收 —— `big-pickle 4/4`、
  `deepseek-v4.1-flash-free 4/4`、`glm-5.3-flash-free 6/6`、
  `minimax-m3.1-flash-free 6/6`（`scripts/e2e_hermes.py`，provider `zenedge`）。
  工具链实测：四模型均能经 hermes 读 1.1MB 文件并回显真实行数。
- **待决策**：网关 `policy.py` 的 `ContextOverflow` 用 `round(chars/4)` 对照
  目录保证值，对这道门放行 8.5~42 倍（实测 deepseek 440,016 chars 被放行、
  上游 400）。收紧会同时影响所有客户端的放行面（含付费与 opencode 本体），
  属契约级改动，单独立项。

### Added — 429 波归因哨兵 + CLI 版本漂移守卫（0.8.30，2026-11-14）

背景：本机 DSH E2E 期间网关被 429 打满并降级备用链。旧判据「Retry-After 指向
UTC0 = 真实配额」被活体账本推翻：**同一出口 IP 在 429 波后自愈**
（telecom `49.70.120.167` 10:33 UTC 429 → 11:39 连续 8×200；cc9
`116.147.31.182` 10:33 429 → 11:34 CLI 金标准 200），且三运营商 IP 同秒
（10:33:18-20）一起 429——上游存在共享池维度的阵发节流，UTC0 形 Retry-After
不足以判配额。AGENTS.md §1 已按此修正（判据只保留「同桶同窗 CLI 对照」）。

- **`scripts/egress_ab_sentinel.py`**（新增）：常驻哨兵，每 3 分钟探一发；
  检测到 429 即在同一桶经其 agent 跑 opencode CLI 金标准，双结果落 JSONL
  （`GATEWAY-BUG` / `upstream-throttle-confirmed`）；`--auto-rotate` 在 CLI
  确认 429 后调管理面换 IP（用户定策：换 IP 重置额度，不轻易判烧穿）。
- **CLI 漂移守卫**（`scripts/sync_zen_free_models.py`）：每日同步追加
  npm `opencode-ai` latest 与固定 pin（1.19.5）比对；漂移则 stderr 告警并入
  `--json` 载荷。协议头因客户端更新而漂移是本项目的高频坑，现每日自动盯。
- 实测记录：10:33 UTC 波次 3 桶 429（`deepseek-v4.1-flash-free`），40 分钟后
  同 IP 三模型（deepseek/beam/big-pickle）全 200 primary；11:39 八连发全 200。

回归测试：`tests/test_free_models.py` 新增漂移守卫 2 例（mismatch 报警 /
registry 故障不阻断）；ruff clean。

### Added — 模型能力档案补齐 12 ID + 上下文/思考强度实测（0.8.29，2026-11-14）

- **档案表 4 → 12**：`model_profile._PROFILES` 补齐当日免费目录全部 12 个 ID
  （models.dev provider `opencode` @ 2026-11-14，与本机 opencode 1.19.5 CLI
  二进制内嵌快照逐值核对一致），删除已下架的 `muse-spark-1.3-contributor-free`。
  此前 8 个无档案 ID 的后果：无上下文守卫、无输出预算、客户端 `reasoning_effort`
  被 `max` 策略静默丢弃——minimax 声明 1M/512k、beam/inkling/nemotron-super-vl
  1M、longcat 1M（temperature=false）、iceman 262k（无流式思考字段、无
  temperature）等差异现在全部可查询（`/v1/models_cus?format=json`）。
- **实测边界**（`scripts/probe_model_context.py`，校准探针 + 主链
  `billing_source=free` 验证，报告
  `E:/ps/dsh_repair_self/model_test/context_probe_20261114/report.json`）：
  big-pickle 368,043 prompt tokens 通过（10-29 保证值 262,139 不变，异构后端池
  再添证据）；minimax 恰好 1,000,000 通过、1,080,000 被厂商原话
  "context window exceeds limit" 拒绝；glm 280,511 / deepseek 280,812 通过
  （声明 200k，软边界）。保证值与守卫值保持一致，实测只进档案注释与文档。
- **思考强度取证**：本机网关 `PAYLOAD_DUMP_DIR` 伪模型零成本取证，确认 DSH
  线上发送 `reasoning_effort`（snake_case），与 `CONTROL_FIELDS` 一致，无需别名。
  effort 扫描：glm 三档全 200（reasoning delta 长度随档位波动）、minimax 五档
  全 200、deepseek 三档全 200（流式未见独立 reasoning delta，上游池行为）。
- **DSH 配置升级**：`_patch()`/`_dsh_model_entry()` 从档案表生成真实能力元数据
  （替换原 131072/32768 占位值），headless 持久补丁与 desktop
  `cordis.patch.yml` 的 `cus_oc` 供应商（12 模型，追加为 proxy-nv 平级、默认
  模型不动）均已再生成；desktop 备份
  `cordis.patch.yml.bak-20261114-1755`。E2E runner 支持 `--models` 过滤。

回归测试：`tests/test_model_profile.py` 新增 6 例（目录全覆盖、下架 ID 不残留、
minimax 1M+ladder、iceman 无思考字段、longcat 无 temperature、可关思考 ID 声明
`none`）；门禁 pytest/ruff/mypy/egress-agent 全绿。

### Fixed — 三件套压测暴露的出口池 / 可观测性缺陷（0.8.28，2026-11-14）

压测：本机 DSH `cus_oc` 供应商，12 个免费裸 ID × 三件套（基础聊天 / 工具调用 /
推理）= 36 case，10m49s，客户端 36/36 PASS。三源证据（网关日志 /
`egress_events.jsonl` / `admin/egresses`）JOIN 后证明**其中 35 case 的 200 来自
备用链 proxy_ms**：主链只成功 9 次，87 次上游尝试打在 probe-dead 的 esp32 死腿上，
另有 20 次 `HTTP 403`。完整索引与原始证据见本机
`E:/ps/dsh_repair_self/model_test/triad_full_20261114/FINDINGS.md`。

- **验收假阳性**：旧 E2E 只校验退出码 + 非空输出，把 fallback 的 200 也算 PASS。
  新增 `scripts/e2e_dsh_triad.py`（逐 case JSONL + 精确 UTC 窗口）与
  `scripts/collect_triad_evidence.py`（三源 JOIN，显式
  `route=primary|fallback|mixed|unmatched`）。
- **B1 死腿白等**：`EgressPool.acquire()` 的 tier5 `dead_legs` 仍包含
  `healthy=false` 的 last-resort 桶；三桶全 cordon 时被选中 87 次，每次
  `503 ESP32 Offline` / TTFB 超时后才交备用链。改为从 dead_legs 剔除
  last-resort，无候选直接 `PoolExhausted`（零上游撞击、秒回）；healthy 的
  last-resort 仍按 tier3 服务。
- **B2 会话指纹漏 model**：`_session_fingerprint()` 只哈希 `messages[:2]` 前 256
  字符，同 prompt 的 12 个模型全绑一个出口 IP，三桶分摊失效（实测 counters 仅
  `owin10-mobile` 有 17233 token）。把 `payload["model"]` 并入哈希。
- **B3 账本无法关联请求**：`EventLog` 新增 ContextVar 请求上下文，`emit()` 自动
  携带 `request_id` + `model`，并发隔离；`new_call()` 绑定二者。
- **B4 日志无显式路由**：`chat completion` 记录新增 `route=primary|fallback`
  （`logsetup.FIELDS` 同步放行），不再靠 `fallback` 字段有无隐式推断。

**未改动 / 待详细分析**：请求级 4xx 仍会经 `ok=True` 计入 `counters.record()`
（既有契约 `test_chat_400_is_not_an_egress_failure` 锁定，改动会翻案，已回退并留
观察项）；`ZEN_ROTATE_ON_HARD_429=false` 使硬 429 不换 IP，本轮主链只成功 9 次、
30 请求阈值未到，**换 IP 重置额度机制没有自然触发数据**；20 次 403 未命中
`FreeTierError` 分类，响应体形状待脱敏采样。对照实验（同网关同出口）证明主链本身
可用：旧别名与 `big-pickle` 各 1 发均 HTTP 200 / `billing_source="free"`。

回归测试 `tests/test_egress_tracing.py`（10 例）。门禁：pytest 548 passed，
ruff clean，mypy clean，egress-agent 67 passed(3 skipped) + ruff/mypy clean。

### Added — opencode 免费模型逐日快照透传（0.8.27，2026-11-14）

户主要求：把 opencode 免费模型按真实 model id 原样透传给用户（客户端供应商
`cus_oc`），并在 ECS 每天 22:00 自动同步——目录有变化才改出口配置，没变化一个
字节都不写。

- **上游事实复核**（2026-11-14 匿名实拉 `GET https://opencode.ai/zen/v1/models`，
  `Bearer public`）：目录共 **86** 条，其中免费 **12** 条 = 11 个 `-free` 后缀 +
  `big-pickle`。旧文档把「目录 85 条」误记成免费模型数，已一并修正（`AGENTS.md`
  硬约束 1）。匿名视图的 `cost` 是嵌套对象且付费条目也全 0，**不可**作免费
  判据；`-free` 后缀 + `big-pickle` 才是稳定判据。
- 新增 `egress/free_models.py`（纯标准库，供宿主脚本与容器共用）：
  `is_free_entry` 成为单一事实源（`egress/catalog.py` 改为 import）、
  `fetch_free_ids`、按 mtime 热加载的 `FreeModelsSnapshot`、原子写快照
  （保留已有文件权限，避免 .env 被放宽 / 新快照 0600 容器读不到）、幂等
  `update_env_key`、以及「只在集合变化时才写」的 `sync_free_models`。
- 网关：配置 `ZEN_FREE_MODELS_FILE` 后，`/v1/models` 在旧别名之外追加全部免费
  裸 ID，`registry.resolve()` 对它们原样透传上游、`public_id()` 原样回显（两个
  模型不串味）；未配置时行为与 0.8.26 完全一致。快照改写按 mtime 热加载，
  **不需要重启容器**。旧别名 `deepseek-ai/deepseek-v4.1-flash` 保留不动。
- 新增 `scripts/sync_zen_free_models.py` 与
  `deploy/ecs/zen-free-models-sync.{service,timer}`：每天 22:00 Asia/Shanghai
  跑一次（`Persistent=true` 补跑）；变化时才原子更新 `/data` 卷快照与 `.env` 的
  `OPENCODE_ZEN_MODELS`，无变化零写入零重启。空目录响应直接退出 2，避免误清空
  对外目录。
- **部署实测**（2026-11-14）：Cloudflare Error 1010 会拦匿名 `/models` 的
  `Python-urllib/3.x` 默认 UA（403），本机与 ECS 双端一致、与出口 IP 无关；
  `fetch_free_ids` 固定带 `curl/8.0` UA 后两端均 200。原子写保留目标已有权限：
  `.env` 维持 0600，新快照 0644 供容器 uid 10002 读。

回归测试：`tests/test_free_models.py`（18 例）覆盖拉取判定与 UA、快照热加载/损坏、
`.env` 幂等改写与 CRLF、unchanged 零写入、dry-run、registry 透传/回显、
`new_call` 双腿一致、`/v1/models` 集成。门禁：pytest 538 passed，ruff clean，
mypy clean，egress-agent 同套全绿。

### Fixed — 出口 IP 横跳折叠 + 过期 cordon 不再误发 cordon_lifted（0.8.26，2026-11-06）

生产依据（ECS 账本 `egress_events.jsonl`，zen-gw 0.8.25）：win107 桶出口 IP 在 `111.55.74.15` ↔ `111.55.74.254` 间每 30~60 秒横跳一次（移动 CGNAT），2026-11-05/06 两天账本各 62/191 条 `egress_ip_observed`、同频 INFO 日志，全被同一对 IP 的反复横跳淹没（其余桶 0-1 条）；另有 QA 在 0.8.25 验证时的 backlog 观察项——cordon 自然到期后若 probe 恰好检出 IP 变化，仍会 emit 带旧 reason 的 `cordon_lifted`（没有 live cordon 可 lift，事件语义错误）。两者均为观测层噪音，运行时判定语义零改动。

- `EgressPool._probe_one` 观测折叠：变化签名 = 排序后的 (previous, current) IP 对，同一签名在 `_IP_FLAP_SUPPRESS_S`（1800s）窗口内重复出现时跳过 `egress_ip_observed` 事件与 INFO 日志（改打 debug），`state.egress_ip`/`egress_ip_at` 更新照旧；不同 IP 对或窗口过期立即恢复完整记录，首次观测（egress_ip 为 None）永不折叠，长期审计能力保留。`EgressState` 新增纯记账字段 `ip_flap_signature`/`ip_flap_at`（不进 snapshot，admin 输出形状不变）。
- `EgressPool._lift_ip_scoped_cordon()` 入口新增 live-cordon 闸门（`cordoned(time.monotonic())`）：cordon 已过期时 IP 变化不再 emit `cordon_lifted`、不改 failures；live cordon 期间「IP 变化即清 cordon + emit + failures=0」的既有行为原样保留（2026-10-24 opc2 桶事故修复不得削弱）。

回归测试：`test_repeated_ip_flap_observed_once_within_window`、`test_different_ip_pair_rearms_observation`、`test_ip_flap_window_expiry_resumes_observation`、`test_first_ip_observation_is_never_folded`、`test_expired_cordon_not_lifted_by_ip_change`、`test_snapshot_excludes_ip_flap_bookkeeping`。

门禁：pytest 520 passed，ruff clean，mypy clean。

### Fixed — 400 日志补 error 归因 + cordon 自然到期不再残留原因（0.8.25，2026-11-06）

生产依据（ECS，zen-gw 容器 0.8.24）：48h 内（2026-11-05~06）出现 33 个本地 400（`logger: proxy_opencode.chat, msg: chat completion, status: 400, latency_ms ~1.5`），但 chat 日志行没有 error/reason 字段，无法归因是 ContextOverflow 还是空 messages 等其他 InvalidRequest；同日 `GET /admin/egresses` 实测 `"cordoned": false` 旁边残留 `"cordon_reason": "free_quota_exhausted (per-IP daily quota)"`（owin10-mobile、cc9 桶），误导管理面排障。

- `ChatCall.log()` 新增可选 `error` 参数：仅传入时在日志 extra 里输出该字段，其余调用点的日志形状保持不变。`dispatch()` 的 InvalidRequest 分支现在把失败原因写进 400 记录——ContextOverflow 记 `context_length_exceeded: …`，其余 InvalidRequest 记请求形状错误描述（截断 200 字符）。reason 仅含请求形状描述或 token 数字，不含消息内容/凭据（`error` 已是 logsetup.FIELDS 合法键）。
- `EgressState.snapshot()` 的 `cordon_reason` 改为惰性清理：仅 cordon 存续期输出原因，自然到期（如 UTC0 配额窗重置）后输出空串；不动状态机、不动事件账本语义（历史 cordon 事件已归 ledger）。

回归测试：`test_invalid_request_400_log_carries_error_reason`、`test_context_overflow_400_log_names_context_length_exceeded`、`test_normal_chat_log_has_no_error_key`、`test_snapshot_cordon_reason_expires_with_the_cordon`。

门禁：pytest 514 passed，ruff clean，mypy clean。

### Added — 逐请求出口流量账本事件（0.8.24，2026-11-04）

四桶流量审计（2026-11-04 晚）发现：`egress_events.jsonl` 只有 cordon/fallback/probe 事件，**没有逐请求成败记录**——按桶统计流量只能靠 `admin/egresses` 的内存计数（容器重启即失忆），违反 AGENTS.md「统计各桶请求量（成功/失败，含 429/5xx/超时）从 JSONL 事件读取，且必须带 bucket_name + egress_ip」。

- `EgressPool.release()` 现在每次记账都发射 `egress_request` 事件：`egress`（桶名）+ `egress_ip` + `ok` + `kind`（`http_429`/`transport`/`stream_stalled`/…）+ `retry_after_s`。成功与失败（含 429）全覆盖，一次上游尝试一行。
- 同日铁律裁决：低谷期（17:15–18:25 CST）四桶 429 用受控实验复核——同桶同 IP 同代码，小请求 200、14K token 大请求亦 200（低谷已过），代码变量排除；429 归因为上游按 IP+token 慢回填的余量低谷，非代码 BUG。CLI 200 而网关大请求 429 的差异是请求 token 体量（CLI ~200 token vs 业务 20K），不是传输/body/session 路径问题。

门禁：pytest 510 passed，ruff clean，mypy clean。

### Fixed — 删除池级「配额 blackout 连坐」：一条 429 不再让所有新会话陪葬（0.8.21，2026-11-04）

用户报 win107 的 hermes「新会话也根本不能用」。完整输出证据：hermes `-z` 跑满 7 分钟零回答（SSH 超时 124）；ECS 日志 `egress pool in quota blackout; skipping upstream` 连续 585s 直接跳过主链，备用链 proxy_ms 回 `all upstream keys for group 'ms' are cooling down; retry in 300s` → 503 → hermes 重试等 300s。

根因是代码 BUG，不是配额：06:54:06–06:54:21 一条超大会话请求的 retry walk 在 **4 个不同出口 IP** 上各撞一次 429，旧代码把每个 429 都判成 `free_quota_exhausted` 并 cordon 600s，随后 `quota_blackout_s()` 让**之后每一条无关请求（包括全新会话）根本不发往上游**。金标准对照：被判「耗尽」的 mobile `223.68.24.212` 与 telecom `121.226.168.81`，同一时刻用本机 opencode CLI 单发均 **200 OK**——不存在耗尽。

- `ZenDirectAdapter.chat()` 删除两处 blackout 早退（进入时 / 429 中途）；请求永远按正常选桶逻辑发往主链，429 只由 0.8.19 的 `exclude` 有界兄弟桶遍历处理，走完才交备用链。
- `quota_blackout_s()` 保留为兼容探针但不再被客户端 consulted；池级容量判决彻底下线。
- 两个回归测试反转为新契约：`test_chat_still_touches_upstream_despite_pool_blackout`、`test_chat_keeps_walking_siblings_after_429_even_with_blackout`。

门禁：pytest 510 passed，ruff clean，mypy clean。


### Changed — 源头简化：删除指数退避补丁层，4 连败旅程内桶去重（0.8.19，2026-11-04）

用户方向：故障是代码 BUG，从源头解决而不是堆积惩罚机制。理论上没有
「长死的桶」——CLI 对照实验证明任何 IP 静默后单发都能过；所谓长死全是
网关自己反复撞击同一桶造成的。

- **修复重试走重复选桶**：`acquire()` 新增 `exclude` 参数，请求内重试
  旅程排除已试过的桶；无桶可选时抛 `PoolExhausted` 直接交给备用链。
  实测 bug：esp32 唯一非 cordon 时，10 条客户端请求产生 38 次上游尝试
  （每条请求 4 次全落同一桶）。
- **删除 cooldown 指数退避**（0.8.14 引入）：它只为压制「重复选同一死
  腿」——exclude 去重后不存在该场景，线性 streak 封顶 300s 即够。
- **生产关闭 429 自动轮换**（`ZEN_ROTATE_ON_HARD_429=false`）：速率域
  429 换 IP 无意义（慢回填 token 桶跟着段走），轮换只在探针/前缀异常
  或 force 时触发。
- 保留的源头治理：会话粘性（CLI 行为形状）、并发闸 2/桶、cordon 静默
  600s（回填窗口）、fallback 每日预算闸（烧钱保护）。

### Fixed — cordon 的桶彻底静默：网关自己的撞击是 429 持续存在的原因（0.8.18，2026-11-04）

用户金标准实验（同一 IP 上 CLI 对照）推翻了「免费日配额烧穿」的判读：
上游显式回复 `free_quota_exhausted / reset_at 明天 08:00 CST` 的两个桶
（mobile `36.149.54.32`、telecom `49.70.12.133`），**单发真实 CLI 请求当
场 200**。不存在「耗尽等重置」——存在的是网关自己的高频撞击把上游按
IP 的 token 桶（慢回填）持续抽干：0.8.17 把 cordon 桶排进第 3 层接真实
流量后，4 分钟内 55 次撞击全 429。

- cordon 桶不再获得任何 tier（回退 0.8.17）：静默让回填累积，cordon
  到期后桶自动回 `ready`，第一发真实请求以 CLI 级速率重新试探；
- 桶流量新秩序：ready → cooling-非LR → last-resort → cooling-LR →
  probe 死腿 → 全部兜底；
- 测试 `test_cordoned_buckets_stay_silent_while_others_serve` 钉住新语义
  （cordon 期间永不选中 + 到期回轮换）。

### Fixed — cordon 的配额桶重新排在 last-resort 之前（0.8.17，2026-11-04）

0.8.16 部署后 37 分钟生产实测暴露 tiers 漂移：docstring 说「cordon 桶是
排队候选」，实现里 `available()` 把 cordon 桶排除出 healthy/benched 列表，
它们只在最后一层兜底出现——结果 esp32（last-resort，自身免费配额同样
在烧）吸收了 237/286 次上游尝试（每条请求 3-4 次徒劳 CONNECT，每次
ECONNRESET 耗数秒），三个配额桶全程 cordon。

- 新 tier 顺序：ready → cooling-非LR → **cordon 的配额桶** → last-resort
  → cooling-LR → probe 死腿 → 全部。cordon 随时间解除（上游窗口回填），
  是真容量；probe 死腿不会自愈，保持在 LR 之后（旧语义保留）。
- 新建会话绑定打 INFO 日志（`session affinity bound`），迁移日志改由
  重绑点统一发射（迁移事实 = 会话实际落到的桶），命中保持静默。

### Added — 会话粘性：一个会话固定一个桶（0.8.16，2026-11-04）

用户提案（模拟真实 opencode CLI 的会话-出口绑定）：真实客户端是**一个会话 =
单一 IP 上的单条串行流**；此前网关把同一会话的请求散到不同桶（不同 IP），
对上游构成「同会话跨 IP 跳跃」的非真实形状。

- 会话指纹 = `system + 首条 user` 消息前缀的 sha1（16 hex，仅网关内存持有）；
- 同指纹请求粘住同一桶；绑定桶不健康/cordon 时迁移并重绑；请求内重试
  （4 连败兄弟走查）刻意不粘，迁移自由；
- 新会话优先落「无活跃绑定」的桶（最多同时 4 个会话各占 4 桶，超出退化
  共享并由并发闸保护）；`ZEN_EGRESS_AFFINITY_TTL_S`（默认 600s）空闲惰性
  释放，槽位让给新会话。

### Added — 每桶并发闸：把网关自身速率压进上游滑动窗口（0.8.15，2026-11-04）

用户指出的逻辑缺口经同桶 429 时刻 CLI 对照实验证实（telecom 117.95.222.51：
02:14:54 网关形状 429 → 8 分钟后 CLI 200 + 金丝雀 200 + 串行 3 发 200）：
**上游按网段滑动窗口限流，不是日额度、不是永久预烧、形状无罪**。网关自身的
hermes 级并发是窗口的头号燃烧者——换 IP 后 11 秒被打满、cordon 循环把全池
扫进收费备用链。官方 CLI 单会话串行的行为模式天然不触发限流；并发闸即把
网关拉回同一行为形状。

- `ZEN_EGRESS_MAX_INFLIGHT`（默认 0=不限，生产 2）：每桶同时在途请求上限；
  无空位时 acquire() **有界排队**（`ZEN_EGRESS_INFLIGHT_WAIT_S`，默认 20s）
  等待释放，超时才越过上限（有界停顿优于必然的 429 风暴）。3 桶 × 2 = 全局
  6 并发，窗口内有余量。
- `logsetup.FIELDS` 同步 `cap`/`wait_s`。

### Added — 付费备用链日预算闸 + 传输失败指数退避（0.8.14，2026-11-04）

11-03 晚 CGNAT 全段烧穿的系统性处置（用户令：proxy_ms 是收费的，不许再无界烧）：

1. **`ZEN_FALLBACK_DAILY_MAX`（`failover.py`，默认 0=不限）**：备用链每 UTC 日
   成功应答次数预算。超限后主链自身错误**原样**直达客户端（429/异常不再改投
   proxy_ms），breaker 打开时回 gateway-owned 503
   `fallback_budget_exhausted`；`/healthz` fallback 块带 `daily_budget` 用量。
   背景：16:50Z 起三桶轮换全部成功但新 IP 秒 429（CGNAT 预烧），cap 30 打满
   后 66 分钟内 662 次 fallback 全落收费链。
2. **cooldown 封顶后指数退避（`egress/pool.py`）**：连续失败越过 flat cap
   （300s）后每 +5 次翻倍（封顶 3 次翻倍 → 2400s）。esp32 死隧道实测 8h
   1961 次 cooldown、60% 失败率——flat cap 让它每 5 分钟白吃一次重试链。

### Changed — 池内重试 4 连败才允许备用链接管（0.8.13，2026-11-04）

- `FAILOVER_MAX_ATTEMPTS` 3 → 4（`zen/client.py`）：4 次连续桶失败才 fallback
  到 proxy_ms（运维决策 2026-11-04）。现有 2 桶池测试断言（`min(size, 4)=2`）
  不受影响；新增 5 桶池回归测试钉住 `route.call_count == 4`。
- 生产 `.env` `ZEN_QUOTA_CORDON_MAX_S` 600 → 120（部署侧变更，不入库）：新 IP
  硬 429 后 120s 即回轮换而非干等 600s。背景：11-03 16:50Z 三桶同时硬 429、
  同步轮换成功、11–14s 后新 IP 再次 429（CGNAT 预烧），cordon 600s 干等期间
  池塌缩 → esp32 死隧道 444 连败 → 全量 fallback 到截断的 proxy_ms。

### Fixed — 生产日志深挖修两处审计缺陷（0.8.11，2026-10-30）

从 ECS 生产日志 + 出口账本（0.8.9 时代分段）反推，归因链全部落到代码后修复两处，
各配回归测试；核查确认传输层、池语义、轮换语义无行为缺陷：

1. **故障转移日志不带桶名**（`zen/client.py`）：`_log_failover` 四个调用点全部
   补 `egress` extra（白名单已有）。2026-10-30 生产 24h 内 351 条
   `retrying on another` 无桶归属，ECONNRESET 风暴归因只能靠时间戳脆弱关联
   （实测 349/351 来自 esp32 死桶）。
2. **`rotation_applied` 事件的 `ip_from` 是探针已更新的现值**（`egress/pool.py`
   + `egress/rotate.py`）：探针循环先于 rotator 落新 IP 时（实测 02:52:50 vs
   02:53:09），事件读作 `ip_from == ip_to` 的"同 IP 轮换"幻象；改为显式传
   rotator 捕获的源 IP，缺省回退旧值。
   另在 `counters.py` 的 `window_rollover` 处注明 `ended_window` 承载的是
   窗口**起点** epoch（审计误读为"滞后一天的旧窗口"）。

核查结论（勿翻案）：0.8.9 时代账本不变量全部成立——cordon 桶 0 请求、
78/78 cordon_s=600 封顶生效、rotations=7>5 系 0.8.8 时代持久化遗留计数且
0.8.9 cap 正确拒绝；win107 探针死亡仍被选中属 tier-5 兜底设计
（"queueing upstream beats inventing a 502"）。

### Fixed — 自查扫描修四处缺陷（0.8.10，2026-10-30）

系统性代码自查（全模块走读 + 门禁）发现并修复四处，全部配回归测试：

1. **日志字段被静默丢弃**（`logsetup.py`）：`egress/rotate.py` 等处
   `extra={"ip": …, "previous_ip": …, "route": …, "zen_bun_bin": …}` 等 9 个
   字段未登记进 `FIELDS` 白名单，JSON 格式化器按白名单过滤时直接丢掉——
   换 IP 审计（旧→新 IP 对照）在日志里失明。全部登记并加防回归测试。
2. **「一次 200 立即解除隔离」未实现**（`egress/pool.py`）：CHANGELOG 0.8.7 与
   OPERATIONS §4.1 都承诺 cordon 后一次 200 即解除（429 不烧额度、重试免费），
   但 `release(ok=True)` 只清降权、不动 `cordoned_until`——隔离一律等满
   封顶时长。现成功即清零 cordon，与文档语义对齐。
3. **`ZEN_QUOTA_CORDON_MAX_S` 默认值漂移**（`config.py`）：`d2edb7e` 把
   1800→600 时只改了 pool.py/env.example/文档，漏改 config.py 的 dataclass
   默认值与 env 回退值两处——不设该环境变量时实际仍是 1800，与「Default and
   docs now match」的提交声明相悖。统一为 600 并加三方一致性测试
   （Settings 默认 = load_settings 默认 = EgressPool 构造值）。
4. **非整数 `max_tokens` 原样透传上游**（`upstreams/zen/policy.py`）：
   `_apply_output_budget` 遇到字符串 `'8000'`/bool/非整浮点时返回 budget 用于
   上报，但 body 里的非法值原样发往上游——Applied 报告与实际请求不一致，
   且字符串/bool 可能触发上游 400。现数字字符串与整浮点规范为 int 回写，
   不可解析值替换为 budget（`clamped=true`，Applied 与 body 一致）。

### Fixed — edge 不再透传备用链自身的 billing 死亡应答（0.8.9，2026-10-29）

**事故**：22:15-22:28 部署 0.8.8 时按旧流程 `docker rm -f zen-gw` 先停主链再
build（停机 ~13 分钟）。期间 edge 按设计改投 proxy_ms，而 proxy_ms 回的是
`429 {"error":{"message":"insufficient balance"}}`——edge 原样透传。hermes 对
这个形状判 billing 且**不可重试**：整会话不可逆切到 GLM 兜底（上游 empty200，
单次 121-187s），用户每次发新消息都打断一次尝试，最终看到
`No reply: the request was cancelled by a new correction on every attempt`。

**修复（两层）**：
1. **edge**（`fallback_out_of_quota` + `_retry_primary_or_503`）：备用链应答为
   429/503 + billing 标记（`insufficient balance` / `insufficient_quota` /
   `free_quota_exhausted`）时**绝不透传**——改为有界重试主链
   （`EDGE_FALLBACK_DEAD_RETRY_S`，默认 10s，覆盖重建窗口），主链恢复则无缝
   送达，超时回 `503 edge_backup_out_of_quota`（OpenAI 客户端对 503 退避重试，
   对 billing 429 则永久切走）。
2. **部署流程**（OPERATIONS §2）：旧流程先停容器再 build = 主链停机整个构建
   时长。新流程先在 `/tmp/zenbuild` 暂存构建镜像（容器零影响），最后才换树
   重建，停机 ~5-15s。

### Fixed — 单桶故障先在池内重试，备用链降级为最后手段（0.8.8，2026-10-29）

`chat()` 的四个失败分支（429 / 传输 / 5xx / free-tier 403）里都有一条「配置了
备用链就直接放弃池内重试」的短路（当日「备用链先答」决策）。该决策在备用链
健在时成立；**备用链（proxy_ms）欠费后，它把每个单桶故障放大成硬 503**——实测
12:46:45 `owin10-telecom` 429 时其余三桶全部健康，用户请求仍 503。当日此类
503 共 11 次全部如此形成。

改动：池内兄弟桶优先——429 换桶重试（同模型、429 不烧额度、每次重新 mint
session），传输/5xx/403 同样先走池；备用链只在池内尝试用尽
（`min(池大小, 3)`）或全池 blackout 时接管。用户指令依据：「备用连根本用不到，
只有 3 桶也能正常运行」。

### Fixed — 轮换上限从未约束触发路径（0.8.8，2026-10-29）

`MAX_ROTATIONS_PER_WINDOW=5` 只写在失败重试循环里；`threshold` / `hard_429` /
`free_tier_rejected` 三个触发路径完全不检查，而成功轮换会 `reset()` 清掉
`triggered` 旗标、30 分钟后又能再次触发——护栏形同虚设。实测 2026-10-29：
mobile / cc9 各记录 6 次轮换（上限 5），每个新 IP 几分钟内又 429。修复：上限
移到 `EgressRotator.request_rotation` 对**所有**自动触发生效；管理端手动轮换
`force=True` 不受限。日志文案同步修正（"account-scoped" 旧断言 → per-IP +
短窗口限流的实测结论）。

### Fixed — 429 硬隔离时长不再信任 Retry-After（0.8.7，2026-10-29）

上游 429 的 `Retry-After` 指向窗口重置（最多约 12 小时），但**真实条件常常几分钟
就恢复**。旧逻辑据此把桶隔离到日界，等于把一个短故障放大成整天的停机；兜底链
（proxy_ms）当天又欠费，于是隔离期间每个请求都变成硬 503。实测证据：

* 12:34:55 UTC `owin10-mobile`（IP `36.149.54.10`）以 `Retry-After=41106s`
  被判 `free_quota_exhausted`，隔离到 `2026-10-30T08:00+08`；
* 12:47:05 UTC **同一个 IP** 返回 200（经 `bun upstream attempt:
  proxy=100.109.109.108:10001` 确认），间隔 12 分钟；
* 同日 `cc9` 亦在 12:01 判隔离、12:47 恢复服务。

改动：新增 `ZEN_QUOTA_CORDON_MAX_S`（默认 **1800**，0 = 保留旧行为），把
`free_quota_exhausted` 的隔离时长封顶为
`min(距窗口重置, 上限)`；到期后桶自动回到轮换，任意一次 200 立即解除（429 不烧
额度，重试免费）。`quota_blackout_s()` 同步受该上限约束，不再对外宣称"整天黑洞"。
事件 `cordon` 明细新增 `cordon_s` / `capped_from_window_s` 两项，便于回看当时
窗口距离。同时把两条过时注释（"额度是账号级"）改为已定案的 per-IP 口径。

### Added — 第 5 个出口桶 `win107`（2026-10-29）

`100.109.109.107`（江苏宿迁电信 `218.93.215.38`，独享公网 IP）装 Windows
egress-agent，端口 `10001`，计划任务 `EgressAgent-win107`（SYSTEM/ONSTART）。
与移动/联通 CGNAT 桶的差别：它的 IP 不与他人共享，换到的 IP 不会被别人提前
烧穿。**无 ONT 驱动**，故只入 `ZEN_EGRESS_PROXIES` / `ZEN_EGRESS_EXPECT_PREFIX`，
不入 `ZEN_EGRESS_ROTATION` / `ZEN_EGRESS_TOKEN_ROTATION`：它靠 429 反应式兜底，
不主动换 IP。

### Removed — 223722.xyz 的 LLM 域名入口整体删除（2026-10-29）

大陆节点走域名需 ICP 备案，用户决定至少一年内不再使用域名入口，要求连 DNS
一起清空。判据：`zen-gw` 隧道 26 小时累计仅 4 次请求（含 2 次清理前的验证
探针），零真实业务；网关流量全部走内网与 IP 直连，域名不承载任何链路。

* **Cloudflare DNS**（zone `223722.xyz`）：删除 `llm` / `llm2` / `gw2` /
  `zen-gw` / `zen` 五条记录。**保留** 根域 / `www` / `job` / `jsj`（Pages
  站点）与 `phone`（phone 设备隧道，4 条活跃连接）——与网关无关。
* **隧道**：`zen-gw`（`420b27fc`）与 `llm-gateway`（`8e86d61b`，conns=0）
  已 delete；仅剩 `phone-cc9`（`f51388ad`）。
* **ECS**：`cloudflared-tunnel.service` 停止 / disable / 删 unit；
  `/etc/cloudflared`、`/root/.cloudflared`、`/usr/bin/cloudflared`（39M）删除。
* **未动**：出口桶（`owin10-mobile` / `owin10-telecom` / `cc9` / `esp32`）、
  ECS `10002` 入口、本机 `8787` 网关、egress-agent 与计划任务。
* 退役证据：`.workbuddy/memory/retired-223722xyz/`（清理前隧道与 DNS 清单）。
* 重建路径：先 ICP 备案 → `cloudflared tunnel create/login` → 重新添加 ingress
  与 DNS 记录。历史配置模板见本 commit 前的 git 历史。

### Fixed — 换 IP 三个触发器全部失效（0.8.6，2026-10-29）

用户判定「理论上不存在配额耗尽——所有桶都有换 IP 机制；出现了就是代码问题」。
深挖证实：三个触发器**全部**处于失效状态，配额耗尽正是代码缺陷：

* **对话次数触发器（`ZEN_EGRESS_ROTATION=500`）= 死配置**。实测 mobile 换新 IP
  后 1h46m / 47 条请求即烧穿、cc9 40 条烧穿——500 永远够不到。降到 **30**。
* **token 触发器预算标定错误**。mobile 新 IP 烧穿时计数器只有 1,376,605 估算
  tokens：估算口径比上游真实计量低约 2 倍，1.8M 预算还没触发就已经 429。
  降到 **1.2M**（烧穿点的 ~87%）。
* **上游 429 触发器被关闭**（`ZEN_ROTATE_ON_HARD_429` 缺省 false）。其依据
  「额度是账号级」已被 2026-10-29 09:15 实测推翻（同账号 mobile 硬 429 时
  telecom/cc9 继续 42 发全 200）。**生产开启**；防风暴靠 30 分钟成功轮换下限。
* **失败后死锁（最关键）**：轮换失败一次（如 cc9 的 ISP 重发同 IP）后
  `triggered` 锁死整个窗口；唯一重试路径需要新的硬 429/403 事件，而 cordon
  让桶收不到请求 → 事件永远不来 → 桶死到 08:00。修复：
  - 阈值触发器在「失败 + 重试冷却（900s）已过」后重新武装（`record()` 改用
    `_rotation_available` 门）；
  - 轮换失败自动挂**定时重试**（不依赖流量），每窗口上限
    `MAX_ROTATIONS_PER_WINDOW=5`，网关关闭时一并取消。

实弹验证：cc9 admin 触发轮换成功 `122.195.202.133 → 112.83.208.198`，cordon
随即清除、桶带新 IP 回到轮换——agent 侧机制完好，缺的只是网关侧重试循环。

### Removed — 旧栈 8791/8793 彻底下线（含远程旧入口）

旧设备侧网关（本机 `0.0.0.0:8791` 与第二实例 `:8793`）自 2026-10-03 起无成功
业务调用，此后仅被远程旧 LB 以健康检查空转（累计 109,503 次 `GET /v1/models`）。
远程 LB 的 4 个上游（`win10-local:8791` / `owin10:8791` / `phone115:8792` /
`owin10-tel:8793`）现已全部不可达，链路整体为空壳，按用户指令清退。

* 本机：注销 `ProxyOpencodeBoot` 计划任务；停 `:8791`、`:8793` 进程树；删除
  `C:/Users/owin10/proxy_opencode/` 部署树（含 `.venv`）、`proxyo{,2}.log`、
  `payload_dump/`（含历史请求体快照）。
* 远程 `100.90.84.65`：`zen-lb.service` 与 `cloudflared-tunnel.service` 停止并
  disable、unit 已删；`/opt/proxy_opencode`（54M）、`/etc/cloudflared`、
  `/root/.cloudflared` 已删。`llm.223722.xyz` 随之从 404 变为无源（本就不可用）。
* 仓库：删除 `start_gateway.bat`（硬编码 8791 与 `dev-local-key`，无引用）。
* 退役证据留档：`.workbuddy/memory/retired-8791/`（脱敏启动器快照 + 两端源码
  归档，凭据文件已剔除）。

现役入口不变：ECS `http://115.29.231.25:10002/v1`（生产）与本机
`http://127.0.0.1:8787/v1`（WorkBuddy 桌面端）。

## [0.8.5] - 2026-10-29

### Fixed — 一次失败就把出口桶移出轮换（用户明确否决）

演练里 10/10 全 200，但 cc9 在第一次传输失败后就被 cordon，直接从轮换里消失：
该请求虽然走了 proxy_ms，**这个桶却在 300 秒内不再接任何请求**。用户要求的是
「不要移出轮换，用备用链路 proxy_ms 的 deepseek v4.1 flash，然后再回到
proxy_opencode」——即隔离桶不是正确语义。

后果量化（2026-10-29 当日账本）：4 个桶里有 2 个日配额 cordon、2 个交付
cordon，池子被排空，`request_on_cordoned_bucket` 触发 **114 次**——选择逻辑
被迫用回它刚隔离掉的桶，隔离本身没有产生任何保护。

现在：
* **单次失败 = 降权，不是隔离**。该请求照旧交给备用链（0.8.4 的行为），
  这个桶只是排到选择顺序末尾（`egress cooldown`，默认 20s × 连续失败次数，
  上限 300s），**仍然留在轮换里**——它是唯一可用候选时立刻继续服务。
* **成功一次立即恢复**：`release(ok=True)` 清空 cooldown，下一个请求就回到
  正常轮次。
* **任何次数的传输失败都不 cordon**。第一版保留了「连续 3 次失败仍 escalate
  到 `ZEN_EGRESS_CORDON_S`」，演练直接推翻了它：注入故障后 esp32 的 streak
  走到 4/5/10/11/12/13 次，每一次都被隔离——这正是用户要求禁掉的行为，只是
  阈值更靠后。递增的降权窗口（封顶 300s＝旧 cordon 长度）独自承担「这条腿已
  死」的信号：死腿自然排到队尾，永不失去被选资格。cordon 从此只用于 IP 域
  **判决**（硬 429 日配额、free-tier 403），因为那两句的意思是「这个地址别再
  发过来了」，而不是「这一次没成功」。
* 新事件 `egress_cooldown`（带 `count` / `elapsed_s`）；`/admin/egresses`
  快照新增 `cooldown` / `cooldown_remaining_s`，与 `cordoned` 互斥可读。
* 新配置：`ZEN_EGRESS_COOLDOWN_S`（默认 20）、`ZEN_EGRESS_COOLDOWN_MAX_S`
  （默认 300，等于旧 cordon 长度；不再要求小于 `ZEN_EGRESS_CORDON_S`）。

### Changed — 首字节期限按桶分级，不再让降权桶吃掉第二个满分钟

`ZEN_TTFB_S=60` 是给**首次尝试**的耐心额度（健康桶首字节 p95 实测 21s，砍掉
会误伤合法慢请求）。但演练里「第 5 个请求耗时 61 秒」正是这个额度的代价：
一个刚失败过的桶又被观察了整整一分钟，之后才轮到备用链。

现在新增 `ZEN_TTFB_DEMOTED_S`（默认 15s）：处于 cooldown 的桶，其尝试使用
这个短期限，备用链在秒级接住。它**只能缩短不能延长**（配置比 `ZEN_TTFB_S`
大时取小值），`0` 表示关闭分级、全部用 `ZEN_TTFB_S`。bun 传输层对应新增
逐次 `ttfb_s` 覆盖（`ZEN_BUN_TTFB_MS` 与 python 侧 META 等待同步收紧），
httpx 路径把同一期限加在**响应头阶段**（不含正文读取，正文静默仍由
`STREAM_STALL_S` 管）。

## [0.8.4] - 2026-10-29

### Fixed — 单账号故障被兄弟桶吞掉，没走备用链

0.8.1 把 fallback 改成了请求级，但 `zen-direct` 的内部重试仍在原地：一个桶传输
失败 / 5xx / 403 时，循环会 `_acquire()` 换一个**兄弟桶**重试。生产演练
（`nsenter` 注入 `REJECT` 到 cc9 的 `100.87.219.115:10001` 一跳，10 请求）表现为 10/10 全 200、
零 `x-gateway-fallback` 头——请求根本没到 proxy_ms，只是换了另一个账号。这与
「任意一个账号发生故障 → 该请求 fallback 到 proxy_ms → 下一请求回轮询」不符。

现在：只要配置了 `ZEN_FALLBACK_BASE_URL`，单个桶的传输失败 / 5xx / free-tier
403 直接结束本次尝试（释放租约并把该桶 cordon），由外层 `FailoverAdapter` 把
本次请求交给备用链。未配置备用链的部署保持原来的跨桶重试，行为不变。

### Changed — 请求级 fallback 的日志不再报「hold N 秒」

`request_scoped` 模式下 `fallback_engaged` 已写 `hold_s=0`，但 `FALLBACK
RE-ENGAGED` 那行仍打印 `backup continues for 120s`，读日志的人会以为整链被按住。
现在该行按实际语义分支：请求级报「下一次请求会重试池子」，只有全池额度黑屏
（`quota_blackout`）才报 hold 秒数。

## [0.8.3] - 2026-10-29

### Fixed — 一次软探针失败就摘桶，把健康桶从轮询里踢掉

`/healthz` 答 200 但 `ready=false` / `egress_probe_ok=false` 时，池子在**第一次**
就 `healthy=False`。而 agent 侧 `ready` 的语义是「最近一次对 echo_url 的探测
成功」（8s 超时、30s 一次），所以一台 LTE 设备丢一个包就足以让整桶下线 30s。

2026-10-29 夜间复盘（5 小时窗口）：账本 26 条 `probe_failed`，全部
`agent not ready`，全部在下一个探针自愈，期间这些桶 `failures=0`
（20/21 条请求全成功）。后果不是报错，而是**流量被挤到更少的 IP 上**：
单桶承担的 prompt tokens 更多 → 日额度更早烧穿 → 硬 429。

现在：

- `ZEN_EGRESS_PROBE_FAIL_TOLERANCE`（默认 `1` = 历史行为，生产设 `2`）：
  连续 N 次软失败才摘桶；未达阈值只记 INFO，不发 `probe_failed` 事件；
- `last_probe_ok` 仍报原始结果（快照不许说坏探测成功了）；
- **传输失败 / 非 200 不受影响**，仍然第一次就摘桶（2026-10-25 僵尸桶事故：
  agent 的 tailnet 路径没了却继续接活）。

### Fixed — 开机即坏的桶在账本里完全不可见

`probe_failed` 只在「健康 → 不健康」跃迁时写。而 `EgressState.healthy` 默认
`False`，所以一个**从进程启动就坏**的桶永远不产生跃迁，也永远不写事件。

2026-10-29 实测：`owin10-telecom` 的 `bind_source=192.168.2.235` 已不在宿主机上
（`ipconfig` 只剩 Tailscale / 192.168.1.222 / 192.168.56.1，`netsh` 四个接口全
Enabled、无禁用项），绑定源地址失败 → 探测恒失败。它连续数小时不可用，账本却
显示一个干净的池子，只有 `/admin/egresses` 能看出来。

现在 `probe_alert_sent` 保证**每个故障段的第一条一定可见**（与上一状态无关），
同一段内仍只记一条（不每 30s 刷），恢复时清标志、下个故障段重新记。

### Changed — 探针失败原因可归因

`probe_failed` 的 `reason` 从统一的 `agent not ready` 拆成
`ready=false` / `egress_probe_ok=false` / `status <code>`，并附 `(n/N)` 连击数。
两者处置不同（设备上行 vs agent 状态），之前同形导致巡检报告无法归因。

### Changed — 巡检规则按「主导原因 + 是否影响请求」分流

`egress_probe_flapping` 之前对所有形态都输出同一句「设备侧上行，不要调大探针
容忍度」。三种形态的处置互斥，现在按账本里的主导 `reason` 与「是否全部自愈 /
是否有请求失败」分流：

- `egress_probe_ok=false` → 这条腿出不去网（设备/运营商线路）：换 IP、调容忍度
  都无效，先查宽带；
- 异常类名（`ConnectTimeout` 等）→ agent 本身不可达：查 tailnet 与 agent 进程；
- 全部自愈且 `ok_ratio ≥ 0.99` → 采样噪声，降级为 `提示` 并给出
  `ZEN_EGRESS_PROBE_FAIL_TOLERANCE=2` 的做法；
- 其它（含旧账本的 `agent not ready`）→ 保留原文案。

`probe_failed_reasons` 同时进入报告的 evidence，抖动不再是「一个数字」。

## [0.8.1] - 2026-10-29


### Changed — 四个出口桶按「四个账号」语义重做故障处理

之前一个桶被上游判额度耗尽，会把整条 fallback 链按住到重置窗口（实测
`hold_s=15211`，4.2 小时），期间所有用户都在备用模型上跑，即使另外三个桶
完全健康。现在：

- 单桶故障 → **只影响本次请求**（由备用链回答），`hold_s=0`；
- 下一个请求 → 回到出口池的轮询，自然落到下一个健康桶；
- 只有**全池**都被判额度时，才盖上 blackout 截止时间（此时确实无处可转，
  与其每 2 分钟重试一次死池，不如把备用链按住到重置）。

`ZEN_FALLBACK_REQUEST_SCOPED`（默认 `true`）保留旧的「一次故障锁整链」行为，
供对照实验使用。请求级语义下 `fallback_engaged` 事件的 `hold_s` 为 `0`、
`request_scoped` 为 `true`，日志口径可与旧行为区分。

### Fixed — 工具改名是单向的，响应侧从不还原

形状门要求 `tools` 里必须含全部内置工具名，所以客户端自带的同名工具会被改名
成 `client_<name>`（`bash` → `client_bash`）。请求侧改了，响应侧却没有反向
映射：模型回 `client_bash` 时，客户端收到一个自己从未声明过的工具名 ——
要么丢弃，要么当陌生工具执行。现在改名同时登记反向表（请求级 contextvar），
流式（chat SSE、responses SSE）与非流式（chat JSON、upstream error body）
四条路径都按表还原。

### Changed — 上下文上限按实测的**保证值**收敛，并记录异构后端事实

实测（2026-10-29，两次独立扫描）：

- `models.dev` / 快照说的 `{context 200000, input 160000}` **偏小**：258,906
  prompt tokens 正常返回 200；
- 所有拒绝文案统一引用 `262139`，且绑定规则是 `prompt + max_tokens ≤ 262139`
  （实测 261,792 + 1,024 = 262,816 → 400，超出 677）；
- 越过 262,139 后结果**不确定**，因为上游是异构后端池。同一 payload 重复：
  268k 档 2/6 通过、300k 档 4/6 通过（真 prompt 303,265）、315k 档 0/6；
  响应 id 可见三类后端（`chatcmpl-…`、`mai-api-…`、纯 hex）。

因此 guard 保留 262,139 这个唯一**保证**窗口（不是乐观的 303k）：
宣称 303k 会让三分之二的请求打到小窗口后端后失败。本地拦截不烧配额。

### Changed — 客户端指纹追到 1.19.5，新增上游漂移自动检测

- `DEFAULT_ZEN_CLIENT_VERSION` 从 `1.19.4` 改为 `1.19.5`（真实 CLI 抓包确认
  UA `opencode/1.19.5 ai-sdk/provider-utils/4.0.23 runtime/bun/1.4.4`）。
  资产早已是 1.19.5，常量却停在 1.19.4 —— 正是这类漂移没有检测手段。
- 新增 `scripts/sync_opencode.py`：比对 npm `opencode-ai` 的 `latest`、官方
  prompt 模板（`session/prompt/default.txt`，纯文本无插值，与本地资产可直接
  字节比对）、以及 `tool/builtins.ts` 的模块清单。**能自动化的只有版本号和
  prompt 模板**；工具 schema 是 TS 的 Effect `Schema`，没有可靠的 JSON Schema
  静态转换，必须用真实 CLI 抓包重取 —— 脚本对此明确报「需要重新抓包」而不是
  假装修好。
- 新增 `.github/workflows/drift.yml`：每日 09:17 CST 跑一次，漂移即 fail。

> 抓包另证：1.19.5 的 `builtins.ts` 装了 12 个模块，但实际只发 **11 个**工具名
> （`question` 与 `apply-patch` 注册但不提供给模型）。我方资产保留 12 个属于
> 超集，形状门接受超集、拒绝子集，故无需改动。

## [0.8.0] - 2026-10-29

### Changed — 入口与网关拆成两个容器（框架重构）

网关这一侧现在必须跟着上游的形状门频繁改动（内置工具集、prompt 模板、日期），
而 `10002` 过去既是网关又是唯一入口 —— 重建一次就把用户踢下线一次。0.8.0 把两
件事分开：

```
客户端 ──10002──> zen-gw-edge ──primary──> zen-gw:10002 ──> Zen 上游
                        └───────fallback──> 172.17.0.1:10003 (proxy_ms,
                                            deepseek-ai/DeepSeek-V4.1-Flash-1017)
```

- 新增 `proxy_opencode/edge/`：**纯 ASGI 透传**（不算业务、不校验请求体），只在
  响应首字节发给客户端**之前**做一次选路，所以切换不会截断 SSE。
  - 降级判据：探针失败（2s 周期）、连接被拒/超时、`502/503/504`、以及
    `Retry-After > 1h` 或 `code=free_quota_exhausted` 的 429。
  - `400/401/404/422` 等 4xx **不**降级：那是答案不是故障，掩盖它只会让排障更难。
  - 备用请求改写 model（`EDGE_FALLBACK_MODEL`）与 `Authorization`
    （`EDGE_FALLBACK_API_KEY`），并把响应里的 model 改回客户端请求的 id；客户端
    能看到的差异只有响应头 `X-Edge-Route` / `X-Edge-Fallback-Reason`。
  - 只有 `/v1/chat/completions` 可降级：备用中继只说这一种协议，另外两种协议
    宁可保留原错误，也不静默换成另一种格式。
  - `/edge/status`、`/edge/mode`（需 `EDGE_ADMIN_KEY`）支持重建前手动 drain。
- `compose.yml`：`zen-gw` 不再发布端口（`expose 10002`，只在 compose 网络内），
  由 `edge` 发布宿主 `10002`；两个服务共用同一镜像（`zen-gw:0.8`，command 不同），
  一次构建、两处运行，不存在版本漂移。镜像别名随版本从 `zen-gw:0.7` 改为
  `zen-gw:0.8`。
- 生产 `.env` 的 `ZEN_FALLBACK_DEFAULT_MODEL` 由 GLM 改为
  `deepseek-ai/DeepSeek-V4.1-Flash-1017`，进程内备用链路与 edge 的备用链路指向
  同一个模型，避免"主链挂掉后到底给了哪个模型"两套答案。

### 验收

- `GET /healthz` 同时返回 `role: edge`、`primary.alive`、`fallback.configured`。
- 停掉 `zen-gw` 后同一请求仍 200，响应头 `X-Edge-Route: fallback`，模型 id 仍是
  客户端请求的那个。
- 16 个新测试覆盖透传、4xx 不降级、连接失败降级、配额 429 降级、非 chat 路径
  不降级、admin 开关。

## [0.7.17] - 2026-10-29

### Fixed — 真因：body 门，不是额度

**更正 0.7.12–0.7.16 的结论**：那几版把 `429 FreeUsageLimitError` 当成账号级额度
耗尽来治，是错的。用真实 CLI（opencode 1.19.5）在本机抓包重放做对照后，同 IP、
同 bun 传输栈下：

| 请求体 | 结果 |
|---|---|
| CLI 原始请求 | 200 ×3 |
| 我方旧 body（1.19.4 的 10k prompt + 4 个内置工具） | 429 ×3 |
| 我方 body 但只保留 1 个内置工具 / 1 个自造工具 | 429 |
| 我方 body + 12 个内置工具 | 200 |
| 12 个内置工具 + 1 个自定义工具 | 200 |
| CLI 模板 + 桥接说明 + **UTC 日期（Oct 28）** | 429 ×3 |
| 同一份 + **CST 日期（Oct 29）** | 200 ×3 |

两个真因：

- **资产过期**：`zen_builtin_tools.json` 是 1.19.4 时代被裁到 4 个名字的子集，
  而 1.19.5 的门要求**当前客户端的完整 12 个内置工具**（子集即 429）；
  `zen_prompt_default.txt` 同理过期（9960 → 9558 字符，且抓取时混入了抓包机
  自己的 `Instructions from: ...CLAUDE.md`，已清掉）。
  修法：`ZEN_TOOLS_MODE` 默认 `full`（12 个内置全注入 + 客户端工具追加在后），
  客户端工具若与内置同名则重命名为 `client_<name>` 并同步改写历史
  `tool_calls`（内置名字一个都不能少）。
- **日期用了 UTC**：桥接说明在场时，UTC 日期会被判「不是本请求的实时渲染」而
  返回同形 429。改为按上游日界（+8）渲染，`ZEN_PROMPT_UTC_OFFSET_H` 可覆盖。

### Fixed — 公开别名没有映射到上游 id

`_zen_model()` 只查 `ZEN_MODEL_MAP`，生产没配它，于是公开别名
`deepseek-ai/deepseek-v4.1-flash` 剥前缀后变成**付费** id
`deepseek-v4.1-flash` → `401 AuthError`（被 fallback 链掩盖成「主链不可用」）。
现在第二顺位查 `PUBLIC_MODELS` 的第三段（别名 → 上游 id），别名发布即生效。

### 保留

0.7.12–0.7.16 的 `quota_blackout` / `ZEN_ROTATE_ON_HARD_429=false` 仍然保留：
真正的额度耗尽时它们是对的，只是这次不是额度。

## [0.7.16] - 2026-10-29

### Changed

- **硬配额 429 第一个桶就定论，不再扫兄弟桶** — 既然额度是账号级，收到
  `Retry-After > 3600s` 的 429 后另外两个桶注定同样结果：实测首请求 11.8s
  （3 次上游试探）→ 现在 1 次试探即停，省下 2 个 RTT。软 429（短
  Retry-After）行为不变，仍逐个桶 failover。证据：
  `test_final_429_retry_after_becomes_the_blackout_deadline`（断言
  `call_count == 1`）。

## [0.7.15] - 2026-10-29

### Fixed

- **首个请求仍拿不到重置期限（0.7.14 的漏网）** — `FAILOVER_MAX_ATTEMPTS=3`
  而池里有 4 个桶，所以「每个桶都被 bench」这个条件在额度刚耗尽时**永远不
  成立**，`quota_blackout_s()` 恒为 0，最后仍退化成固定 120s 熔断（实测首个
  请求 10.9s，0.7.14 上复现）。改为直接采信响应证据：`_release_for_status`
  把 `Retry-After > HARD_QUOTA_RETRY_AFTER_S(3600s)` 的 429 盖上
  `__quota_blackout_s__`，尝试预算耗尽时用它作为熔断期限。
  证据：`test_final_429_retry_after_becomes_the_blackout_deadline`。

## [0.7.14] - 2026-10-29

### Fixed

- **额度刚耗尽的那一个请求仍然走完四个桶** — 0.7.12 的黑名单只在请求**开始**
  时判定，重启后的进程 cordon 状态是空的，于是第一个请求照样逐个桶试（实测
  7.14s 才拿到 fallback 的 16 token 回答）。429 分支现在每次桶被判配额耗尽
  后立即复查 `quota_blackout_s()`，全池见底就停手并带上重置期限，首个请求
  也走「秒回 + 熔断撑到重置」的路径。证据：
  `test_chat_stops_retrying_once_a_429_tips_the_pool_into_blackout`。
  （该判断在 4 桶 3 次尝试下不成立，0.7.15 用 Retry-After 证据补齐。）

## [0.7.13] - 2026-10-29

### Fixed

- **额度耗尽会把四个桶全部送进换 IP，重启 ONT 却换不来任何额度** — 0.7.12
  部署后第一次 429，四个桶依次触发 `hard_429` 轮换：`owin10-mobile` /
  `owin10-telecom` / `cc9` 重启光猫，`esp32-bucket` 重启 MiFi。既然额度是
  账号级，这些重启一个字节的额度都拿不到，反而每条链路断网 ~65s、隧道重建、
  家庭网络抖动。新增 `ZEN_ROTATE_ON_HARD_429`（**默认 false**）：硬 429 只
  cordon 到窗口重置，不再动硬件。证据：
  `test_hard_429_does_not_rotate_by_default`。
- **「配额耗尽但远低于 token 预算 = 预算配错」这条 ERROR 会天天误报** — 额度
  是账号级，单桶 token 计数根本预测不了它（兄弟桶烧的是同一份额度，账本被清
  空时更是 0）。改为 WARNING、只在 `0 < tokens < budget` 时输出，文案写明
  「account-scoped，此预算无法预测」。

## [0.7.12] - 2026-10-29

> 0.7.9–0.7.11 的条目未补写（当时的变更只在 `git log` 里，事后重建等于伪造
> 记录，故留空）。

### Fixed

- **全池额度耗尽时每个请求白跑 4 次上游** — 免费层额度是**账号级**（实测
  2026-10-29 02:00 CST）：四个出口 IP、ECS 自己的 IP，以及刚重启 MiFi 换来的
  全新 IP（`111.55.72.119` → `111.55.74.1`）在几分钟内先后返回同一
  `FreeUsageLimitError`，`Retry-After` 全部指回 08:00 窗口重置。换句话说
  **换 IP 只换限流桶，换不来额度**；池里所有桶带着配额判定被 bench 之后，
  再逐个桶试一遍只是把 fallback 链推后一个上游 RTT/桶（实测 16 token 的回答
  耗 7.25s）。新增 `EgressPool.quota_blackout_s()`：仅当**每个**桶都带
  `free_quota_exhausted` / `free_quota_soft` 判定时返回剩余秒数，适配器据此
  直接返回 429 + `__quota_blackout_s__`，一次上游都不打。
  证据：`test_quota_blackout_requires_every_bucket_to_be_benched`、
  `test_chat_answers_quota_blackout_without_touching_upstream`。
- **配额型 429 只按住 fallback 熔断 120s，两分钟后又去撞死墙** — 熔断窗口是
  固定 `ZEN_FALLBACK_HOLD_S`，而账号额度要到窗口重置才恢复：每 2 分钟就有一个
  请求先走完死池再被备用模型回答。现在 `_trip` 接受 `blackout_s`，按
  `min(blackout, 24h)` 撑满熔断窗口并在账本里记 `quota_blackout=true`。
  证据：`test_quota_blackout_holds_breaker_until_reset`、
  `test_quota_blackout_hold_is_capped_at_one_day`。

### Changed

- 配额熔断原因文案 `per-IP daily quota` → `account daily quota`：口径错了，
  会误导 operator 去做无效的 IP 轮换（本次实测就是被它带偏的）。
- 日志白名单新增 `blackout_s`（`logsetup.FIELDS` 是 `extra` 进日志的唯一通道）。

## [0.7.8] - 2026-10-28

### Fixed

- **诊断在「账本被窗口裁光」这一支上直接崩掉** — `diagnose.py` 第 264 行起用的是
  `findings.append(_finding(...))["evidence"].update(...)`，而 `list.append` 返回
  `None`，`["evidence"]` 于是抛 `TypeError: 'NoneType' object is not subscriptable`。
  触发条件恰好是最需要报告的形态：整本账本落在窗口外。本轮实测复现——
  `.venv\Scripts\python.exe scripts/self_optimize.py ... --events-window-hours 5`
  在 53 条账本、7 条 `fallback_failed` 的情况下崩溃退出，报告一个字都没写出来。
  修法：先构造 finding、更新 `evidence`、再 append。证据：
  `test_all_events_dropped_emits_a_clock_skew_finding_instead_of_crashing`。
- **5 小时窗口在本机实例上永远读不到账本：日志本地时间 vs 账本 UTC** — 本机
  `LOG_FORMAT=text` 的日志行头是**本地时间**（`2026-10-28 12:17:22`，UTC+8），
  事件账本写 UTC（`2026-10-28T04:17:22+00:00`）。`record_epoch()` 把无时区时间
  按 UTC 解释，锚点因此超前 8 小时，`--events-window-hours 5` 把整本账本裁光，
  报告只留一句误导性的「事件账本可能未开启」。实测：锚点
  `2026-10-28T12:09:01+00:00`、丢弃 52 条、`fallback_failed` 全部消失；加
  `--log-tz local` 后锚点回到 `2026-10-28T04:16:55+00:00`、保留 53 条，
  7 条 `fallback_failed` 正常触发 critical。修法：`window_events()` /
  `summarize()` / `analyze()` 增加 `log_tz_offset_s`，CLI 增加
  `--log-tz {utc,local}`（`local` 从 `astimezone().utcoffset()` 取偏移）。
  容器日志是 UTC，默认值保持 `utc`。证据：
  `test_window_events_aligns_a_local_time_log_with_the_utc_ledger`。

### Changed

- **换 IP 的主触发从「请求条数」改为「token 额度」** — 上游免费层按 token 计量，
  不是按调用次数。2026-10-28 实测：本机 08:00–15:52 只发了 **166 条**请求就吃
  429（`Retry-After` 指向次日 UTC0），而同窗口累计 prompt 是 **10,347,914
  tokens**（WorkBuddy 长上下文，均值 62k/条）；ECS 三桶全天合计仅 52 条 /
  1.87M tokens，`owin10-mobile` 的 IP 仍一天死两次（04:14 换到 223.68.47.105 →
  07:57 又耗尽）。原来的 `ZEN_EGRESS_ROTATION=500` 条阈值因此**永不触发**（单桶
  日计数 7–15 条），两次轮换全靠 hard 429 reactive，也就是先吃墙再换 IP。
  改动：新增 `ZEN_EGRESS_TOKEN_ROTATION`（每桶每窗口估算 prompt tokens 上限，
  默认建议 8M 对 ~10M 额度留 20% 余量）作为主闸，条数阈值保留为粗粒度副闸；
  `BucketCounts.tokens` 随快照持久化、随 08:00 窗口与成功轮换归零。
  计量口径由 `ZenDirectAdapter` 在取租约时把上下文闸已算出的
  `Applied.estimated_input` 戳到 `Lease.tokens`，`EgressPool.release` **仅在
  ok 路径**折叠（429/5xx 不消耗额度）。证据：
  `test_token_budget_fires_before_the_request_threshold`、
  `test_token_only_bucket_still_rotates`、
  `test_chat_stamps_the_prompt_estimate_on_every_lease`。
  注意：LTE 桶是 CGNAT 共享出口，邻居流量烧的是同一个 IP 的额度，自有 token
  计量无法覆盖这部分——那一类仍只能靠 hard 429 reactive 兜底。

## [0.7.7] - 2026-10-28

### Fixed

- **非流式请求没有卡顿看门狗，一个静默桶吃掉整个 90s 主链预算** — 生产实测
  两条 `stream:false` 请求 `latency_ms=96475.4` / `97941.8`，都带
  `fallback=proxy_ms`、`fallback_reason=primary timeout`。时间轴对齐到毫秒：
  `18:01:41` 在 `cc9` 发出 bun 尝试 → `18:03:11` 兜底触发，正好 90s，等于
  `ZEN_FALLBACK_PRIMARY_TIMEOUT_S`；`18:05:40` → `18:07:10` 同理。中间**没有**
  任何 `egress failover` 行，说明既没有换桶、也没有 TTFB 超时：上游把响应
  **响应头**发回来了（所以 `forward.ts` 的 `ZEN_BUN_TTFB_MS` 只管头，永不触发），
  随后正文一个字节都没有。根因在 `_consume_ok`：`stream=true` 走
  `StreamRelay`（有 `STREAM_STALL_S` 看门狗），`stream=false` 走
  `aggregate_sse()`，那条通路**没有任何字节期限**，只被外层 90s 兜底期限
  兜住。于是客户端等 96s 后由一个**不同模型**（GLM-5.3-Flash）回答，而当时
  池里还有健康桶可用。修法：`aggregate_sse(..., stall_s=)` 按
  `STREAM_STALL_S` 约束「下一行正文」的等待，超时抛
  `StreamStalled(ConnectionError)`；换桶循环据此重试另一个桶（非流式客户端的
  wire 上还没有任何字节，重试对客户端不可见）。流式通路保持原语义不变：那里
  字节已经发出去了，只能合成终止符，不能重试。租约释放用独立的
  `kind=stream_stalled`（与 `aggregate_error` 分开，前者是死隧道、后者是坏
  响应体）。证据：`test_aggregate_stall_raises_a_retryable_connection_error`、
  `test_non_stream_stall_blocks_the_bucket_and_retries_elsewhere`。

### Added

- **报告能看见「桶在抖」了**（`egress_probe_flapping`，warning）——24 小时窗口内
  `probe_failed` 113 条，但诊断规则一条都没报，只能靠人工 grep。计数口径是
  **健康→不健康的状态跃迁**（`pool.py` 每次跃迁只记一行），所以高计数＝反复
  抖动、持续宕机只留 1 条，二者不会混。实测：`owin10-telecom` 56、
  `owin10-mobile` 48（这两个是同一台设备 `100.109.109.108` 的两个端口，同向
  抖动＝设备侧问题）、`cc9` 6、`esp32-bucket` 3。动作明确指向设备/隧道，并写明
  **不要**为抖动放宽探针容忍度。证据：
  `test_diagnose_flags_probe_flapping_per_bucket`、
  `test_diagnose_stays_quiet_on_a_single_probe_transition`。
- **日配额 cordon 速率进报告**（`quota_cordons_high`，info）——同一窗口 17 次
  `free_quota_exhausted` / 16 次成功换 IP，这个数字是判断
  `ZEN_EGRESS_ROTATION` 阈值（现为 `*-500`）是否合理的唯一依据。动作栏照抄
  429 归因红线：先做传输栈/body 新鲜度/session 三变量消融，**不得**仅凭 429
  下调阈值。证据：`test_diagnose_flags_quota_cordon_rate_without_touching_rotation`。

## [0.7.6] - 2026-10-28

### Fixed

- **自我优化报告把 12 天账本和 24 小时日志并成一张表，凭空造出 critical** —
  每日巡检报 `[严重] 兜底链自身失败：主链与 proxy_ms 同时不可用`
  （`{"fallback_failed": 125, "incidents": 129}`），退出码 1，按纪律要先修
  proxy_ms。实测证伪：`proxy_ms /healthz` 回 200、`version 3.0.1`、
  `uptime 25572s`、7 个 key；24 小时窗口内 `fallback_failed` 为 **0**，
  最后一条失败在 `2026-10-26T18:42Z`（30 小时前）。根因：账本是整文件读取
  （`tail -c 2000000` 带回 10-16 起的 8631 条），日志是 `--since 24h` 导出的
  255 条，`summarize()` 对两侧不做对齐，于是 12 天历史被当成当前状态。
  修法：`summarize(..., window_hours=)` 以**两侧最新时间戳**为锚把账本裁到窗口内
  （默认 24h，新增 `--events-window-hours`，0 = 不裁），无 `ts` 的记录保留并单独
  计数；锚点取数据不取墙钟，同一输入重放必得同一结论。报告「事件账本」行现在
  打印窗口/锚点/丢弃条数（本次运行：`kept 603 / dropped 8028`）。证据：
  `test_window_events_drops_ledger_history_older_than_the_log_window`、
  `test_stale_ledger_failure_alone_no_longer_raises_a_critical`。
- **TTFB 期限规则读错了相位，既报不出真风险又给错动作** — `ttfb_ms` 在本栈
  量的是中继把**已到手**的首块交给路由的瞬间（实测 0.2–0.3ms），不是上游首字节；
  上游整包缓冲后重放成 SSE 的轮次里它恒为亚毫秒，于是「首块 p95 > 0.8 ×
  `ZEN_TTFB_S`」这条规则在真实负载上**永远不可能触发**（实测首字节前 p95 已达
  63839.8ms，规则沉默）。现在取 `max(ttfb_p95, 首字节前 p95)`——每条流记录只填
  其中一侧，取大才是「客户端见到第一个字节前的最坏耗时」。
- **同一个 63.8s 曾会被建议「调大 ZEN_TTFB_S」，那是反向操作** — 实测
  `17:41:30` 首桶 `owin10-mobile` 发出尝试、`17:42:31`（恰好 60s 后）
  `TtfbTimeout` 换桶、`17:42:34` 由 `owin10-telecom` 200 收尾：期限正常工作，
  是那个桶吃满了它。调大只会让死桶每轮多占 60s+。因此按「窗口内是否有请求内
  换桶」分流：有 → 新增 `head_deadline_absorbed`（info，动作＝查那个桶，
  **不要**调大期限）；无 → 仍报 `ttfb_deadline_tight`（warning）。证据：
  `test_diagnose_separates_a_bucket_eating_the_deadline_from_a_tight_deadline`。

## [0.7.5] - 2026-10-28

### Fixed

- **桌面端实例完全没有兜底链：主链 429 直通客户端** — 生产报障「请求过于频繁，
  请等几秒再发送 / 429 Free usage limit reached」，`request_id=...` 与本机会话
  一致。定位：请求打的是 `http://127.0.0.1:8787`（`~/.workbuddy/models.json`），
  而 `gateway_wb.bat` 里**没有任何 `ZEN_FALLBACK_*`**，`build_adapter` 在不配
  base URL 时根本不包 `FailoverAdapter` —— 兜底链只存在于 ECS 的 `.env`。
  本机单 IP、无出口池，免费额度一穿就无路可走，于是 6 条请求连续
  `status=429 latency_ms≈1.6-2.4s`，客户端只能报「稍后再试」（实际要等次日）。
  修法：本机实例接上 proxy_ms（`http://115.29.231.25:10003`，ModelScope
  `ZhipuAI/GLM-5.3-Flash`）作为备份链，`HOLD_S=300`（额度是整天级的，短窗口
  只会反复撞同一个 429）。验收：主链 429 时日志出现
  `PRODUCTION INCIDENT - FALLBACK ENGAGED` + `FALLBACK ROUTING: model
  'big-pickle' -> 'ZhipuAI/GLM-5.3-Flash'`，`scripts/e2e_workbuddy.py`
  **6/6 通过**（含工具调用、Responses、Anthropic 事件）。
- **兜底 base URL 多写一个 `/v1` 就让整条备份链 404** — 适配器自己拼
  `/v1/chat/completions`，`ZEN_FALLBACK_BASE_URL=http://host:10003/v1` 会拼成
  `/v1/v1/chat/completions`，proxy_ms 回 404，`FailoverAdapter` 判为「备份也
  失败」并回 503 `fallback_backup_error`——现象是「兜底配了却不生效」。
  实测证据：`backup gateway http://115.29.231.25:10003/v1 answered HTTP 404`。
  现在 `config._api_base` 归一化（剥离尾部 `/`、`/v1`，只此一段），两种写法
  等价；8 条参数化测试钉住（含「更深路径不被剥」的反例）。
- **本机常驻任务其实不存在** — 计划任务 `proxy_opencode-wb-gateway` 查无此项，
  8787 是一个早于配置变更的手工进程（`created 01:13:45`，`Stop-Process` 失败后
  仍在服务旧 env）。已重新注册（SYSTEM / AtLogOn / 失败重启 3 次 / 无执行时限）
  并重启，`/healthz` 现在带 `fallback` 状态块。

## [0.7.4] - 2026-10-28

### Fixed

- **请求级错误不再冒充链路故障** — `FailoverAdapter` 原先 `except Exception` 通吃：
  `ContextOverflow`（提示词过长，客户端的问题）被当成主链不可用，于是
  ①记一条 `PRODUCTION INCIDENT - FALLBACK ENGAGED` ②熔断 120s，其间**所有**
  客户端的请求都被送到 proxy_ms ③把同一个超长请求换个模型再答一遍，客户端永远
  学不到「你超长了」。实测证据：`fallback_reason: "ContextOverflow: ... this
  request is about ..."`，随后 60s 内三条正常请求都带 `fallback_reason:
  "hold window"`。现在 `InvalidRequest`（含 `ContextOverflow`）直接抛出，路由层
  回 400 `context_length_exceeded`，兜底链不动。回归测试
  `test_request_level_fault_never_engages_the_backup_chain` /
  `test_invalid_request_also_skips_the_backup_chain`。
- 说明：兜底命中期间（熔断窗口）请求由 proxy_ms 的模型服务，其限额自然是它自己的
  ——上下文守卫因此留在「模型侧」的 zen 适配器里，与所调模型一致。

## [0.7.3] - 2026-10-28

> 主题：模型参数与 opencode 本体对齐 + ECS 侧旧部署彻底清理重建。端口、链路、
> 密钥、对外模型 ID 一律未变（`115.29.231.25:10002` → caddy → `127.0.0.1:10010`，
> 别名 `deepseek-ai/deepseek-v4.1-flash` → `big-pickle`）。

### Added

- **`proxy_opencode/model_profile.py`** — 模型参数的唯一出处，逐项抄自
  `sst/opencode` @ dev（2026-10-27）：仓内 models.dev 快照的限额与能力位、
  `util/token.ts` 的 `len/4` 估算、`session/compaction.ts` 的压缩阈值、
  `session/model-request.ts` 的输出预算。big-pickle：窗口 200000 / 输入 160000 /
  输出 32000，压缩点 **136000**。
- **`proxy_opencode/upstreams/zen/policy.py`** — 三条下发规则：
  ①模型目录没有 `effort` 列表时丢弃客户端的 thinking 控制（big-pickle 即如此，
  客户端本体也没有该调节项，模型按自身上限推理）；
  ②输出预算按 `outputLimit` 补齐/收窄；③提示词超过输入上限时本地拒绝。
- **`ContextOverflow`** — 400 `context_length_exceeded`，与上游同形，因为
  opencode 正是靠这个形状触发压缩（`reason: "overflow"`）；本地拒绝不烧免费额度。
- **新配置**：`ZEN_CONTEXT_GUARD`、`ZEN_CONTEXT_INPUT`、`ZEN_REASONING_POLICY`
  （max|client|off）、`ZEN_OUTPUT_BUDGET`（mirror|clamp|off）。
- **`docs/MODEL_PROFILE.md`** — 参数出处表、压缩点推导、守卫行为、目录暴露口径。
- `/v1/models_cus?format=json` 条目附带 `limit` / `capabilities` /
  `reasoning_efforts` / `compaction_ceiling` / `source`；未知 id 仍为裸字段
  （不给不认识的模型编限额）。`/v1/models` 契约不变。

### Changed

- **ECS 部署形态收敛为「git 工作树即全部」**：删除 `/opt/zen-gw/src` 下的旧快照
  残留（`proxy_opencode.bak-2026*`、`*.egg-info`、`.pytest_cache`/`.mypy_cache`/
  `.ruff_cache`、`runtime-logs`、`.e2e_tmp`、`.e2e_real_gw.log`、`.workbuddy*`）
  与 `/opt/zen-gw/src-backup-*.tgz`；`.env` 与 `data/` 单独备份后原样回填，
  重建镜像 `zen-gw:0.7`（附加版本标签），端口与链路不动。

### Notes

- `logsetup.FIELDS` 增加 `dropped` / `estimated_input` / `max_tokens`：策略动作
  需要留痕，但只记字段名与数字，不记值。

## [0.7.2] - 2026-10-28

> 主题：按关注点重构 + 清理下线物 + 桌面端接入。协议事实未变（AGENTS.md 硬约束 1
> 全部保持不变），门禁由四条收敛为 gateway 三条 + egress-agent 三条。

### Changed

- **refactor(insights): 拆为 `insights/` 包** — `parse`（JSONL 账本 + 文本/JSON 日志，
  含从行头恢复 message）、`metrics`（计数/占比/最近秩分位/相位配对）、
  `diagnose`（规则与阈值）、`render`（报告）。对外仍是 `proxy_opencode.insights`
  的 `analyze/diagnose/...`，调用方无感；规则与阈值集中在 `diagnose`。
- **refactor(egress): `pool.py` 拆出 `models.py`** — `EgressSpec`/`EgressState`/
  `Lease`/配额窗口助手独立成纯数据模块，`pool.py` 只保留选择、cordon、探活与租约记账
  （845 → 678 行）。`from .pool import EgressSpec, Lease, ...` 的既有引用照旧可用。
- **refactor(upstreams): `zen_direct.py`（1166 行）拆为 `upstreams/zen/` 包** —
  按关注点分离，单文件不再同时承担六件事：
  `protocol`（请求头/UA/Retry-After 解析）、`ids`（session/request/workspace 标识）、
  `prompt`（body 门模板与逐请求渲染）、`tools`（形状门工具注入）、
  `body`（请求体组装）、`aggregate`（SSE → 单条 completion）、`errors`（免费层 403
  改写）、`client`（适配器编排：桶级 failover、传输选择、租约释放）。
  prompt/tools 资产移入 `upstreams/zen/assets/`。所有纯函数不再依赖 Settings
  对象，可直接单测；`upstreams/__init__` 只暴露 `zen.ZenDirectAdapter`。
- **refactor(routes): 三条协议路由的响应装配去重** — 新增 `routes/_render.py`
  （`begin` / `streaming` / `json_response`），三处重复的「兜底头 + SSE 注记 +
  生命周期 relay + usage 记录」收敛为一处；此前三份拷贝已经开始漂移（一条路由
  漏注记、另一条跳过 stream 记录）。
- **refactor(docs): 门禁口径同步** — `ruff check proxy_opencode tests scripts`
  （scripts 纳入静态检查）。

### Removed

- **chore: 删除 `balancer/`（旧栈边缘 LB）** — `ARCHITECTURE.md` 早已标注
  「现役栈不部署」，0.7.x 单栈后它是纯维护负担（~700 行 + 33 测试 + 一个 CI job）。
  CI 两个 workflow、AGENTS/CONTRIBUTING/README/OPERATIONS/engineering-constraints
  与代码注释里的引用同步清除；需要时从 git 历史取回。
- **chore: 清理 opc2 下线设备引用** — 示例值/夹具/部署文档改为现役桶名
  （`owin10-mobile` / `owin10-telecom` / `cc9`）；**历史测量记录保留原设备名并标注
  `since-retired`**，不把旧证据改写成现役设备。

### Added

- **feat(client): WorkBuddy 桌面端接入 + 端到端验收** — `docs/CLIENT_WORKBUDDY.md`
  记录桌面版 `~/.workbuddy/models.json` 的格式（数组、字段、热重载、日志判据）与
  本机回环实例（`127.0.0.1:8787`，计划任务 `proxy_opencode-wb-gateway`，
  bun 传输栈）。新增 `scripts/e2e_workbuddy.py`：六项检查覆盖桌面端真实形态
  （别名不泄漏、SSE + 工具 + reasoning、非流式聚合、tool_calls、Responses 与
  Anthropic 事件序列），实测 6/6 PASS。

## [0.7.1] - 2026-10-27

### Added

- **feat(insights): 日志驱动的自我优化闭环** — 新增
  `proxy_opencode/insights.py`（纯函数：解析 / 指标 / 诊断 / 渲染）+
  `scripts/self_optimize.py`（CLI，退出码 1 = 有 critical）+ 设计文档
  `docs/SELF_OPTIMIZATION.md`。把网关自身三源遥测（JSONL 事件账本、
  请求/流日志记录、`/admin/egresses` 快照）折成 11 条确定性诊断规则
  （兜底链自身故障 / 主链抖动 / 截断率 / 静默超时 / 首块期限 / 换 IP 未落地 /
  模型漂移 / 账本未开…），每条带 `evidence` 与按代价排序的 `action`；
  429 归因一律遵守「传输 → prompt → session → 才 IP 配额」红线，不诱导换 IP。
  相位口径（`latency_ms − duration_ms`）按 `request_id` 跨两条日志行配对，
  单行相减会永远缺字段（本模块首版即踩此坑，已改并加测）。
  测试 `tests/test_insights.py`（20 条，含 CLI 退出码与文本/JSON 双格式）。

### Fixed

- **fix(observability): 日志字段白名单补齐兜底归因与写停滞字段** —
  `logsetup.FIELDS` 缺 `fallback`/`fallback_model`/`fallback_reason`
  （`routes/_pipeline.fallback_log_fields()` 每个兜底请求都会携带）与
  `blocked_s`（client-write-stall 警告）、`bytes`/`timeout_s`（failover 首块
  预取 debug 行），两个 formatter 把它们静默丢弃——兜底服务的轮次在日志里
  看起来与主链完全一样，写停滞警告丢失阻塞时长（该坑曾咬过 key_id/ttl_hours，
  见 `test_key_lifecycle_fields_are_rendered` 同类回归）。
  回归测试 `test_fallback_provenance_fields_are_rendered`。

### Changed

- **chore(cleanup): 清理死代码与多余换行** — 删除 `egress/pool.py` 末尾全仓库
  零引用的 `PoolStats` dataclass（`field` 导入一并移除）；`routes/chat.py` 里
  单名 `ServeCompletion` 的 import 去掉无意义的括号换行，3 行变 1 行。
  （同文件里那段同名模块的别名 import 被 ruff/isort 的 `combine-as-imports`
  规则要求单独成段，属规范输出而非冗余，未合并。）

## [0.7.0] - 2026-10-27

> 本节覆盖 v0.5.0 以来 0.6.x→0.7.x 的全部累计变更（107 commits，2026-10-13 →
> 2026-10-27），含 0.7.0a1–a5 五个 alpha。0.7.0 起为生产稳定版。

### Added

- **feat(esp32): 控制通道 HELLO 鉴权（协议契约 bump v4）** — 适配器 :9999 必须公网
  可达（ESP32 从 MiFi NAT 后外连），v3 实测有公网扫描者连入（azenv/SSH 探测），
  且 HELLO 无鉴权＝任何主机可冒充 ESP32 抢占桶槽并收走 CONNECT 流量。v4 在
  `HELLO <name> <lan_ip>` 追加第 4 段共享密钥（固件 `CTRL_SECRET` 常量 / 适配器
  `ESP32_CTRL_SECRET` 环境变量），不匹配回 `BYE` 立即断开；适配器侧密钥为空时
  退回 v3 兼容免鉴权。同批把适配器收编为 ECS systemd 单元
  `esp32-bucket-adapter.service`（此前 nohup 裸进程，无自愈，本次排查中即因
  ssh 会话退出而双实例/全灭过）。实测：假 HELLO 被拒并留痕、真 ESP32 正常注册、
  CONNECT 数据面 2/2 成功。
- **feat(egress): 新增 `egress-agent-esp32/` 模块（ESP32 桶，移动 MiFi 上行）** —
  原 `esp32_p1` 独立仓库合并为子模块：PlatformIO 固件（反向隧道、双网 fallback、
  并发信号量）+ 网关侧适配器（`esp32_bucket_adapter.py`，标准桶接口
  `CONNECT`+`/healthz` :10005）+ MiFi 换 IP 工具（`tools/reboot_mifi.py`）。
  线协议契约冻结 v3 见模块内 `PROTOCOL.md`（改协议先改契约）。
  接入桶池：`ZEN_EGRESS_PROXIES` 追加 `esp32=http://127.0.0.1:10005`。
  实测：CONNECT/HTTP 全链路、8 并发（4 立即+3 排队+1 超时）、断链自愈、
  MiFi 重启后全链路恢复。
- **feat(egress): 按请求数的周期性出口轮换（每桶 500 条成功请求换 IP）** — 此前
  轮换只由硬 429 / 403 触发（即「烧穿之后才换」），运维侧要求在配额耗尽**之前**
  主动换 IP，避免单桶当日成功请求数逼近免费层上限触发 429。新增
  `ZEN_EGRESS_ROTATION`（如 `owin10-mobile=500,owin10-telecom=500,cc9=500`）：
  `counters.record()` 后达到阈值即 `rotation_requested`（trigger=`threshold`，
  ONT 重启换 IP），计数器随成功轮换归零重新武装；与既有机制协同——硬 429 仍
  绕过阈值立即轮换、`HARD_ROTATE_MIN_INTERVAL_S` 下限防抖、失败重试冷却。
  测试 `test_threshold_triggers_rotation_and_resets_counter` /
  `test_threshold_fires_exactly_once_and_resets_on_rotation` /
  `test_settings_parse_rotation_thresholds`。

- **feat(failover): 兜底启用升格为生产事故级记录** — 运维侧要求备用链路接管时
  「醒目提醒 + 日志留痕」。首次跳闸从 WARNING 升为 **ERROR**
  `PRODUCTION INCIDENT - FALLBACK ENGAGED`（INFO 过滤的采集也必留存，
  `PRODUCTION INCIDENT` 前缀可直接 grep 告警）；同一轮故障内的再次跳闸仍是 INFO
  `FALLBACK RE-ENGAGED`（continuation，不重复报事故）；备用链也不可达时 ERROR
  `PRODUCTION INCIDENT - FALLBACK FAILED`；恢复闭合记 WARNING
  `PRODUCTION INCIDENT CLOSED - FALLBACK RECOVERED`。JSONL 事件新增 `severity`
  字段（`incident` / `continuation` / `recovered`），事件账本可按严重度过滤。
  测试 `test_first_trip_is_error_level_production_incident` /
  `test_incident_severity_lands_on_jsonl_events` /
  `test_backup_failure_is_marked_as_incident` /
  `test_re_trip_keeps_continuation_severity`。

### Fixed

- **fix(egress): 探针成功不再清零请求级失败连击（esp32 僵尸桶当日 43/44 失败从未
  cordon）** — `_probe_one` 成功路径无条件把 `failures` 清零并刷 `egress_recovered`
  事件，本意是「agent 恢复后给干净档案」。但 `/healthz` 只反映 agent 控制通道：
  2026-10-27 esp32 桶的 ESP32 控制通道全天在线（探针 30s 一次全绿），其移动 MiFi
  数据面却已劣化（6 次 CONNECT 2 次超时，1MB 下载仅 6.7KB/s），客户端请求 44 次
  首跳 43 次 `502 Tunnel Failed`/`ECONNRESET`。每次探针成功都把请求失败连击在
  凑满 3 之前抹掉，3 连败 cordon **永远无法触发**，least-in-flight 继续把 ~25% 流量
  送进坏桶（当日 44 次 `egress_recovered` 事件刷屏佐证）。现在失败连击只能由
  **成功的请求**（`release(ok=True)`）或**真实的 agent 恢复**（探针从 unhealthy→
  healthy 的跃迁，即控制通道确实断过又回来）清零；`egress_recovered` 事件也随之
  只在跃迁时发一次，不再每 30s 刷屏。测试
  `test_probe_success_keeps_request_failure_streak` /
  `test_probe_recovery_after_outage_resets_and_emits_once`。

- **fix(failover): 备用链路错误不再顶替主链路身份（billing 429 归因错乱）** —
  2026-10-27 00:03Z 客户端收到 `provider: oc1id / layer: billing / retryable:false /
  HTTP 429: insufficient balance`：proxy_ms 的计费 429 被原样中继，客户端读成 zen
  主链路的配额墙并放弃重试，运维还会误判为「该换 IP」。现在 `_via_secondary` 把
  备用错误重塑为网关自有的 `503 fallback_backup_error`（消息只带备用地址与原状态
  码，不回显上游正文），并照旧清零 `_fallback_until` 让下一请求立刻探测主链路。
  测试 `test_backup_error_body_is_not_echoed_to_client` +
  `test_backup_error_relay_releases_hold_for_next_primary_probe`。

- **fix(responses): 生命周期事件名改回 `response.in_progress`** — 流式 `/v1/responses`
  在 `response.created` 之后发的是裸 `in_progress`，而 Responses 线上事件名是
  `response.in_progress`。`event:` 头与 `data.type` 都不匹配任何 SDK 的分派表，
  客户端**静默丢弃**该事件：网关自己的流看着完整，codex 之类客户端却看不到进度
  态。测试 `test_responses_endpoint_streams_masked_events` 现在同时断言正确名存在、
  裸名不存在。

- **fix(routes): 聚合响应体的"合成 SSE"分支补上 `relay_stream`** — `/v1/responses`
  与 `/v1/messages` 在客户端 `stream=true`、上游却返回整包 JSON 时，直接把单块
  SSE 交给 `StreamingResponse`，绕过了 `relay_stream`：因此**没有 `stream ended`
  终态记录**（延迟/结束原因丢失），也没有客户端写停顿看门狗。现在两条路由都走同
  一个包装器，成功率与流生命周期记账和真流式一致。测试
  `test_stream_from_aggregated_body_still_logs_the_stream_end`。

- **fix(egress): 租约释放幂等 + 取消时归还 in-flight 名额** — `Pool.release` 无条件
  `inflight -= 1`，而传输层存在「先 `release` 再抛出」的路径（bun 传输失败后
  `raise ConnectionError`），网关的 `except` 分支又不会再释放一次——两种写法叠加
  会让一次请求的释放被记两次，**把别的请求的 in-flight 名额也减掉**，least-in-flight
  选择因此长期偏斜。`Lease` 增加 `released` 标记，重复判决直接忽略（并记 debug）。
  同时新增 `Pool.abandon(lease)`：客户端中断 / 任务取消这类「桶没有过错」的退出
  只归还名额，不记成功、不记失败、不写事件、不 cordon；适配器在
  `except BaseException` 里调用它再重新抛出（此前的写法会永久泄漏名额，只能靠重启
  进程回收）。测试 `test_release_is_idempotent_for_the_same_lease` /
  `test_abandon_returns_the_slot_without_a_verdict`。

- **fix(egress): 探针容忍非对象 JSON** — `_probe_one` 对 200 响应只做
  `payload = resp.json()`，随后 `payload.get(...)`。agent 返回数组或裸字符串时
  会抛 `AttributeError` 逸出探针循环（与 1c2413d 修掉的「僵尸桶」是同一处代码
  路径的另一种触发形式）。现在非 dict 载荷按空对象处理，走正常的
  healthy/unhealthy 判定。测试 `test_probe_tolerates_non_object_health_payload`。

- **fix(bun): `ZEN_TTFB_S=0` 必须显式导出 `ZEN_BUN_TTFB_MS=0`** — 文档语义是「0
  关闭额外首字节计时器」，但 Python 侧只在 `ttfb_s > 0` 时才设置该环境变量；
  变量缺失让 `forward.ts` 落到默认 `60000`ms，于是"关闭"实际变成"60 秒硬截止"。
  改为无条件导出（含 `"0"`）。测试
  `test_post_without_header_deadline_exports_explicit_zero`（旧用例断言"不导出"，
  即把缺陷写成了契约）。

- **fix(failover): 每请求的 `FALLBACK ROUTING` 从 WARNING 降为 INFO** — 这是一条
  **正常路由**记录（备用链路启用期间每个请求一行），24h 实测 238 行，把真正的
  WARNING 淹在同一级别里。跳闸/恢复的状态跃迁日志保持 WARNING/INFO 原有级别。

- **fix(errors): 只有显式请求错才回 400，其余 ValueError 一律 500** — 管线把适配器
  抛出的**任何** `ValueError` 映射成 `invalid_request_error`，包括上游响应体解析
  意外（线上 2026-10-25 一例：2.2s、`usage=null`、HTTP 400）。后果有两层：把上游
  故障说成"你的请求有错"，且请求级 4xx **不参与桶间 failover**，等于同时损失可用
  性。新增 `errors.InvalidRequest(ValueError)` 作为唯一的客户端错标记
  （`_build_body` / `tools_contract` / `anthropic_proto` 三处校验改用它），
  `dispatch` 仅对 `InvalidRequest` 回 400，其余 `ValueError` 回 500 并记 ERROR
  （不带正文）。同时 `_aggregate_sse` 对非数值 `created` 容忍。测试
  `test_bare_valueerror_from_adapter_is_a_500_not_a_400` /
  `test_invalid_request_still_maps_to_400`。

- **fix(zen): 上游跳增加首字节（响应头）超时** — 生产实测 12h 内 5 次客户端请求
  在 305–315s 完成、其后流本身只需 0.5–4s：`zen_timeout_s=300` 是整个交换的唯一
  上界，黑洞隧道（agent 掉线 / ONT 重启 / CONNECT 不响应）会用掉全部预算才轮到换
  桶。`forward.ts` 新增 `ZEN_BUN_TTFB_MS`（响应头到达即清除该定时器，之后的静默
  交给既有流看门狗），Python 侧 `post()` 的 META 等待也改用该预算兜底，配置项
  `ZEN_TTFB_S`（默认 60s，0 关闭）。同时 `_log_failover` 带上传输失败原因——此前
  300s 悬挂在日志里**零痕迹**，因此长期未被发现。测试
  `test_post_fails_fast_when_no_headers` /
  `test_post_env_carries_header_deadline` /
  `test_ttfb_deadline_default_and_env`。
- **fix(egress): 探针传输失败即判不健康（消灭僵尸桶）** — `_probe_one` 的
  `ConnectTimeout` 会逃逸到探针循环，被 `logger.exception` 打成完整 traceback
  「probe failed unexpectedly」，且 `healthy`/`last_probe_ok` 完全不更新：agent
  已死的桶继续接客，直到 3 次请求级失败（线上出现「10 consecutive failures
  (transport)」连续串与同桶 305s 悬挂）。现在传输异常/未就绪一律落为
  `healthy=false`、`probe_failed` 事件、单行 WARNING（仅按状态跃迁记录），探针
  改用共享连接池。测试 `test_probe_connect_timeout_marks_bucket_unhealthy` /
  `test_probe_failure_logs_once_per_transition`。
- **fix(egress): cordon 只在状态跃迁时记账 + 软 429 缩短租约** — 每个 429 都会
  重新 cordon 到 UTC0 并重发 ERROR 与 `cordon` 事件（单 6h 48 条 ERROR、单日
  ~250 条事件），把唯一可用于归因的事件账本淹掉；且 `Retry-After` 为软限流
  （≤3600s）时同样被禁到当日窗口末，等于一个 30s 节流罚掉一整天容量。现在重复
  判决只静默延长、跃迁才记账，软 429 按 `Retry-After` 设短租约，更短的判决不得
  覆盖更长的存活 cordon。测试 `test_repeated_429_reports_one_cordon_transition` /
  `test_soft_429_cordons_for_retry_after_not_the_whole_day` /
  `test_late_hard_429_does_not_shorten_a_live_cordon`。
- **fix(egress): `expect_prefix` 降级为审计字段** — 前缀是手工维护的白名单，却被
  当作「解除 cordon」与「轮换成功」的硬前置。线上 owin10-telecom 合法出口
  `117.95.178.237`（及多个 `49.x`/`121.234.x`）不在名单内，导致 cordon 永不解除、
  单日 11/21 次轮换被判失败，与 ARCHITECTURE §6「前缀只作审计」自相矛盾。现在 IP
  真的变化即可解除 IP 域 cordon 并接受轮换结果，不符时记 WARNING +
  `prefix_mismatch` 事件，提醒维护名单。`rotate` 仍拒绝「IP 未变」（ISP 重发同址）。
  测试 `test_quota_cordon_lifted_for_out_of_prefix_ip_change` /
  `test_prefix_violation_accepted_and_flagged`。
- **fix(failover): 熔断闭合加迟滞，抑制抖动** — 单次主链路成功即 `FALLBACK
  RECOVERED`、单次失败即 `FALLBACK ENGAGED`，主链路约一半成功率时按请求速率来回
  切换（线上单日 57 engaged / 11 recovered，20 分钟内 6 次往返），每次切换都把
  客户端正在用的模型换成备用网关的 ID。改为连续 N 次成功才闭合
  （`ZEN_FALLBACK_RECOVER_AFTER`，默认 2），同一轮故障内的再次跳闸记为 INFO
  `FALLBACK RE-ENGAGED`（事件保留 `re_trip` 字段）。备用返回错误时释放窗口的
  既有语义不变。测试 `test_recovery_needs_consecutive_successes` /
  `test_failure_resets_the_recovery_streak` /
  `test_re_trip_is_logged_as_continuation`。
- **fix(egress): 免费层 403 触发也受 30 分钟轮换下限约束** — `should_rotate_on_
  free_tier` 此前不看 `HARD_ROTATE_MIN_INTERVAL_S`，形状门若收紧会按 403 频率
  连续重启光猫；body/形状故障换 IP 无效，故与硬 429 路径统一。测试
  `test_free_tier_trigger_respects_the_rotation_floor`。

- **fix(zen): body 门是「prompt 快照新鲜度」而非「真身文本」** — hermes 端到端
  `429 insufficient balance`（备用链路 proxy_ms 计费错误原样透传）+ 主链路三桶
  同时 `429 FreeUsageLimitError`。同出口 IP、同分钟、同 bun 传输、每次新 mint
  session 的 2×2 消融定案：官方 1.19.3 客户端匿名直跑 **200**，网关请求 **429**
  （`retry-after`→UTC0）⇒ 该 IP **没有烧穿**，是 body 门伪装成配额门。UA / 工具集
  / AGENTS 附录单独都不是判别项；**system prompt 的 `Today's date:` 停在抓包当天
  就 429，刷成当天即 200**，模型名与工作区路径属同类「旧抓包重放」信号。修复：
  `zen_prompt_default.txt` 换为 2026-10-25 官方客户端实拍真身（9559B），新增
  `_render_prompt(model)` 每请求重写模型名 / UTC 当天日期 / 工作区路径，
  `_inject_marker()` 传实际发送的上游 ID。实测同桶 **3/3 200**（修复前同一请求体
  4/4 429）。同时确立 **429 归因红线**：四因同形，换 IP 只对真实 IP 配额有效，
  排障顺序 = 传输 → prompt 新鲜度 → session → IP。测试
  `test_prompt_asset_is_a_live_client_capture` /
  `test_render_prompt_binds_model_date_and_workspace` /
  `test_prompt_date_matches_client_date_string` /
  `test_body_marker_renders_requested_model_not_capture_model`。
- **fix(failover): 备用链路返回错误时立即释放保持窗口** — proxy_ms 欠费回
  `429 insufficient balance`，旧行为把后续 120s 流量全压在它上面，客户端判
  `billing/retryable:false` 放弃，而主链路 429 可能只是 body/传输/session 门误伤。
  现在 `_via_secondary` 收到错误中继（非连接失败）时原样回传、记 ERROR
  `FALLBACK FAILED` + JSONL `fallback_failed{status}`，并清零 `_fallback_until`
  让下个请求重新探测主链路；备用**不可达**仍保留熔断。测试
  `test_backup_error_relay_releases_hold_for_next_primary_probe`。
- **fix(zen): 每次上游试探重新 mint 会话（session 单次使用）** — 上游对复用会话
  一律回层 2 同款 429（同 IP：新 mint=200、立即重放=429，且该 IP 随后仍连续服务
  新 mint ≥3 发）。旧 `chat()` 每客户端请求 mint 一次贯穿三条 failover 腿 = 从
  第二腿起重放已消费会话。改为 in-loop 逐试探 `_headers()`；测试
  `test_chat_mints_fresh_session_per_upstream_attempt`。
- **fix(zen): 免费层形状门收紧为「≥4 真名内置工具」** — 1/2/3 真名全 403；4 真名
  200 且 schema/description 内容不校验；混入 1 个改名工具即 403。UA 版本 / 头名
  （含 2.0 系改名）/ `b3` / `traceparent` / `x-opencode-client` 值均不敏感。
  `ZEN_TOOLS_MODE=minimal` 注入数 2→4（`bash,edit,glob,read`）、UA 改
  `1.19.4/ai-sdk 4.0.23/bun 1.4.4`、头集对齐 1.19.4（新增
  `x-opencode-session-id` 双头、去 legacy `x-session-id` 与重复
  `x-opencode-request-id`、`x-opencode-project` 改固定 40-hex）。
- **fix(zen): 兜底耗尽的匿名 403 改回 503 `egress_unavailable`** — 出口级 403
  原样透传会被客户端判 `auth/retryable:false`；轮换约 90s 后全池即可恢复。非门槛
  403 与带 key 模式仍按请求级透传。`zen_direct._egress_gate_answer`。
- **fix(stream): SSE 停顿看门狗 + 租约按结局释放** — 死隧道令流零字节静默满 300s
  读超时，异常穿透 `StreamRelay` 掐断客户端 SSE（hermes `stream_drop`）。
  `STREAM_STALL_S`（默认 60s）超时或中途传输异常 → 合成
  `finish_reason:"length"` + `[DONE]`；关闭钩子携带结局，`stalled`/`interrupted`
  按失败释放（3 连败 cordon），`cut` 与客户端断连仍按 ok。
- **fix(stream): 客户端写停滞看门狗** — `CLIENT_STALL_S`（默认 60s）：生成器停在
  `yield` = ASGI 写被背压阻塞，超阈值即判客户端段死 → WARNING
  `client write stalled`、取消响应任务、释放上游并写终态。监视任务自行完成释放
  与日志（被取消的响应任务会让生成器成环，依赖 close 会拖到 GC）。
- **fix(deploy): 容器启动补 `setup_logging()`** — Dockerfile 走
  `uvicorn --factory`，从未经过 `python -m proxy_opencode`，容器根 logger 无
  handler：全部 INFO 被丢弃、WARNING 走 lastResort 无 extras，无法归因到桶。
- **fix(log): httpx 访问日志静默（红线）** — httpx INFO 行打印完整 URL，池探针
  URL 的 userinfo 携带 agent Basic 凭据 → 泄入容器日志。`setup_logging` 将
  `httpx`/`httpcore` 压到 WARNING，不得回退（
  `test_setup_logging_silences_httpx_access_lines`）。
- **fix(egress): 配额/门槛 cordon 随 ISP 换 IP 解除** — cordon 是对出口 IP 的
  判决：探针观测到 IP 变化、新 IP 在 `expect_prefix` 内且就绪 → `cordon_lifted`；
  外前缀 IP、探针未就绪、transport streak cordon 不解除。
- **fix(egress): `POST /rotate` 传输失败不再立即判失败** — 命令可能已送达或 ONT
  自行重拨；照常在 deadline 内轮询，观测到合法新 IP 即按成功收敛，明确 HTTP 拒绝
  才是最终失败。
- **fix(egress): 僵尸桶 `ready` 语义（两层防御）** — agent `/healthz` 的 `ready`
  曾硬编码 true，出口全灭仍答 ready。agent 端改为
  `egress_probe_ok is not False and 探针新鲜`（`PROBE_READY_GRACE_S=45s`）；网关
  `_probe_one` 另把 `egress_probe_ok is False` 直接判 unhealthy。
- **fix(egress): 选桶轮询均摊** — 原 `min(inflight, name)` 在全空闲时恒取字母序
  最前的桶（顺序请求全落单桶）；改为 `itertools.count()` 轮转 + 稳定
  least-inflight。
- **fix(egress): 免费层 403 `FreeTierError` 按出口 IP 处理** — 释放为
  `free_tier_rejected`（失败）+ 立即 cordon + 绕过阈值换 IP（每窗口每桶一次，
  共用失败冷却）。此前按 ok 释放 → 桶一直"健康"地返回 403。
- **fix(relay): 上游空错误体补标准信封** — 上游偶发 `400 {}`，裸 dict 中继后
  掩码层又注入 `model`，客户端只看到 `400 {"model": ...}`（SDK 显示
  "malformed"）。规则：带 `error` 键原样中继，其余包成 OpenAI 错误信封（裸
  detail/message 截断 200 字符保留）。
- **fix(relay): 静默上游截断合成 `finish=length`** — 显式告知输出上限停止，
  而非协议违规。

### Added

- **feat(failover): zen-direct 出口级故障自动切备用链路 `proxy_ms`** — 主链路撞
  429/5xx/503 出口闸门/传输失败时改由同机 proxy_ms（ModelScope 聚合网关）服务，
  `ZEN_FALLBACK_HOLD_S`（默认 120s）后半开探测切回；请求级 4xx 不切换。实现
  `upstreams/failover.py` 的 `FailoverAdapter`（覆盖三个协议路由 + `/v1/models`），
  `ZEN_FALLBACK_BASE_URL` 空则不包装。三处提醒：WARNING/ERROR 日志、JSONL
  `fallback_*`、`/healthz` 的 `fallback` 块。测试 `tests/test_failover.py` 12 例；
  ECS 实弹非流式/流式均正常。
- **feat(transport): zen 上游一跳改走 bun 子进程** — 上游按 TLS/HTTP 栈判定：
  同一新出口 IP 分钟级对照，bun（boringssl/HTTP2）字节级克隆重放 200、httpx
  （OpenSSL/HTTP1.1）同字节 429（伪装成配额）。实现
  `zen_bun/forward.ts`（stdin body → stdout SSE 直通、stderr 单行
  `META {status,headers}`、hop-by-hop 头剥离、`AbortController` 超时）+
  `upstreams/zen_bun_transport.py`（spawn/环境净化/代理注入/超时/kill + httpx
  响应面鸭子类型）；`zen_direct._exchange` 分发器（bun 优先、httpx 回退，语义与
  日志一致）；镜像预装 bun 1.4.4。`ZEN_BUN_TRANSPORT/ZEN_BUN_BIN/ZEN_BUN_SCRIPT`；
  dev 无 bun 自动回退。测试 `tests/test_zen_bun_transport.py` 13 例。
- **feat(egress): 硬 429 换 IP 30 分钟下限** — `ZEN_EGRESS_ROTATE_MIN_INTERVAL_S`
  （默认 1800，0=关闭），只在**上一次换 IP 成功**后生效（失败重试仍走 15 分钟
  cooldown）。动机：429 四因同形，只有真实配额能靠新 IP 解决；2026-10-25 把非
  配额 429 当配额，单日轮换 32/20/13 次并打散隧道。
- **feat(egress): `onts[].interface` 接受字面 IPv4** — `SIOCGIFADDR` ioctl 只存在
  于 Linux，Windows/Android 写接口名会被静默忽略（两台 ONT 同为
  `192.168.1.1` 时会打错光猫）。新增 `egress.source_address()`（接口名走 ioctl，
  失败回退字面 IPv4）；测试 `test_source_address_literal_ipv4` /
  `test_ont_bind_source_accepts_literal_ipv4`。
- **feat(egress): owin10 单设备双桶接入出口池** — `10001` 有线移动
  （`bind_source 192.168.1.222`）、`10002` 电信 WiFi（`bind_source
  192.168.2.235`），Python 直跑于 `C:\egress-agent`，Task Scheduler `ONSTART`
  SYSTEM 自启；两桶均接 ONT（`huawei` / `huawei_ct`）并实弹轮换成功。
- **feat(egress): Windows 桶部署路径** — `deploy/windows/README.md`（schtasks +
  `bind_source`，含 `win10` 用 `.venv` + Startup 的旧路径对比）。
- **feat(egress): 出口池自动换 IP（P5）** — 每桶日窗 `[08:00, 08:00+1d)`
  Asia/Shanghai，达 `ZEN_EGRESS_ROTATION` 阈值触发；硬 429（`Retry-After >
  3600s` 或无该头）与 403 门槛绕过阈值。编排：标记 rotating → `/rotate` → 轮询
  IP 变化且在前缀内 → 清 cordon、计数归零；计数快照落 `/data` 跨重启存活。
  `/admin/egresses` 增 `counters` 块与手动 `POST /admin/egresses/{name}/rotate`。
- **feat(egress): 结构化事件日志** — `egress/eventlog.py`（JSONL，5MB×2 轮转，
  写失败自动禁用），记录 cordon / 换 IP 前后 IP / 探测到的 IP 变化 /
  `window_rollover` / `free_catalog_refreshed` / `fallback_*`。
- **feat(stream): `STREAM_STALL_S` / `CLIENT_STALL_S` 配置项**（默认 60s，0=关闭；
  事实源 `proxy_opencode/config.py`）。

### Changed

- **chore(egress): 出口池收敛为 owin10 双桶 + cc9** — `win10` 移出（与
  owin10-mobile 同 CGNAT 出口、无独立换 IP 能力），`opc2` 两桶随设备永久下线
  移除；`EXPECT_PREFIX` 补当日实测落段（telecom `121.234.0.0/16`、cc9
  `122.195.0.0/16`、mobile `36.149.0.0/16`），否则换 IP 后 cordon 解不开。
- **chore(zen): 公开模型目录回笼单别名** — 撤第二别名 `opencode/big-pickle`，
  `PUBLIC_MODELS=deepseek-ai/deepseek-v4.1-flash:DeepSeek V4.1 Flash:big-pickle`
  （备份 `.env.bak-singlemodel`）。
- **chore(ops): owin10 Hermes 客户端 provider 收敛为 `oc_uni`** — `openai-api` 是
  Hermes 内置 provider，且 `auth.json` 的 `credential_pool` 会被 backing source
  反复播种（几分钟内复活）。三步清理见 `docs/OPERATIONS.md` §2.2。
- **docs: 文档整体浓缩（本版）** — 同一事实只在一处维护：`ARCHITECTURE.md` 只留
  拓扑/端口/池语义/ADR，`OPERATIONS.md` 只留现状/操作/排障/风险，事故编年压缩为
  表格，`EGRESS_OBSERVABILITY.md` 区分「已落地的决策事件流」与「待落地的逐请求
  账本」，`CHANGELOG` 合并重复小节。

### Docs

- **docs: GitHub 访问方式（`ACCESS.md` §6）** — 远端
  `git@github.com:gitychzh/proxy_opencode.git`，统一 SSH over 443
  （`ssh.github.com:443`，国内 22 端口常被阻断）、`~/.ssh/config` 模板、各机私钥
  归属与工作副本路径、`ssh -T` 验证口径。`gh` CLI 未安装，不要依赖 `gh auth`。
- **docs: Egress 健康判定口径统一** — `healthy = ready 且探针 200`；
  `matches_prefix` 仅作审计字段，不再影响健康。

### Removed

- 旧栈残留：ECS 上的 `zen-lb` / `zen-glm53` / `cloudflared-ingress`（2026-10-17
  清退）、ECS 本机桶（机房 IP 额度即耗）、opc2 双桶（设备永久下线）。
- 文档中的三桶/四桶历史拓扑、"两栈并存"、双桶性能对比与抓包复盘细节（压缩为
  `ARCHITECTURE.md` §10 与 `OPERATIONS.md` §5 的要点）。
