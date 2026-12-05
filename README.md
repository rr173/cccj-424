# 社区陶艺工坊 · 双色订样协调模拟（含共用窑炉烧制调度）

多家社区陶艺工坊各自维护**本地成品色卡与价格**，互不共享数据库。一个订样申请
指定两种颜色（本模拟为 `蓝 blue` 与 `白 white`），任意工坊可供其中一色、允许
分家供货，每色最多取一片。协调服务在故障、抢片、改价、重放与崩溃恢复下，
仍必须满足“**两色一起承诺，否则都无外送承诺**”，并由一台独立持久的寄出
接收端确认两份色片都实际寄出后才能对客户完成。

本仓库是一个**纯 Python 标准库、可确定性复现、自带不变量校验**的完整模拟
系统：9 个剧本、53 个自动化测试；`demo` 一次运行共执行 **302 条检查**
（剧本专属 `S0-*…S8-*` 断言 + 基于落盘产物的 `V01–V23` 不变量），全部
通过（退出码 0）；独立 `verify` 子命令可对历史运行复算落盘不变量
（剧本8 烧制调度含 V21 炉次合法性 / V22 优化器从快照独立复算 / V23 确认
入库守恒）。`./run_demo.sh` 一键复现；`./run_firing_demo.sh` 单独复现
共用窑炉烧制调度演示；`./run_recall_demo.sh` 单独复现釉料批次召回演示；
`./run_settlement_demo.sh` 单独复现工坊货款结算演示。

> **新增：共用窑炉烧制调度服务**（`pottery/firing.py` +
> `pottery/firing_scenario.py` + 剧本8 `kiln_scheduling`）。多家工坊共用
> 至多 3 台窑、16 个整数刻度、12 张尚未开炉工单；窑有容量与可烧配方、
> 配方有固定时长、停窑为半开区间 `[起,止)`（首端计入、末端不计，最迟
> 完工允许恰好到期）。工单记录唯一编号 / 工坊 / 该工坊已有颜色 / 配方 /
> 正整数片数 / 最早开烧 / 最迟完工；同一工单整批同炉，同炉可合烧不同工坊
> 的同配方工单，合计不超容量且烧制区间不与同窑炉次 / 停窑重叠。优化器按
> 「按期片数最多 → 这些工单完工时刻之和最小 → 按 `(开炉时刻,窑编号,排序
> 工单列表)` 的炉次序列字典序最小」精确求解（扫描序分支限界 DFS，
> 12 单 / 3 窑 / 16 刻毫秒级；与无剪枝暴力参照及记忆化 DP 随机差分一致）。
> 调度员可登记停窑并改排未开炉工单；停窑与**已开炉次**重叠一律拒绝；
> 指令按排程版本对账——完全未变炉次复用原指令，改期 / 改窑 / 改组合 /
> 撤下的旧指令永久失效，迟到重放也不能开炉；开炉须在指定时刻、一次开炉
> 仅一次、成功重送返回原结果；烧制满时长后按炉一次性确认各工单合格数
> （0..qty，同结果幂等、改报冲突），合格品以确定性片号
> `<ws>-<color>-fired-<工单>-<k>` 进入所属工坊真实色卡（工坊侧再幂等），
> 确认 / 入库重送 / 重启均不重复增加可售库存；新片复用既有定价与本地顾客 /
> 订样流程，无用料登记即 `glaze_batch` 为空、沿用未追溯规则。后端入口
> `python3 -m pottery.cli firing ...` 与 `firing-demo`，一键脚本
> `./run_firing_demo.sh`。详见 [第 10 节](#10-共用窑炉烧制调度服务新增)。

> **既有：工坊货款结算服务**（`pottery/settlement.py` + `pottery/bank.py`
> + 剧本7 `workshop_settlement`）。结算服务以**独立寄出端 SQLite 中
> `status=sent` 的包裹原锁定价**逐包裹确认收入（每包裹一次、永不改写；
> 召回未寄的同单兄弟片不影响已寄片收入）；客服退款按编号+原包裹+正整数
> 金额登记、同包裹累计不超收入；收入与退款按结算受理序号 FIFO 逐笔抵扣
> （保留配对关系、欠款结转后来收入）；运营按付款编号+工坊+正整数上限
> 受理付款，按最早剩余收入固定逐包裹分配并在结果明确前冻结；独立持久
> 银行（`bank/bank.db`，另有 stdio 进程入口）按付款编号以
> `min(安排额, 当时余额)` 唯一出款（可部分、可为零）；结算按原分配顺序
> 拆分实际到账，短款释放回池；回执丢失/延迟/重复、结算与银行分别重启后
> 可对账幂等完成。剧本7 完整演示「同工坊两笔在途付款期间发生退款 →
> 银行一笔部分到账且回执丢失 → 双端重启 → 恢复对账 → 新收入继续抵扣
> 欠款」。详见 [第 9 节](#9-工坊货款结算服务新增)。

> **既有：釉料批次召回服务**（`pottery/recall.py` + 剧本6 `glaze_recall`）。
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
| 结算收入只认独立寄出端已确认寄出的包裹，每包裹一次、取原锁定价；同单另片召回未寄不影响已寄片；未确认寄出无收入；改价/改单不改写 | `settlement.py::SettlementService.ingest_mailing` 直读 `mail.db` parcels，仅 `status=sent` 入账，键为 `parcel_id` 幂等，`amount=locked_price` 固定；剧本7 O4 蓝片召回拦截无收入、同单丁白已寄仍计 1 元；`verifier V17` 全量对应复算 | `S7-01/02/16/19/20`；`tests/test_settlement.py::test_revenue_only_for_sent_parcels...`；`V17` |
| 客服登记已办妥退款：退款编号+原包裹+正整数金额；同包裹累计≤收入；退款从所属工坊货款收回；编号幂等/冲突 | `register_refund` 校验正整数、包裹须有收入、`Σ同 parcel 退款+本次 ≤ amount`；同号同内容幂等、同号异内容 `RefundIdConflict`（CLI 退出码 2）；退款按 `ws_id` 入工坊台账 | `S7-07/08`；`test_refund_cap_validation_idempotency_and_conflict`；CLI `settle refund` |
| 未到账且未安排付款的收入按受理先后 FIFO 抵扣未收回退款，保留逐笔关系；余额=抵扣后剩余；欠款结转后来收入 | 全局 `accept_seq`（收入/退款/付款共用）；`_offset_sweep` 以「最旧未清退款 × 最旧自由收入（`amount-offset-reserved-arrived>0`）」贪心配对，写 `offset_links`（link_id/双方序号/金额）与事件；付款结果释放与新收入入账都触发收敛 | `S7-07/12/14/17`；`test_fifo_offset_across_parcels...`、`test_later_ingested_revenue_recovers_carried_refund`；`V18/V20` |
| 同工坊多笔在途付款；按付款编号指定工坊与正整数上限；按最早剩余收入安排且≤可支付余额；受理即固定金额与逐包裹分配，结果明确前冻结；零余额拒绝且无部分账目 | `schedule_payment` 先收敛抵扣再算 `payable_balance`，`arranged=min(cap,balance)`，按收入 `accepted_seq` FIFO 生成 `allocations` 并增 `reserved`；先试算后一次性落盘，拒绝不建单/不占序号；同号同内容返回原单、异内容 `PaymentIdConflict` | `S7-04/05/06/09`；`test_payment_fifo_cap_rejection...`；`V18` |
| 独立持久银行接收端；可补充资金；按付款编号记账，出款=min(安排额,当时可用资金)（可为零）；一笔付款唯一最终结果 | `bank.py::BankService` 自有 `bank/bank.db`（account/bank_payments/bank_events）；`fund` 注资；`pay` 以 `payment_id` 主键幂等，首次 `paid=min(arranged,balance)` 并扣余额，重送返回原结果不二次扣款；另有 `bank_stdio.py` 真子进程入口与 `bank-server` CLI | `S7-03/10/11/22`；`test_bank_partial_result_split...`、`BankStdioProcessTests`；`V19` |
| 结算拿结果后按原分配顺序定各包裹实际到账，未到账部分重新可抵扣/下次付款；新退款可在结果未明期间登记且不改写在途安排；已到账历史不因退款改写 | `apply_bank_result` 严格按 `allocations` 原序把 `paid` 拆到包裹（顺序内 min），增 `arrived`、释放全部 `reserved`，再跑抵扣收敛；已 `settled` 的付款重复结果幂等、异结果拒绝；抵扣池排除 `arrived/reserved` | `S7-12/14/15`；`test_bank_partial_result_split_and_reconcile_and_duplicate`、`test_refund_carries_when_revenue_reserved...`；`V18` |
| 结算与银行可分别重启；回执丢失/延迟/重复；重送同付款号得原安排与最终结果（未明显示在途），不因余额变化再次付款；恢复后对账完成；查询展示完整明细 | 两者独立目录/存储，World 提供 `crash_restart_settlement/bank`；总线 `bank_pay(_reply)/bank_query(_reply)` 可阻断/重放；`SettlementActor` 幂等应用回执，`reconcile_via_bus` 与 CLI `settle reconcile` 直读 bank.db 补落；`workshop_view`/`render_workshop`/`settle query --json` 逐包裹五额+退款+付款原安排/到账分配 | `S7-10/11/13/14/15/21/23`；`test_settlement_and_bank_restart_preserve_ledger`；`tests/test_settlement.py::test_cli_settle_query...` |
| 召回不改原订单承诺与锁定价；被拦截片不算已寄出、未发齐订单不完成 | 新增终态 `RECALL_INTERCEPTED`（`model.OrderStatus`）；`_recall_intercept_order` 保留 `promise.total` 与各行锁价、发 `conclusion_recall_intercepted`；完成仍严格要求两包裹 `sent`；`V16` 断言拦截单不得 COMPLETED | `S6-17/23/30`；`V01/V15/V16` |
| 多工坊共用窑炉：工单字段、整批同炉、同配方合烧、容量 / 半开区间 / 时长约束；至多 3 窑 / 16 刻度 / 12 未开炉工单 | `firing.py::FiringService.add_order/add_kiln/add_recipe` 与 `optimize_schedule`；区间 `[start,end)` 位掩码与 `half_open_overlap`；`MAX_KILNS/MAX_PENDING_ORDERS/DEFAULT_HORIZON` 常量与校验 | 剧本8 `S8-01/04/11`；`tests/test_firing.py::OptimizerTests`；`V21` |
| 排程三级最优（按期片数→完工和→`(开炉时刻,窑编号,排序工单)` 序列字典序），已开炉固定、时间推进后只排尚能开烧时段 | 扫描序分支限界 DFS + 安全剪枝；`replan` 以 `now` 为槽位下界、已开炉次作固定占用；`Clock` 单调；`current_plan.recompute_input` 供独立复算 | `S8-02/03/11`；40 组随机暴力差分；`V22` |
| 停窑登记与改排；与已开炉重叠拒绝；旧指令改期/改窑/改组合/撤下后迟到不能开炉，未变炉次沿用原指令；开炉指定时刻、一次一次、重送查原结果；交错可按受理顺序解释 | 指令 `load_key` 对账复用 / `superseded` + `superseded_by`；`register_shutdown` 重叠检测；`open_firing` 状态机与幂等；`FiringActor` 总线 `firing_open_request/_reply`；审计 seq+tick | `S8-05…S8-16`；`test_firing` 生命周期用例；`messages.jsonl` blocked/deliver 审计 |
| 烧后按炉确认合格数（0..qty）；同结果幂等、改报拒绝；仅确认合格品入库、按工单可查；确认/入库重送/重启不重复增库存；新片走现有定价售卖与订样、无用料按未追溯；重启后可查开炉/完工/入库，原有色片照常交易 | `confirm_load` + `ConfirmationConflict`；`WorkshopActor.receive_fired_pieces` 确定性片号 + 按 `work_order_id` 幂等；`World.crash_restart_firing/workshop`；剧本8 两张衔接订样单与本地售卖；`V23` 守恒 | `S8-17…S8-27`；`test_firing::FiringServiceTests/FiringScenarioTests`；`firing_report.json`/`firing_ledger.txt` |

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
   ┌──────────────────────────────────────────────┐   ┌──────────────────┐
   │ 工坊货款结算服务 SettlementActor（新增）       │◄─►│ 独立银行接收端    │
   │ settlement/settlement_state.json + events   │bank│ BankActor        │
   │ 收入=mail.db sent 包裹原锁定价(每包裹一次)    │pay/│ bank/bank.db     │
   │ 退款 FIFO 逐笔抵扣 · 付款固定分配/在途冻结     │qry/│ 账户余额+付款编号 │
   │ 到账按原分配序拆分 · 重启/对账/幂等           │rep-│ 唯一出款 min(安排,│
   │ CLI: settle ingest/refund/pay/bank-pay/      │ly  │  余额)，可部分/零 │
   │      reconcile/query                        │   │ CLI bank-server  │
   └──────────────────────────────────────────────┘   └──────────────────┘
   所有消息经 Bus（messages.jsonl 全量审计），支持断链/延迟/重放/崩溃清队列
```

- **进程边界的真实性**：各 actor（客户、协调器、各工坊、寄出端、召回服务、
  结算服务、银行、剧本6 的邮政回执槽）共享同一个确定性消息总线（便于剧本
  精确注入故障与逐消息取证），但每个服务拥有**独立持久化目录与存储**
  （工坊/协调器/召回/结算为原子 JSON 快照 + JSONL 审计；寄出端与银行为
  各自独立的 SQLite `mail.db` / `bank.db`，召回范围落在 mail.db 的
  `recalls/recall_scopes` 表），重启即从磁盘重建。寄出端与银行另外提供
  **真正的独立 OS 进程**入口 `pottery/mailing_stdio.py`（支持
  `recall_sync`）与 `pottery/bank_stdio.py`，由测试以子进程 kill/重启
  验证包裹、召回闸门、银行账户与付款结果持久化。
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
| `workshop_settlement` | **工坊货款结算全套**：甲蓝三笔真实寄出收入（10/10/8，含改价 10→8→99 免疫）与丁白四笔 1 元；银行注资后 **P1(上限12) 按 FIFO 分配 R1=10+R2=2、P2(上限10) 分配 R2=8，两笔在途并存且池满**；零余额第三笔付款被拒；**在途期间登记退款 RF=10（指定 R2）全额结转**；退款幂等/冲突/超额/非法纪律；**P1 银行部分出款 9/12 且回执被阻断丢失**，银行重启结果仍在、重送不二次扣款；P2 部分出款 7/8 正常回执，短款 1 先抵扣；**结算重启**后总线对账补应用 P1（按原序 R1→9/R2→0），收敛后退款尚欠 6；重复回执/重复应用幂等；**O7-3 新收入 R3=8 入账继续抵扣 6 清欠**；O7-4 召回对照（蓝片拦截无收入、同单丁白已寄计 1）；丁 PAY-DING-1 全额 3 到账；银行资金守恒 26 注资=19 出款+7 余额 | 24 条 `S7-*` + 43 条落盘不变量（含 V17–V20）全过；产物 `settlement_report.json`（阶段快照）与 `settlement_ledger.txt`（中文核对单）；`./run_settlement_demo.sh` 一键复现 |
| `kiln_scheduling` | **共用窑炉烧制调度全套**：5 工坊 / 2 配方（时长 3、5）/ 3 窑（容量 6/8/4）/ 10 工单在 t=0 提交，三级最优初始排程 4 炉（16 片全排入、完工和 48、字典序最小）；**FIRE-0001（K2[0,3)，甲+乙+丁 8 片合烧）t=0 已开烧**；t=1 登记 K2[1,2) 停窑因与已开炉重叠被拒，改登记 **K3[1,4) 停窑**（压未开炉的 FIRE-0002）；改排 rev2 中 **FIRE-0003 完全未变复用原指令**，FIRE-0002（改窑 K3→K2）与 FIRE-0004（组合被合并）双双作废、四张高温工单合并为 **FIRE-0005（K2[3,8)，6 片）**；t=2 准时开 FIRE-0003，**先发的旧指令 FIRE-0002 请求迟到投递被 `InstructionStale` 拒绝**；烧制服务重启后 t=3 经总线开 FIRE-0005，**首次回执链路阻断丢失、重送返回原结果（duplicate）**，直接重送同查原结果；t=9 三炉烧满后按炉确认合格矩阵（WO-04 零合格、WO-02 三片只合格 2 等），**仅 14 片合格品入库**（甲3/乙3/丙1/丁5/戊2）；烧制服务与甲/乙/丁工坊分别重启后重复确认返回原确认、WO-01 入库重送不增片；**新乙白被本地顾客买走**（已售片不可再售）；清竞争库存+丁白临时 2→30 后，订样单 `app-s8-fired-retain` 实际保留两片**新烧制**片（甲 `jia-blue-fired-WO-01-1`@10 + 乙 `yi-white-fired-WO-02-2`@8=18）寄出 COMPLETED（包裹无 glaze_batch=未追溯）；丁白改回 2 后第二单 `app-s8-original-trade` 保留**原有** `ding-white-1`@2 + 新甲 `jia-blue-fired-WO-01-2`@10=12 完成，本地再买走原有 `ding-white-3` | 28 条 `S8-*` + 24 条落盘不变量（含新增 V21–V23）全过（剧本合计 52 检查）；产物 `firing_report.json`（阶段快照+规定节点）与 `firing_ledger.txt`（中文调度核对单）；`./run_firing_demo.sh` 一键复现 |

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
├── settlement/                      # 工坊货款结算服务（剧本7；CLI settle 也会在任意剧本目录创建）
│   ├── settlement_state.json        # 逐包裹收入 / 退款单 / 付款单 / offset_links（原子快照）
│   └── settlement_events.jsonl      # 收入确认/退款登记/逐笔抵扣/付款受理/银行落账审计
├── bank/                            # 独立持久银行接收端（SQLite bank.db）
│   ├── bank.db                      # bank_account / bank_payments（按付款编号唯一结果）/ bank_events
│   └── bank.db-wal、bank.db-shm     # SQLite WAL 文件
├── ws_jia/ ws_yi/ ws_bing/ ws_ding/ ws_wu/   # 各工坊独立状态（色片含 glaze_batch）
│   ├── workshop_state.json
│   └── workshop_events.jsonl
├── mailing/mail.db                 # SQLite：parcels / mail_events / recalls / recall_scopes
├── recall_report.json               # 剧本6 各阶段处置报告（processing→definite）
├── settlement_report.json          # 剧本7 各阶段账目快照 + 最终全量视图 + 规定剧情节点
└── settlement_ledger.txt            # 剧本7 最终中文货款结算核对单
```

## 5. 运行方式

环境：Python 3.11（仅标准库；无需联网、无需第三方依赖）。

```bash
# 一键：9 个剧本 + 全部不变量校验，产物在 runs/demo-<时间戳>/
./run_demo.sh

# 只跑共用窑炉烧制调度演示（剧本8：停窑改排/旧指令迟到被拒/新指令开烧/合格片入库）
./run_firing_demo.sh
python3 demo.py firing-demo --root /tmp/my-firing

# 只跑釉料批次召回演示（剧本6），并在结尾打印完整中文处置清单
./run_recall_demo.sh
python3 demo.py recall-demo --root /tmp/my-recall

# 只跑工坊货款结算演示（剧本7：在途付款/退款抵扣/部分到账回执丢失/重启对账）
./run_settlement_demo.sh
python3 demo.py settlement-demo --root /tmp/my-settlement

# 或直接用模块/启动器（启动器兼容 python3 -I 隔离模式）
python3 demo.py demo
python3 -m pottery.cli demo --root /tmp/myrun --only reversal_trap
python3 -m pottery.cli demo --only glaze_recall   # 只跑召回剧本
python3 -m pottery.cli demo --only workshop_settlement  # 只跑结算剧本
python3 -m pottery.cli demo --only kiln_scheduling  # 只跑烧制调度剧本

# 只跑一个剧本
python3 -m pottery.cli scenario overlap_quote4_literal
python3 -m pottery.cli scenario glaze_recall
python3 -m pottery.cli scenario workshop_settlement
python3 -m pottery.cli scenario kiln_scheduling

# 对已有运行目录重做落盘校验（剧本目录或含 summary.json 的运行根均可）
python3 demo.py verify runs/demo-<时间戳>

# 自动化测试（53 个，含独立进程寄出端/银行持久化 + 召回闸门跨重启 +
# 结算全链路 + 烧制优化器差分/指令幂等/剧本8 端到端与 CLI）
./run_tests.sh
python3 -m unittest discover -s tests -v
python3 -I -m unittest discover -s tests      # 隔离模式同样通过

# 单独启动独立进程版寄出接收端（JSON-lines over stdio，支持 recall_sync）
python3 -m pottery.mailing_stdio --state-dir /tmp/mail-state
# 单独启动独立进程版银行接收端（JSON-lines over stdio）
python3 -m pottery.bank_stdio --state-dir /tmp/bank-state
# 银行 stdio 输入示例：
# {"id":1,"op":"fund","amount":100}
# {"id":2,"op":"pay","payment_id":"PAY-1","ws_id":"jia","amount":12}
# {"id":3,"op":"query","payment_id":"PAY-1"}   # 重送同号返回原结果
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

### 工坊货款结算后端操作入口（`python3 -m pottery.cli settle ...` / `bank ...`）

对任意已跑出的剧本目录（或全新目录）执行；结算台账在 `<D>/settlement/`，
银行库在 `<D>/bank/bank.db`，收入依据是 `<D>/mailing/mail.db`：

```bash
D=runs/settlement-demo-<时间戳>/workshop_settlement
# 0) 一键演示（内部跑剧本7 并打印完整核对单）
python3 demo.py settlement-demo --root /tmp/my-settlement
# 1) 从独立寄出端确认收入：所有 status=sent 包裹逐笔入账（幂等，取原锁定价）
python3 -m pottery.cli settle ingest --dir "$D"
# 2) 客服登记已办妥退款（正整数；同包裹累计≤收入；同号同内容幂等、换内容退出码 2）
python3 -m pottery.cli settle refund --dir "$D" \
  --refund-id RF-2026-001 --parcel parcel-app-s7-r2-blue --amount 10
# 3) 运营按付款编号指定工坊与正整数上限受理（FIFO 固定逐包裹分配；零余额退出码 2）
python3 -m pottery.cli settle pay --dir "$D" --payment-id PAY-2026-001 \
  --ws jia --cap 12
# 4) 向独立银行付款账户补充资金 / 查看账户与按编号记账结果
python3 -m pottery.cli bank fund --dir "$D" --amount 100
python3 -m pottery.cli bank status --dir "$D" --json
# 5) 直连银行按付款编号出款并立即把最终结果落结算账（正常连通路径）
python3 -m pottery.cli settle bank-pay --dir "$D" --payment-id PAY-2026-001
# 6) 回执丢失/延迟或结算重启后的恢复对账：直读 bank.db 补落全部在途付款
python3 -m pottery.cli settle reconcile --dir "$D"
python3 -m pottery.cli settle reconcile --dir "$D" --payment-id PAY-2026-001
# 7) 查询：每家工坊逐包裹 收入/已抵扣/在途/实际到账/可用、未收回退款明细、
#    每笔付款原安排与最终到账分配（--json 同时附银行账户与付款台账）
python3 -m pottery.cli settle query --dir "$D"
python3 -m pottery.cli settle query --dir "$D" --ws jia
python3 -m pottery.cli settle query --dir "$D" --json
```

作为库使用时参考 `pottery/settlement_scenario.py`：`World(root,
"workshop_settlement", cast=SETTLEMENT_CAST)` 已装配结算+银行 actor；
常用入口 `w.ingest_settlement()`、`w.settle_refund(...)`、
`w.settle_payment(...)`、`w.fund_bank(...)`、
`w.dispatch_payment_to_bank(...)`（经总线，回执可被链路阻断/重放）、
`w.reconcile_settlement_via_bus()`、
`w.reconcile_settlement_from_bank_db()`、
`w.crash_restart_settlement()/w.crash_restart_bank()`；核心算法在
`pottery/settlement.py::SettlementService`（与传输无关，CLI/actor/测试共用），
银行核心在 `pottery/bank.py::BankService`，独立进程入口
`python3 -m pottery.bank_stdio --state-dir <dir>`。

### 共用窑炉烧制调度后端操作入口（`python3 -m pottery.cli firing ...`）

对任意已跑出剧本8 的目录（或全新目录）执行；烧制台账在 `<D>/firing/`
（`firing_state.json` 原子快照 + `firing_events.jsonl`），CLI 时钟从落盘
`tick` 恢复且只进不退；`confirm` 的入库 sink 直连 `<D>/ws_<工坊>/` 色卡，
与剧本 / actor 同一套按工单幂等的片号规则：

```bash
D=runs/firing-demo-<时间戳>/kiln_scheduling
# 0) 一键演示（内部跑剧本8 并打印中文核对单）
python3 demo.py firing-demo --root /tmp/my-firing
# 1) 配置：配方（固定时长）→ 窑（容量 + 可烧配方；至多 3 台）
python3 -m pottery.cli firing init --dir "$D" --horizon 16
python3 -m pottery.cli firing recipe-add --dir "$D" --recipe-id R-LOW --duration 3
python3 -m pottery.cli firing kiln-add --dir "$D" --kiln-id K1 --capacity 6 \
  --recipes R-LOW --name 一号窑
# 2) 工坊提交待烧工单（颜色须是 ws_<id> 现有色卡；至多 12 张未开炉）
python3 -m pottery.cli firing order-add --dir "$D" --order-id WO-01 \
  --ws jia --color blue --recipe R-LOW --qty 2 --earliest 0 --deadline 12
# 3) 登记停窑半开区间 [start,end)（与已开炉次重叠 → 退出码 2 拒绝），随后改排
python3 -m pottery.cli firing shutdown-add --dir "$D" --kiln K3 --start 1 --end 4 \
  --id SD-8-K3-MAIN
python3 -m pottery.cli firing plan --dir "$D"                 # 中文排程总览
python3 -m pottery.cli firing plan --dir "$D" --json          # 含 recompute_input
python3 -m pottery.cli firing instructions --dir "$D"          # 指令状态/作废指向
# 4) 对时到指令指定刻度后凭指令开炉（重复成功请求返回原结果）
python3 -m pottery.cli firing advance --dir "$D" --to 3
python3 -m pottery.cli firing open --dir "$D" --instruction FIRE-0005
# 5) 烧满时长后按炉一次性确认各工单合格数（0..qty；相同重提幂等、改报 rc=2）
python3 -m pottery.cli firing confirm --dir "$D" --load FIRE-0001 \
  --result WO-01=2,WO-02=2,WO-03=2,WO-05=1
# 6) 查询窑/配方/停窑/工单/排程/指令/确认入库全量视图
python3 -m pottery.cli firing query --dir "$D"
python3 -m pottery.cli firing query --dir "$D" --json
```

作为库使用时参考 `pottery/firing_scenario.py`：`World(root,
"kiln_scheduling", cast=FIRING_CAST)` 已装配 `FiringActor`（总线地址
`firing`，处理 `firing_open_request/_reply`）与入库 sink；常用入口
`w.firing_add_recipe/add_kiln/add_order`（自动校验工坊现有色）、
`w.firing_shutdown(...)`、`w.firing_plan()`（改排 + 指令对账）、
`w.firing_open(iid)` / `w.firing_open_via_bus(iid)`、
`w.firing_confirm(load_id, {wo: q})`、`w.crash_restart_firing()`、
`w.crash_restart_workshop(ws_id)`；核心算法在
`pottery/firing.py::FiringService` 与纯函数 `optimize_schedule`
（与传输无关，CLI/actor/剧本/测试共用）。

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
- `V17`（结算台账存在时）每笔结算收入都对应 mail.db 中 `sent` 包裹、
  金额等于 `locked_price`、工坊归属一致；每个 sent 包裹恰好一笔收入
  （收入权威与每包裹一次）。
- `V18` 结算台账守恒：逐包裹 `offset+reserved+arrived ≤ amount` 且
  `offset` 等于抵扣链接合计；退款 `recovered` 等于链接合计且同包裹累计
  退款不超收入；在途付款分配合计 = 行 `reserved`、已结清到账拆分合计 =
  行 `arrived`；付款分配合计=安排额；已结清付款的逐包裹到账按原分配顺序
  独立重算 FIFO 一致。
- `V19` 银行 `bank.db` 与结算付款编号一一对应、安排额一致、已结清出款额
  一致；银行出款不超安排；账户守恒 `Σ注资 − Σ出款 = 当前余额`；每编号
  仅一行最终记账（重送只增 `duplicate_count`）。
- `V20` 收入/退款/付款共用的受理序号全局唯一；登记/受理/抵扣/落账审计
  事件齐全；消息审计无处理器异常（非报价类重放的幂等由 V18/V19 与
  `S7-15` 覆盖，`V09` 只针对旧报价回复重放）。
- `V21`（烧制台账存在且登记了窑/工单时）当前全部有效炉次（issued/opened）
  物理合法：窑与配方存在且窑可烧该配方、炉次时长等于配方时长、合计片数
  ≤ 窑容量、每工单同配方且满足 `earliest ≤ start` 与 `end ≤ deadline`
  （到期恰好允许）、区间在生产时段内；与所有停窑区间及同窑其他有效炉次
  半开不重叠；每张工单至多属于一个有效炉次；已开炉次的
  `open_result.opened_tick` 与实际开烧一致。
- `V22` 最后一版排程的 `recompute_input` 快照可独立重跑 `optimize_schedule`，
  片数 / 完工和 / 字典序序列与落盘 `current_plan` 完全一致；`plan.instruction_ids`
  中的指令均存在且 `load_key` 属于本版 `load_keys`（未变复用 / 改排作废
  对账）。
- `V23` 确认 / 入库守恒：每份确认的结果覆盖炉次全部工单且合格数在
  `[0,工单片数]`；确认合格合计 = 各工坊 `workshop_state.json` 中按
  `work_order_id` 溯源的新片数，片号与入库回执一致、工坊内无重复片号；
  `firing_opened` 审计条数 = 已开炉指令数、`load_confirmed` 审计条数 =
  确认单数（重复开炉 / 重复确认不落新账）。

剧本专属断言以 `S0-* … S8-*` 编号写入各 `report.json`（剧本6 共 32 条
`S6-*`，剧本7 共 24 条 `S7-*`，剧本8 共 28 条 `S8-*`）。

## 7. 边界与说明

- 总线 actor 运行时是**确定性进程内模拟**：消息传递、断链、重放、崩溃清队
  都有显式实现与审计；它不是真实网络栈。服务的持久化与恢复逻辑与传输
  解耦（消息就是纯 dict 信封），寄出端与银行另有真实子进程 + SQLite
  验证（`mailing_stdio.py` / `bank_stdio.py`，测试以 kill/重启覆盖）。
  若要扩展为多机部署，只需为 `Bus.send` 提供 Unix socket/TCP 传输
  （`pottery/cli.py mail-server`、`bank-server` 已是 stdio 进程边界的
  样例）；召回范围同步消息 `recall_scope_sync` 与银行付款消息
  `bank_pay/bank_query` 走同一总线，CLI 也可直连各自 SQLite 落账/对账。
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

---

## 9. 工坊货款结算服务（新增）

### 9.1 领域模型与账本恒等式

结算服务 `pottery/settlement.py` 拥有独立目录 `settlement/`
（`settlement_state.json` 原子快照 + `settlement_events.jsonl` 审计），
银行 `pottery/bank.py` 拥有独立 SQLite `bank/bank.db`。两者与协调器/
工坊/寄出端/召回的存储互不共享，可分别重启。台账四类对象：

- **逐包裹收入 `revenue[parcel_id]`**：只在 `ingest_mailing(mail_rows)`
  时产生，权威来源是寄出端 `mail.db` 中 `status='sent'` 的行；
  `amount = locked_price`（原锁定价，入账后任何改价/改单都不改写），
  `parcel_id` 主键保证每包裹一次；未 sent（含召回拦截、延迟未确认）
  不产生收入。每行四个资金分项：
  `offset`（已抵扣退款）、`reserved`（已受理未最终的付款分配额=在途）、
  `arrived`（银行最终实际到账）、以及派生的
  `available = amount - offset - reserved - arrived`（可用额）。
  恒等式 `amount = offset + reserved + arrived + available` 由 `V18`
  逐行复算。
- **退款单 `refunds[refund_id]`**：客服登记「已办妥」退款，内容为
  `{refund_id, parcel_id（原包裹）, ws_id（派生自收入行）, amount}`；
  校验正整数、原包裹已有收入、`Σ 同一 parcel_id 的退款金额 + 本次
  ≤ 该包裹收入`。状态 `outstanding/partial/recovered`，`recovered`
  为已抵扣额，`links` 是本退款的逐笔配对副本。
- **付款单 `payments[payment_id]`**：运营请求内容为
  `{payment_id, ws_id, cap（正整数上限）}`；受理后固定
  `arranged_amount = min(cap, 当时可支付余额)` 与
  `allocations=[{parcel_id, amount}]`（FIFO 原分配顺序，不可变）；
  状态 `in_flight → settled`，结算后写 `bank_paid_amount` 与
  `arrivals=[{parcel_id, arranged, arrived}]`。
- **抵扣链接 `offset_links[]`**：只增台账，每条
  `{link_id, refund_id, parcel_id, amount, refund_accepted_seq,
  revenue_accepted_seq, tick}` 保留「哪笔退款、在什么受理序下、抵扣了
  哪个包裹的多少收入」的逐笔关系；一笔退款可拆多包裹，一片收入可被
  多笔退款抵扣。

收入入账、退款登记、付款/退款/付款受理共用全局单调计数器
`accept_seq`（`V20` 校验唯一），这就是「结算服务受理先后顺序」的
确定性依据；所有写操作先校验/试算、最后一次性 `DurableState.save()`
（原子替换快照），拒绝路径不建单、不占序号、不改余额。

### 9.2 FIFO 逐笔抵扣

`SettlementService._offset_sweep(ws_id)` 是收敛式配对引擎，在**每次**
可能改变自由池的受理后运行（退款登记、收入入账、付款结果落账释放）：

1. 取工坊内受理序最旧的未清退款（`recovered < amount`），缺口
   `need`；
2. 取工坊内受理序最旧且 `available > 0` 的收入包裹；
3. `take = min(need, available)`，增该包裹 `offset`、增退款
   `recovered`，追加一条 `offset_links` 与 `refund_offset` 事件；
4. 重复直到退款清或无合格收入（此时退款结转，等待后来收入或在途释放）。

注意抵扣池**只含** `available>0` 的收入：已到账（`arrived`）与已安排
在途（`reserved`）的份额都不可再抵扣——「新退款允许在银行结果未明期间
登记，但不能改写已安排付款或把在途金额当成可用款」「已经到账的历史
不能因退款改写」由此保证。付款安排同样以抵扣收敛后的
`payable_balance = Σ available` 为上限，并按收入受理序「最早剩余收入」
分配；同一工坊可有多笔 `in_flight` 付款，后受理的付款只看到前序付款
预留后的剩余。

### 9.3 独立银行与到账拆分

`BankService`（actor 总线地址 `bank`，另有 `bank_stdio.py` 真进程）：

- `fund(amount)` 增 `bank_account.balance`（`account_funded` 事件）；
- `pay(payment_id, ws_id, arranged_amount)` 以 `payment_id` 为主键：
  首次记账 `paid = min(arranged, balance)`（资金不足部分到账，余额为 0
  时 `paid=0`），扣减余额并落 `bank_payments` 最终行；同编号重送只增
  `duplicate_count` 并返回首次结果，**绝不二次扣款**；
- 银行结果经总线 `bank_pay_reply` / `bank_query_reply` 回结算；回执可被
  链路阻断（丢失）、延迟、重放。结算 `apply_bank_result` 是唯一落账
  入口且幂等：已 `settled` 的付款收到相同 `paid` 返回
  `duplicate_result`，收到不同结果拒绝（一笔付款只有一次最终结果）。
- 拆分规则严格按付款 **原分配顺序** 遍历 `allocations`，对银行出款
  `paid` 做顺序内 FIFO：`arrive_i = min(alloc_i, 剩余 paid)`；随后
  对每个分配行 `reserved -= alloc_i`（整笔预留释放）、
  `arrived += arrive_i`。未到账的短款因此回到 `available`，并立即触发
  抵扣收敛（可抵扣退款）或留待下次付款。

恢复对账两条路径：总线恢复后 `SettlementActor.reconcile_via_bus()`
对所有 `in_flight` 付款发 `bank_query`（剧本7 演示）；CLI/重启后用
`settle reconcile` 直读 `bank.db` 调 `reconcile_from_bank` 补落。
结算与银行各自重启都从磁盘重建（剧本7 在 P1 结果丢失后分别重启银行、
结算并对账；`tests/test_settlement.py` 另有重启持久化与 stdio 子进程
用例）。重送同一付款编号的 `settle pay` 也只返回原安排与当前状态
（未明时 `status=in_flight`），不重新分配。

### 9.4 查询视图

`SettlementService.workshop_view(ws)` / `all_workshops_view()` 与
`SettlementService.render_workshop/render_all` 提供：

- 工坊汇总：收入合计、已抵扣、在途、实际到账、可用；退款笔数/总额/
  已收回/未收回；付款笔数/在途数/安排合计/到账合计；
- **逐包裹**：`revenue_amount / offset_amount / in_flight_amount /
  arrived_amount / available_amount`、受理序、该包裹的全部抵扣链接与
  付款分配；
- **未收回退款明细**：编号、原包裹、登记额、已收回、未收回、状态与
  逐笔抵扣去向；
- **每笔付款**：编号、工坊、cap、固定安排额、原分配顺序、状态
  （在途/已结清）、银行最终出款合计与逐包裹「安排→实际到账」。

CLI `settle query --dir <D> [--ws <id>] [--json]` 输出该视图，
`--json` 还附带银行账户与全部付款记账；剧本7 结束时另写
`settlement_ledger.txt` 中文核对单与 `settlement_report.json`
（含 `stage_two_inflight_refund`、`stage_p1_partial_receipt_lost`、
`stage_after_p2`、`stage_after_reconcile`、
`stage_new_revenue_clears_debt` 阶段快照与 `required_beats` 节点）。

### 9.5 剧本7 的规定剧情与账目（可复现的数字证据）

演员表仅两家：甲 `jia` 蓝片初始 10 元 4 片（主线），丁 `ding` 白片
1 元 4 片（多工坊对照）；订单仍由既有协调器/保留/寄出协议自然产生。
甲工坊 FIFO 收入序与最终账目：

| 收入行 | 来源包裹 | 原锁定价 | 最终 抵扣 | 最终 到账 | 可用 | 说明 |
|---|---|---:|---:|---:|---:|---|
| R1 | `parcel-app-s7-r1-blue`（O7-1，t 早期） | 10 | 1（OL-000002，RF 经 P1 短款释放配对） | 9（P1 部分到账） | 0 | 甲价 10 时锁定 |
| R2 | `parcel-app-s7-r2-blue`（O7-2） | 10 | 3（OL-000001=1 来自 P2 短款；OL-000003=2 来自 P1 对 R2 的零到账份额） | 7（P2 部分到账） | 0 | RF-S7-1 的指定原包裹 |
| R3 | `parcel-app-s7-r3-blue`（O7-3，甲已改价 8） | 8 | 6（OL-000004，恢复对账后新收入） | 0 | 2 | 改价后新锁价；继续清欠款 |

剧情节拍（与题面要求一一对应，全部有 `S7-*` 断言）：

1. O7-1/O7-2 双片真实寄出并 COMPLETED，两次 `settle ingest` 确认
   R1=10、R2=10（丁 W1/W2 各 1），重复入账幂等跳过；
2. 银行注资 9；`PAY-S7-1`（甲，cap=12）→ 安排 **12**，原分配
   `R1=10 + R2=2` 并预留；`PAY-S7-2`（甲，cap=10）→ 最早剩余只有
   R2 的 8，安排 **8**，分配 `R2=8`；两笔在途并存，甲 20 元收入
   全部 `reserved`，可支付余额 0；第三笔 `PAY-S7-EMPTY` 被
   `NoPayableBalance` 拒绝（无单、无序号、无账目改动）；
3. 在两笔结果未明期间登记 `RF-S7-1`（原包裹 R2，金额 10=该包裹收入
   上限）：自由池为空 → 全额结转 `outstanding=10`，已固定付款分配
   不变；随后验证金额非正、R1 登 11 超上限、未知包裹、同号异额冲突、
   同号同内容幂等、付款号冲突/幂等；
4. 阻断发往结算的链路后下发 P1：银行余额 9 → 出款 **9/12**（部分），
   `bank_pay_reply` 被总线阻断（`messages.jsonl` 有 blocked 审计，
   **回执丢失**）；结算侧 P1 仍 `in_flight`；随后 `crash_restart_bank`
   重开同一 `bank.db`，P1 结果 9 仍在，重送 `bank.pay(P1,...)` 返回
   duplicate 且余额不二次扣；
5. 再注资 7 下发 P2：银行出款 **7/8**，回执正常到达 → 按原序 R2
   到账 7，释放 1 元短款并立即 FIFO 抵扣 RF（RF 已收回 1、欠 9）；
6. `crash_restart_settlement` 用同一快照重建台账（P1 原安排与 1 条
   抵扣链接不丢）；恢复链路后 `reconcile_via_bus` 发 `bank_query`，
   补应用丢失的 P1 结果：按原分配序 `R1→9、R2→0`；释放的
   `R1 短款 1` 与 `R2 份额 2` 依次抵扣 RF（累计收回 4、尚欠 6）；
   重放 `bank_query_reply` 与重复 `apply_bank_result` 均幂等
   （链接仍 3 条、到账不重复）；
7. 甲蓝 10→8（晚于 R1/R2 锁定）后 O7-3 以新价锁 R3=8 寄出，
   `ingest` 新收入即按 FIFO 抵扣 RF 剩余 **6** → RF 全额收回，
   R3 余 2 可用；随后甲再改 99，三笔历史收入仍 10/10/8；
8. O7-4 复用召回：`jia-blue-4` 绑定问题批 `jia::G-S7-RECALL`，
   召回生效同步后蓝片确认被闸门 `recall_blocked`、订单
   `RECALL_INTERCEPTED`（9 元锁价不变）→ 蓝片无收入；同单丁白
   W4 已确认寄出 → 丁工坊计收入 1 元（题面首段规则的跨服务证据）；
9. 丁工坊 W1..W4 各 1 元；银行再注资 10，`PAY-DING-1`（丁，cap=3）
   按最早收入分配 W1/W2/W3 各 1，银行全额出款 3 并到账，W4 留可用；
   丁视图不含甲的退款/付款（工坊隔离）；
10. 银行总账守恒：注资 9+7+10=26，出款 9+7+3=19，余额 7；三个付款
    编号各一条最终记账。

剧本7 共 24 条 `S7-*` 断言，`verify_directory` 对其产物复算 43 条
不变量（含新增 V17–V20），`tests/test_settlement.py` 另含 12 个
测试方法（领域规则、交错链路、重启持久化、CLI、银行 stdio 子进程）。
运行 `./run_settlement_demo.sh` 或 `python3 demo.py settlement-demo`
可复现并在结尾打印完整中文核对单。

---

## 10. 共用窑炉烧制调度服务（新增）

`pottery/firing.py` 是与传输无关的调度台账核心（`FiringService` + 纯函数
`optimize_schedule` + 总线 actor `FiringActor`），`pottery/firing_scenario.py`
是剧本8 `kiln_scheduling`；它在不改动既有订样协议的前提下，把“待烧色片”
的生产调度与“烧后合格品回库交易”接成一条闭环。状态独立落在
`<剧本目录>/firing/firing_state.json`（原子快照）+ `firing_events.jsonl`
（逐条受理审计，带全局单调 `seq` 与逻辑 tick）。

### 10.1 领域模型与硬约束

- **时间**：整数刻度；一次模拟的固定生产时段为 `[0, horizon)`，默认
  `horizon=16`（即十六个刻度位置 0..15）。所有区间一律半开
  `[start, end)`：**首端计入、末端不计**；工单 `deadline` 是“最迟完工
  时刻”，允许 `start + duration == deadline`（恰好到期）。
- **配方 `recipes`**：`recipe_id → duration`（固定正整数时长）。
- **窑 `kilns`**：`kiln_id → {capacity, recipes[]}`；至多登记
  `MAX_KILNS=3` 台，超出抛 `KilnLimitError`；窑只能烧其 `recipes` 内配方，
  炉次合计片数（按工单 `qty` 求和）≤ `capacity`。
- **工单 `orders`**：`order_id` 唯一，记录 `ws_id`、`color`（必须是该工坊
  色卡已有颜色；剧本 / CLI 分别从活工坊与 `ws_<id>/workshop_state.json`
  取色卡快照传入 `workshop_colors` 校验）、`recipe_id`、正整数 `qty`、
  `earliest`、`deadline`，以及提交时的 `workshop_colors` 快照。尚未开炉
  （状态 `pending/scheduled`）的工单至多 `MAX_PENDING_ORDERS=12` 张。
  同号同内容重提幂等返回原单；同号异内容抛 `OrderIdConflict`（拒绝不占
  序号）。
- **炉次 / 指令 `loads`**：一次排程产出的每个炉次就是一条开炉指令
  `FIRE-####`，字段含 `kiln_id/recipe_id/duration/start_tick/end_tick/
  order_ids（排序）/piece_total/load_key/status`。同一工单必须整批同炉；
  同一炉可合烧不同工坊但**同配方**的工单。
- **停窑 `shutdowns`**：`sd_id → {kiln_id,start,end}`；登记时与该窑所有
  **已开炉次**的实际烧制区间做半开重叠检测，重叠即抛
  `ShutdownOverlapsFiredLoad` 并落 `shutdown_rejected` 审计、不写台账。
  与未开炉计划重叠是允许的——那正是改排的输入。

### 10.2 三级优化目标与精确算法

`replan()` 以当前时钟 `now`、全部窑 / 配方 / 停窑、已开炉次（成员、窑、
**实际开烧时刻**固定为硬占用）和所有未开炉工单为输入调用
`optimize_schedule`，目标严格按题面字典序：

1. **按期排入的色片总数最大**：`Σ 被排工单 qty`（片数，不是工单数）；
2. **这些工单的完工时刻之和最小**：合炉工单在同一 `end = start + duration`
   完工，贡献 `len(order_ids) * end`（每张工单计一次，与片数无关）；
3. **炉次序列字典序最小**：炉次先按 `(start_tick, kiln_id)` 排序，每个
   炉次的比较键为 `(start_tick, kiln_id, tuple(sorted(order_ids)))`，
   序列按 Python 元组 / 列表字典序比较（短前缀更小）。

算法是**扫描序分支限界 DFS**：外层遍历刻度 `t`（只排 `t >= now`），内层
按窑编号遍历槽位 `(t,k)`，每槽决定“不开炉”或枚举该窑可烧配方的工单
非空子集作为炉次动作（容量 / `t ≥ max earliest` / `t+d ≤ min deadline` /
不与停窑和已开炉位掩码重叠）；DFS 维护已选炉次键序列（扫描序即裁决序，
故已选键构成最终序列前缀）、累计片数与完工和、各窑 `busy_until`。
全局 incumbent 用完整三级键比较；剪枝使用安全的片数上界、完工和下界，
以及仅在数值目标至多打平 incumbent 时启用的**前缀字典序剪枝**
（前缀已在首个差异处更大 / incumbent 是其真前缀则子树不可能更优）。
分支按 `(-片数, 完工贡献, 字典序键)` 排序以尽早取得强 incumbent。
规模上限下实测：12 单全宽松对抗例约 4.3 s（2.9 万节点），剧本10 单混合
约束约 40 ms；`tests/test_firing.py` 另以 40 组随机小实例与无剪枝
集合装载暴力参照差分、并与记忆化 DP 互验，结果零分歧。每次排程还在
`current_plan.recompute_input` 存下完整输入快照，供 `V22` 从落盘独立
复算。

### 10.3 指令身份对账与开炉协议

- 每次 `replan` 递增 `plan_rev` 并求新最优序列；把新炉次的规范化键
  `load_key = kiln|start|duration|sorted(orders)` 与当前 `issued` 指令
  对账：**键完全相同的炉次复用原 `FIRE-####` 指令**（`plan_rev` 更新，
  发送历史 / 指令编号不变，“完全未变的炉次可继续使用原指令”）；新键发
  新指令；不在新序列中的旧 `issued` 指令置 `superseded`，并尽量按工单
  集合血缘填 `superseded_by`（先精确匹配工单集，再按交集）。
- 开炉 `open_firing(iid)`：
  - `opened` 且有 `open_result` → 返回原结果并带 `duplicate=True`
    （**一次开炉只发生一次；成功指令的重送能查到原结果**）；
  - `superseded/withdrawn` → 落 `open_rejected_stale` 审计并抛
    `InstructionStale`；总线 actor 把它翻译成 `firing_open_reply
    {ok:False, reason:"InstructionStale"}`；
  - `issued` 但 `clock.now() != start_tick` → `WrongOpenTick`
    （开炉必须在指令指定时刻执行）；
  - 成功则置 `opened`，记录 `opened_tick = actual_start_tick = now`、
    `actual_end_tick = now + duration`（**每炉从实际开炉起占窑满一个
    配方时长**），工单迁 `firing`，落 `firing_opened` 审计。
- **交错受理顺序**：所有状态变更都是单线程同步的服务调用，每条审计带
  单调 `seq` 与 tick；总线 `pump_one` 逐条投递。停窑登记 / 改排与开炉
  请求无论经直连还是总线，都按实际调用 / 投递顺序原子生效——剧本8 用
  “t=0 把旧 `FIRE-0002` 开炉请求投入队列、t=1 停窑改排、t=2 才投递”
  证明晚到的旧指令按受理顺序被拒；用“阻断 dispatcher 链路 → 首次回执
  blocked 丢失 → 解除后重送”证明回执丢失 / 重复下幂等恢复。
- `World.crash_restart_firing()` 注销 actor、清除发往 `firing` 的在途
  消息并用同一 `firing/` 目录重建 `FiringActor`（同一 Clock，时间不倒退）；
  `crash_restart_workshop(ws_id)` 同理重建工坊 actor。

### 10.4 完工确认、合格片入库与既有交易闭环

- `confirm_load(load_id, {order_id: qualified})` 必须一次性覆盖炉次全部
  工单；`qualified` 为整数且 `0 ≤ q ≤ 工单 qty`；且当前 tick ≥
  `actual_end_tick`（烧满时长）。首确认落 `confirmation`（含
  `confirm_id=CF-<iid>`、`accepted_seq`、每工单 `receipts`）与
  `load_confirmed` 审计；**相同结果重提返回原确认（`duplicate=True`，
  不再触发入库）；改报任何数量抛 `ConfirmationConflict`**。
- 入库经可注入 `inventory_sink`：`World` 把它接到
  `WorkshopActor.receive_fired_pieces(work_order_id, color, qualified,
  recipe_id, confirmed_tick)`。新片追加到该工坊对应色卡 `pieces`，状态
  `available`，带 `origin:"kiln_fired"`、`work_order_id`、`recipe_id`、
  `fired_confirmed_tick`；片号确定性为
  `<ws_id>-<color>-fired-<work_order_id>-<k>`。工坊侧按
  `work_order_id` 查已有溯源片：重复入库 / 重启重放直接返回原片号与
  `duplicate=True`，**绝不重复增加可售库存**；`qualified=0` 不建片并留
  `zero_qualified_no_inbound` 回执。烧制服务台账的
  `inventory_receipts[oid]` 与工坊色卡互为证据，`V23` 全量对账。
- 新片**不另建价格体系**：它属于既有色卡，报价 / 保留 / 本地售卖 /
  订样选择全部走原流程（`WorkshopActor._on_quote/_on_reserve/
  control_local_sale` 按 `color_cards[color].price` 与 `pieces[].status`
  工作）。剧本8 演示：新乙白被本地顾客买走且已售片不可再售；清掉竞争
  库存并临时改价后，既有协调器订单 `app-s8-fired-retain` 实际保留两片
  新烧制片并经寄出端 `sent` 完成；第二张订单 `app-s8-original-trade`
  则同时保留一片新甲蓝与一片**原有**丁白，重启后原有片仍可本地购买。
- 新片没有用料登记时不带 `glaze_batch` 字段，邮寄包裹该字段为空，进入
  召回服务既有的 `untraced_parcels` 未追溯桶——**不按颜色 / 工坊推测
  批次**。

### 10.5 剧本8 时间线与证据索引

演员表 `FIRING_CAST`（甲蓝@10×2 原片、乙白@8×2、丙蓝@6×1、丁白@2×3、
戊蓝@12×1）与 10 张工单、R-LOW(d3)/R-HIGH(d5)、K1(6,LOW)/K2(8,
LOW+HIGH)/K3(4,HIGH) 构成确定性剧情；完整逐拍断言为 28 条 `S8-01…S8-28`，
落盘后 `verify_directory` 另跑 24 条 V 检查（含 V21–V23），剧本合计
52 条全过。结构化产物 `firing_report.json`（阶段快照 + `required_beats`
规定节点布尔）与 `firing_ledger.txt`（`FiringService.render_query` 中文
调度总览 + 交易衔接 JSON）。一键复现：

```bash
./run_firing_demo.sh                 # 产物 runs/firing-demo-<时间戳>/
python3 demo.py firing-demo --root /tmp/firing
python3 -m pottery.cli scenario kiln_scheduling   # 单剧本
python3 -m pottery.cli verify runs/firing-demo-<时间戳>/kiln_scheduling
python3 -m unittest tests.test_firing -v           # 17 个测试方法
```

`tests/test_firing.py` 覆盖优化器三级目标 / 容量 / 半开区间 / 当前时刻 /
固定炉次 / 随机暴力差分，服务限额 / 幂等冲突 / 停窑重叠 / 指令生命周期 /
开炉时刻与幂等 / 确认冲突与入库幂等 / 重启持久化，以及剧本8 端到端与
`firing` CLI 后端（含拒绝退出码 2）。
