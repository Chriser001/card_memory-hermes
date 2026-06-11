# Card Memory — 分层记忆卡片插件

[![Hermes](https://img.shields.io/badge/Hermes_Agent-000000?style=flat-square)](https://hermes-agent.nousresearch.com)
[![SQLite](https://img.shields.io/badge/SQLite-003B57?style=flat-square&logo=sqlite&logoColor=white)](https://sqlite.org)
[![FTS5](https://img.shields.io/badge/FTS5-003B57?style=flat-square&logo=sqlite&logoColor=white)](https://sqlite.org/fts5.html)
[![DeepSeek V4 Flash](https://img.shields.io/badge/DeepSeek_V4_Flash-4F6BED?style=flat-square&logo=deepseek&logoColor=white)](https://deepseek.com)

SQLite + FTS5 的轻量记忆卡片系统。零常驻内容开销，标题索引自动注入，正文按需读取。

## 设计理念

```
之前所有记忆方案：系统主动揣测你需要什么 → 自动 recall 全文 → 上下文膨胀/数据污染
card-memory：        首轮注入标题索引 → 我知道有什么 → 按需读正文 → 零冗余开销
```

两层结构：

```
第一层: card_memory_list() / auto-inject → 精简标题列表（首轮自动注入，<50 token）
第二层: card_memory_read()               → 详细正文（按需加载，几百 token）
```

首轮自动注入卡片标题列表（标识哪些内容在 card memory 中），让你知道有什么可查。
正文内容不做 auto-recall、不做 prefetch 注入——只有主动 read 时才会消耗 token。

## 自动注入机制

每个新 session 首轮，`pre_llm_call` hook 自动将标题索引注入到用户消息上下文：

```
📇 【Card Memory — 以下内容在 card_memory 插件中，用 card_memory_read(title) 取详情】
  [1] (project) OpenClawHomeAssistant 仓库
  [2] (config) hermes-agent 本地补丁
  ...
```

- **仅首轮** — `_card_index_injected` 守卫确保后续轮次不重复注入
- **位置** — 注入到用户消息区，不在 system prompt 最前面，不覆盖身份/技能
- **实时** — 每次新 session 从 SQLite 读取，增删卡片后立即生效
- **开销** — 13 张卡片约 350 token，只付一次

生命周期：

```
新 session → on_session_start（重置守卫）
          → pre_llm_call（读 DB → 注入标题索引）
          → 此后每轮 pre_llm_call → 守卫跳过，零成本
```

## 存储架构

SQLite 三表结构：

| 表 | 作用 |
|----|------|
| `entries` | 卡片元数据：标题、分类、来源、过期标记、时间戳 |
| `entry_contents` | 卡片正文（1:1 关联 entries.id） |
| `entries_fts` | FTS5 全文索引（自动同步，零维护） |

关键字段：

```
entries:
  id              INTEGER  PRIMARY KEY
  title           TEXT     UNIQUE       ← 唯一标题
  category        TEXT                  ← 分类（ha/config/plugin/...）
  source          TEXT                  ← 来源（user/session）
  stale           INTEGER              ← 0=当前有效 1=可能过时
  created_at      TEXT                 ← 创建时间
  modified_at     TEXT                 ← 最后修改时间
  last_queried_at TEXT                 ← 最后读取时间（可追踪活跃度）

entry_contents:
  id              INTEGER  PRIMARY KEY ← 与 entries.id 一致
  content         TEXT                 ← 完整正文
  created_at      TEXT
  modified_at     TEXT
```

## 可用工具

| 工具 | 功能 | Token 开销 |
|------|------|-----------|
| `card_memory_list` | 列出标题+元数据（可分类/过期过滤/排序） | 极低 ~50 |
| `card_memory_read` | 读取一张卡片的完整正文 | 按内容量 |
| `card_memory_add` | 创建新卡片 | 仅写入时 |
| `card_memory_update` | 更新卡片（可改标题/正文/分类/过期标记） | 仅修改时 |
| `card_memory_search` | FTS5 全文搜索标题+正文（支持短语/通配/布尔） | 仅搜索结果 |
| `card_memory_delete` | 删除卡片 | 仅删除时 |

## Dream — LLM 驱动的定期整理

`card-memory` 本身是纯 CRUD。**定期整理（Dream）作为独立的 cron 任务运行**，命令参考：

```
hermes cron "card-dream" --schedule "0 3 * * 0" \
  --prompt "分析所有 card-memory 条目，合并相似内容、标记过时条目、优化标题。先 card_memory_list 看有哪些，再 card_memory_read 读可能重复的对比，最后 card_memory_update / card_memory_delete 执行整理。"
```

Dream 的设计特点：
- **零常驻代码**——cron 任务走 Hermes 现有的调度器
- **LLM 驱动判断**——不需要写余弦距离或 embedding 去做"是否相似"的硬逻辑
- **渐进式运行**——条目少时周跑一次够了，多了可改天跑
- **自然语言描述整理策略**——"把关于 HA addon 构建的条目合并"而不是设一个阈值

## 与现有记忆系统的分工

| 层 | 机制 | 内容 | 成本 |
|----|------|------|------|
| **system prompt memory** | 每轮自动注入 | 高频核心事实（~700 chars） | 常驻零开销（KV cache） |
| **card-memory (auto-index)** | 首轮 pre_llm_call 注入 | 标题索引（~350 chars） | 仅首轮付一次 |
| **card-memory (正文)** | 手动 read → load | 扩展知识（不限量） | 仅使用时 |
| **session_search** | 按需搜索 | 对话历史 | 仅搜索时 |

## 环境变量

- `CARD_MEMORY_DB_PATH` — 自定义数据库路径（默认 `~/.hermes/card-memory/cards.db`）

## 示例

```bash
# 存一条
card_memory_add(title="hermes-model-config", content="provider: deepseek-v4-flash\nmodel: deepseek-v4-flash\n备注: 生产主力模型", category="config")

# 浏览
card_memory_list()
card_memory_list(category="config")

# 读取
card_memory_read(title="hermes-model-config")

# 搜索
card_memory_search(query="FTS5 插件")
card_memory_search(query="hermes OR qqbot")

# 更新
card_memory_update(title="hermes-model-config", stale="yes")

# 删除
card_memory_delete(title="old-stale-note")
```

## 构建原因

之前尝试过的记忆方案各有死穴：

| 方案 | 问题 |
|------|------|
| MemPalace (向量) | 每轮 auto-recall ~769 tokens，回音室效应，旧数据污染，KV cache 碎片化 |
| hermes-memory (一代自制记忆插件) | 函数上已死——写入保守提取弱，数据库常空 |
| memory-lancedb-pro | TypeScript/OpenClaw 生态，不能直接搬 |
| TencentDB | Docker gateway 反插件设计，产品经理"evaluating"两个月 |
| MCP 方式 | 30 个工具 ~4900 chars 常驻开销 |

最终结论：**标题索引自动注入 + 正文按需读取**。不需要向量，不需要 embedding，不需要全量 auto-recall。
