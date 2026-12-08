# 架构设计文档 (`bodyweld_qc_parser`)

## 1. 系统定位与数据流

`bodyweld_qc_parser` 处理白车身焊装产线视觉复检设备与质检员终端持续推送的 Markdown 围栏混合工单流，输出经过工艺规范版本绑定、缺陷代码强校验与多规则仲裁的装配放行或停线指令。

端到端流式管线由八个职责物理独立的子包按有向无环图（DAG）分层协作：

1. **持久化底座层（`weld_session_store`）**：使用 SQLite WAL 模式存储工艺规范版本表（`process_specs`、`spec_meta`）、VIN 会话断点表（`vin_sessions`）、幂等放行账本（`release_ledger`）与异常隔离表（`quarantine_records`）。所有写操作采用 `BEGIN IMMEDIATE` 事务与版本号乐观锁。
2. **字节解码层（`utf8_span_stitcher`）**：逐字节状态机完成流首 UTF-8 BOM 剥离、CRLF/LF 跨块归一、多字节汉字/焊接符号/组合字符跨块拼接，以及非法 UTF-8 续字节和截断 EOF 尾字节的 `\ufffd` 替换恢复，同时记录精确字节偏移、字符偏移与字素簇偏移。
3. **工位缓冲与背压层（`station_feed_buffer`）**：为每个 VIN 维护独立的 `bytearray` 缓冲与读头指针 `head`，仅在消费前缀超过阈值且占总容量一半以上时执行压缩，保证线性均摊开销；超出单 VIN 配额抛出背压拒绝异常，超出全局配额时优先驱逐空闲非在途 VIN 槽位。
4. **增量词法扫描层（`fence_block_lexer`）**：逐字符读取拼接文本并按逻辑行驱动围栏状态转换。区分行内反引号与围栏边界、跟踪引号内转义序列（含 `\uXXXX`）与大括号/中括号嵌套深度、强制执行单行字符数与单块字节数上限，并识别显式续流边界。
5. **协议阶段状态机（`ticket_stage_fsm`）**：在 `SUMMARY_PROSE`、`DEFECT_ITEM_BLOCK`、`AWAITING_ACTION`、`REWORK_ACTION_BLOCK` 与 `RESYNC_SEEK` 之间转换。支持 JSON 与结构化 KV 两种围栏负载，并将孤立返修指令、无主闭合围栏及语法故障转化为可隔离的故障事件。
6. **缺陷代码与公差校验层（`defect_code_validator`）**：依据当前会话绑定的工艺规范版本，核验缺陷国标/厂标编码、停用状态、车身区域白名单与千分位/带单位计量数值（熔核直径 `mm`、板间隙 `mm`、压痕深度 `%`、电极压力 `N`/`kN`）。
7. **异常隔离与续流恢复层（`broken_ticket_quarantine`）**：对受损帧、未知或停用缺陷码、超长/超深负载及规范切版丢弃的半帧生成确定性指纹并落库；同时提供字节级续流扫描器，定位下一个合法围栏或重同步标记。
8. **放行裁决与早吐策略层（`rework_release_policy`）**：对无结构风险的外观综述立即早吐 `EARLY_ADVISORY`；对含虚焊、烧穿、漏焊、裂纹等高危关键词的说明暂扣等待整块校验。整块到达后完成多规则冲突仲裁（如操作员申请放行与强制停线冲突时以最严安全级别覆盖），并在原子事务中核对当前活跃规范锁版本与幂等键。

## 2. 跨模块状态与工艺规范版本传播

当工艺工程师通过 API 或协调器切换或回滚焊装工艺规范（例如 `GBW-2026.1` 切换至 `GBW-2025.1`）：

1. `weld_session_store.switch_active_spec` 以 `expected_lock_revision` 乐观锁原子更新 `spec_meta`，并将所有绑定旧版本的活跃 `vin_sessions` 标记为 `STALE_ISOLATED`。
2. `station_feed_buffer.on_spec_version_changed` 清空旧纪元 VIN 槽位中的未消费残余字节并产出 `StaleFrameDrop`。
3. 协调器重置受影响 VIN 的拼接器、词法扫描器与状态机，并将未完结半帧登记至 `broken_ticket_quarantine`（`STALE_SPEC_PARTIAL_FRAME`），避免旧规范半帧混入新规范流或产生脏提交。
4. 即使在并发窗口下有旧帧抵达 `rework_release_policy`，`commit_release_decision` 仍会在 SQLite 事务内再次核对 `(expected_spec_version, expected_lock_revision)`，彻底阻断陈旧版本提交。

## 3. 任意切分等价性保障

整个解析链路在 `utf8_span_stitcher` 逐字节消费并归一化行尾，在 `fence_block_lexer` 按字符驱动且仅在换行符或流结束时结算逻辑行与结构诊断，因此无论同一份 UTF-8 字节流以单字节、随机分块还是整包输入，生成的词法记号、状态机事件、字符偏移、仲裁结论与隔离指纹均完全一致。
