# 协议规范与接口契约 (`bodyweld_qc_parser`)

## 1. 流式工单报文协议

报文为 UTF-8 文本流（允许流首携带可选 BOM `\xef\xbb\xbf` 以及 `\r\n`/`\n` 混合换行），由自然语言综述段与 Markdown 围栏结构块交替组成：

### 1.1 综述段（`SUMMARY_PROSE`）
- 普通文本行记录工位巡检观察，可包含中文说明、焊缝测量符号（如 `⌀4.8mm`、`±0.1mm`、`⚡`）以及行内反引号引用（如 `` `BW-SPAT-03` ``）。
- 仅包含轻微外观观察的句子立即早吐 `EARLY_ADVISORY`；若包含高危结构关键词（`虚焊`、`漏焊`、`烧穿`、`裂纹`、`HOLD_LINE`、`SCRAP_SHELL` 等）或引用 `MAJOR`/`CRITICAL` 级别缺陷码，则标记 `HELD_FOR_FULL_BLOCK`，等待对应围栏块完成整块校验。

### 1.2 缺陷条目块（`weld-ticket` / `weld-defect` / `weld-inspect`）
- 由行首 3 个及以上反引号（`` ``` ``）或波浪号（`~~~`）加标签开启，由同字符且长度不少于开围栏的闭合行结束。
- 支持 JSON 对象/数组或结构化键值对（`key: value` / `key = value`，多缺陷项可用 `---` 分隔）。
- 常用字段：`ticket_id`、`vin`、`station_id`、`spec_version`（可选，若声明则必须与当前活跃规范一致）、`spot_id`、`zone`、`defect_code`、`nugget_mm`、`sheet_gap_mm`、`indentation_pct`、`force_n`（支持千分位与 `N`/`kN` 单位换算）、`defect_count`、`notes`、`requested_action`、`idempotency_key`。

### 1.3 返修动作块（`weld-rework` / `weld-action` / `weld-release`）
- 关联前序待定 `ticket_id`（或携带内联 `defects` / `no_defects: true`），声明操作员申请的处置动作：
  `RELEASE_GATE` < `ADVISORY_LOG` < `REWORK_POLISH` < `REWORK_SPOT_ADD` < `REWORK_TIG` < `HOLD_LINE` < `SCRAP_SHELL`。
- 仲裁规则：最终动作取缺陷规范强制要求与操作员审慎升级中的更严级别；若操作员申请低于强制要求，则强制覆盖并记录 `SAFETY_OVERRIDE` 冲突轨迹。

### 1.4 续流重同步标记
- 独立行 `===RESYNC===`、`---TICKET---` 或 `<<<RESYNC>>>` 可强制中止损坏或未闭合的前序围栏并将状态机复位至 `SUMMARY_PROSE`，保证后续工单继续解析。

## 2. 内置焊装工艺规范与缺陷代码字典

| 缺陷代码 | 含义 | `GBW-2025.1` 级别 / 动作 | `GBW-2026.1` 级别 / 动作 |
|---|---|---|---|
| `BW-COLD-01` | 虚焊/冷焊 | `CRITICAL` / `HOLD_LINE` | `CRITICAL` / `HOLD_LINE` |
| `BW-BURN-02` | 烧穿/焊穿 | `CRITICAL` / `HOLD_LINE` | `CRITICAL` / `HOLD_LINE` |
| `BW-SPAT-03` | 表面飞溅 | `COSMETIC` / `ADVISORY_LOG` (限 3 处) | `COSMETIC` / `ADVISORY_LOG` (限 2 处) |
| `BW-MISS-04` | 漏焊/缺焊点 | `CRITICAL` / `HOLD_LINE` | `CRITICAL` / `HOLD_LINE` |
| `BW-EDGE-05` | 焊点偏边 | `MAJOR` / `REWORK_SPOT_ADD` | `MAJOR` / `REWORK_SPOT_ADD` |
| `BW-INDENT-06` | 压痕超深 | `MAJOR` / `REWORK_TIG` | `MAJOR` / `REWORK_TIG` |
| `BW-CRACK-07` | 焊核裂纹 | `CRITICAL` / `SCRAP_SHELL` | `CRITICAL` / `SCRAP_SHELL` |
| `BW-SHIFT-08` | 焊点偏移 | `MINOR` / `REWORK_POLISH` | `MINOR` / `REWORK_POLISH` |
| `BW-MARK-09` | 电极压印痕迹 | `COSMETIC` / `ADVISORY_LOG` | 已停用（强校验隔离） |
| `BW-HAZ-10` | 热影响区脆裂 | 未定义 | `CRITICAL` / `HOLD_LINE` |

白车身区域白名单：`A_PILLAR`、`B_PILLAR`、`ROCKER_SILL`、`FLOOR_PAN`、`ROOF_RAIL`、`DOOR_RING`、`DASH_CROSS`。

## 3. HTTP API 契约

- `GET /healthz`：服务健康检查与当前活跃工艺规范版本、锁版本号、全局滞留字节数。
- `GET /routes`：返回全部 HTTP 路由清单。
- `GET /api/v1/specs`：列出全部工艺规范配置与当前生效版本。
- `POST /api/v1/specs/switch`：提交 `{"target_version": "GBW-2025.1", "expected_lock_revision": 1}`，乐观锁冲突返回 `409`。成功响应除 `active_spec` 与 `isolated_stale_frames` 外，还返回 `chain_verdicts`：逐在途链给出可核验裁决——`COMMITTED_CONTINUE_REWORK`（裁决已原子提交，返修按已提交裁决继续，附 `release_id`/已提交动作）或 `INVALIDATED_PENDING`（待决链作废并隔离，附 `quarantine_id` 与保留原始焊点数据的 `dropped_excerpt`/`payload_sha256`）。
- `POST /api/v1/streams/ingest`：提交 `{"vin": "...", "station_id": "...", "stream_text": "...", "chunk_size": 7, "eof": true, "idempotency_key": "..."}`，返回早吐列表、放行裁决与隔离记录；超出背压配额返回 `429`。
- `GET /api/v1/releases?vin=...&spec_version=...`：查询已原子提交的放行/停线记录。
- `GET /api/v1/quarantine?vin=...`：查询异常工单隔离清单与原因分布汇总；汇总直接聚合持久化台账，与记录逐条对应，重启后保持一致，重复坏帧不虚增计数。
- `GET /api/v1/sessions?vin=...`：查询 VIN 会话断点与内存缓冲水位遥测。
