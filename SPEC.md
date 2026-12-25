# AI 英语词汇分级与语境记忆工作台 — 技术规范 (SPEC.md)

## 1. 项目定位与架构总览

本项目由「本地 Web 工作台」与「Windows 桌面定时弹窗进程」两部分组成，通过共享的本地 SQLite 数据库解耦协作。桌面弹窗支持独立运行与开机自启，无需依赖 Web 服务常驻。

### 目录结构

```text
ai-vocab-studio/
├── SPEC.md                 # 本架构规范（唯一事实源）
├── .gitignore
├── requirements.txt        # fastapi, uvicorn, openai, pydantic, python-multipart, pytest
├── config.example.json     # 脱敏配置模板（提交至 Git）
├── config.json             # 本地真实 API 配置（已 gitignore）
├── data/
│   └── vocab.db            # SQLite 数据库（WAL 模式，已 gitignore）
├── core/
│   ├── __init__.py
│   ├── config.py           # config.json 读写与模型回退逻辑
│   ├── db.py               # SQLite 建表、WAL、progress.json 迁移、CRUD、权重抽词
│   ├── prompts.py          # 内置 Prompt 模板管理 + 底层强制 JSON 契约拼接
│   └── llm_client.py       # OpenAI 兼容多模态调用、JSON 解析校验、顽固词造句
├── web/
│   ├── __init__.py
│   ├── server.py           # FastAPI 后端与 REST API
│   └── static/
│       ├── index.html      # 单页工作台（Tailwind CSS CDN）
│       └── app.js          # 前端交互逻辑（原生 ES6）
├── desktop/
│   ├── __init__.py
│   └── popup_app.py        # 基于原版 Tkinter 改造的弹窗主程序
├── 背单词.pyw               # Windows 无黑框双击入口（调用 desktop.popup_app.main）
└── run_web.py              # 本地 Web 工作台启动脚本（默认 127.0.0.1:8765）
```

## 2. 配置文件规范 (config.json / config.example.json)

采用 OpenAI 兼容接口协议，支持「主多模态模型」与「轻量造句模型」分开配置；若 `sentence_model` 的 `api_key` 或 `model` 为空，则自动回退复用 `vision_model`。`timeout_seconds` 为顶层字段。

```json
{
  "vision_model": {
    "base_url": "https://api.deepseek.com/v1",
    "api_key": "",
    "model": "qwen-vl-max"
  },
  "sentence_model": {
    "base_url": "",
    "api_key": "",
    "model": ""
  },
  "timeout_seconds": 60
}
```

## 3. 数据库设计 (data/vocab.db, SQLite + WAL)

每次获取连接时必须执行：`PRAGMA journal_mode=WAL;`、`PRAGMA busy_timeout=5000;`、`PRAGMA foreign_keys=ON;`。

### 3.1 words 表（词库与学习进度）

| 字段 | 类型 | 约束 / 默认值 | 说明 |
| --- | --- | --- | --- |
| `word_key` | TEXT | PRIMARY KEY | 规范化主键 `word.strip().casefold()` |
| `word` | TEXT | NOT NULL | 单词或短语展示原形 |
| `meaning` | TEXT | NOT NULL | 中文释义 |
| `importance` | INTEGER | NOT NULL DEFAULT 3 CHECK(importance BETWEEN 1 AND 5) | AI 重要度评分（1~5） |
| `ai_reason` | TEXT | NOT NULL DEFAULT '' | AI 给出的打分理由 |
| `correct` | INTEGER | NOT NULL DEFAULT 0 | 累计答对次数 |
| `wrong` | INTEGER | NOT NULL DEFAULT 0 | 累计答错次数 |
| `is_stubborn` | INTEGER | NOT NULL DEFAULT 0 | 顽固词锁定标记（0/1），进入后仅支持手动解除 |
| `example_sentence` | TEXT | NOT NULL DEFAULT '' | 助记英文例句，目标词用 `[[...]]` 包裹 |
| `sentence_translation` | TEXT | NOT NULL DEFAULT '' | 例句中文翻译 |
| `sentence_status` | TEXT | NOT NULL DEFAULT 'none' | none / pending / ready / failed |
| `created_at` | TEXT | NOT NULL | ISO-8601 时间戳 |
| `updated_at` | TEXT | NOT NULL | ISO-8601 时间戳 |

### 3.2 prompt_templates 表（可自定义 Prompt 模板）

| 字段 | 类型 | 约束 / 默认值 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PRIMARY KEY AUTOINCREMENT | 模板 ID |
| `name` | TEXT | UNIQUE NOT NULL | 模板名称（如“六级阅读高频词”） |
| `stage` | TEXT | NOT NULL | 目标阶段标签（如“四级”、“六级”、“考研英语一”） |
| `content` | TEXT | NOT NULL | 用户可自由编辑的评分标准提示词 |
| `default_content` | TEXT | NOT NULL DEFAULT '' | 内置模板原始文本（用于一键恢复默认） |
| `is_builtin` | INTEGER | NOT NULL DEFAULT 0 | 是否系统内置（内置不可删除，可恢复默认） |
| `is_active` | INTEGER | NOT NULL DEFAULT 0 | 是否当前默认选中模板 |
| `updated_at` | TEXT | NOT NULL | ISO-8601 时间戳 |

### 3.3 app_settings 表（Web 与桌面端共享设置）

键值对表（`key TEXT PRIMARY KEY`、`value TEXT NOT NULL`），初始默认值：

| 设置键 | 默认值 | 约束 / 说明 |
| --- | --- | --- |
| `interval` | `"5"` | 1~86400 整数 |
| `unit` | `"分钟"` | `"分钟"` 或 `"秒"` |
| `corner` | `"右下角"` | `"左上角"` / `"右上角"` / `"左下角"` / `"右下角"` |
| `stubborn_threshold` | `"3"` | 正整数，顽固词触发阈值 |

### 3.4 老数据迁移规则

`init_db()` 执行时，若 `words` 表为空且项目根目录存在 `progress.json`：

- 自动读取 `progress.json` 中的 `words`、`interval`、`unit`、`corner`。
- 导入全部词条：保留原有 `word`、`meaning`、`correct`、`wrong`，设置 `importance = 3`、`is_stubborn = 0`、`sentence_status = 'none'`（不自动批量调用 AI，避免启动时产生意外 API 消耗）。
- 迁移不删除原 `progress.json`，仅作为一次性读取源。

## 4. 核心业务规则

### 4.1 抽词权重公式

保留原版错题加权思路，并乘以重要度系数 $k(\text{importance})$：

$$W = k(\text{importance}) \times \left(1 + 2 \times \frac{\text{wrong} + 1}{\text{correct} + 1}\right)$$

重要度系数映射表：

| 重要度 | 系数 | 说明 |
| --- | --- | --- |
| 1 分 | 0.4 | 仅当用户在预览区手动捞回 1 分词时生效 |
| 2 分 | 0.6 | |
| 3 分 | 1.0 | |
| 4 分 | 1.5 | |
| 5 分 | 2.2 | |

### 4.2 顽固词状态机（粘性锁定）

判定指标：净错次数 `net_wrong = wrong - correct`。

触发时机：在桌面弹窗结算为“错误（按 2）”且写入 `wrong += 1` 后检查：若 `is_stubborn == 0` 且 `(wrong - correct) >= stubborn_threshold`，立刻将 `is_stubborn` 置为 1、`sentence_status` 置为 `'pending'`，并在后台守护线程异步调用造句接口。

粘性规则：后续答对（`correct += 1`）绝不自动解除 `is_stubborn`。仅允许用户在 Web 工作台手动关闭该词的顽固词标记。

弹窗展示降级保护：

- 抽中 `is_stubborn == 1` 且 `sentence_status == 'ready'` 且 `example_sentence` 非空：进入语境自测模式——第一屏仅展示带下划线高亮的目标词英文例句（解析 `[[...]]` 标记，移除方括号并对内部文本应用加粗+下划线）；按 1/2 后揭晓「单词原形 + 中文释义 + 例句中文翻译」，再次按 1/2 计分。
- 若 `is_stubborn == 1` 但例句尚未生成（pending / failed / none）：自动降级为普通单词卡片显示；若状态为 failed 或 none，静默拉起后台线程重试一次，绝不阻塞弹窗。

### 4.3 Prompt 防崩机制与 1 分过滤协议

双层提示词拼接：发给大模型的 System Prompt = 用户可编辑模板（含目标阶段与 1-5 分评判准则，明确告知模型 1 分词将被系统过滤丢弃） + 代码底层硬编码的强制输出协议（不暴露给用户修改，确保无论用户怎么改模板，输出结构始终合法）。

解析提词 JSON 契约：

```json
{
  "items": [
    {
      "word": "ubiquitous",
      "meaning": "无处不在的；普遍存在的",
      "importance": 5,
      "reason": "六级阅读高频核心词"
    }
  ]
}
```

造句 JSON 契约：要求例句中必须且仅用双中括号 `[[...]]` 包裹目标词（允许词形变化，如 `[[clung]]`），例句长度控制在 12~22 词且语境能清晰提示词义：

```json
{
  "example_sentence": "Despite the strong evidence, he still [[clung]] to his outdated beliefs.",
  "sentence_translation": "尽管证据确凿，他依然固守着自己过时的观念。"
}
```

前端 1 分过滤展示：解析结果返回前端后，2~5 分词按分数降序展示且默认勾选；1 分词自动归入默认折叠且默认不勾选的「已过滤低分词（1分）」区域，用户可展开检查或手动勾选捞回。

## 5. Web 工作台功能页（4 个 Tab）

- **AI 导词**：选择 Prompt 模板（可临时微调） -> 粘贴文本或拖拽/上传图片（支持多图或单图 Base64 传入多模态模型） -> 点击分析 -> 预览分级结果（含 1 分折叠区，可修改分数/释义/勾选） -> 一键入库。
- **词库与顽固词**：搜索、按分数/顽固词筛选、查看错/对/净错统计；支持手动开关顽固词状态、修改释义与分数、手动点击「生成/换一句例句」、删除词条、兼容旧版 TXT/CSV 文件导入。
- **Prompt 工坊**：管理多套模板（内置四级、六级、考研英语一 3 套默认模板），支持新建、编辑、设为默认、删除自定义模板、一键恢复内置默认。
- **设置**：配置 `vision_model` 与 `sentence_model`（含 API 连通性测试按钮），配置弹窗间隔、单位、角落位置与顽固词净错阈值 N。

## 6. 桌面弹窗兼容性要求

改造 `背单词.pyw` 时必须完整保留原版体验：

- 仅依赖 Python 标准库（Tkinter）+ 项目 `core/`（通过 `core/db.py` 读写 SQLite，不直接依赖 FastAPI）。
- 保留 Windows 单实例互斥锁（Mutex）、开机登录自启（注册表）与前 5 分钟免打扰、四个屏幕角落定位（避开任务栏）。
- 保留 0.5 秒防误触、1/2 两段式按键结算、防长按连发。
- 每次弹出新题前从 SQLite 实时读取最新词库与设置（解决与 Web 端的并发同步问题）。
- 使用无边框只读 `tk.Text` 渲染顽固词例句，通过 `tag_configure` 精准渲染下划线与强调色。
