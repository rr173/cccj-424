"""社区陶艺工坊 · 双色订样协调模拟系统。

模块划分
--------
model      领域常量、状态机、消息信封与字典序工具
store      原子 JSON 持久化、JSONL 审计日志、逻辑时钟
bus        进程内消息总线 / actor 框架（可断链、延迟、重放、崩溃）
workshop   独立工坊服务：本地色卡 / 价格 / 库存 / 短时保留 / 数量门槛 / 釉料绑定
mailing    独立持久的样品寄出接收端（SQLite；召回范围闸门）
coordinator 协调服务：同轮报价、最低价+字典序选组合、双片同承诺、恢复
recall     釉料批次台账（原料/分装/混成来源图）、片绑定、召回单与处置报告
recall_scenario  剧本6：混批召回 / 回执丢失 / 延迟确认 / 断链恢复端到端演示
bank       独立持久的银行付款接收端（SQLite bank.db：注资、按付款编号唯一出款）
settlement 工坊货款结算服务：寄出收入确认、退款 FIFO 抵扣、付款安排与到账拆分
settlement_scenario 剧本7：两笔在途付款期间退款 / 部分到账回执丢失 / 双端重启对账
firing     共用窑炉烧制调度：窑/配方/停窑/工单、三级最优排程、指令对账与开炉、
           完工确认与合格片幂等入库（原子快照 + JSONL；FiringActor 走总线）
firing_scenario 剧本8：停窑改排 / 旧指令迟到被拒 / 丢回执重送 / 新指令开烧 /
           合格片接入既有订样与本地售卖 / 各方重启恢复
customer   模拟客户（只接收明确结论）
verifier   不变量校验与证据核对（含 V14/V16 召回、V17–V20 结算/银行落盘不变量）
scenarios  故障 / 价格逆转 / 重放 / 字典序 / 召回 / 货款结算等剧本
cli        命令行入口（demo / scenario / verify / mail-server / bank-server /
           recall / settle / bank / recall-demo / settlement-demo）
mailing_stdio  可独立进程运行的持久寄出接收端（JSON-lines over stdio，含 recall_sync）
bank_stdio     可独立进程运行的持久银行接收端（JSON-lines over stdio）
"""

__version__ = "1.0.0"
