# 分阶段捕获

日志清空时，当前记录和按阶段查询的结果失去同步，后续日志也无法从旧视图读到。

本题的 phase_log.Journal() 是可直接挂载到 Python logger 的 logging.Handler。只处理 logger 已经送达的记录，不改 logger 配置。仅需覆盖单线程同步程序和单事件循环中的 asyncio 任务。无活动阶段时忽略日志。

- with journal.phase(name, minimum=None) 进入阶段。name 是非空字符串。minimum 是非负整数（排除 bool），或用 None 继承外层阈值，无外层时默认 0。显式指定可以提高或降低阈值。只有最内层活动阶段接收达到其阈值的记录。退出时恢复上层状态，原异常继续抛出。
- 新建异步任务继承创建时的上下文，之后各任务的阶段栈独立。所有上下文共用同一个日志仓库，同名阶段共用同一个列表。允许退出后重复进入，同一个上下文栈内禁止重复进入已有名称。名称、阈值不合法或重复嵌套均抛 ValueError，且不改变活动状态。
- journal.get_records(name) 按名称返回持久的实时 list，尚未进入过的名称也能提前取得空列表。journal.records 属性与当前名称的上述列表是同一对象。元素为原始 LogRecord，按实际接收顺序排列。调用方不会修改列表与记录。
- journal.clear() 清空当前名称的全部记录，其他阶段不受影响。持有旧引用时也应立刻看到清空与后续新增。无活动阶段时使用 records 或 clear() 抛 RuntimeError。
