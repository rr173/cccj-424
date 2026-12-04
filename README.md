# 社区陶艺工坊 · 双色订样协调模拟

多家社区陶艺工坊各自维护**本地成品色卡与价格**，互不共享数据库。一个订样申请
指定两种颜色（本模拟为 `蓝 blue` 与 `白 white`），任意工坊可供其中一色、允许
分家供货，每色最多取一片。协调服务在故障、抢片、改价、重放与崩溃恢复下，
仍必须满足“**两色一起承诺，否则都无外送承诺**”，并由一台独立持久的寄出
接收端确认两份色片都实际寄出后才能对客户完成。

本仓库是一个**纯 Python 标准库、可确定性复现、自带不变量校验**的完整模拟
系统：6 个剧本、12 个自动化测试；`demo` 一次运行共执行 **114 条检查**
（剧本专属 `S0-*…S5-*` 断言 + 基于落盘产物的 `V01–V13` 不变量），全部
通过（退出码 0）；独立 `verify` 子命令可对历史运行复算其中 85 条落盘
不变量（每剧本 13–20 条）。`./run_demo.sh` 一键复现。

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
                                ▲  customer_notice（只收明确结论）
                                │
   ┌────────────────────────────┴────────────────────────────┐
   │                    协调服务 CoordinatorActor             │
   │  申请受理/幂等 · 同轮报价 · 组合排序(总价,字典序)          │
   │  双片 reserve 原子锁证 · 对外承诺 · 履约轮询 · 恢复对账  │
   │  持久化：coordinator/coordinator_state.json + events.jsonl│
   └───┬───────────────┬──────────────────┬──────────────────┘
       │ quote/reserve/ │ consume 交接清单  │ mail_status / 轮询
       │ release        ▼                  ▼
       │      ┌──────────────────┐   ┌──────────────────────┐
       ├─────▶│ 工坊 甲 ws_jia   │   │ 寄出接收端 MailingActor│
       │      │ 蓝 价格/库存/保留 │   │  SQLite mail.db       │
       │      └──────────────────┘   │  received→sent 确认   │
       ├─────▶│ 工坊 乙 ws_yi  ...  │   └──────────────────────┘
       └─────▶│ 工坊 丙(门槛)/丁    │            ▲
              │ 各自独立状态目录     │            │ 独立进程模式：
              └──────────────────┘             python -m pottery.mailing_stdio
   所有消息经 Bus（messages.jsonl 全量审计），支持断链/延迟/重放/崩溃清队列
```

- **进程边界的真实性**：六个 actor 共享同一个确定性消息总线（便于剧本精确
  注入故障与逐消息取证），但每个服务拥有**独立持久化目录与存储**
  （工坊/协调器为原子 JSON 快照 + JSONL 审计；寄出端为 SQLite），
  重启即从磁盘重建。寄出端另外提供**真正的独立 OS 进程**入口
  `pottery/mailing_stdio.py`，由测试以子进程方式 kill/重启验证持久化。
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
├── ws_jia/ ws_yi/ ws_bing/ ws_ding/   # 各工坊独立状态
│   ├── workshop_state.json
│   └── workshop_events.jsonl
└── mailing/mail.db                 # SQLite：parcels / mail_events
```

## 5. 运行方式

环境：Python 3.11（仅标准库；无需联网、无需第三方依赖）。

```bash
# 一键：6 个剧本 + 全部不变量校验，产物在 runs/demo-<时间戳>/
./run_demo.sh

# 或直接用模块/启动器（启动器兼容 python3 -I 隔离模式）
python3 demo.py demo
python3 -m pottery.cli demo --root /tmp/myrun --only reversal_trap

# 只跑一个剧本
python3 -m pottery.cli scenario overlap_quote4_literal

# 对已有运行目录重做落盘校验（剧本目录或含 summary.json 的运行根均可）
python3 demo.py verify runs/demo-<时间戳>

# 自动化测试（12 个，含独立进程寄出端 kill/重启持久化）
./run_tests.sh
python3 -m unittest discover -s tests -v
python3 -I -m unittest discover -s tests      # 隔离模式同样通过

# 单独启动独立进程版寄出接收端（JSON-lines over stdio）
python3 -m pottery.mailing_stdio --state-dir /tmp/mail-state
# 输入示例：
# {"id":1,"op":"ping"}
# {"id":2,"op":"receive","parcel":{"parcel_id":"p1","order_id":"o1","color":"blue","price_locked":2}}
# {"id":3,"op":"confirm_sent","parcel_id":"p1"}
# {"id":4,"op":"order_status","order_id":"o1"}
```

作为库使用时，参考 `pottery/scenarios.py`：构造 `World(root, name, cast=[...])`
即可装配任意演员表，直接调用 `w.submit(...)`、`w.workshops[id].control_set_price(...)`、
`w.workshops[id].control_local_sale(...)`、`w.crash_coord()/w.restart_coord()`、
`w.confirm_all_sent(...)`，用 `w.wait_status/wait_terminal` 驱动确定性流程。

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

剧本专属断言以 `S0-* … S5-*` 编号写入各 `report.json`。

## 7. 边界与说明

- 总线 actor 运行时是**确定性进程内模拟**：消息传递、断链、重放、崩溃清队
  都有显式实现与审计；它不是真实网络栈。服务的持久化与恢复逻辑与传输
  解耦（消息就是纯 dict 信封），寄出端另有真实子进程 + SQLite 验证。
  若要扩展为多机部署，只需为 `Bus.send` 提供 Unix socket/TCP 传输
  （`pottery/cli.py mail-server` 已是 stdio 进程边界的样例）。
- 价格为整数元、tick 为逻辑时间；数值仅用于清晰表达题例（2/8 等），
  协议本身与单位无关。
- 本项目不依赖任何外部服务或网络访问。
