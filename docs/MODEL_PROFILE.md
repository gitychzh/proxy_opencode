# 模型参数：与 opencode 本体逐项对齐

网关是「替上游说话」的一方，所以它报出的数字必须就是上游的数字。本文记录每个
参数的**出处**（opencode 源码行）与网关侧的行为，改之前先读这里。

事实基线：`sst/opencode` @ `dev`，2026-10-27（`git log` 最新提交同日）。不是
从文档抄的，是从代码读的；每一条都能在原地复核。

## 1. 出处

| 事实 | 源码位置 |
|---|---|
| 模型目录（限额、能力、推理档位） | `packages/core/src/models-dev/snapshot.txt`（provider `opencode`） |
| token 估算 `round(len/4)` | `packages/core/src/util/token.ts`（`CHARS_PER_TOKEN = 4`） |
| 自动压缩阈值 | `packages/core/src/session/compaction.ts`（`calculateCeiling`） |
| 输出预算 | `packages/core/src/session/model-request.ts`（`outputLimit`） |
| 「超长」被拒 → 触发压缩 | `session/compaction.ts`：`{reason: "overflow"}` |

## 2. big-pickle 的参数（照抄，勿改）

```jsonc
{
  // models.dev 快照写的是 {context 200000, input 160000}，**实测已过期**：
  // 2026-10-29 把 prompt 一路顶到上游自己的拒绝线，它的原话是
  //   "Input token count (294840) exceeds the model's maximum context
  //    length of (262139), no tokens left for generation"
  // 实测通过点（上游回显的 prompt_tokens）：57,240 / 92,440 / 104,760 /
  // 118,840 / 132,040 / 149,640 / 162,840 / 198,040 / 203,320 / 233,240
  // 全部 200；294,840 → 400。约束是 prompt + max_tokens ≤ 262,139。
  //
  // 2026-10-29 二次实测（关 guard 的金丝雀，重复取样）补上关键一点：
  // **上游是异构后端池，越过 262,139 之后结果不确定**。
  //   268,000 目标 → 2/6 通过（真 prompt 263,703 / 271,665）
  //   300,000 目标 → 4/6 通过（真 prompt 303,265）
  //   315,000 目标 → 0/6 通过
  //   响应 id 可见三类后端：chatcmpl-… / mai-api-… / 纯 hex
  // 所以对外只宣称 262,139 这个**保证值**。宣称 303k 会让约三分之二的请求
  // 落到小窗口后端后失败（换来一个 400，还先烧了配额）。
  "limit": { "context": 262139, "input": 261000, "output": 32000 },
  "capabilities": {
    "reasoning": { "supported": true },   // 注意：没有 effort 列表、没有 toggle
    "tools": { "supported": true },
    "structured_output": true,
    "temperature": true
  },
  "compatibility": { "reasoning_field": "reasoning_content" }
}
```

推论（这就是「为什么我们的网关也屏蔽思考强度」）：

- `capabilities.reasoning` 只有 `supported: true`，**没有** `effort` 数组 →
  opencode 客户端渲染不出调节项，也不会下发改动档位的字段，模型按自身上限推理。
  对照：同目录下 `deepseek-v4.1-flash-free` / `glm-5.3-flash-free` 声明了
  `effort: ["low","high","max"]`，那些模型客户端才有调节项。
- ~~因此网关在 `ZEN_REASONING_POLICY=max`（默认）下**丢弃**客户端送来的
  `reasoning_effort` / `thinking` / `reasoning` / `include_reasoning` /
  `budget_tokens`~~ —— **2026-11-23 起默认改为 `client`：原样透传。** 实测
  上游并不校验档位是否在目录声明内（`hy4-flash-free` 的 `low`/`medium`、
  `big-pickle` 的 `low` 全部 200），所以网关丢弃字段属于私自改客户端参数，
  违反「1:1 反代、不改原有参数」。`max`/`off` 仍保留供诊断，生产不用。
  仍只记字段**名字**，值不进日志。

## 3. 压缩点（222K，按实测窗口算）

`calculateCeiling(limit)`：

```
window  = limit.input || limit.context          // big-pickle: 261000（实测）
reserve = max(floor(window*0.15), window >= 32000 ? 16000 : 0)  // 39165
ceiling = window - reserve                       // 221835
```

即按实测窗口，压缩点是 **221835**；262139 是上游真正的总窗口，261000 是我们
留出输出下限后的输入上限。models.dev 快照给的 160000/136000 已经过期——
按那个数值，客户端会在 136K 就压缩，白白浪费一半可用上下文。

网关不自己压缩对话（那是客户端的事，服务端替客户端改写历史会破坏 prompt 缓存
与工具调用配对）。网关做的是同一件事的另一半：**在输入上限处给出上游同款的拒绝**。

## 4. 上下文守卫（默认关闭）

> **2026-11-23 起：网关不做任何入站限制。** 最大上下文、自动压缩、最大输入、
> 输出预算这些都属于 **agent**（opencode 自己按模型目录算 `calculateCeiling` /
> `outputLimit`），网关只做透传。曾经的本地拒绝都建立在一个错误常量上，见 §4.1。

`ZEN_CONTEXT_GUARD=0`（默认）：请求原样转发，网关不按 token 或字符数拒绝任何
prompt。设为 `1` 才恢复本地拒绝（保留给 `scripts/probe_model_context.py` 这类
探针）：估算超过模型输入上限时本地 400，`code=context_length_exceeded`，形状与
上游一致（opencode 靠这个 code 触发 overflow 压缩）。`ZEN_CONTEXT_INPUT=N`
只在守卫打开时改写上限。

### 4.1 为什么撤掉「字符门」

旧代码对四个免费 id 强制 `round(chars * 0.33966) <= 32000` 的 94,200 字符上限，
拒绝文案里写「at most 32000 prompt tokens are accepted」。这个 32000 是从
2026-11-17/18 一次二分（92,675 字符过、94,442 字符拒）反推出来的，探针都是
高密度内容。

**推翻它的证据来自厂商自己的客户端**（这是最硬的一手数据，不经过我们的网关）：
opencode 桌面版用内置 `opencode` provider 跑 `deepseek-v4.1-flash-free`
（会话 `ses_e0d3252b…`，359 条消息），`session_message.tokens` 逐轮记录显示
上下文一路涨到 **169,767 prompt tokens**（≈90 轮全部 200），随后在
169,767 → 19,432 之间发生自动压缩。200,000 窗口 × 85% = 170,000 正是
opencode 的 `calculateCeiling` 压缩点。

对照我们网关：同一模型的 241,531 字符请求被判成「about 82038 prompt tokens」并
以「at most 32000」拒绝。上游实际分词密度也能侧面印证 0.33966 高估——一条
130,701 字符的请求上游只记 **17,760** prompt tokens（≈7.4 字符/token）。

结论：**32000 这道门不是上游的限制**，客户端能跑到 170K tokens。限额
（窗口、压缩点、最大输入、输出预算）全部归 **agent**，网关只做透传。

`GATE_PROMPT_TOKENS` / `GATE_CHARS_RATIO` / `GATE_PROMPT_CHARS` 常量保留在
`model_profile.py` 里作为历史与探针参数，**任何 profile 的 `prompt_chars` 必须为
0**（`test_the_character_gate_is_retired_from_every_profile` 守着这一点）。

> 排障提示：往上游发大 prompt 做边界实验时，**必须确认响应 `model` 字段是
> 不带 `-free` 的裸 id 且 `metadata.adapter=zen-direct`**——否则就是兜底链
> `proxy_ms` 接的，那个 200 与 Zen 的接受度无关（2026-11-23 踩过）。

## 5. 输出预算

`ZEN_OUTPUT_BUDGET=off`（默认）：不动客户端的 `max_tokens` /
`max_completion_tokens`。`mirror` = 没给就补、给多了压到窗口余量；`clamp` = 只压不补。
`outputLimit` 的公式（`requested = min(limit.output || 32000, 256000)` 等）保留给
`mirror` / `clamp` 两个非默认模式。

## 6. 目录暴露

- `/v1/models`：保持 OpenAI 标准四字段（id/object/created/owned_by），契约冻结。
  自动发现类客户端（hermes 等）只认这个形状。
- `/v1/models_cus?format=json`：**隐藏**目录，带 `limit` / `capabilities` /
  `reasoning_efforts` / `compaction_ceiling` 与 `source`。给自己人核对参数用。
- 未知上游 id：一律不加任何限额字段——给不认识的模型编数字，是网关开始拒绝合法
  流量的起点。

## 7. 与本机客户端配置的一致性

WorkBuddy 桌面版的 `~/.workbuddy/models.json` 里 `maxInputTokens` /
`maxOutputTokens` 必须与上表一致（160000 / 32000）。曾经填成 131072 / 32768，
那是更早一版的估算值，会让客户端在 131K 就以为到顶，比本体早 29K 开始压缩。

## 8. 回归门

```bash
pytest tests/test_model_profile.py tests/test_zen_policy.py -q
```

`test_big_pickle_limits_match_the_live_upstream_not_the_stale_snapshot` 与
`test_big_pickle_declares_reasoning_without_effort_levels` 是这两条事实的钉子：
上游目录一变，它们先红。

## 9. 免费目录全量档案（models.dev @ 2026-11-14，1.19.5 二进制快照交叉验证）

2026-11-14 把档案表从 4 行补齐到 12 行（与当日免费目录一一对应），并删除已
下架的 `muse-spark-1.3-contributor-free`。目录来源：`models.dev` provider
`opencode`（`GET https://models.dev/api.json`），与本机 opencode 1.19.5 CLI
二进制内嵌快照逐值核对一致。`context` 为**保证值**（守卫按它拒绝），
「实测」列是 2026-11-14 校准探针的结果（`scripts/probe_model_context.py`，
主链验证 `usage.opencode.billing_source == "free"`）：

| id | context(保证) | output | 实测边界 | reasoning efforts | temperature | structured | attachment |
|---|---|---|---|---|---|---|---|
| big-pickle | 262139* | 32000 | 368,043 通过 / 无拒绝 | —（无档位） | ✓ | ✓ | ✗ |
| mimo-v2.6-flash-free | 200000 | 32000 | 未测 | —（无档位） | ✓ | ✗ | ✓ |
| deepseek-v4.1-flash-free | 200000 | 32000 | 280,812 通过 / 无拒绝 | low/high/max | ✓ | ✓ | ✓ |
| glm-5.3-flash-free | 200000 | 32000 | 280,511 通过 / 无拒绝 | low/high/max | ✓ | ✓ | ✓ |
| longcat-2.5-free | 1000000 | 262144 | 未测 | —（仅 toggle） | ✗ | ✗ | ✓ |
| iceman-free | 262144 | 131072 | 未测 | —（无档位） | ✗ | ✗ | ✗ |
| inkling-2-small-free | 1048576 | 131072 | 未测 | none/minimal/low/medium/high/max | ✓ | ✗ | ✓ |
| beam-free | 1048576 | 131072 | 未测 | low/medium/high/xhigh/max | ✓ | ✓ | ✗ |
| flint-40b-free | 262144 | 65536 | 未测 | low/medium/high/xhigh/max | ✓ | ✓ | ✗ |
| nemotron-3.5-super-vl-free | 1048576 | 131072 | 未测 | none/minimal/low/medium/high/xhigh | ✓ | ✗ | ✓ |
| nemotron-3.5-lightning-free | 262144 | 262144 | 未测 | —（无档位） | ✓ | ✓ | ✗ |
| minimax-m3.1-flash-free | 1000000 | 512000 | 1,000,000 通过；1,080,000 拒（厂商原话 "context window exceeds limit"） | low/medium/high/xhigh/max | ✓ | ✗ | ✓ |
| hy4-flash-free | 1048576 | 65536 | **1,281,215 chars→867,947 tok 通过；1,290,595 chars 拒**（见 §12） | none/high | ✓ | ✓ | ✓ |

\* big-pickle 是实测覆盖（2026-10-29 + 2026-11-14 双日），目录仍写 200000/160000——
上游是**异构后端池**，越过保证值之后能否通过取决于落在哪个后端（10-29：
268k→2/6 通过，300k→4/6，315k→0/6）。保证值就是守卫值；实测值只是
「池子里的大窗口后端有时给到这么多」的记录，不得对外宣称。

iceman-free 特殊：`reasoning: true` 但**没有** interleaved 字段（流式不吐
独立思考 delta，`reasoning_field=""`），且 temperature / structured_output
均为 false。

## 10. 思考强度参数与 DSH 线格式取证

- 客户端唯一有效的思考档位字段是 **`reasoning_effort`**（snake_case）。
  2026-11-14 用本机网关 `PAYLOAD_DUMP_DIR` 对 DSH 做了零成本取证
  （伪模型 id → dump 在模型解析前落盘，不打上游）：DSH 线上发的就是
  `reasoning_effort`，与 `policy.py` 的 `CONTROL_FIELDS` 一致，无需别名。
- **默认 `ZEN_REASONING_POLICY=client`（2026-11-23 起）：所有控制字段原样
  透传，网关不判断档位是否在目录里。** 旧默认 `max` 仅在模型档案声明了
  efforts 且取值在列内才透传、其余丢弃——那是网关替客户端改参数，已降级为
  诊断选项。`off`=全丢弃。
- 实测（effort 扫描，512-token 探针，全部 200）：glm-5.3-flash-free 的
  reasoning delta 长度随档位变化（low 74 / high 39 / max 241 字符——小样本
  随机性明显，但档位字段被上游接受）；minimax 五档全 200；
  deepseek-v4.1-flash-free 三档全 200 但流式未见独立 reasoning delta
  （后端把它并进 content 或剥离，与 `interleaved.reasoning_content` 声明
  不符，是上游池行为，不是网关问题）。
- 探针工具：`scripts/probe_model_context.py --effort-sweep`（本地网关
  `ZEN_CONTEXT_GUARD=0` 下运行，`ZEN_REASONING_POLICY` 默认已是 `client`；
  每个 200 都烧探测 IP 的当日额度，阶梯故意保守）。

## 11. 免费层「估算器门」（2026-11-16 当时的结论；**已于 2026-11-23 作废**，见 §4.1）

> ⚠️ **本节结论已作废。** 2026-11-23 用厂商自带 opencode 客户端实测：同一模型
> 的上下文跑到 **169,767 prompt tokens** 仍 200（随后在 ~170K 自动压缩），
> 而本节声称的「单请求 32000 prompt tokens 硬顶」对当时的探针成立、对现在的
> 客户端流量不成立。网关已停止按此门拒绝请求（§4）。本节仅保留为当时的实测
> 记录，**不得据它给客户端设阈值**。真正该配的压缩点见 §4 / §7。

**这是本项目此前未记录的一道门**，比模型窗口更早生效，必须与 §9 的
「保证值」区分开看。

### 11.1 事实

上游对**每一次请求**独立校验估算体积，超限即 400（`code=context_length_exceeded`），
错误体原文同时给出两个数：

```
This model's maximum context length is 200000 tokens and at most 32000 prompt
tokens are accepted. This request is about 188497 prompt tokens.
```

- **模型最大上下文**（`200000` / `262139` / `1000000`）是窗口声明；
- **`at most 32000 prompt tokens`** 是免费层对**单请求输入**的硬顶；
- `about N` 是上游估算器的结果——**它固定按 `round(chars * 0.339)` 计**，
  与内容语言/类型**无关**：自然中文、英文 filler、纯 4-byte 符号串，实测
  `about/chars` 全部落在 0.334~0.339（3 组独立阶梯：0.3380 / 0.3342 / 0.3387）。

换算成体积：**约 94.4K chars 就是免费层的单请求硬顶**，与模型无关。

### 11.2 为什么 §9 的 368K/1,000,000 能过

§9 那次探针用英文 filler 阶梯，走到 368K tokens 仍 200——因为**真实 tokenizer
把内容折得更密**：`usage.prompt_tokens` 与 `about` 是两个不同的数，前者是真实
BPE 计数，后者是上游控制面的估算。

2026-11-16 用 4-byte 罕见字符（U+20000 / U+2A700，真实密度实测 **4.09~4.21
tok/char**，而估算器只按 0.339 计）可以把真实 tokens 藏在 94K chars 以内，
于是能在**不超估算门**的前提下把 usage 顶到：

| 模型 | 实测接受（usage.prompt_tokens） | filler |
|---|---|---|
| deepseek-v4.1-flash-free | 384,470 | U+20000 × 94000 |
| big-pickle | 384,468 | U+20000 × 94000 |
| minimax-m3.1-flash-free | 384,468 | U+20000 × 94000 |
| glm-5.3-flash-free | 384,179 | U+2A700 × 94000 |

**自然文本的真实可用边界（2026-11-17 二分实测，这才是用户能用的量）**：

| 模型 | 最大 200 chars | 对应 usage.prompt_tokens | 首次 400 chars |
|---|---|---|---|
| big-pickle | 92,675 | **90,769** | 94,442 |
| deepseek-v4.1-flash-free | 92,675 | 71,238 | 94,442 |
| glm-5.3-flash-free | 92,675 | 70,947 | 94,442 |
| minimax-m3.1-flash-free | 92,675 | 71,236 | 94,442 |

四个模型的 chars 边界**完全相同**（92,675 过 / 94,442 拒，about 32,067~32,074），
再次印证门是字符数而非模型差异。big-pickle 的 usage 偏高（90,769）是因为它
自己的 tokenizer 更细；deepseek/glm/minimax 三个在 71K 上下。**按 usage 记，
单请求可用输入约 71K~91K tokens；按字符记，约 92.7K 字符。**

**但这 384K 是测量技巧的产物，不是可用容量。** 常规文本（自然中文/英文）
永远先撞 94.4K chars 的估算门：实测中文 64,124 chars → 200，96,209 chars → 400。
对外给客户端配窗口时，**只能按估算门口径**，不得宣称 384K。

同轮 4-byte 字符上探到 94,300/95,000/100,000 runes 全部 400，`about`
32,044/32,218/33,468——证明天花板是**字符数**而不是 tokens。

### 11.3 对客户端/网关配置的含义

| 层 | 该填什么 | 理由 |
|---|---|---|
| 网关 context guard | 保持目录保证值 | 它是 opencode 契约的一半；放开会让客户端不压缩 |
| hermes `context_length` | **64000**（引擎硬下限） | 低于 64000 `agent_init` 直接 `ValueError`；且 hermes 用 4 chars/token 估算，0.75 阈值 = 192K chars，早已越过 94.4K 门，主压缩不会先触发 |
| 实际压缩 | 靠 `trigger_source=overflow` | 撞上游 400 后立即压缩，日志可见；这是唯一生效路径 |
| 输出预留 | 目录 `output` 值 | `_compute_threshold_tokens` 会按 `context - max_tokens` 算输入预算 |

hermes 侧可复现配置：`scripts/configure_hermes_zenedge.py`（写 provider +
model_overrides 两块，`--dry-run` 可先看）。

### 11.4 网关 guard 的缺口（0.8.35 已修）

`policy.py` 的 `ContextOverflow` 原本用 `estimate_request()`（即 `round(chars/4)`）
对照 `profile.limits.window()`。对照 94.4K chars 的真门，各模型放行倍数：

| 模型 | 旧 guard 阈值(window) | 折合 chars | 上游真门 chars | 放行倍数 |
|---|---|---|---|---|
| big-pickle | 261,000 | 1,044,000 | ~94,479 | 11.1× |
| deepseek / glm | 200,000 | 800,000 | ~94,479 | 8.5× |
| minimax | 1,000,000 | 4,000,000 | ~94,479 | 42.3× |

实测确认：deepseek 发 440,016 chars（中文自然文本）→ 旧网关**放行**，上游 400
（`about=118468`），代价是白跑一轮往返 + 一条出口租约。

**0.8.35 修法**：`Limits.prompt_chars` 记实测字符边缘（四个 id 均为 94,200），
`apply_request_policy` 在 token 守卫之前先按字符判，超了就用上游原文措辞本地
拒绝（`at most 32000 prompt tokens ... about N prompt tokens`），不碰出口池。
`estimated_tokens` 用 `round(chars * 0.33966)`（上游控制面系数），与上游报的
`about` 同量纲；`input_limit_override` 只调 token 窗，抬不开这道物理门。

边界验收（2026-11-18，含网关注入的 33.8K tools）：59,997 chars 消息 → 200；
61,981 chars 消息 → 400（`about 32554`，本地 0.17s 返回）。未测门限的 id
（`longcat` / `iceman` / `inkling` / `beam` / `flint` / `nemotron-*` / `mimo`）
`prompt_chars` 保持 0 = 不启用字符门，仍只按 token 窗判 —— 给未知模型发明上限
是本项目明令禁止的。

**0.8.36 补文案**：命中字符门时 `compaction_ceiling` 渲染成
`min(ceiling, 32000)`（可达的压缩点），并在上游原句之后追加 `[proxy_opencode]`
段给出字符账（总字符 / tools / messages / 超出量）。原句前缀一字不改，
`code` 仍是 `context_length_exceeded` —— 换形状会让 opencode 重试同一个
prompt 而不是起压缩。

### 11.5 复现命令

```bash
# 四模型稳定性 + 延迟（每模型 5 发流式）
python3 scripts_local/stability_ctx_probe.py

# 估算门口径验证（中文自然文本，看 about/chars 恒定）
python3 scripts_local/ctx_probe.py http://115.29.231.25:10002 "$KEY" \
    deepseek-v4.1-flash-free 26000
```

## 12. hy4-flash-free：不走估算门的新一代免费层（2026-11-17 实测）

2026-11-16 上游新增 `hy4-flash-free`（canonical `tencent/hy4-flash`，腾讯 Hy
系列低价档），11-17 进入匿名目录（86 条 / 免费 12 条，同轮 minimax 下架）。
ECS 每日 22:00 同步在 11-16 已自动把它写入快照与 `.env`，网关纯透传无需改代码
即已可调用（chat 冒烟 200，`billing_source=free`）。

**关键差异：它不受 §11 的 `at most 32000 prompt tokens` 估算门约束。**
旧四模型用 `about = round(chars×0.339)`，约 94.4K chars 就撞顶；hy4 走的是**真实
1,048,576-token 窗口**，中文密度约 0.68 tok/char，可直接吃百万字符级输入：

| 测量 | 结果 | 证据 |
|---|---|---|
| 自然中文最大 200 | **1,281,215 chars → 867,947 真实 tokens** | `scripts_local/hy4_ctx_bisect_20261117.json` |
| 首次 400 | 1,290,595 chars（`about=1,299,317`） | 同上 |
| 阶梯上探 | 1,000,000 chars→200(685,664 tok)；1,299,970 chars→400 | `scripts_local/hy4_ctx_upper_20261117.json` |
| 4-byte U+20000 | 94,009 chars→384,264 tok（密度 4.086 tok/char） | `scripts_local/hy4_phase_4byte_20261117.json` |
| E2E 三件套 | 基础聊天 200 / 工具调用 `get_weather` 200 / 推理 200（246 reasoning tok，思考默认开） | 本轮对话 |

400 错误体原文（与旧模型的 `FreeUsageLimitError` 完全不同形）：
```
This endpoint's maximum context length is 1048576 tokens. However, you requested
about 1308710 tokens (1302533 of text input, 6161 of tool input, 16 in the output).
```
注意两套 `about` 口径：成功响应按真实 BPE（`usage.prompt_tokens`，1.28M chars→867,947），
400 错误体按 `chars×1.007` 的粗估。**判据以真实窗口 1,048,576 tokens 为准**，
对外按 ~1.28M 中文字符 / ~868K tokens 宣称，不得沿用旧模型的 94.4K chars。

目录参数（权威）：context 1,048,576 / input 983,040 / output 65,536；
reasoning efforts `[none, high]`（`none` 仅客户端手动可选，默认推理开启，网关
从不关思考）；attachment ✓（jpeg/png/webp/gif）。`max_tokens` 请求 120,000
实测 200（上游不在请求阶段硬拒 output，仅实际生成时约束）。
`model_profile` 已补录。§11.4 的 guard 对 hy4 **保持 token 窗判**（`prompt_chars`
留 0）：hy4 的 400 错误体用的是 `chars×1.007` 粗估，与四模型的 `0.33966` 不同
口径，套同一个字符门系数会把 `about` 报错量级。代价是 983,040 token 窗折合
~3.9M chars 才拦（真门 1.29M chars，放行 3×），比四模型时代的 8.5~42× 小一个
量级；真要收紧时按 per-model 系数一并做，不要硬塞共用常量。

复现：
```bash
python3 scripts_local/hy4_ctx_probe.py --phase chars     # chars 门（已证 >150K）
python3 scripts_local/hy4_ctx_upper.py                    # 阶梯上探逼出 400
python3 scripts_local/hy4_ctx_probe.py --phase 4byte      # 真实 tokenizer 密度
python3 scripts_local/hy4_ctx_probe.py --phase output     # 输出预算
```

## 13. 流式回答的 usage：上游不发，网关补（0.8.35，2026-11-18）

同一请求的两种传输给的东西不一样：

| 传输 | 内容帧 | 终止 | `usage` |
|---|---|---|---|
| `stream: false` | 一条完整 message | — | **有**，`prompt_tokens` 是真实 BPE 计数（实测 92,675 chars 中文 → 62,807；11-17 同长度 → 71,238） |
| `stream: true` | 内容/思考增量 | `finish_reason` | **没有**（个别后端会给，原样透传） |

`stream_options.include_usage` 已经由 `zen/body.py` 强制写进上游 body，但对这批
后端无效——2026-11-18 实测：8 个内容帧 + 终止帧，没有任何 `choices: []` 的
usage 帧。凡是靠 usage 计上下文的客户端（DSH 的 `token-meter` 就是）会整场会话
读到 0 token，也就看不见自己离 §11 那道门还有多远。

`StreamRelay` 因此在终止帧之后补一帧 OpenAI 形状的 usage（`choices: []`、
`estimated: true`）：

- prompt 侧 = `estimate_upstream_tokens()`：CJK 0.70 tok/char、ASCII 0.28
  tok/char、+300 结构开销。对两次实测分别高 3.8%（62,807）与低 8.5%（71,238）
  —— 同一个池的 tokenizer/后端组合会把密度挪 ±13%，这个系数取的是中点；
- completion 侧 = 流内实际生成字符数 × 0.6（含 `reasoning_content` 与
  `tool_calls.arguments`，后者在 `completion_tokens_details.reasoning_tokens`
  里单列）；
- 上游真给了 usage 就**一律不合成**（测试 `test_relay_never_overrides_a_real_upstream_usage`）。

它是**估算，不是账单**：`estimated: true` 就是给读者看的。要精确账单只有
`stream: false` 一条路。
