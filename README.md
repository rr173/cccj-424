# 社区陶艺工坊 · 双色订样协调模拟

多家社区陶艺工坊各自维护**本地成品色卡与价格**，互不共享数据库。一个订样申请
指定两种颜色（本模拟为 `蓝 blue` 与 `白 white`），任意工坊可供其中一色、允许
分家供货，每色最多取一片。协调服务在故障、抢片、改价、重放与崩溃恢复下，
仍必须满足“**两色一起承诺，否则都无外送承诺**”，并由一台独立持久的寄出
接收端确认两份色片都实际寄出后才能对客户完成。

本仓库是一个**纯 Python 标准库、可确定性复现、自带不变量校验**的完整模拟
系统：7 个剧本、24 个自动化测试；`demo` 一次运行共执行 **183 条检查**
（剧本专属 `S0-*…S6-*` 断言 + 基于落盘产物的 `V01–V16` 不变量），全部
通过（退出码 0）；独立 `verify` 子命令可对历史运行复算落盘不变量
（旧 6 剧本 85 条；含召回剧本的新运行根共 122 条，其中剧本6 37 条）。
`./run_demo.sh` 一键复现；`./run_recall_demo.sh` 单独复现釉料批次召回演示。

> **新增：釉料批次召回服务**（`pottery/recall.py` + 剧本6 `glaze_recall`）。
> 工坊登记釉料批次（原料 / 分装 / 混成，`工坊::批号` 复合身份、跨工坊引用、
> 来源登记后固定成图），每片可追溯色片绑定一个实际交接批次；运营按召回编号
> 指定问题批次，服务按来源图任意层闭包命中（多路径去重、未追溯不按颜色推断），
> 并以**独立寄出端 SQLite 实际落盘的确认结果**把已接收命中包裹分为
> 「已寄出，需通知客户」与「未寄出，已拦截」。召回生效后寄出端闸门拒绝命中
> 包裹的确认、晚到命中包裹落盘即拦截、生效后新登记衍生批同样受约束；
> 断链/重启可显示处理中，恢复后对账得出明确结果。详见
> [第 8 节](#8-釉料批次召回服务新增)。

---

## 1. 需求 → 实现 / 证据对照

| 需求（题面） | 实现位置 | 证据 |
|---|---|---|
| 工坊各自维护本地色卡与价格，不共享数据库 | `pottery/workshop.py`：每工坊独立状态目录 `ws_<id>/workshop_state.json` + `workshop_events.jsonl`；价格/库存/保留/报价全部本地持久化 | 各 `runs/demo-*/<剧本>/ws_*/` |
| 两指定颜色，任一工坊可供其一，允许分家；每色最多一片 | `coordinator.py::_evaluate_round` 对同轮报价做笛卡尔积组合，每色取 1 片；同店供两色也允许（代码通用） | `verifier.py V08` 重算最优组合 |
| 较低总价选组合，同价按工坊字典序 | `model.choose_best_combo`，键 `(总价, (各颜色工坊中文名 Unicode 码位序))`；`tests/test_core.py::TestLexicographicSelection` | 剧本3 `tie_lexicographic`（甲蓝1+丁白5 与 甲蓝1+乙白5 同为 6 → 选 **甲+丁**，因 `丁 U+4E01 < 乙 U+4E59`） |
| 报价锁定时刻必须存在过被承诺的同一个组合，不能拼接不同时间已失效低价 | 只采用同一 `round_id` 的报价；选定后对两家分别 `reserve`，**两份保留都成功并各自锁价**后才写 `locked_quote`（含共同区间），再对外承诺 | `verifier V05/V06/V08`；剧本2 `S2-03/04/08` 证明跨期假 4（甲旧价2 + 乙新价2）永不锁定、旧重放被拒 |
| 工坊可短时保留色片 | 保留租约 `hold_ttl`（逻辑 tick），到期 `sweep_expired` 自动释放，幂等 release/consume | `workshop.py`；剧本2 恢复后 `hold=released` |
| 可有数量门槛 | 色卡 `min_qty`；`reserve` 对 `qty < min_qty` 返回 `below_min_qty`，报价阶段即过滤（演员表中丙蓝起订 2 片，单片申请不可选） | 剧本1/2/4/5 中丙始终不入选；`V08` 重算一致 |
| 不允许全店停止定价 | 工坊对每个到达的 `quote_request` 必回 `quote_reply`；断链由总线层模拟，恢复后重发 | `verifier V11`（已投递报价请求 100% 有回复；阻断请求单独计数） |
| 本地顾客可随时买走最后一片 | `WorkshopActor.control_local_sale` 直接把可用片置 `sold_local`；可在保留请求投递前注入 | 剧本2 `S2-02`：丁白最后一片被本地顾客买走 → `reserve sold_out` → 释放甲片 → 换轮重试 |
| 已实际承诺的义务保留，不能因工坊后来涨价改写 | `reserve` 成功即把 `price_locked` 写入保留与交接清单；之后 `set_price` 只改色卡现价，不动保留；完成价/邮寄锁价始终是锁定值 | 剧本0 `S0-03/04`、剧本1 `S1-04`、剧本4 `S4-04`、`verifier V07` |
| 寄出服务是独立持久的模拟接收端 | `pottery/mailing.py`：独立 actor + 自有 SQLite `mailing/mail.db`（parcels/mail_events 表）；另有独立 OS 进程入口 `pottery/mailing_stdio.py`（JSON-lines/stdio） | `tests/test_mailing_process.py`：启动→收包裹→确认寄出→`terminate`→同目录重启→记录仍在；`verifier V12`；剧本4 中重启寄出端 |
| 两份色片都确认实际寄出才能对客户完成 | 协调器轮询 `mail_status`，仅当该单两色 parcel 均 `status=sent` 才 `COMPLETED` 并发完成结论 | `verifier V03`；各剧本 `S*-completed-*` |
| 整体事务未对外承诺时，故障恢复后两色可全不保留 | 协调器状态机在 `LOCKED`（锁证已落盘、`commit_lock` 未处理）处可崩溃；重启 `recover()` 见无 `promise` → 释放全部保留 → 终态 `ABORTED_NO_PROMISE` + 明确结论 | 剧本2 `S2-05/06`；`verifier V10` |
| 已对外承诺后的义务跨故障保留 | 重启见 `promise` → 凭持久化 dispatch 进度幂等重发 consume/mail-receive 并继续轮询 | 剧本4 `S4-02/03`（协调器+寄出端先后重启仍完成，总价 4） |
| 过程中可显示未决，不能把任一色单独作为已承诺发给顾客 | 客户视图 `customer_view`：`RECEIVED/QUOTING/RESERVING/LOCKED` 一律 `pending`；只有 `PROMISED`（双行明细齐备）才 `committed_both`；通知序列受检 | `verifier V02/V15`；剧本0/1 `S*-05` 断言通知序列恰为 `application_received → promised_both → completed` |
| 通信恢复后每个申请有明确结论 | 所有订单终态（COMPLETED / DECLINED / ABORTED_NO_PROMISE / FULFILLMENT_FAILED）均带中文 conclusion，并向客户发终态通知 | `verifier V01/V15` |
| 旧回复重复不得恢复已撤报价 | 信封带 `id/corr/round_id/replay`；协调器校验当前轮次与匹配条目，旧轮/旧 corr/重放一律 `reply_rejected` 落审计；总线支持 `replay` 注入 | 剧本2 `S2-04` 注入第一轮甲旧报价重放；`verifier V09` |
| 故障 + 价格逆转示例：甲蓝 2→8、乙白 8→2；报价 4 必须有真实共同区间并成功留下双片 | **剧本0** 按题例仅设甲/乙，错开逆转（乙 t=2 先 8→2，甲 t=6 后 2→8），协调器在重叠窗 `[2,6)` 内锁定 甲蓝2+乙白2=4，共同区间 `[2,82]`，双片保留→寄出→完成；**剧本2** 则把两次逆转设为同刻反向（低价窗不重叠），证明跨期拼接的假 4 被拒绝、崩溃恢复后全释放 | `overlap_quote4_literal` 与 `reversal_trap` 的 report.json / console.txt |
| 釉料批次以「工坊+批号」识别，可为原料或由已登记的一个/多个批次分装、混成；来源登记后固定；允许别家工坊批次 | `recall.py::RecallService.register_batch`：键 `ws::batch_no` 复合身份；来源引用必须已登记（`UnknownBatch`），同键不同来源重登记 `BatchConflict`，同定义幂等；来源图按“先源后衍”构造天然无环；CLI `recall register-batch --source ...` | 剧本6 `S6-01/02/03`；`tests/test_recall.py::RecallDomainTests` |
| 每片启用追溯色片绑定一个已登记批次，以实际交接片为准；任意层衍生命中；多路径只计一片；无用料记录保留未追溯、不按颜色推断 | `RecallService.bind_piece` + `WorkshopActor.attach_glaze` 镜像到色卡片；`_on_consume` 把 `glaze_batch` 带入包裹与 mail.db；`affected_closure` 集合闭包 + 报告按 parcel/piece 去重；无 `glaze_batch_key` 的包裹进 `untraced_parcels` | `S6-04/08/20/28/31`；`V14-recall-piece-binding-mirror`；领域单测 |
| 运营按召回编号指定问题批次并查询处置；同号重送同批只一次、同号换批拒绝 | `RecallService.issue_recall/activate_recall`；`cli recall issue/query`；召回单持久化于 `recall/recall_state.json` | `S6-09/11/12`；`test_cli_recall_id_conflict_exit_code` |
| 结果按包裹列出工坊、相关批次、订单、颜色、客户，分「已寄出，需通知客户」「未寄出，已拦截」；以寄出端实际落盘确认为准 | `RecallService.query_report/render_report` 直读 `mail.db`  parcels；`status=sent` → 通知桶，其余 → 拦截桶；客户名取协调器订单快照 `customer_name` | `S6-25/26/27/29`；`recall_report.json`；CLI `recall query` |
| 召回生效后命中片不能再确认寄出；晚到命中包裹拦截并列清单；生效后新登记衍生批同样受约束；干净来源照常寄出 | `MailingService` 新增 `recalls/recall_scopes` 表与 `confirm_sent` 闸门（`recall_blocked`）；`receive_parcel` 落盘即打 `recall_hold`；范围带版本同步、查询按当前图动态闭包；协调器见 `recall_hold` 转 `RECALL_INTERCEPTED` | `S6-13/14/15/16/18/22/23/24/30`；`V16`；独立进程测试 `MailingRecallGateProcessTests` |
| 召回/确认交错、断连或重启可显示处理中，恢复后有明确结果；寄出端独立持久 | 范围同步走总线 `recall_scope_sync(_reply)` + SQLite 持久；断链时 `sync_state=pending`，报告 `disposition_state=processing` 并列在途项；恢复 `RecallActor.reconcile` + 协调器重启补投；寄出端 kill/重启后闸门仍在 | `S6-19/21/22/24`；`tests/test_recall.py::test_recall_gate_persists_across_process_restart` |
| 召回不改原订单承诺与锁定价；被拦截片不算已寄出、未发齐订单不完成 | 新增终态 `RECALL_INTERCEPTED`（`model.OrderStatus`）；`_recall_intercept_order` 保留 `promise.total` 与各行锁价、发 `conclusion_recall_intercepted`；完成仍严格要求两包裹 `sent`；`V16` 断言拦截单不得 COMPLETED | `S6-17/23/30`；`V01/V15/V16` |

### 关于“报价 4”的两种时间结构（关键设计判断）

题例给出的两条价格轨迹若**同刻反向**发生（甲 `2→8` 与乙 `8→2` 在同一时刻），
则“甲的旧低价 2”与“乙的新低价 2”分属互不重叠的时间窗，任何 `4 = 2+2`
都不可能对应一个真实存在过的同组合承诺——这正是协调协议必须拒绝的
**跨期低价拼接**（剧本2 用重放攻击演示）。

而题面同时要求“报价 4 必须有真实共同可供区间且成功留下双片”，因此剧本0
把两次逆转编排为**错开**顺序：乙先降到 2（t=2），甲后涨到 8（t=6），
于是 t∈[2,6) 内甲蓝=2 且乙白=2，`(甲,蓝,2)+(乙,白,2)=4` 是同一轮询价、
同一 `commit_id`、两份重叠有效保留支撑的真实报价，系统在该窗口内成功
留下两片并完成寄出。两个剧本合起来同时证明了“真 4 必须有共同区间”和
“假 4（跨期拼接）必被拒”。此外剧本1 还用四家工坊给出另一条真实 4
（甲蓝2 + 丁白2）并演示锁定后逆转不改价。

---

## 2. 架构

```
                         模拟客户 RecordingCustomer
                                ▲  customer_notice（明确结论 / 召回通知）
                                │
   ┌────────────────────────────┴────────────────────────────┐
   │                    协调服务 CoordinatorActor             │
   │  申请受理/幂等 · 同轮报价 · 组合排序(总价,字典序)          │
   │  双片 reserve 原子锁证 · 对外承诺 · 履约轮询 · 恢复对账  │
   │  见 recall_hold → RECALL_INTERCEPTED（承诺/锁价不变）    │
   │  持久化：coordinator/coordinator_state.json + events.jsonl│
   └───┬───────────────┬──────────────────┬──────────────────┘
       │ quote/reserve/ │ consume 交接清单  │ mail_status / 轮询
       │ release        ▼                  ▼
       │      ┌──────────────────┐   ┌──────────────────────┐
       ├─────▶│ 工坊 甲 ws_jia   │   │ 寄出接收端 MailingActor│
       │      │ 蓝 价格/库存/保留 │   │  SQLite mail.db       │
       │      │ 片上 glaze_batch  │   │  received→sent 确认   │
       │      └──────────────────┘   │  recall_scopes 召回闸门│
       ├─────▶│ 工坊 乙 ws_yi  ...  │   └──────────────────────┘
       └─────▶│ 工坊 丙(门槛)/丁    │            ▲
              │ 各自独立状态目录     │            │ recall_scope_sync(v版本)
              └──────────────────┘             │
   ┌────────────────────────────────────────────┴──────────────┐
   │ 釉料批次召回服务 RecallActor（新增）                        │
   │ recall/recall_state.json + recall_events.jsonl             │
   │ 批次来源图(原料/分装/混成) · 单片绑定 · 召回编号幂等/冲突    │
   │ 任意层闭包 · 处置报告(以 mail.db 落盘 status 为准)         │
   │ CLI: pottery.cli recall register-batch/bind/issue/         │
   │      activate/sync/query/notify；独立进程寄出端 stdio     │
   └───────────────────────────────────────────────────────────┘
   所有消息经 Bus（messages.jsonl 全量审计），支持断链/延迟/重放/崩溃清队列
```

- **进程边界的真实性**：各 actor（客户、协调器、各工坊、寄出端、召回服务、
  剧本6 的邮政回执槽）共享同一个确定性消息总线（便于剧本精确
  注入故障与逐消息取证），但每个服务拥有**独立持久化目录与存储**
  （工坊/协调器/召回为原子 JSON 快照 + JSONL 审计；寄出端为 SQLite，
  召回范围也落在 mail.db 的 `recalls/recall_scopes` 表），
  重启即从磁盘重建。寄出端另外提供**真正的独立 OS 进程**入口
  `pottery/mailing_stdio.py`（支持 `recall_sync`），由测试以子进程
  kill/重启验证包裹、确认与召回闸门持久化。
- **确定性时钟** `Clock`（整数 tick）：剧本推进时间、安排超时/TTL/逆转
  时刻；不依赖真实 sleep，整套套件秒级跑完且可复现。

## 3. 协议时序（正常成功路径）

1. 客户 `submit(customer, [blue, white], idem_key)`；协调器幂等受理，
   订单 `RECEIVED → QUOTING`，向**全部登记工坊**发同一 `round_id` 的
   `quote_request`，并设定报价超时自消息。
2. 工坊按**当前本地色卡**回 `quote_reply`（含 quote_id、现价、库存、
   `min_qty`）；重复回复按 quote_id 去重。
3. 协调器收集齐（或超时按已收报价）后，过滤库存/门槛，枚举两色组合，
   按 `(总价, 工坊字典序)` 选最优，落 `round_candidates` 证据，进入
   `RESERVING`。
4. 对选中组合逐片发 `reserve_request`（带 `commit_id/idem_key/quote_id/
   expected_price/ttl`）。工坊校验 quote 仍有效且**现价未变**：
   - 成功：选一片可用色片，置 `held`，写入 `price_locked` 与到期 tick，
     回 `reserve_reply`；
   - 失败（`price_changed/sold_out/below_min_qty/unknown_quote`）：
     协调器释放本轮已保留片，`round_no+1` 重新询价（上限 8 轮），
     耗尽则 `DECLINED` 明确结论。
5. 两片保留都成功 → 生成 `locked_quote`（两行锁价、hold_id、
   `common_interval=[max(created), min(expires)]`），状态 `LOCKED` 落盘；
   随后投递 `commit_lock` 自消息（**崩溃窗口**）。
6. `commit_lock` 处理时创建持久 `promise`（双色双行、总价、锁证 id），
   状态 `PROMISED`，向客户发 `promised_both`（客户视图此时才是
   `committed_both`）。**此点之前对外无承诺，崩溃恢复可全释放。**
7. 对每片发 `consume_request`：工坊把保留置 `consumed`、色片置
   `dispatched`，返回确定性 `parcel_id=parcel-<order>-<color>` 的交接
   清单；协调器转 `mail_receive` 给寄出端（SQLite 幂等登记）。
8. 剧本中的“邮政模拟”对包裹调 `confirm_sent`（实际寄出确认，持久化）；
   协调器轮询 `mail_status`，两色均 `sent` → `COMPLETED`，发完成结论
   （含两包裹号与锁定价）。

**恢复矩阵**（`CoordinatorActor.recover`，重启时对所有非终态单执行）：

| 重启时持久状态 | 恢复动作 | 终态/后续 |
|---|---|---|
| 无 `promise`（RECEIVED/QUOTING/RESERVING/LOCKED） | 对所有已知 hold 发 release；记录结论 | `ABORTED_NO_PROMISE`（两色可全不保留）+ 客户明确结论；客户可另提新单 |
| 有 `promise`（PROMISED） | 幂等重发未完成的 consume/mail_receive，重新轮询 | 继续到 `COMPLETED`，锁定价不变 |

崩溃模拟会注销 actor 并清除总线中发往该 actor 的在途消息（等价进程死亡
丢失内存定时器/收件箱）；重放注入则复制历史信封并保留旧 `round_id`。

## 4. 剧本清单

运行 `python3 demo.py demo`（或 `./run_demo.sh`）依次执行：

| 剧本 | 覆盖的故障/机制 | 关键结果 |
|---|---|---|
| `overlap_quote4_literal` | 题例原样：甲蓝 2→8(t6)、乙白 8→2(t2) 错开逆转 | t=2 重叠窗锁定 **甲+乙=4**，共同区间 `[2,82]`，双片寄出完成，t6 涨价不改 2 元锁价 |
| `headline_quote4` | 四工坊比价、锁定后同时逆转、客户通知纪律 | 最优真实组合 **甲蓝2+丁白2=4**（次优甲+乙=10），完成 18 项剧本校验 |
| `reversal_trap` | 本地顾客抢丁片、换轮、价格同刻逆转、旧报价重放、**承诺前 kill 协调器并重启**、恢复后新单 | 第一轮真 4 组合因抢片换轮；第二轮真实价 甲8+乙2=10；重放 r1 甲旧价被拒；崩溃后两 hold 释放、`ABORTED_NO_PROMISE`；新单完成 |
| `tie_lexicographic` | 同总价字典序裁决 | 两个 6 元组合并列，选 `('甲','丁')` |
| `crash_after_promise` | 承诺后协调器崩溃重启 + 寄出端 SQLite 进程式重启 | 恢复摘要 `resumed_promised=[app-retain]`，总价 4 完成，两包裹 `locked_price=2` |
| `partition_recovery` | 工坊链路全断、报价超时重试、恢复后重询价、idem_key 重复提交 | 12 条 blocked 审计；恢复后第 4 轮锁定 4 元完成；重复提交命中同一申请 |
| `glaze_recall` | **釉料批次召回全套**：跨工坊原料→混批→二层分装来源图、片绑定随包裹带出；包裹 A 确认已落盘但回执丢失；包裹 B 确认请求延迟到召回生效后被闸门拒绝；断链期间晚登记衍生批+晚到订单显示处理中，恢复重同步+协调器重启补投后明确；寄出端重启闸门仍在；干净订单召回期间照常完成；客户召回通知 outbox | 32 条 `S6-*` + 37 条落盘不变量全过；最终清单 **1 件已寄出需通知（王秀兰/甲蓝/问题批）+ 3 件未寄出已拦截（陈静混批蓝、陈静二层分装白、孙磊晚衍生蓝）**；产物 `recall_report.json` |

每个剧本目录包含：

```
runs/demo-<时间戳>/<剧本名>/
├── messages.jsonl                 # 总线全部 send/deliver/blocked/replay/crash 审计
├── summary 见上层 summary.json
├── report.json                    # 本剧本全部 Check（含 S* 剧本断言与 V* 不变量）
├── transcript.txt 等价物：console.txt（在运行根目录）
├── coordinator/
│   ├── coordinator_state.json      # 全部订单状态机快照（原子写）
│   └── coordinator_events.jsonl     # 协调事件审计
├── recall/                          # 釉料批次召回服务（仅剧本6 有实质数据）
│   ├── recall_state.json            # 批次来源图 / 片绑定 / 召回单（原子快照）
│   ├── recall_events.jsonl          # 登记/生效/范围扩展/同步审计
│   └── notifications.jsonl         # `recall notify` 生成的客户通知 outbox
├── ws_jia/ ws_yi/ ws_bing/ ws_ding/ ws_wu/   # 各工坊独立状态（色片含 glaze_batch）
│   ├── workshop_state.json
│   └── workshop_events.jsonl
├── mailing/mail.db                 # SQLite：parcels / mail_events / recalls / recall_scopes
└── recall_report.json               # 剧本6 各阶段处置报告（processing→definite）
```

## 5. 运行方式

环境：Python 3.11（仅标准库；无需联网、无需第三方依赖）。

```bash
# 一键：7 个剧本 + 全部不变量校验，产物在 runs/demo-<时间戳>/
./run_demo.sh

# 只跑釉料批次召回演示（剧本6），并在结尾打印完整中文处置清单
./run_recall_demo.sh
python3 demo.py recall-demo --root /tmp/my-recall

# 或直接用模块/启动器（启动器兼容 python3 -I 隔离模式）
python3 demo.py demo
python3 -m pottery.cli demo --root /tmp/myrun --only reversal_trap
python3 -m pottery.cli demo --only glaze_recall   # 只跑召回剧本

# 只跑一个剧本
python3 -m pottery.cli scenario overlap_quote4_literal
python3 -m pottery.cli scenario glaze_recall

# 对已有运行目录重做落盘校验（剧本目录或含 summary.json 的运行根均可）
python3 demo.py verify runs/demo-<时间戳>

# 自动化测试（24 个，含独立进程寄出端持久化 + 召回闸门跨重启）
./run_tests.sh
python3 -m unittest discover -s tests -v
python3 -I -m unittest discover -s tests      # 隔离模式同样通过

# 单独启动独立进程版寄出接收端（JSON-lines over stdio，支持 recall_sync）
python3 -m pottery.mailing_stdio --state-dir /tmp/mail-state
# 输入示例：
# {"id":1,"op":"ping"}
# {"id":2,"op":"receive","parcel":{"parcel_id":"p1","order_id":"o1","color":"blue",
#   "ws_id":"jia","ws_name":"甲","piece_id":"jia-blue-1","price_locked":2,
#   "glaze_batch":{"ws_id":"jia","batch_no":"G-JIA-RAW","key":"jia::G-JIA-RAW"}}}
# {"id":3,"op":"recall_sync","recall":{"recall_id":"R1","target_key":"jia::G-JIA-RAW",
#   "status":"effective","version":1,"scope_keys":["jia::G-JIA-RAW"]}}
# {"id":4,"op":"confirm_sent","parcel_id":"p1"}   # → {"ok":false,"reason":"recall_blocked"}
# {"id":5,"op":"order_status","order_id":"o1"}
```

### 釉料召回后端操作入口（`python3 -m pottery.cli recall ...`）

对任意已跑出的剧本目录（或全新目录）执行：

```bash
D=runs/recall-demo-<时间戳>/glaze_recall
# 1) 工坊登记批次：原料 / 分装（单一已登记来源）/ 混成（多个已登记来源）
python3 -m pottery.cli recall register-batch --dir "$D" \
  --ws jia --batch G-JIA-RAW --kind raw --note "问题批次"
python3 -m pottery.cli recall register-batch --dir "$D" \
  --ws bing --batch G-BLEND-MIX --kind blend \
  --source jia::G-JIA-RAW --source bing::G-BING-RAW
# 2) 把实际色片绑定到批次（同时镜像到 ws_<ws>/workshop_state.json 色卡）
python3 -m pottery.cli recall bind --dir "$D" --ws bing --piece bing-blue-1 \
  --batch bing::G-BLEND-MIX
# 3) 运营按召回编号指定问题批次（默认登记即生效并把范围写入寄出端 mail.db）
python3 -m pottery.cli recall issue --dir "$D" --recall-id R-2026-001 \
  --ws jia --batch G-JIA-RAW
#    同号重送同批幂等；同号换批退出码 2（RecallIdConflict）
python3 -m pottery.cli recall list --dir "$D"
# 4) 查询处置：按包裹列出工坊/相关批次路径/订单/颜色/客户，分两类
python3 -m pottery.cli recall query --dir "$D" --recall-id R-2026-001
python3 -m pottery.cli recall query --dir "$D" --recall-id R-2026-001 --json
# 5) 为「已寄出，需通知客户」桶生成客户通知 outbox（recall/notifications.jsonl）
python3 -m pottery.cli recall notify --dir "$D" --recall-id R-2026-001
# 断链恢复后把最新范围（含后来登记的衍生批）重同步到寄出端
python3 -m pottery.cli recall sync --dir "$D" --recall-id R-2026-001
```

作为库使用时，参考 `pottery/recall_scenario.py`：构造 `World(root, "glaze_recall",
cast=RECALL_CAST)` 后用 `w.register_glaze_batch(...)`、`w.bind_glaze(...)`、
`w.recall.service.issue_recall/activate_recall/query_report(...)`、
`w.recall.sync_scope/reconcile/notify_sent_customers(...)` 装配任意召回剧情；
`w.crash_restart_mailing()/w.restart_coord()/w.crash_restart_recall()` 可注入
寄出端/协调器/召回服务重启。

## 6. 校验器检查项（`pottery/verifier.py`，全部基于落盘产物）

- `V01` 每个申请终态且有明确结论；`V15` 客户收到对应终态通知；
- `V02` 任何 `committed_both` 视图都有含两色双行的持久 `promise` 为据；
- `V03/V04` 完成单两包裹均 `sent`、总价与锁价一致；
- `V05` 锁定明细的 quote 全部属于同一 `round_id`（防跨轮拼接）；
- `V06` 共同区间非空且与工坊 hold 的创建/到期、锁价一致；
- `V07` 按价格日志重放锁定时刻有效价，逆转后锁定价免疫；
- `V08` 仅用该轮消息独立重算最优组合，与锁定组合一致；
- `V09` 注入的旧回复重放均被协调器以 `reply_rejected(replay=true)` 拒绝；
- `V10` 承诺前恢复中止的订单，其全部 hold 在工坊侧为 released/expired；
- `V11` 链路可达时每个已投递报价请求都有回复（工坊不停定价）；
- `V12` 寄出端 SQLite 包裹/确认数与完成单一致；`V13` 审计完整、无处理器异常。
- `V14`（召回台账存在时）批次来源图完整、来源键均已登记；片绑定与工坊色卡
  `glaze_batch` 镜像一致；召回目标批次均存在；
- `V16`（每个生效召回）按当前来源图闭包复算范围，逐包裹核对分类与 mail.db
  落盘状态一致：已 sent 命中片不带拦截标记（→需通知），未寄命中片必有
  `recall_hold`（→已拦截），范围键已持久化进 mail.db `recall_scopes`，
  含被拦截片的订单绝不为 COMPLETED。

剧本专属断言以 `S0-* … S6-*` 编号写入各 `report.json`（剧本6 共 32 条
`S6-*`）。

## 7. 边界与说明

- 总线 actor 运行时是**确定性进程内模拟**：消息传递、断链、重放、崩溃清队
  都有显式实现与审计；它不是真实网络栈。服务的持久化与恢复逻辑与传输
  解耦（消息就是纯 dict 信封），寄出端另有真实子进程 + SQLite 验证。
  若要扩展为多机部署，只需为 `Bus.send` 提供 Unix socket/TCP 传输
  （`pottery/cli.py mail-server` 已是 stdio 进程边界的样例）；召回范围
  同步消息 `recall_scope_sync` 走同一总线，CLI 也可直连 SQLite 落范围。
- 价格为整数元、tick 为逻辑时间；数值仅用于清晰表达题例（2/8 等），
  协议本身与单位无关。
- 本项目不依赖任何外部服务或网络访问。

## 8. 釉料批次召回服务（新增）

### 8.1 领域模型与不变量

- **复合批次身份**：`batch_key = "<工坊 ws_id>::<批号 batch_no>"`。
  批次记录 `{key, owner_ws_id, batch_no, kind: raw|repack|blend,
  sources: [{ws_id,batch_no}], registered_tick, note}` 存于
  `recall/recall_state.json`（原子快照）+ `recall_events.jsonl`。
  批号只需工坊内唯一；甲工坊的 `G1` 与乙工坊的 `G1` 是两个批次，
  丙的混批可以把甲的批次与丙自有原料列为来源。
- **来源图只增且先源后衍**：登记衍生批次时每个来源键必须已在台账中，
  因此图按构造无环；同一键重复登记时来源/形态必须完全一致（幂等），
  否则 `BatchConflict`——“来源登记后固定”。
- **命中闭包**：`affected_closure(batches, target)` 沿 `sources` 的反向边
  （来源→衍生）做集合 BFS，返回问题批次自身与任意深度的分装/混成下游；
  `hit_path` 另给出一条取证路径。闭包在**每次查询时按当前图重算**，
  所以召回生效后才登记的衍生批自动进入范围（剧本6 的 `G-BLEND-LATE`）。
- **单片绑定**：`bind_piece(ws_id, piece_id, batch)` 要求批次已登记；
  同片同批重绑幂等、改绑他批 `PieceAlreadyBound`。`World.bind_glaze`
  同时调 `WorkshopActor.attach_glaze` 把引用写到色卡 `pieces[].glaze_batch`；
  工坊 `consume` 生成交接包裹时以**实际交接的那一片**为准带出该字段，
  寄出端落进 `parcels.glaze_batch_key`。没有绑定的片/包裹该字段为空，
  报告归入 `untraced_parcels`，**绝不按颜色或工坊推测**。
- **去重**：闭包是集合（多路径不产生多批）；报告遍历 mail.db 包裹时按
  `piece_id || parcel_id` 去重，同片多条来源路径命中只计一片。
- **召回编号纪律**：`issue_recall(recall_id, target)` 同号同目标返回同一单
  （`duplicate=True`，审计 `recall_issue_idempotent`）；同号不同目标抛
  `RecallIdConflict`，CLI 退出码 2。召回单状态 `issued → effective`，
  生效时计算 scope v1；图扩展后 `refresh_scopes` 升版本（v2…）。

### 8.2 处置分流：以寄出端落盘为唯一权威

`RecallService.query_report(rid, mail_rows, orders, customer_names)` 只接受
**独立寄出端 SQLite 的 parcels 行**（内存 actor 与 CLI 都读同一个 `mail.db`），
对闭包内包裹逐条产出条目，并按 `parcels.status` 分流：

| mail.db 实际状态 | 分类 | 业务动作 |
|---|---|---|
| `sent`（确认已事务提交，即使回执丢失/延迟重复） | `sent_notify` 「已寄出，需通知客户」 | 列出客户/订单/工坊/颜色/批次路径，`recall notify` 写通知 outbox，actor 亦可发 `recall_notification` 客户通知 |
| `received`（含确认被闸门拒绝 `recall_blocked`、晚到落盘即打 `recall_hold`） | `intercepted` 「未寄出，已拦截」 | 协调器下次轮询读到 `recall_hold` → 订单 `RECALL_INTERCEPTED` + 明确客户结论 |

寄出端闸门（`MailingService.confirm_sent`）在更新 sent 前查
`recall_scopes JOIN recalls WHERE status='effective'`：命中即写
`mail_events: confirm_blocked_by_recall`、置 `parcels.recall_hold` 并返回
`{ok:false, reason:"recall_blocked"}`，**不改 status**。范围同步
`recall_scope_sync`（总线消息或 stdio `recall_sync` 或 CLI 直连）以
`(recall_id, batch_key)` 主键版本化覆盖，并立即把“未寄出且命中”的既有
包裹打标；`receive_parcel` 对新到命中包裹落盘即打标（晚到拦截）。
已 `sent` 的行永远不被事后召回改写。

### 8.3 交错、断连与重启的处理中语义

- 召回生效、范围扩展都通过带 `scope_version` 的同步下发；`RecallActor`
  收到 `recall_scope_sync_reply` 才把召回单 `sync_state` 置 `synced`，
  发送时若目标链路在 `Bus.blocked` 则保持 `pending`。
- `query_report` 在 `sync_state=pending` 或存在“工坊已交接但 mail.db
  尚未入账”的在途命中片时返回 `disposition_state="processing"` 并附
  `processing_reasons/pending_items`；已落盘部分仍给出当前清单，不臆造
  未到达的包裹。
- 通信恢复后 `RecallActor.reconcile()` 重发全部生效召回的最新范围
  （寄出端按版本幂等覆盖）；协调器重启 `recover()` 凭持久 promise
  幂等补投 `mail_receive` 并重新轮询；寄出端 kill/重启用同一 `mail.db`，
  `parcels/recalls/recall_scopes` 全部保留，闸门继续生效
  （`tests/test_recall.py` 子进程用例覆盖）。

### 8.4 剧本6 的两件关键包裹（`glaze_recall`，32 条 S6 断言）

演员表与路由由既有比价/保留协议自然选出（价格与片数编排，未绕过协调器）：

```
问题批次 P = jia::G-JIA-RAW（甲原料，检出缺陷）
   └─ 丙 bing::G-BLEND-MIX（混成 = P + bing::G-BING-RAW）   ← 混批命中
        └─ 丁 ding::G-DING-REPACK（分装）                   ← 二层衍生
   └─（召回生效后登记）丙 bing::G-BLEND-LATE（混成 = P）    ← 晚登记衍生

O1 app-r6-sent  王秀兰：甲蓝 jia-blue-1 绑 P（包裹 A）+ 丁白干净
   A 的 mail_confirm 在召回前于 mail.db 落盘 sent(t=2)；回复回执被
   postal 链路阻断（messages.jsonl 有 blocked/mail_confirm_reply，
   邮政回执槽收不到 A）→ 召回查询据落盘判【已寄出，需通知客户】；
   O1 双片真实寄出，COMPLETED，锁价 4 不变。
O2 app-r6-block 陈静：丙蓝 bing-blue-1 绑 MIX（包裹 B）+ 丁白 ding-white-2 绑 RK
   B 的 mail_confirm 以 deliver_tick 调度到召回生效之后；R1 生效并同步 v1
   （两件 O2 包裹打 recall_hold）；延迟确认到达即被拒 recall_blocked，
   拒绝回执由邮政槽收存；O2 → RECALL_INTERCEPTED，总价 6 锁价不变。
O3 app-r6-late 孙磊：丙蓝 bing-blue-2 绑生效后才登记的 LATE + 乙白干净
   断链期间 v2 同步与 O3 的 mail_receive 均被阻断 → 查询 processing；
   恢复链路 + reconcile v2 + 重启协调器补投后，C 落盘即拦截，O3 终态
   RECALL_INTERCEPTED，总价 10 不变；随后寄出端重启，C 的再确认仍被拒。
O4 app-r6-clean 赵敏：戊蓝干净(5) + 乙白-2 干净(6)，召回生效期间
   双确认照常 → COMPLETED（11 元），其包裹不出现在召回清单。
```

最终 `recall_report.json` / `recall` CLI 输出的名单与本节开头的演示结论
一致：**通知 1 件（王秀兰）、拦截 3 件（陈静×2、孙磊×1）**，另有
`yi-white-3` 未绑定备用片保持未追溯。运行 `./run_recall_demo.sh` 可复现
完整中文清单；`python3 -m pottery.cli verify runs/demo-<时间戳>/glaze_recall`
可对落盘产物复算含 V14/V16 在内的 37 条不变量。
