# 小咪客服 · 电商 AI 智能客服

基于 **FastAPI + RAG** 的电商智能客服，覆盖产品 / 物流 / 支付 / 售后四类问答，提供两种接入方式：

- **HTTP API**（含 SSE 流式）+ 本地聊天页
- **企业微信「微信客服」**（客户在微信里直接对话）

核心设计原则：**答案不由模型生成**。模型只做两件事——判断场景、在候选里选编号；答案原文、阈值判断、模板渲染全部由代码执行。所以答错时能定位到具体环节，也能保证不编造。

> 完整方案见 [docs/技术实现方案.md](docs/技术实现方案.md)

---

## 效果

| 评测 | 规模 | 结果 |
|---|---|---|
| 检索 · test 集 | 32 题 | R@1 **96.9%** · R@3 **100%** · MRR **0.984** · 平均 174 ms |
| 检索 · dev 集 | 32 题 | R@1 81.2% · R@3 96.9% · MRR 0.891 · 平均 173 ms |
| 端到端冒烟（真实 LLM） | 22 题 | **22/22 命中**，全部 L0 直答，0.95–2.23 s |

知识库规模：141 条知识对 / 623 条检索文档 / 1024 维向量（Embedding：`text-embedding-v4`）。

---

## 系统架构

```mermaid
graph TB
    subgraph 接入层
        WX[企业微信「微信客服」]
        API[FastAPI<br/>REST + SSE]
        WEB[本地聊天页<br/>web/index.html]
    end

    subgraph 编排层
        LG[LangGraph<br/>triage → recall / fallback]
    end

    subgraph 业务层
        PL[pipeline<br/>召回决策 · 取答案原文 · 渲染]
    end

    subgraph 能力层
        LLM[LiteLLM · LLM<br/>分诊 / 候选选号]
        EMB[Embedding<br/>text-embedding-v4]
    end

    subgraph 存储层
        DB[(SQLite + sqlite-vec<br/>kb_pairs / kb_docs / kb_vec<br/>sessions / messages)]
        CFG[语料与配置<br/>data/corpus/*.jsonl<br/>data/shop_config.yaml]
    end

    WX -->|回调事件| CB[app/wecom/callback<br/>验签 · 解密 · 后台任务]
    CB -->|sync_msg 拉正文| WX
    CB --> LG
    CB -->|send_msg / service_state| WX
    WEB --> API
    API --> LG
    LG --> PL
    PL --> LLM
    PL --> EMB
    PL --> DB
    PL --> CFG
```

---

## 一次问答怎么走

```mermaid
flowchart TD
    A[用户消息] --> B[分诊<br/>场景 + 置信度 + 是否追问]
    B -->|场景 none 或 置信度 &lt; 0.5| L3[L3 建议补充信息]
    B -->|命中四场景| C[查询向量化 + 场景内 KNN<br/>K=20 → 按 pair_id 去重 → Top5]
    C -->|无候选| L3
    C --> D{top1 分数 ≥ 场景阈值?}
    D -->|否| L2[L2 澄清<br/>列出相似问题让用户选]
    D -->|是| E{top1 − top2 ≥ 0.05 ?}
    E -->|是| F[直接取 top1 编号]
    E -->|否| G[模型只在 Top5 里选编号<br/>输出 pair_id，不写答案]
    G -->|选不出| L4[L4 转人工]
    F --> H[按 pair_id 回查答案原文]
    H -->|带 conditions 且与订单状态不符| L4
    H --> I[模板渲染<br/>分数偏低时追加一句“可核实”]
    I --> L0[L0 直答]
```

| 级别 | 含义 | 触发条件 | 客户看到 |
|---|---|---|---|
| L0 | 直答 | 命中知识对且条件匹配 | 答案原文（模板渲染后） |
| L2 | 澄清 | 分数低于阈值 / 跨商品歧义 | 列出 3 个相似问题让用户选 |
| L3 | 建议补充 | 场景无法判断 / 无候选 | 提示说明是发货、支付、退换还是商品问题 |
| L4 | 转人工 | 选不出编号 / 条件不符 | 告知已转人工，并真正把会话转入待接入池 |

---

## 快速开始

```bash
# 1. 安装依赖
python -m venv .venv && .venv/bin/pip install -r requirements.txt

# 2. 配置 .env（见下表，只填键值，不要提交到 git）

# 3. 构建向量索引（data/*.db 不入库，必须先建）
.venv/bin/python scripts/build_index.py            # 增量
# .venv/bin/python scripts/build_index.py --full   # 全量重建

# 4. 启动
.venv/bin/python -m uvicorn app.api:app --host 127.0.0.1 --port 8000 --reload

# 5. 冒烟
curl http://127.0.0.1:8000/health
curl -X POST http://127.0.0.1:8000/chat -H "Content-Type: application/json" \
     -d '{"message":"我的货到哪了"}'
```

必需配置项（`.env`，仅列键名）：

| 键 | 用途 |
|---|---|
| `DEEPSEEK_API_KEY` | LLM 凭据（分诊 / 选号） |
| `LLM_MODEL` | 模型标识，默认 `deepseek/deepseek-chat` |
| `EMBED_API_KEY` / `EMBED_BASE_URL` / `EMBED_MODEL` | Embedding 服务（默认阿里百炼 `text-embedding-v4`） |
| `RETRIEVAL_MODE` | `vector`（向量检索，默认推荐）/ `plans`（旧清单选号） |
| `RECALL_THRESHOLD_*` | 各场景相似度下限，按场景分别校准 |
| `WECOM_*` | 企业微信接入所需配置（不用企微可不填，详见方案文档） |

---

## 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 + 知识库/会话统计 |
| POST | `/chat` | 单轮问答，返回场景、`plan_code`、`fallback_level` |
| POST | `/chat/stream` | SSE 流式，事件契约 `meta → stage → delta → done` |
| POST | `/admin/reindex` | 知识热更新：重建 `kb_docs` / `kb_vec`，不发版生效 |
| GET | `/` | 本地聊天页 |
| GET / POST | `/wecom/callback` | 企业微信回调（验签 / 事件推送），`WECOM_ENABLE=true` 才挂载 |

---

## 技术栈

| 层 | 选型 | 用途 |
|---|---|---|
| 服务 | FastAPI + Uvicorn | REST、SSE、企微回调 |
| 编排 | LangGraph | `triage → recall / fallback` 状态图 |
| LLM | LiteLLM + Jinja2 提示词 | 分诊、候选选号、分支选择 |
| Embedding | 阿里百炼 `text-embedding-v4`（1024 维，批 10） | 语料与查询向量化 |
| 向量检索 | SQLite + sqlite-vec | 场景内 KNN，单文件零运维 |
| 企微 | 自研回调（SHA1 验签 + AES-256-CBC）+ 微信客服 API | 收发消息、会话状态 |
| 工具 | `scripts/` · `evals/` | 索引构建、接入自检、检索与端到端评测 |

---

## 目录结构

```
app/
  api.py            # 路由：/chat、/chat/stream、/admin/reindex、/health
  config.py         # 全局配置（import 时读 .env）
  graph.py          # LangGraph 编排
  pipeline.py       # 分诊 → 召回决策 → 取答案 → 渲染
  llm/              # LiteLLM 统一入口、Embedding 客户端
  prompts/          # Jinja2 提示词：triage / select_pair / select_plan / branch_pick
  stores/           # kb_db（知识与向量）、plan_db、session_db、shop_config
  tools/            # 订单查询（当前为 Mock，字段固定便于替换真实接口）
  wecom/            # crypto（验签解密）、client（API 封装）、callback（回调入口）
scripts/            # build_index / import_plans / validate_plans / chat_cli / check_wecom
evals/              # recall_eval（检索评测）、run_eval（端到端冒烟）
data/               # corpus 语料、shop_config.yaml、plans.db（不入库）
docs/               # PRD、向量检索方案、本技术实现方案
```

---

## 企业微信「微信客服」接入（概览）

```mermaid
sequenceDiagram
    participant C as 客户微信
    participant W as 企业微信服务器
    participant S as 本服务 /wecom/callback
    participant A as 企微 API

    C->>W: 发消息
    W->>S: POST 事件 kf_msg_or_event（只有 Token + OpenKfId）
    S-->>W: 5 秒内返回 success（正文处理放后台任务）
    S->>A: kf/sync_msg（token + cursor）拉增量消息
    A-->>S: msg_list + next_cursor + has_more
    S->>S: 去重 → 分诊 → 召回 → 渲染
    S->>A: kf/send_msg 回复
    A-->>C: 客户收到回复
    S->>A: kf/service_state/trans 2（答不了时转人工）
```

三条硬约束（决定了代码里的很多设计）：

| 约束 | 代码里的应对 |
|---|---|
| 回调必须 5 秒内响应 | 重活放 `BackgroundTasks`，回调只做验签解密 |
| 客户咨询后 48 小时内最多发 5 条 | 发送前做配额检查，超额跳过并转人工 |
| 只有特定会话状态允许 API 发消息 | 遇 `95018` 先查会话状态，`state=2` 先拉回智能助手再重试，`state=3`（人工接待）直接放弃 |

详细链路、回调三关、错误码处置表与运维要点见 [docs/技术实现方案.md §2.7](docs/技术实现方案.md)。

---

## 文档索引

| 文档 | 内容 |
|---|---|
| [docs/技术实现方案.md](docs/技术实现方案.md) | 产品流程 + 技术实现路径 + 企微接入细节（本文档的完整版） |
| [docs/PRD-智能客服.md](docs/PRD-智能客服.md) | 产品需求文档 |
| [docs/技术方案-向量检索版.md](docs/技术方案-向量检索版.md) | 向量检索方案的推导与设计细节 |

---

## 已知限制

- **依赖外部模型服务**：LLM 与 Embedding 均需可用凭据；无 LLM 凭据时无法分诊与选号。
- **订单数据是 Mock**：`app/tools/order.py` 返回固定订单，替换真实接口不影响上层。
- **企微临时隧道不稳定**：开发期用临时隧道暴露回调，域名会变、进程不能关；生产建议固定域名或云主机部署。
- **企业可信 IP 需逐个配置**：出口 IP 变化后要同步更新白名单。
- **跨商品歧义仍会走澄清**：向量召回在多个商品分数接近时选择让用户澄清，而不是硬答。
