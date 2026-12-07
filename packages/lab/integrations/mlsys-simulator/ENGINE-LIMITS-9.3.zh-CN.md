# 9.3 冻结轨迹 × 16GB 目录：引擎级执行限制报告

日期：2026-12-06。对象：`mlsys-simulator`（本方 in-tree 检出 **1.24.0**，
`packages/simulator`；目录 `mlsys-agent-catalog-v1/v2`，硬件 rx9070xt / rtx5080，16 GB）。
面向：模拟器团队。性质：**接口契约全部通过之后的引擎/目录规模限制**，不是数据接口缺陷；
1.20 联调结论（[REVIEW-v1.20](REVIEW-v1.20.zh-CN.md)）不受影响。

## TL;DR

9.3 任务已换成真实 deep-research 冻结轨迹（613 行子代理调用；本方会话副本按契约做
披露式适配后 604 行）。该负载在 16 GB BF16 目录下**不存在任何可完成全部 604 行的
配置组合**。三堵结构性的墙（全部实测，非推断）：

| # | 墙 | 一句话 | 关键数字 |
|---|---|---|---|
| 1 | KV 容量死锁 | 4b 单卡 KV 池装不下两条 ~27K token 行；`preemption="none"` 下引擎整体停机而非行级回压 | 池 7,738,490,880 B；两条行 ≈7.9 GB；2 行卡死 → 552 行级联 blocked |
| 2 | 事件上限 | `MAX_AGENT_EVENTS=1_000_000`；唯一避开墙 1 的 conc=1 配置按 batch=1 解码需 ~3M 事件 | 1,013,508 输出 token × ~3 事件/token ≈ 3.0M；~1/3 处撞 `SIMULATION_EVENT_LIMIT` |
| 3 | 模拟时长 | 4b 池串行 ~157 行 × ~100–117 s/行 ≈ 1.6–1.9 万模拟秒，远超任务窗口 | 实测行成本 ~100 s（26K in/2.5K out）；54 行子集 makespan 1633 s 线性外推 |

墙 1、2 是硬墙（适配器常量/目录精度/抢占策略）；墙 3 是软墙（时长窗口本方可调，
但单独调大无用——墙 1/2 仍在）。三堵墙的杠杆都在模拟器侧，见文末建议。

## 复现环境

- 请求由本方 lab 按 `protocol-v1.20` profile 会话生成（`request_bytes`，已过
  `RunRequest` strict 校验与合作方 `agent_contract` 校验），HTTP POST 到
  `python -m mlsys_sim.agent_service --port 8899`（in-tree 1.24.0）；
  事件取证用 `mlsys_sim.dag.simulate_dag(detailed_events=True)` 直接跑同一 pool 构造。
- 基线策略（会话副本）：`qwen3-4b` ×1（gpu0，context 40960）+ `qwen3-0.6b` ×3
  （gpu1–3，context 32768），BF16/BF16；负载 604 行（613 行冻结轨迹经披露式
  drop+clamp 适配：删 9 行超目录容量、2 行输出 clamp 到 8192；源轨迹零改动）。
- 负载规模：604 行；input 合计 14,063,160 token；output target 合计 1,013,508 token；
  4b 档 157 行（26%），单行 max in+out 40,898。

## 墙 1：KV 容量死锁（preemption=none + 共享 max_concurrency）

**现象**（util 0.95、max_concurrency 2、4b×1 副本，实测）：引擎在模拟时刻
219,802 ms 停机，`error_code=MEMORY_NO_PROGRESS`。4b 池事件序列：

```
46,982 ms  REQUEST_ARRIVAL s007-c3 (in 25,936 / out 3,060)
47,244 ms  REQUEST_ARRIVAL s005-c3 (in 25,823 / out 1,248)
72,748 ms  MEMORY_WAIT s005-c3  KV_CAPACITY_EXCEEDED   ← 解码步放不下
73,312 ms  MEMORY_WAIT s007-c3  KV_CAPACITY_EXCEEDED
           → 引擎停机（preemption="none"，无受害者可逐出）
           → 第 3 条 4b 行 s003-c3 在停机前未获得任何执行步
             （_can_activate 在槽位满时静默跳过，该行留在等待集）
           → DAG 级联：552 行 BLOCKED_DEPENDENCY / MODEL_POOL_UNAVAILABLE（91% 负载）
```

停机时 4b 池快照：`used_blocks 3280/3280, free_blocks 0`，
`kv_pool_reserved_bytes 7,738,490,880`，`kv_bytes_per_token 147,456`（4b，BF16，
2×36 层×8 KV 头×128 维×2 B）。两条 ~27K token 的行并存即 ~7.9 GB > 池容量；
单条最大行（40,898 token ≈ 6.0 GB）单独可容纳——**死锁是"并发对"问题，不是单行问题**。

**结构性耦合**：`serving.max_concurrency` 被适配器同时映射到每个 pool 的
`max_batch_size` 与 `max_active_requests`（`agent_adapter.py:123`），4b 与 0.6b
共享同一值。0.6b 池（14,590,148,608 B）的 KV 从不是瓶颈：最坏行对 ~7.0 GB、
甚至 4 条最坏行并存（~14.0 GB）都装得下；4b 池要求 conc=1 才安全。
一个共享旋钮无法同时满足两个 pool。引擎本身支持
preemption/swap（`engine.py:_preempt/_swap_victim`），但适配器钉死
`preemption="none"`（`agent_adapter.py:123`）；TP 被目录拒绝
（`UNCONFIRMED_TOPOLOGY`，`agent_adapter.py:102-104`）；KV 精度目录只有 BF16
（`agent_catalog.py:103-106,138`）。

**对照实验**（同一 54 行分层子集，util 0.95）：

| max_concurrency | 结果 |
|---|---|
| 1 | **54/54 完成**，makespan 1,633,074 ms，72,471 事件，13 s 墙钟 |
| 2 | 213,211 ms 停机，28/54 完成，同样的 4b 行对死锁 + 级联 |

90 行前缀子集（conc 1）同样 90/90 完成、759 s——conc=1 在小子集上稳定可行。
但全量 604 行在 conc=1 下撞墙 2（见下），所以 conc=1 不是全量负载的出路。

## 墙 2：事件上限（MAX_AGENT_EVENTS = 1,000,000）

`agent_adapter.py:25` 钉死 `MAX_AGENT_EVENTS = 1_000_000`（每 pool 引擎）。
batch=1（conc=1，唯一避开墙 1 的配置）时每个输出 token 产生 ~3 个事件
（STEP_START / STEP_COMPLETE / TOKEN_READY；实测 90 行前缀 4b 池：
12,907 token → 38,733 事件 ≈ 3.0/token）。全量 1,013,508 输出 token →
**~3.0M 事件，在 ~333K token（约 1/3 负载）处撞 `SIMULATION_EVENT_LIMIT`**。
高并发下 batch 合并事件（conc 16 实测 3600 s 内未撞上限），但高并发先撞墙 1。
两堵墙互相封死：能跑完事件数的并发跑不过 KV，跑得动 KV 的并发跑不完事件数。

## 墙 3：模拟时长（软墙，但单独无解）

实测 4b 行成本：s003-c3（26,214 in / 2,529 out）到达至完成 ~100 s；90 行前缀
4b 池 6 行最后完成于 703.9 s ≈ 117 s/行（含争用）。全量 4b 档 157 行在 conc=1、
单副本下串行 ≈ **15,700–18,400 模拟秒**。0.6b 池不是瓶颈：90 行前缀实测
~27 s/行（3 副本摊薄），全量 447 行 ≈ 4,000 模拟秒。
makespan ≈ max ≈ 1.6–1.9 万模拟秒，而任务窗口 `duration_s=3600`
（`max_simulated_ms=3.6M`）。墙 3 本方可调（加大窗口），但调大后仍撞墙 1/2，
故列为软墙。HTTP 服务的 `MAX_AGENT_WALL_S=1800` 不是绑定约束
（实测模拟:墙钟比 ~30–125:1，1.6 万模拟秒 ≈ 130–550 s 墙钟）。

## 本方已做的适配（均已披露，源轨迹与合作方契约零改动）

- 会话副本（`prepare()`，仅 exercise 工作区）：删 9+1 行超目录容量行
  （`input + min(output, 8192) > 40960`；已验证封闭集合——无幸存行依赖被删行，
  零重连）、2 行输出 clamp 到契约上限 8192、baseline context clamp 到 40960；
  profile meta 与 GUIDE.md 披露全部计数。
- 适配后契约层全通过：604/291 行全部过 `agent_contract` 校验，
  max in+out 40,898 ≤ 40,960。
- **未做**（按本方决定）：不为绕开引擎墙而子采样负载；9.3 模拟器 profile
  exercise 暂缓发布。fixture 教学轨（本地 mock 后端）使用全量 604/291 行，
  不受本报告影响。

## 建议杠杆（模拟器侧，按性价比排序）

1. **事件预算参数化**：`MAX_AGENT_EVENTS` 改为每请求可传（或提到 ≥4M），
   或在目录文档给出"16GB BF16 下可完成的最大输出 token 数"。落地方可直接
   解锁 conc=1 全量执行（配合本方加大 duration 窗口）。
2. **适配器暴露抢占/换出策略**：引擎已支持 preemption/swap；`preemption="none"`
   钉死使 2 行 KV 对撞升级为全局停机。行级回压（blocked 等待而非 stop）或
   可配置的 swap 策略能让 conc≥2 可探索，也是最有教学价值的一档（学生能观察
   16GB  envelope 下的抢占代价）。
3. **目录增加 FP8 KV 精度**：kv/token 减半后两条 27K 4b 行 ≈3.9 GB < 7.74 GB 池，
   conc=2 在 16GB 上自然可行；与墙 1 的教学叙事（精度换容量）直接契合。
4. **确认 4b 的 TP 拓扑**：当前 `UNCONFIRMED_TOPOLOGY` 拒绝；多卡 4b 池可
   同时抬高单行上限与并发对上限。
5. **文档化 16GB-BF16 envelope 的可调度边界**：单池最坏常驻上下文
   （~52K token @3280 blocks）、并发行对上限、以及"超界负载的预期失败形态"
   （当前是 MEMORY_NO_PROGRESS 全局停机 + 级联 blocked，学生难以归因）。

## 影响与复跑条件

- 本方 9.3 模拟器 profile exercise（`protocol-v1.20/v1.21`）暂缓发布；
  相关验收测试保持红列，作为本报告的事实记录。
- 9.1/9.2 与 fixture 教学轨不受影响。

**红列清单**（2026-12-06，`pytest tests/test_simulator_backend.py tests/test_jobs.py
tests/test_web_views.py`，PYTHONPATH 含 in-tree simulator；web_views 修复后 5 failed / 77 passed）：

| 测试 | 失败形态 | 对应墙 |
| --- | --- | --- |
| `test_simulator_backend.py::test_profile_worker_preserves_http_evidence_and_unknown_metrics[9.3-10]` | run=failed（录制证据仍是旧 10 行样本，与 604 行会话副本不匹配；重录成功证据以全量可完成为前提） | 全部（前置） |
| `test_simulator_backend.py::test_inprocess_runs_the_real_in_tree_simulator[9.3]` | run=timed_out（3600 s 截止） | 墙 3 |
| `test_jobs.py::test_rtx5080_profile_covers_every_task[9.3-rtx5080_x4]` | evaluate status=timed_out | 墙 3（conc16 高并发下先撞截止） |
| `test_jobs.py::test_sweep_reproduces_the_rtx5080_reference` | sweep 无可行点 → best=None | 墙 1/2/3 |
| `test_jobs.py::test_development_resamples_cover_the_other_tasks[9.3]` | resample run=failed | 墙 1 |

已转绿：`test_unreleased_dag_rows_have_no_fabricated_timeline`、
`test_templates_describe_the_exercise[9.3]`（ctx clamp 修复后）；
`test_every_view_reads_without_changing_anything[9.3]`（fixture 轨，原失败是测试钉死
旧样本根节点 ID "plan"，已改为"链根 = 无依赖请求"的不变量，28/28 绿，与引擎墙无关）。
复跑条件满足后上述红列应全部恢复。
- **复跑条件**：杠杆 1（或 2/3 任一）落地后，本方 drop+clamp 会话副本即可直接
  重跑——无需改负载；本方随后重生成教师参考与 HTTP 证据、恢复红列测试。
  复现命令与请求构造见附录。

## 附录：复现要点

```bash
# 1) 起 in-tree 服务（lab 仓库外，simulator 包目录）
PYTHONPATH=packages/simulator python -m mlsys_sim.agent_service --port 8899

# 2) 构造请求：lab 侧按 protocol-v1.20 profile 建会话工作区，
#    Course.ensure("mlsys", simulator_profile="protocol-v1.20") → 9.3 会话 →
#    Lab.make_spec(baseline, seed=42, 0, "development") →
#    simulator_backend.request_bytes(ws, spec, id, config["simulator_service"])
#    （604 行；strategy 即上文基线；evaluation.duration_s=3600, timeout_s=1800）

# 3) POST /v1/simulate → 200；util 0.8/conc 16 基线实测：
#    run=timed_out(simulation_limit)，completed 313，failed 25
#    （MEMORY_NO_PROGRESS ×22，KV_CAPACITY_EXCEEDED ×3），blocked 236。
#    改 serving.gpu_memory_utilization=0.95 / max_concurrency=2 →
#    219,802 ms 停机（墙 1 事件序列见上）。

# 4) 事件取证（无 HTTP，直接引擎）：
#    agent_adapter._device_map/_pool 构造 pools → dag.simulate_dag(...,
#    detailed_events=True) → result["events"] 按 model_id 过滤。
```

关键常量出处（in-tree 1.24.0）：`agent_adapter.py:22-25`
（`MAX_AGENT_BODY_BYTES`/`MAX_AGENT_WALL_S`/`MAX_AGENT_EVENTS`）、
`agent_adapter.py:102-104`（TP 拒绝）、`agent_adapter.py:123`
（`preemption="none"`、`max_batch_size=max_active_requests=max_concurrency`）、
`agent_catalog.py:103-106`（BF16-only）、`agent_catalog.py` `MAX_CONTEXT_TOKENS=40960`。
上述常量在 1.20–1.24 线内未见变更意图说明；本报告只对实测的 1.24.0 负责。