# 衡枢自治运维（HENGSHU AutoOps）方案 v2

> 状态：评审稿 v2（融合用户开发提示词 `hengshu-aiops-prompt.md`；未动工）
> 阶段铁序：**S0 → S1 → S2 → S3，不许跳**。S0 不带任何 AI，先做地基。

## 1. 为什么支持（购买理由）

B 类客户（气隙机房：政务/军工/能源/金融内网）——机器不能联网，出问题没人能远程排查，集成商派人飞一次现场 = 差旅 + 工时 + SLA 违约，单次万元级。所有成熟 AIOps 都是 SaaS 或依赖云端大模型，**它们进不了那个房间**。

数据已就位：GPU 指标/心跳/服务状态/录屏/审计/webhook 采了大半年。推理入口自带（衡枢 router:9000 OpenAI 兼容）。**边际成本远低于表象，且这是第一个购买理由直接挂客户钱包的功能。**

**存在的唯一理由：整套东西离线可运行，不依赖任何外网调用（含模型下载/遥测/崩溃上报）。**

## 2. 硬约束（两版合并后的全集，违反即返工）

| # | 约束 | 来源 |
|---|---|---|
| C1 | **日志/指标/事件绝不进向量库**——结构化存储 + 时间/节点/级别/关键词精确过滤；向量库只存知识 | 两版一致 |
| C2 | **模型地址可配** `AIOPS_LLM_ENDPOINT` + `AIOPS_LLM_MODEL`（OpenAI 兼容）：本机 CPU / 集群 GPU 节点 / 客户自 endpoint；**空值=纯规则模式，功能完整可用不报错**（硬要求） | 提示词强化 |
| C3 | **自愈四级 L0-L3，默认 L1**；L3 白名单仅三动作（重启容器/清过期日志/清 /tmp 缓存）；禁止清单硬编码不可配 | 两版一致 |
| C4 | **不占生产 GPU**——AIOps 组件默认纯 CPU；需 GPU 时客户显式指定节点并在控制台标注「该卡被管理面占用」 | 提示词新增 |
| C5 | **防雪崩**：同一动作同一时刻全集群只允许 1 个节点执行（排队串行） | 提示词新增 |
| C6 | 免责链完整事务：快照→执行→验证→失败自动回滚→审计+录屏（asciinema 复用） | 两版一致 |
| C7 | 不引入 K8s Operator/Kafka/Celery；不改 license/Ed25519/凭据逻辑；不重写现有采集，只增量扩展 | 两版一致 |
| C8 | 全程离线，零外网调用 | 提示词强化 |

## 3. 架构

```
Agent × N（增量采集）──心跳/指标/日志增量──▶ Redis
                                        │
hsops 自治运维引擎（新进程 :9200，纯 CPU）◀─┘
  ├─ 采集汇聚：节点健康档案 + 日志库（SQLite FTS5）
  ├─ 规则引擎：rules/*.yaml 声明式匹配 → 诊断+建议
  ├─ 趋势器：磁盘/硬件/容量三外推
  ├─ 对话层：意图路由 → SQL 检索 / 知识 RAG / 规则库（LLM 可空）
  └─ 自愈器：L0-L3 策略 + 免责链 + 防雪崩串行锁
console UI：设备画像页 / 告警与命中规则 / 运维助手对话 / 动作审计回放
```

- **hsops 独立进程**（与 hse 同构，FastAPI+Redis，气隙双架构 tar）——console 挂≠运维停。
- 日志库/健康档案：**SQLite on console 机**（`AIOPS_DB_PATH` 可配），FTS5 虚表做日志倒排；字段 `ts, node_id, component, level, source, message, request_id, structured_fields(JSON)`。
- 知识库：SQLite 向量（bge-m3 embedding 复用 HSE 通道），内容=部署手册/配置项释义/pitfalls/历史 case/Xid 对照表/vLLM 故障对照。
- **LLM 只是可选增强**：纯规则模式下——S0 画像、S1 规则诊断、S2 趋势、S3 只读命令菜单全部可用；LLM 只在场时负责「把检索结果组织成自然语言」。

## 4. 阶段任务

### S0 · 设备画像与健康档案（无 AI 地基）

**Agent 增量采集**（结构化上报，不打断现有心跳）：
- GPU 硬件健康：ECC 错误计数（Volatile/Aggregate × Correctable/Uncorrectable）、Retired Pages、温度、功耗、Throttle Reasons（`nvidia-smi -q -d ECC,TEMPERATURE,POWER,CLOCK`）
- `dmesg` 的 NVRM Xid：解析 ts / PCI 地址 / Xid code（正则增量 tail，去重）
- 磁盘：各挂载点总量/已用/剩余 + **按日增长斜率**（agent 本地滚动 7 日样本）
- 容器事件：退出码、OOMKilled、重启次数、上次启动时间（docker inspect，巡检循环已有雏形）
- 网络（多机 TP 关键）：节点间 RTT / 丢包率（agent 向其他在线 agent_addr 周期 ping 采样）
- vLLM 深度：num_requests_running/waiting、kv_cache_usage、gpu_prefix_cache_hit_rate（collector 增量）

**落库**：`node_health(ts, node_id, metric, value, tags)` + `node_events(ts, node_id, type, level, detail)`（agent 推送，hsops 入库；推送游标断点续传）。

**控制台「设备画像」页**：一表全节点——卡型/驱动/ECC 累计/最近 Xid/磁盘预计写满小时/24h 重启数/健康分。

**验收**：docker 内存限制造 OOM → 30s 内现 node_events；造磁盘增长数据 → 画像显示「预计 X 小时后写满」；伪造 Xid 注入 → 画像可见；单测 ≥8。

### S1 · 故障规则库（护城河层）

`rules/` 目录，一规则一 YAML（声明式 match → diagnosis + suggest_commands + severity + auto_fix）：
```yaml
id: vllm-oom-during-load
match: {event_type: container.exit, exit_code: [137,139], log_contains: ["out of memory","CUDA out of memory"]}
diagnosis: 模型加载期显存不足（残留进程占用或 max_model_len/gpu_memory_utilization 过高）
suggest_commands: ["nvidia-smi --query-compute-apps=pid,used_memory --format=csv", "ps aux | grep vllm", "降 gpu_memory_utilization 至 0.85 重试"]
severity: high
auto_fix: null
```

**首批 12 类**（全部来自实踩经验）：加载 OOM / 运行期 OOM / KV>90% / 显存碎片化假象 / crash loop / 心跳超时抖动 / Agent-Redis 断连 / 磁盘写满 / 温度功耗节流 / ECC 不可纠正累积 / Xid 分类释义（13/31/43/45/48/63/64/79/94/95 对照表入库） / 多机 TP 网络劣化 / 端口冲突镜像缺失。

引擎：事件→匹配→产出「诊断+可复制命令」→ Redis+SQLite → 控制台「当前命中规则」列表。

**验收**：每规则一单测（构造事件断言命中+命令非空）；控制台可见命中列表；**纯规则模式（endpoint 空）全功能可用**。

### S2 · 趋势预测（规则外推，不用大模型）

| 预测项 | 方法 | 输出 |
|---|---|---|
| 磁盘写满 | 近 7 日用量线性回归 | 预计 X 小时后写满 |
| 硬件故障风险 | ECC 不可纠正+Retired Pages+Xid 频率累积斜率 | 低/中/高 + 换卡建议 |
| 容量不足 | KV 使用率+队列深度+P95 联合趋势 | 预计 X 天后需加实例 |

**验收**：构造时序数据输出预测；三算法单测；构造数据误报率 ≤10%。

### S3 · 对话层 + 自愈执行器

- **意图路由**：查日志→结构化 SQL（**绝不走向量**）；查知识→RAG；查健康→画像库；要建议→规则库；要执行→自愈器
- **证据引用强制**：每条结论带原始指标/日志行/规则 id；答案两段式【依据】+【建议操作】
- 自愈执行器：四级+白名单+免责链+**防雪崩串行锁**（全集群同时只允许 1 个节点执行动作，其余排队）；执行前台必须展示「将要做什么/影响范围/回滚方式」
- 动作台账：`aiops_actions(ts, node_id, rule_id, level, operator, snapshot, result, rollback_status)`

**验收**：「node-03 昨天为什么挂了」→ 结构化结果+证据；endpoint 空时降级为只读菜单不报错；白名单外动作拒绝+入审计；L2 全链可追溯+强制失败一次验证自动回滚；单测 ≥15。

## 5. License 位

第 12 能力位 **`autoops`，ENT 专属**。引擎降 STD 时：检测器停、对话 403、自愈锁 L0；**进行中的免责链完成当次回滚再停**（不留半截现场）。签发器库同步后重签 ENT 证。

## 6. 风险清单

| 风险 | 缓解 |
|---|---|
| 日志推送撑爆 console 磁盘 | 每节点限速 1MB/min，只采 stderr+WARN 以上；日志库 7 天滚动清 |
| 弱模型误诊 | **LLM 永不直接触发动作**——执行只由规则引擎发起，模型只解释 |
| 回滚失败 | ERR 告警+锁死该节点 L3 待人解；快照含完整容器 spec 人工可兜底 |
| 安全评审质疑 LLM | endpoint 可指向集群内；脱敏默认开；**可整体空值（纯规则全功能）** |
| SQLite FTS5 精简 Python 缺失 | 打包期自检，缺失降级 LIKE（功能降级不炸） |

## 7. 与提示词原文的差异（仅剩三处，请拍板）

1. **hsops 独立进程**（提示词未指定形态）——与 hse 同构的独立服务 :9200，console 挂≠运维停；若你希望并入 console 也可以，代价是耦合同生共死。
2. **日志倒排用 FTS5**（提示词只说 SQLite 结构化）——FTS5 是 CPython 自带扩展零新依赖，关键词 MATCH 比 LIKE 快两个量级；打包自检不过自动降级 LIKE。
3. **周报**（提示词未含）——建议 S3 后加 M5 候选：每周自动生成集群健康周报（检测数据现成，LLM 可选），做销售演示素材。不承诺进首版。

## 8. 一句话商业话术

「别人的 AIOps 要联网，我们的自治运维连大模型都可以不出你的机房——没有大模型也照跑。」
