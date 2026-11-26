# proxy_opencode 会话沉淀（oc3113 · OpenCode Zen 免费模型网关）

从 Claude Code 历史会话提炼，按时间倒序。**已并入 [docs/MODEL_PROFILE.md](docs/MODEL_PROFILE.md)、
[AGENTS.md](AGENTS.md)、[CHANGELOG.md](CHANGELOG.md) 的内容标 DUP，此处只沉淀增量。**

> 版本脉络：0.8.45 → 0.8.51 连环修 SSE 线协议；分支 `fix/egress-pool-self-heal`（未合并）。

## 33d14b1a — deepseek v4.1 flash 真实最大上下文实测（2026-11-25）★NEW

- 目标：实测 `opencode/deepseek-v4.1-flash-free` 真实最大上下文是否官方 200K。
- 链路 `:3113` → `zen-direct`（v0.8.51，guard 关、bun 传输开），`billing_source=free`，
  `model` 回显裸 id。
- **官方 200K 是客户端声明窗口，客户端在 `200,000×0.85=170,000` 处主动压缩**：本机
  `opencode.db` 会话（`ses_e0ce0e9f…`，381 条）5 次 `reason:"auto"` 压缩，压缩前 prompt tokens =
  169,962 / 166,976 / 169,883 / 167,635 / 169,853，全落 **167K–170K**；压缩后掉到 22,528–37,975。
- **上游真实可吃远超 200K**：单汉字 500,006 字符（502,753 tokens）通过；ASCII 填充 1,449,322 字符
  （727,378 tokens）通过；英文散文 1,481,689 字符（291,836 tokens）通过；自然中文 497,232 字符
  （339,088 tokens）通过、498,116 字符拒绝（2/2 稳定复现）。
- **门是「字符数 × 每字符权重（随码位升高）」的估算体积门**，非真实 token 门、非纯字节门：
  同样 498K 字符 ASCII 过、中文拒；换算字节都落在 ~1.45–1.50 MB（中文 1,491,696 B、单字
  1,500,018 B、ASCII 1,449,322 B、散文 1,481,689 B）；2 字节字符 é 在 900,039 B 就挂、emoji 4 字节
  1,520,039 B 拒。
- 陷阱：兜底链 `proxy_ms`(`:3114`) 的 200 会回显**不带 `-free` 的 `model`、`billing=null`**，
  不计入结论；大请求会触发临时 429（小请求仍正常）。

## 684a5e4b — 稳定性 0.8.45→0.8.51 连环修 + 摘 esp32 桶（2026-11-24→25）★NEW

- 目标：修 `Invalid oc3113/openai-compatible-chat stream event` 生产故障，系统挖 bug。
- 6 版连环修（全部部署验证）：
  - **0.8.48 真根因**：`scan_line` 用只认紧凑 JSON 的字节正则读 `id`（`"id":"..."` 遇 `"id": "..."`
    空格失配→编造 `chatcmpl-zen-*`，且把 `tool_calls[].id` 当 completion id、`model` 发成 `""`），
    改为 `json.loads` 单次解析。
  - 0.8.45 completion-id 分裂（`pin_stream_id`）；0.8.46/47 `[DONE]` 非末事件（`skip_separator`）；
    0.8.49 `sse_mask` 的 `[^"]*` 在 `\"` 处截断致非法 JSON，改 `_STR = rb'(?:[^"\\]|\\.)*'`；
    0.8.50 Anthropic 交错 tool call 把 args 发到已关块，加 `self.live_tool` 单开块约束；
    0.8.51 tool 改名 alias 与客户端已声明 `client_*` 撞名致错工具执行，改
    `taken = set(reserved) | {客户端工具名}` 去重。
- **SSE 线协议两条硬约束**（沉淀）：同一响应所有 chunk 共享一个 `id`；`data: [DONE]` 必须是最后一个
  事件。`scan_line` 必须 JSON 解析而非字节正则；mask 正则需容忍 `\"` 转义。
- **摘 esp32 桶**：`esp32-bucket`(172.18.0.1:10005) 呈僵尸桶特征（83 调 49 失败=59%，探针却绿），
  2026-11-25 从 `ZEN_EGRESS_PROXIES` 移除并重建容器，池降为 3 桶（`owin10-mobile`
  100.109.109.108:10001、`owin10-telecom` :10002、`cc9` 100.99.99.95:10001）。未改「请求级失败
  不得移出轮转」规则（owner 2026-10-29）。
- **已知遗留缺陷（未修）**：`rename_collisions` 的 `mapping` 按原名键，客户端同名声明两次时后者
  覆盖前者，`restore_map()` 只留 `{'client_bash_2':'bash'}`，首个 alias 不可还原。
- 门禁 617 passed、ruff、mypy 全绿。

## 175ba501 — 清污客户端 + 撤销网关侧上下文门（2026-11-23）★NEW

- 目标：把 ychzh 远程 opencode desktop 接上 oc3113，先清空其所有第三方网关；查清「自带
  deepseek v4.1 flash 正常、走 oc3113 报错」的根因。
- **根因**：`proxy_opencode/upstreams/zen/policy.py` 对 4 个 free id 强制
  `round(chars*0.33966) <= 32000`（即 94,200 字符门），报错文案谎称「at most 32000 prompt tokens」。
  两数均系 2026-11-17/18 在稠密内容上二分外推，非厂商限制；0.33966 高估约 2.7×
  （130,701 字符请求上游只计 17,760 tokens ≈ 7.4 字符/token）。
- **修复（owner 决策）**：网关侧不做任何入站限制——`ZEN_CONTEXT_GUARD=0`、`ZEN_OUTPUT_BUDGET=off`；
  `policy.apply_request_policy` 默认 `context_guard=False`/`output_budget_mode="off"`；四 profile
  `limits.prompt_chars` 全置 0。**最大上下文/自动压缩/最大输入一律归 agent 侧。旧的 94,200 字符 /
  32,000 token 门已作废，不要恢复。**
- 方法学自纠：300k/600k/1200k 探针曾返回 200，实为兜底链 `proxy_ms`
  (`ZEN_FALLBACK_BASE_URL=http://172.18.0.1:3114`) 应答（`model` 回显不带 `-free`）；清空 fallback
  后 1200k 变 502（全桶 429）。已写入 AGENTS.md/MODEL_PROFILE.md 红线。
- 客户端侧：清掉 nv-ecs/ms-ecs/wb2api/db3115/amd-radeon，`disabled_providers:["nvidia","opencode"]`，
  只留 `oc3113`（11 模型，baseURL `http://115.29.231.25:3113/v1`），11/11 E2E 通过。
- 门禁：`test_zen_policy.py` 28 passed；全套 581 passed；须 `env -u HOST` 跑（本机 shell 的
  `HOST=0.0.0.0` 会炸 18 个 config 测试）。
