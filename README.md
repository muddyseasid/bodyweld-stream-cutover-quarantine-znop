> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 整车焊装产线质检工单流式解析与缺陷代码强校验 (`bodyweld_qc_parser`)

面向汽车白车身（BIW）焊装产线视觉复检与人工质检工单的增量流式解析、缺陷代码强校验与装配放行裁决服务。系统基于 Python 3.11 纯标准库构建，无第三方运行时依赖，通过 SQLite WAL 持久化焊装工艺规范版本、VIN 工位会话断点、幂等放行账本与异常隔离记录。

## 核心能力

- **工位流式接入与背压隔离**：按 VIN 隔离有界字节缓冲与头指针压缩，防止长流拼接退化并执行单车/全局配额背压。
- **跨块 UTF-8 与偏移拼接**：处理流首分片 BOM、CRLF/LF 混用、多字节汉字/焊缝测量符号（`⌀`、`±`、`⚡`）与组合字符的跨块拼接及异常续字节恢复。
- **Markdown 围栏增量词法扫描**：识别 `weld-ticket` / `weld-rework` 围栏开闭、行内反引号、JSON/KV 转义序列与嵌套深度上限，保证单字节、随机分片与整包流解析结果完全一致。
- **多阶段协议状态机与强校验**：串联综述段、缺陷条目段与返修动作段；按当前工艺规范版本校验焊点缺陷代码枚举、停用代码、白车身区域白名单与熔核直径/板间隙/压痕/电极压力公差。
- **早吐与整块裁决分级**：无风险的外观说明与轻微飞溅提示立即早吐；涉及虚焊、烧穿、漏焊、裂纹等结构风险及放行/停线动作的工单在整块校验与多规则冲突仲裁通过后原子落库。
- **异常隔离与续流恢复**：对未闭合围栏、非法转义、超深嵌套、未知缺陷码或规范切版遗留半帧执行隔离登记，并通过显式续流标记或下一合法围栏边界恢复后续工单解析。

## 快速运行

所有测试与 CLI 命令均基于 Python 3.11 标准库运行，默认将运行时 SQLite WAL 数据写入 `DATA_DIR` 或系统临时目录，不污染源码目录。

```bash
# 运行完整单元测试与接口测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行端到端产线流式演示（包含早吐、虚焊覆盖放行、幂等重试、异常续流与规范切版隔离）
PYTHONPATH=src python3 -m bodyweld_qc_parser.cli demo

# 运行吞吐、P95 时延与 tracemalloc 峰值内存基准测试
PYTHONPATH=src python3 -m bodyweld_qc_parser.cli bench --items 600

# 运行随机切分三态等价性与对抗畸形流验证
PYTHONPATH=src python3 -m bodyweld_qc_parser.cli fuzz --seed 42 --iterations 40

# 启动 HTTP API 服务（默认监听 0.0.0.0:8000）
PYTHONPATH=src python3 -m bodyweld_qc_parser.cli serve --host 0.0.0.0 --port 8000
```

## Docker Compose 部署

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18333/healthz
curl -s http://127.0.0.1:18333/routes
docker compose down --remove-orphans
```

## 文档索引

- 架构与模块分层设计：[docs/DESIGN.md](docs/DESIGN.md)
- 协议格式、缺陷代码字典与 HTTP 契约：[docs/SPEC.md](docs/SPEC.md)
