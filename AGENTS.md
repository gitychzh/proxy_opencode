# AGENTS.md — 本仓库维护约定（改代码前必读）

> **文档地图（同一事实只在一处维护）**：
> - 本文件 = **协议事实与安全红线**（硬约束）
> - [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) = 拓扑、端口注册表、出口池语义、ONT 驱动、ADR
> - [`docs/OPERATIONS.md`](docs/OPERATIONS.md) = 当前部署状态、常用操作、排障与风险
> - [`docs/ACCESS.md`](docs/ACCESS.md) = 入口、凭据名称与去向（不含值）
> - [`docs/EGRESS_OBSERVABILITY.md`](docs/EGRESS_OBSERVABILITY.md) = 事件流与逐请求账本规格
> - [`docs/SELF_OPTIMIZATION.md`](docs/SELF_OPTIMIZATION.md) = 自我优化闭环（诊断规则、执行分级、兜底保证）
> - [`docs/CLIENT_WORKBUDDY.md`](docs/CLIENT_WORKBUDDY.md) = 桌面端（WorkBuddy）接入与端到端验收
> - [`docs/MODEL_PROFILE.md`](docs/MODEL_PROFILE.md) = 模型参数（限额/压缩点/思考强度/输出预算）与 opencode 本体的对应关系
> - [`docs/engineering-constraints.md`](docs/engineering-constraints.md) = 工程化基线
> - [`README.md`](README.md) = 对外说明；[`CHANGELOG.md`](CHANGELOG.md) = 版本历史

## 项目概述

`proxy_opencode`：OpenAI 兼容网关。默认 **`zen-direct`** 直连 OpenCode Zen（镜像
opencode 1.19.4 客户端协议）；另保留 `opencode-serve`（驱动本机官方 serve）与
`openai`（通用透传）。生产部署 = ECS 单容器 + 多设备出口池，见 ARCHITECTURE。

## 硬约束（不可违反）

### 1. 免费层协议事实（多层门）

历次活体复测：2026-09-30 / 10-02 / 10-13 / 10-17 / 10-24 / 10-25。**各门独立，
顺序为：形状 → 传输栈 → session → body → 模型 → 真实配额。**

- **形状门（403 `FreeTierError`）**：至少 **4 个 distinct 工具**，`function.name`
  属于内置集（`bash/edit/glob/grep/read/skill/task/todowrite/webfetch/websearch/write`），
  且 `stream: true`。**schema/description 内容不校验**（4 真名 + 空 schema 亦 200）；
  UA 版本、头名（含 2.0 系改名）、`b3`/`traceparent`/`x-opencode-client` 值均不敏感。
  1/2/3 真名、掺改名工具、`stream:false` → 403。默认 `ZEN_TOOLS_MODE=minimal`
  注入 `bash,edit,glob,read`。
- **传输栈门（429，伪装成配额）**：上游按 TLS/HTTP 栈判定。同一新出口 IP 分钟级
  对照：bun（boringssl/HTTP2）字节级克隆 **200**，httpx（OpenSSL/HTTP1.1）同字节
  **429**（头级单变量全通过）。**生产出网必须走 bun**：镜像内置 bun +
  `zen_bun/forward.ts` 一次性子进程（`ZEN_BUN_TRANSPORT=1`，经当前桶 agent 作
  HTTPS 代理，SSE 直通）；httpx 仅 dev/test 回退。**换 IP 对 httpx 无解。**
- **session 单次使用**：`x-opencode-session` 被上游按单次使用判定——重放已消费
  会话（即便 IP 健康、headers/body 字节相同）回同款 429（同 IP：新 mint=200、
  立即重放=429，该 IP 随后仍能服务新 mint ≥3 发）。网关**每次上游试探都重新
  mint**（`zen_direct.chat()` 循环内 `_headers()`）。
- **session 编码**：`x-opencode-session` 必须 descending
  （`~((ms<<12)+counter)&0xFFFFFFFFFFFF`，同毫秒 counter < 64）；ascending 恒定
  403。`x-opencode-request`（`msg_`）仍 ascending。1.19.4 实发双头
  `x-opencode-session` + `x-opencode-session-id`（同值），**不发** legacy
  `x-session-id`，不重复 `x-opencode-request-id`；`x-opencode-project` 为
  字面量 `global`（1.19.5 实发，2026-11-03 抓包；1.19.4 曾发 40-hex，已废弃），
  固定 40-hex 是跨 IP 可追踪身份，不得作为默认值。
- **body 门（快照新鲜度）**：上游校验请求体是否"本请求的现场渲染"。同 IP、同
  bun、同样新 mint session 的 2×2 对照：官方客户端 200 / 网关 429；UA、工具集、
  AGENTS 附录单独都不是判别项，**`Today's date:` 停在抓包当天就 429，刷成当天即
  200**（同段还含模型名与工作区路径）。因此 `zen_prompt_default.txt` 只是**结构
  模板**，`_render_prompt(model)` 每请求重写 `model named X` /
  `The exact model ID is opencode/X`（用别名映射后的实际上游 ID）/
  `Today's date: <UTC 当天>` / 工作区 → `/workspace/opencode`。
  **严禁原样冻结发送或手工简化模板**（旧日期/旧模型名/`D:\proxy_opencode` 会被
  回同形 429）。`max_tokens` 无关；用户消息可任意短。`ZEN_MARKER_MODE` 默认
  `full`（bridge 注记 ~70 token 过不了门）。回归测试
  `test_prompt_asset_is_a_live_client_capture` /
  `test_render_prompt_binds_model_date_and_workspace` /
  `test_prompt_date_matches_client_date_string` /
  `test_body_marker_renders_requested_model_not_capture_model`。
- **模型门（401 `AuthError: Missing API key`）**：免费层只服务免费裸 ID
  （`-free` 后缀或 `big-pickle`）；付费裸 ID（如 `deepseek-v4.1-flash`）同
  headers/body 回 401，且 failover 链不会因 401 触发。匿名 GET
  `https://opencode.ai/inference/v1/models`（`Bearer public`，不经网关）可列
  目录（2026-11-14 匿名实测 **86 条，其中免费 12 条** = 11 个 `-free` 后缀 +
  `big-pickle`；GET 不烧额度）。**目录总数 ≠ 免费模型数**：匿名视图的 `cost`
  是嵌套对象且付费条目也全 0，不能用来判免费，判据只有 `-free` 后缀 +
  `big-pickle`（见 `egress/free_models.py:is_free_entry`）。别名改写用
  `ZEN_MODEL_MAP`（精确命中优先于 provider 前缀剥离）。
- **prompt 字符门（400 `context_length_exceeded`）**：这四个 id 的真实 prompt
  上限不是目录里的 200k token 窗，而是 `round(chars * 0.33966) <= 32000` ——
  **字符门，与模型、语言、内容类型都无关**（2026-11-17 与 11-18 两次二分同结论：
  92,675 chars 过、94,442 拒，四 id 完全同门）。`chars` 统计**整个请求**，含注入
  的内置工具 JSON：2026-11-18 实测 59,997 chars 消息 + 33.8k tools = 93,861 chars
  → 200；61,981 + 33.8k = 95,845 → 400（`about 32554`）。所以 tools 越多的客户端
  可用对话越少（DSH 46 个工具 38,913 chars ⇒ 对话只剩 ~55k chars）。错误体原文
  `maximum context length is 200000 tokens and at most 32000 prompt tokens are
  accepted ... (the client compacts below 170000 tokens)`：那句 170000 是上游给
  opencode 的压缩点，与真实门无关，**不要据此设客户端阈值**。0.8.35 起网关用
  `Limits.prompt_chars`（94,200，实测边缘）在本地先拒，不再烧一次出口租约；
  `input_limit_override` 调的是 token 窗，抬不开这道物理门。
- **这条 400 是我们自己发的，不是上游转发的**（2026-11-18 定稿）：`errors.py`
  的 `ContextOverflow.describe()` 逐字复刻上游文案（opencode 靠
  `code=context_length_exceeded` 触发 overflow 压缩，换形状会让 CLI 重试同一
  个 prompt）。判别方法只有两条：**耗时**（本地 2–4 ms，上游往返 3–20 s）与
  **日志 `error` 字段**（本地 `context_length_exceeded: ...` 只由
  `_pipeline.py` 的 `isinstance(exc, ContextOverflow)` 分支写；上游 4xx 走
  `_raw_relay_body` 原样透传，`error` 为空）。0.8.36 起本地文案在保留原句之后
  追加 `[proxy_opencode]` 段，给出真实字符账（总字符 / tools / messages / 超出量）
  且把"compacts below"改成**可达**的 32000，不再复读 170000。
- **流式回答不带 usage**：同一请求非流式返回 `prompt_tokens`（2026-11-18 实测
  62,807），流式只给内容帧 + 终止 `finish_reason`，没有 `choices: []` 的 usage
  帧（个别后端会给，则原样透传）。0.8.35 起网关在终止帧之后补一帧
  `choices: []` + `estimated: true`，客户端才看得见上下文占用。注意 DSH 的
  `session.v4.jsonl` 里 `usage.inputTokens` **恒为 0**（所有会话、所有 provider
  都一样），那是它的日志口径，不能用它判断 provider 有没有报 usage。
- **SSE 线协议两条硬约束**（0.8.45/0.8.46，均由 opencode 报
  `Invalid oc3113/openai-compatible-chat stream event` 追出）：①**一条响应的所有
  chunk 必须共用同一个 `id`**——兜底链 `proxy_wb` 会在中途换号重试并拼接两条流，
  实测生产 8/14（57%）响应含两个 id，网关用 `sse_mask.pin_stream_id()` 首个 id
  胜出兜住（**解析 JSON 而非字节正则**，否则会改坏
  `choices[].delta.tool_calls[].id`）；②**`data: [DONE]` 必须是最后一个事件**——
  中继曾把上游的 `[DONE]` 原样转发后才补合成帧，现改为逐行再发送、扣留 `[DONE]`
  由网关最后统一发出（兜底链每次命中，因它不回流式 usage）。
- **真实配额（429 `FreeUsageLimitError`）**：按**出口 IP / UTC 日**计量成功调用，
  UTC0 重置（额度小，数十发 200 量级即见烧穿；`Retry-After` 指向 UTC0）。传输
  失败、TLS EOF、超时、403 **不烧额度**，不得据此判断配额。

**429 归因红线**：`429 FreeUsageLimitError` 有**四个互斥成因且响应完全同形**——
①传输栈 ②body 快照 ③session 复用 ④真实 IP 配额。**换 IP 只对 ④ 有效**；把
①②③ 当 ④ 处理会触发无谓 ONT 轮换（实测单日 32/20/13 次）并打散隧道。
排障顺序：**传输 → prompt 新鲜度 → session → 才怀疑 IP 配额**；不得仅凭 429
触发换 IP。

**2026-11-14 判据修正（已被下面 2026-11-25 的定稿覆盖，保留作证据链）**：
`Retry-After` 指向 UTC0 **不再是**真实配额的充分判据——同一出口 IP 在 429 波后不换 IP 即恢复 200
（telecom `49.70.120.167` 10:33 UTC 429 → 11:39 连续 200；cc9
`116.147.31.182` 10:33 429 → 11:34 opencode CLI 金标准 200），且波及三个
不同运营商 IP 同秒发生（10:33:18-20）。上游存在**共享池维度的阵发节流**，
其 429 同样携带 UTC0 形 Retry-After，约 1 小时内自愈。唯一有效判据仍是
**同桶同窗 opencode CLI 金标准对照**：CLI 200 = 网关侧问题（修代码）；
CLI 429 = 上游真节流（换 IP 重置额度）。该对照已自动化为常驻哨兵
`scripts/egress_ab_sentinel.py`（429 出现的瞬间在同一桶跑 CLI，双结果落
JSONL；`--auto-rotate` 在 CLI 确认后调用管理面换 IP）。CLI 版本漂移由
每日同步脚本检查（npm latest != 固定 pin 时 journal 告警）。

**2026-11-25 判据定稿（owner 规则，0.8.44）——只有一条**：看 429 的
`Retry-After`。

- **`Retry-After` 落在下一次 08:00 Asia/Shanghai（±1h）** → 该出口 IP 的额度
  真的用完了：cordon 该桶（`ZEN_EGRESS_CORDON_S`，默认 300s，任意一次 200 立即
  解除）并让设备侧换 IP。判据实现见 `egress/models.py:is_window_reset_429`。
- **其余一切 429（无 header / header 很短 / header 指向别处）** → 瞬时限额：
  只降权几秒，重试走**同一个地址**，**不 cordon、绝不换 IP**。
  依据：同一地址在「日配额」判决后 1s/4s/8s 就又 200；199 条带时间戳的生产 429
  全部落在 08:00–08:58 CST，另 2 条无 header。

据此**已删除**三层「第二猜测」（它们都对 header 已明说的事实再猜一次，各自
造成过事故）：共享池阵发判别 `free_quota_burst`（0.8.34 引入，45s 静默）、
新地址豁免 `fresh_address()`（0.8.42 引入）、每窗口请求数 / token 闸门
（`ZEN_EGRESS_ROTATION` / `ZEN_EGRESS_TOKEN_ROTATION`，现仅写日志观测）。
**不要恢复它们。** 也不要有每窗口换 IP 次数上限：旧的 `MAX_ROTATIONS_PER_WINDOW=5`
在池子全灭时填满，网关再也拿不到可用 IP（2026-11-25 事故，只能人工强制轮换）。
风暴闸只有 `ROTATION_MIN_INTERVAL_S`（成功后静默）与
`ROTATION_RETRY_COOLDOWN_S`（失败重试节奏），池子全灭时绕过前者。

**排障红线**：桶出口上**成功（200）**的活体调用会消耗该 IP 当日额度——实验少而
精、clone-first（原样先行）；429/403/401/传输失败不烧额度。

403 failover / cordon / 换 IP 的**防御性语义保留**（ARCHITECTURE §6），但根因
归因以本节的判定模型为准。模型目录自 2026-10-02 起用免费裸 ID；官方 1.19.4 实发
UA `opencode/1.19.4 ai-sdk/provider-utils/4.0.23 runtime/bun/1.4.4`（值不敏感，
保持镜像）。

### 2. 回环限定

- `OPENCODE_SERVE_URL` 只允许 loopback（`config.py` 强制校验）
- `OPENCODE_ZEN_BASE_URL` 只允许 `opencode.ai` / loopback（`zen_direct` 校验）

### 3. 工程化门禁（必须全绿）

改代码必须同步改测试与文档。CI 无条件执行，任一侧红都拦：

```bash
pytest tests/
ruff check proxy_opencode tests scripts
mypy proxy_opencode
cd egress-agent && pytest tests/ -q && ruff check egress_agent tests && mypy egress_agent
```

语义化版本 + CHANGELOG；commit 用 conventional commits。门禁**不得**写"未安装
则跳过"（会让它静默失效）。

### 4. 日志红线（不可违反）

绝不记录消息内容、prompt、tools 详情、`Authorization`、API Key 或任何 key。请求
观测只记路由、时延、状态码、异常分类等非敏感字段。`httpx`/`httpcore` 的 INFO
访问日志会打印带凭据的 URL，`setup_logging` 已压到 WARNING，**不得回退**
（`test_setup_logging_silences_httpx_access_lines`）。详见
[`docs/EGRESS_OBSERVABILITY.md`](docs/EGRESS_OBSERVABILITY.md)。

### 5. 凭据不入仓库

真实密钥、口令、ONT 凭据一律不提交。去向见 [`docs/ACCESS.md`](docs/ACCESS.md)。
`tests/test_no_secrets.py` 扫描全部跟踪文件作为防回归闸门。

## 开发规范

- **⚠️ 2026-11-23：上一条的「32000 prompt tokens / 94.2K 字符门」已作废，网关
  不再据此拒绝任何请求。** 反证来自厂商自带 opencode 客户端（不经过本网关）：
  内置 `opencode` provider 跑 `deepseek-v4.1-flash-free` 的会话把上下文跑到
  **169,767 prompt tokens**（~90 轮全 200），随后在 ~170K（200K × 85%）自动压缩。
  `ZEN_CONTEXT_GUARD` 默认 0、`ZEN_OUTPUT_BUDGET` 默认 off，profile 的
  `limits.prompt_chars` 全为 0。**限额（窗口/压缩点/最大输入/输出预算）由 agent
  负责，网关只透传。** 详见 `docs/MODEL_PROFILE.md` §4.1。
- **同一原则适用于思考档位**：`ZEN_REASONING_POLICY` 默认 `client`，客户端发什么
  就转发什么。实测上游不校验档位是否在目录声明内（`hy4-flash-free` 的
  low/medium、`big-pickle` 的 low 全 200），网关替客户端丢弃字段就是私自改参数。
  两侧目录的窗口参数也必须照原样：免费层既有 200K（`deepseek-v4.1-flash-free`）
  也有 1M（`hy4-flash-free` / `longcat-2.5-free` / `minimax` / `beam-free`），
  不得用单一数字一刀切。
- **排障红线（新增）**：往上游做大 prompt 边界实验时，只认响应 `model` 为不带
  `-free` 的裸 id **且** `metadata.adapter=zen-direct` 的结果；兜底链 `proxy_ms`
  的 200 与 Zen 接受度无关（2026-11-23 踩过，差点据此得出错误结论）。

- **最小改动**：新增协议 → `formats/` 转换器 + `routes/` 薄路由；新增上游模式 →
  `upstreams/` 的 `UpstreamAdapter` 实现并在 `build_adapter` 注册。
- **保持一致**：改动需与周边结构、命名、风格一致；不造轮子（优先既有组件）。
- **文档同步**：影响拓扑/运维/入口时同步 ARCHITECTURE / OPERATIONS / ACCESS。
- **可观测**：统计各桶请求量（成功/失败，含 429/5xx/超时）从 JSONL 事件读取，
  且**必须带 `bucket_name + egress_ip`**。
