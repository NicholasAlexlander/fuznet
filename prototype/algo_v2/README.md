# Algorithm v2 prototype

Status: iteration 6, review only.  
Branch: `design/algo-v2`.  
The prototype is also wired into the experiment runner as
`--sequence-mode skeleton-random-v2`; existing modes are unchanged.

## 1. 目标与边界

这一版只改**序列生成**，不改验证流程、工具链和网表生成：

- 骨架结构保持不变：一条 `place_design`、一条主 `route_design`，place 在前 route 在后。
- 参数池沿用当前 `run_variants.py` 的小参数池。
- 改动集中在四层：
  1. 三阶段动作数：上限翻倍，扁正态分布。
  2. 覆盖率：所有合法阶段动作 + 布局/布线锚点参数至少出现一次。
  3. 专业性：特征相关参数在覆盖阶段优先，之后 3× 权重。
  4. 相似度：与历史序列匹配度过高的候选重抽；重试用尽后接受最低相似度。

`fixed` 算法不改，继续作为随机基线。

## 2. 已确认的设计选择

| 项 | 选择 |
|---|---|
| 相似度阈值 | **0.90**（只拒绝非常像的序列） |
| 相似度重试 | 20 次；用尽后接受最低相似度 |
| 专业性语义 | 覆盖阶段至少一次；之后 3× 权重 |
| 覆盖率停止 | 默认关闭；只结束覆盖阶段 |
| 覆盖范围 | **所有合法动作**；布局/布线锚点参数也纳入 |
| 长度 sigma | **0.75L** |
| 交付形式 | 独立原型 + 设计文档；不改现有代码 |
| `fixed` | 不改 |

## 3. 三阶段长度分布

原上限：

| 阶段 | L | 新上限 2L |
|---|---:|---:|
| 布局前 | 7 | 14 |
| 布局后布线前 | 8 | 16 |
| 布线后 | 4 | 8 |

`[0, 2L]` 上的截断离散正态：

```text
mean  = L / 2
sigma = 0.75 * L
P(k) ∝ exp(-0.5 * ((k - mean) / sigma)^2),  k = 0..2L
```

`sigma = 0.75L` 时中心概率约为均匀分布的 1.5 倍，均值约为：

- L=7：5.26
- L=8：6.03
- L=4：2.94

覆盖阶段为了补未覆盖项，动作数可能临时大于采样长度；随机阶段严格使用该分布。

## 4. 覆盖

### 4.1 覆盖宇宙

每个网表单独维护覆盖表，包含：

- 布局前阶段：28 个动作（22 个 `opt_design` 显式参数 + 6 种功耗范围）
- 中段：23 个动作（3 个后置逻辑 + 6 种功耗 + 1 个 `place_post` + 13 个布局后物理优化）
- 布线后：17 个动作（3 个后置逻辑 + 10 个布线后物理优化 + 4 个布线动作）
- 布局锚点：9 个参数项
  - `-no_psip`、`-no_bufg_opt`、`-no_timing_driven`
  - `-clock_vtree_type` 的 3 个取值
  - `-net_delay_weight` 的 3 个取值
- 布线锚点：3 个参数项
  - `-no_timing_driven`、`-tns_cleanup`、`-no_psir`

布局/布线锚点按**参数项**覆盖，不要求覆盖所有组合。自动插入的 `repair` / `reroute_cleanup` 属于结构辅助动作，不计入覆盖表。

### 4.2 覆盖阶段

- 每个阶段优先取未覆盖动作，专业性必选项排在最前。
- 每个阶段最多取 `2L` 个未覆盖动作；不足时用加权随机动作填充到采样长度。
- 布局锚点优先覆盖未覆盖的 `no_*` 组合，然后分别覆盖 clock/net 的各个取值。
- 布线锚点优先覆盖未覆盖的 timing 和 `-no_psir`。
- 当所有项计数 ≥1，标记 `coverage_complete`。

当前池子下，覆盖大约需要 7 条计划：

1. 覆盖全部 `no_*`、`-no_timing_driven`、`-no_psir` 以及大部分阶段动作；
2. 覆盖 3 个 `-clock_vtree_type` 取值；
3. 覆盖 3 个 `-net_delay_weight` 取值。

### 4.3 覆盖停止

- 默认 `coverage_stop=False`：覆盖完成只结束覆盖阶段，之后继续随机生成，直到条数/时间预算。
- `coverage_stop=True`：覆盖完成后整个网表停止，仅作为可选实验模式。

## 5. 专业性

静态特征来自 `case.json` 的 `features` 和 `primitive_counts`：

```text
has_carry, has_muxf, has_srl, has_dsp, has_bram,
lut_count, reg_count, max_fanout
```

`max_fanout` 当前 case.json 没有，留作后续从 DCP/网表计算；默认 0，相关规则不生效。

### 5.1 必选项（覆盖阶段至少一次，之后 3×）

| 特征 | 必选参数 | 阶段 |
|---|---|---|
| CARRY4 > 0 | `opt_design -carry_remap` | 布局前 |
| MUXF5/6/7/8 > 0 | `opt_design -muxf_remap` | 布局前 |
| SRL* > 0 | `opt_design -shift_register_opt`、一种 `-srl_remap_modes` | 布局前 |
| DSP48E1 > 0 | `opt_design -dsp_register_opt` | 布局前 |
| RAMB* > 0 | `opt_design -bram_power_opt`、`phys_opt_design -bram_register_opt`、`-bram_enable_opt` | 布局前 / 中段 |

### 5.2 加权项（2× 或 3×）

| 特征 | 加权参数 |
|---|---|
| SRL | `phys_opt_design -shift_register_opt` 2× |
| DSP | `phys_opt_design -dsp_register_opt` 2× |
| LUT ≥ 8 | `-remap`、`-aggressive_remap`、`-resynth_remap`、`-resynth_area` 2× |
| 寄存器 ≥ 8 | `-control_set_merge`、`-merge_equivalent_drivers` 2×；`phys_opt_design -retime` 2× |
| 高扇出 | `-hier_fanout_limit 512` 3×；`phys_opt_design -fanout_opt` 3× |

## 6. 相似度控制

候选计划与**当前网表的历史计划**比较，取最大相似度。

```text
items = 按实际顺序排列的动作 key（功耗动作算一个 key，不展开三条 Tcl）

jaccard = 多重集 Jaccard(items_a, items_b)
order   = LCS(items_a, items_b) / max(len(a), len(b))
length  = 1 - |len(a) - len(b)| / max(len(a), len(b))

similarity = 0.6 * jaccard + 0.3 * order + 0.1 * length
```

- `similarity >= 0.90`：拒绝并重抽。
- 最多重抽 20 次；全部超过阈值时接受最低相似度，并记录 `accepted_least_similar`。
- 覆盖计划不做相似度过滤，因为它们本来就按覆盖块构造；随机阶段才过滤。
- 精确重复也会被 0.90 阈值挡住（相似度 1.0）。

### 6.1 在线反馈（iteration 3）

生成不再是“先生成 80 条再跑”，而是“生成一条、跑一条、反馈一条”。

每条验证结果转成 `Outcome`：

```text
status        simulation_pass / miter_counterexample_candidate / implementation_error
mismatch      (cycle, triggered wires) 或 None
export_hash   规范化 impl.v 的哈希
crash         是否是 Vivado 段错误/异常终止
```

生成器新增两个入口：

- `record_known_group(outcome)`：把 `original` / `explicit-default` 对照命中的组记为已知组；
- `record_outcome(plan, outcome)`：根据变体结果更新权重。

规则：

| 结果 | 处理 |
|---|---|
| 已知组重复命中 | 降低该计划所有动作的权重（0.5×），缩短后续长度（`length_scale -= 0.05`） |
| 新功能组 | 记录组；给该计划动作一个小幅 boost（1.5×），长度略增（`length_scale += 0.1`） |
| 工具崩溃 | 记录 `crashes`；惩罚该计划动作，缩短长度 |
| 通过 | 只计数，不改变权重 |

`length_scale` 限制在 `0.7–1.25`，作用于三阶段的采样长度。boost 在每个计划生成后衰减
一半，避免长期偏向同一条序列。`-carry_remap` 这类被反复确认的参数会从 3× 权重逐步
降到 1× 以下。

运行器在 `scripts/run_variants.py` 中改成惰性生成：每次拿到一条结果、调用
`record_outcome` 后才生成下一条。断点续跑时，已经缓存的 `result.json` 会重新喂回
`record_outcome` / `record_known_group`，保证续跑后的反馈状态和原运行一致。

序列相似度 0.90 仍保留为近似重复的兜底；主要去重已经改成**结果组**
（cycle + wires），不再主要依赖动作序列相似度。

### 6.2 饱和停止与因果退役（iteration 4）

iteration 3 的烟测显示：a9 在 30 条里已经没有新组，却继续跑到 80；a8 的输入级组
也会反复命中。iteration 4 增加三个预算控制：

1. **饱和停止**
   - 覆盖完成 + 至少一个已知组 + 连续若干条没有新组 → 停止该网表。
   - 普通网表窗口 20 条；对照命中的输入级网表窗口 12 条。
   - 覆盖计划不计入窗口，只统计覆盖完成后的随机计划。
   - 停止时写 `variants/<run>/v2-stop.json`，试点调度器据此跳过已完成任务。

2. **对照命中的输入级策略**
   - `original` / `explicit-default` 命中的组通过 `record_known_group` 写入；
   - 设置 `controls_hit=True`，该网表使用更短的停止窗口；
   - 这样 a8 只需找到额外的 cycle-3 组，然后很快停止。

3. **已知因果动作退役**
   - 同一动作在已知组重复命中中出现 `retire_after=3` 次后，权重降到
     `retired_weight=0.02`；
   - 保留极小探索概率，不再关闭该动作；
   - a9 的 `-carry_remap` 退役后，后续命中从 12 条降到 3 条。

iteration 4 烟测（a9/a8，v2，最多 80 条）：

| 案例 | 停止 | 命中 | known repeats | new groups | crashes |
|---|---:|---:|---:|---:|---:|
| a9 | 27（7 覆盖 + 20 随机） | 3 | 2 | 1 | 0 |
| a8 | 19（7 覆盖 + 12 随机） | 10 | 9 | 1 | 0 |

对比 iteration 2/3：a9 从 32/80、12/80 降到 3/27；a8 从 60/80、45/80 降到 10/19。
唯一功能组没有增加，但已知重复占用的预算大幅下降。

### 6.3 特征 × 参数覆盖（iteration 5）

iteration 4 的结果和单参数复现说明：功能 Bug 主要来自参数本身。因此覆盖从
“每个网表把所有合法动作跑一遍”改为两层：

1. **优先覆盖：特征 × 参数**
   - 只把当前网表特征相关、或本身是通用改写的参数放进 priority 集合；
   - 例如 CARRY4 → `-carry_remap`，MUXF → `-muxf_remap`，SRL →
     `-shift_register_opt` / `-srl_remap_modes`，DSP → `-dsp_register_opt`，
     BRAM → `-bram_*` / `-memory_opt`，寄存器 → `-control_set_merge` /
     `-merge_equivalent_drivers` / `-resynth_seq_area`，LUT →
     `-remap` / `-aggressive_remap` / `-resynth_*`；
   - `-retarget`、`-propconst`、`-sweep`、通用物理优化和布线动作也属于优先层；
   - 优先层通常 1–2 条计划完成。

2. **全覆盖：所有合法动作 + 锚点**
   - 只在优先层完成后、且当前网表**还没有已知组**时执行；
   - 一旦对照或变体已经产生已知组，就跳过这个低价值全覆盖，直接进入随机/饱和；
   - 这样无命中网表仍然满足“所有合法动作覆盖”，已知饱和网表不再把预算花在
     空操作和锚点上。

饱和停止的条件也从“全覆盖完成”改为“优先覆盖完成 + 已知组 + 窗口”。summary 同时
报告 `coverage@`（优先覆盖完成位置）和 `full cov@`（全覆盖完成位置）。

iteration 5 烟测（a9/a8，v2，最多 80 条）：

| 案例 | 停止 | priority@ | full@ | 命中 | known rep | new groups | crashes | impl errors |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| a9 | 23 | 3 | - | 4 | 3 | 1 | 0 | 0 |
| a8 | 24 | 3 | - | 9 | 8 | 1 | 0 | 1 |

- 优先覆盖 3 条完成；已知输入跳过了剩余 17/22 项全覆盖。
- a9 比 iteration 4 更早停（27 → 23），a8 略晚（19 → 24），因为 cycle-3 新组出现得更晚。
- 原始命中没有明显增加，唯一功能组没有变化。
- a8 的 1 条实现失败是 variant-021：布线后 `phys_opt_design -critical_cell_opt` 留下
  incomplete/erroneous routing，下一条 `-routing_opt` 前的检查中止。它不是崩溃、也不是
  功能差异，是状态依赖的实现失败；当前 repair 规则只覆盖布线后的 `opt_design`。

### 6.4 A+B+C：稳定性、归因、campaign 覆盖（iteration 6）

iteration 6 把之前汇总的三批改动一起落实。

**A. 稳定性与失败分类**

- 布线后的每个 `physical_post` 动作后，Tcl 检查 `ROUTED_FULLY / ERRORS_IN_ROUTES`；
  如果出错，先执行 `route_design -no_timing_driven -no_psir` 补线，再检查；
  仍失败才中止。补线后保存 `stages/<label>_repair.*`。
- `result.json` 增加 `failure_kind`：
  `tool_crash` / `routing_incomplete` / `timeout` / `tool_error` / `null`。
- v2 反馈按类型处理：路由失败只缩短长度、不退役参数；超时同理；崩溃才退役上下文。

**B. 特征与归因**

- 从 `fuzzed_netlist.json` 提取：
  - CARRY4 的 `CI` 是否非常量、`CO/O` 是否可观察；
  - max fanout；
  - LUT/寄存器/SRL/DSP/BRAM/MUXF/BUFG 计数。
- `-carry_remap` 的 must/priority 现在要求“CARRY4 的 CI 非常量且输出可观察”；
  CI 常量的 CARRY4 不再强制这个参数。
- 优先覆盖拆成 **tier0（特征/must 动作）** 和 **tier1（通用改写/物理动作）**；
  tier0 先覆盖，tier1 后覆盖。
- 因果退役只统计 tier0 动作，且每个已知组最多退役 5 个动作。
- 新增单参数探针：命中新组后，对计划中的 pre-place tier0 动作单独跑原始输入；
  能复现同一 `(cycle, wires)` → `root_cause=<action key>`；
  `record_outcome` 按 root cause 合并同一根因的多个输出组。
- v2 统计增加 `known_root_repeats`；stop/progress 记录 `known_root_causes`。

**C. Campaign 覆盖与报告**

- `v2-progress.json` 导出 `coverage_counts`、`full_keys`、tier0/tier1 keys/remaining、
  features、known root causes、retired actions。
- `run_pilot.py` 汇总 `feature-coverage.json`：
  - 特征 × 参数的 expected/covered/missing；
  - 所有合法动作的 campaign 覆盖率；
  - root cause 的跨案例汇总。
- 饱和停止仍用优先覆盖（tier0+tier1）+ 已知组 + 窗口；已知输入跳过全覆盖。

iteration 6 烟测（a9/a8，v2，最多 80 条；routing 误判修复后）：

| 案例 | 停止 | priority@ | full@ | 命中 | known rep | new groups | crash | routing | impl errors | root |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| a9 | 24 | 4 | - | 2 | 1 | 1 | 0 | 0 | 0 | carry_remap |
| a8 | 20 | 5 | - | 10 | 9 | 1 | 1 | 0 | 1 | carry_remap |

- tier0/tier1 都在 priority@ 完成；已知输入跳过剩余 16/20 项全覆盖。
- 单参数探针：a8 一次命中 carry_remap；a9 依次试了 srl/shift/carry/muxf，carry 复现同一组。
- 特征覆盖矩阵：所有 expected 特征×参数都已覆盖；full legal 66/80，缺的 14 项是已知输入主动跳过的空操作/锚点。
- a8 的 1 条 tool_crash 是 variant-017（returncode 139），不是 routing；补线规则没有覆盖崩溃，崩溃仍单独分类。
- 失败分类修复后，不再把 Tcl 回显的检查文本当成 routing failure。
- 用 iteration 5 的 a8 `variant-021` 原序列重新生成 Tcl 复跑：条件补线实际执行，
  最终 0 routing errors、`VARIANT_COMPLETE`。目录：
  `labs/analysis-reroute-fix-20261128/a8-variant-021-physical-repair/`。

## 7. 生成流程

```text
每个网表：
  1. features_from_case(case.json)
  2. 先跑 original / explicit-default 对照
     命中的 cycle + wires 记为 known_groups
  3. 覆盖阶段:
        tier0：特征/must 动作
        tier1：通用改写/物理动作
        如果没有已知组：再执行所有合法动作 + 锚点的全覆盖
        如果已经有已知组：跳过全覆盖，直接进入随机阶段
        记录覆盖
        每条结果喂回 record_outcome
  4. 在线阶段:
        每条前检查 should_stop（饱和 / 覆盖停止）
        采样扁正态长度（受 length_scale 影响）
        加权采样三阶段动作（已有已知组惩罚、退役）
        采样布局/布线锚点
        插入 repair / reroute_cleanup
        布线后 physical_post 后必要时补线
        相似度过滤
        命中新组 → 单参数探针 → root_cause
        跑完一条 → record_outcome → 再生成下一条
        should_stop 为真 → 写 v2-stop.json，结束该网表
  5. 输出统计 + v2-progress + campaign feature/root coverage
```

`coverage_stop=True` 时覆盖完成后停止；默认关闭。

## 8. 代码结构

```text
prototype/algo_v2/
├── __init__.py
├── generator.py          # 独立原型，可运行、可测试
├── test_generator.py     # 30 项离线测试
├── offline_validation.py # 与现有 generate_tcl 对接的离线验证
├── VALIDATION.md         # iteration 2 的 8 案例验证结果
└── README.md             # 本文档
```

运行器集成：

```text
scripts/run_variants.py  --sequence-mode skeleton-random-v2
scripts/run_pilot.py     fixed / skeleton / v2 三组试点调度
```

主要类：

- `Action`：一个参数动作，包含 key、Tcl 命令、阶段。
- `Plan`：pre / place / mid / route / post 五段；post 含自动 repair/cleanup。
- `CoverageTracker`：覆盖宇宙、计数、剩余项。
- `FeaturePolicy`：必选项和加权项。
- `Generator`：覆盖阶段、随机阶段、相似度过滤、统计。

运行：

```bash
python3 prototype/algo_v2/generator.py --plans 12
python3 prototype/algo_v2/generator.py --case labs/.../case.json --plans 12
python3 prototype/algo_v2/test_generator.py -v
```

## 9. 与现有流水线的集成计划（下一版再做）

1. 在 `run_case` 中读取 `case.json` 的 `features` 和 `primitive_counts`。
2. 新增 `--sequence-mode skeleton-random-v2`，生成 `Plan`，转换成现有 `stages` 字典。
3. 保留现有 `generate_tcl`、阶段快照、状态检查、`repair`/`reroute_cleanup` 规则。
4. 在 `result.json` 增加：
   - `coverage_plans`、`coverage_remaining`、`coverage_complete`
   - `similarity_rejections`、`accepted_least_similar`、`last_similarity`
   - 实际阶段动作数和长度分布采样值
5. 保持 `fixed` 与旧 `skeleton-random` 不变，作为对照。

## 10. 限制与风险

- 优先层按当前网表的特征计算；跨网表的“特征×参数矩阵”还没有单独的汇总/去重，目前靠不同案例准备来覆盖。
- 已知组网表会跳过低价值全覆盖；无命中网表仍执行全覆盖。因此“所有合法动作覆盖”在饱和网表上不保证。
- 锚点/空操作参数仍属于全覆盖层，但不再占用优先层的 1–2 条计划。
- 优先层实际用了 3 条而不是 1–2 条；priority 集合的大小仍受三阶段上限约束。
- iteration 6 已给布线后的 `phys_opt_design` 加条件补线，但补线会改变时序/布线状态，
  需要在后续阶段重新检查。
- 单参数探针目前只覆盖 pre-place 的 tier0 动作；mid/post 命中仍归类为 state/unknown。
- a9 烟测依次探了 srl/shift/carry/muxf 四个动作；探针顺序还可以按 CI/特征进一步优化。
- 探针耗时没有计入 `tool_seconds`，正式比较工具时间时需要补上。
- 已知重复组会映射到已记录的 root cause，但 root cause 仍是动作 key，不是最小化指纹。
- 布线后补线规则处理 routing error，不处理 segfault；a8 的 tool_crash 仍会单独出现。
- `max_fanout` 用网表端口出现次数近似，`has_carry_observable` 用输出网络是否出现多次判断；
  都是启发式，需要在真实 DCP 上复核。
- `feature-coverage.json` 是 campaign 报告，还没有反过来调度“下一份网表选什么特征”；
  下一步才能做主动矩阵调度。
- root cause 目前是动作 key，不是最小化指纹；跨案例相同动作会合并，但仍需最小化确认。
- 锚点覆盖仍按参数项，不覆盖所有合法组合；例如 `-clock_vtree_type` 与 `-no_psip` 的组合不在覆盖表里。
- 特征规则本身仍是静态的；iteration 3 通过结果反馈做衰减，但还没有“CARRY4 的 CI 非常量”这类结构条件。
- 饱和停止可能错过很晚才出现的新组；20/12 条窗口是经验值，需要更多案例验证。
- 因果退役按“动作在已知重复计划中的出现次数”统计，比较粗；a8 的输入级 Bug 会让 25 个动作一起退役，后续应收窄到高频因果动作或 must/feature 动作。
- 序列相似度 0.90 仍作为近似重复的兜底；主要去重已改为结果组（cycle + wires）。
- v2 统计里有 `crashes`，但试点汇总的 `implementation_errors` 仍包含崩溃；正式实验需要把 rare/crash 与功能 Bug 分开。
- `fixed` 不改，因此 A/B 比较时应明确收益来自长度、覆盖、专业性还是算法结构。
- 这轮试点显示原始命中数会被已知 `-carry_remap` 饱和；正式比较必须按结果组/根因去重。

## 11. 迭代约定

- 分支：`design/algo-v2`
- 每次迭代在 `README.md` 顶部更新 `iteration N`，并单独提交。
- 后续可以按 `design/algo-v2.1`、`design/algo-v2.2` 建分支，或在同一分支上打 tag。
- 原型通过测试后再接入 `scripts/run_variants.py`；接入前不修改现有实验代码。

## 12. 迭代记录

- **Iteration 1 (2026-11-28)**：独立生成器、覆盖、专业性、相似度、长度分布；12 项测试。
- **Iteration 2 (2026-11-29)**：增加 `Plan.to_stages()`，与现有 `generate_tcl()` 对接；在 8 个 ladder 案例上生成 1024 条计划，0 个 Tcl 错误，覆盖全部合法动作和锚点参数，7 条计划完成覆盖。详见 [VALIDATION.md](VALIDATION.md)。
- **Iteration 3 (2026-11-29)**：加入在线反馈、已知组惩罚、新组 boost、崩溃惩罚、长度自适应、对照组种子，以及断点续跑时的缓存结果回放；运行器支持 `--sequence-mode skeleton-random-v2`。18 项原型测试通过；在线/续跑烟测通过。
- **Iteration 4 (2026-11-29)**：加入饱和停止、对照命中短窗口、已知因果动作退役；a9 在 27 条停止、命中降到 3；a8 在 19 条停止、命中降到 10。20 项原型测试通过。
- **Iteration 5 (2026-11-29)**：覆盖改成“特征 × 参数优先”；优先层 3 条完成；已知组网表跳过全覆盖；饱和停止改用优先覆盖条件。23 项原型测试通过。
- **Iteration 6 (2026-11-29)**：A+B+C 一起落地——布线后 `phys_opt_design` 条件补线、`failure_kind` 分类、从网表提取 CI/observable/fanout、tier0/tier1 覆盖、退役收窄、单参数探针与 root cause、campaign 特征/根因覆盖报告。30 项原型测试通过。烟测 a9 24 条/2 命中、a8 20 条/10 命中，root 都归到 `pre:opt_design -carry_remap`；routing 误判已修复；a8 仍有 1 条 tool_crash。
