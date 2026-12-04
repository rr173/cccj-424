"""社区陶艺工坊 · 双色订样协调模拟系统。

模块划分
--------
model      领域常量、状态机、消息信封与字典序工具
store      原子 JSON 持久化、JSONL 审计日志、逻辑时钟
bus        进程内消息总线 / actor 框架（可断链、延迟、重放、崩溃）
workshop   独立工坊服务：本地色卡 / 价格 / 库存 / 短时保留 / 数量门槛
mailing    独立持久的样品寄出接收端（SQLite）
coordinator 协调服务：同轮报价、最低价+字典序选组合、双片同承诺、恢复
customer   模拟客户（只接收明确结论）
verifier   不变量校验与证据核对
scenarios  故障 / 价格逆转 / 重放 / 字典序等剧本
cli        命令行入口
mailing_stdio  可独立进程运行的持久接收端（JSON-lines over stdio）
"""

__version__ = "1.0.0"
