# 词境 · AI 英语词汇分级与语境记忆工作台

> 一个本地优先的英语词汇学习工具：用 AI 从文章与截图中筛选值得背的词，把复习放进桌面弹窗，再用上下文例句把顽固词真正记牢。

词境由 **FastAPI 本地 Web 工作台** 与 **Windows 定时弹窗** 两部分组成。两端通过共享的 SQLite（WAL 模式）实时协作：在 Web 端导入、编辑或修改设置后，桌面弹窗下一次读取即可生效，无需重启，也无需 Web 服务保持常驻。

## 核心特性

- **多模态图文导词**：支持粘贴英文文本、上传单张/多张图片以及图文混合输入；图片转换为 Base64 `image_url` 后交给 OpenAI 兼容的视觉模型。
- **1~5 分分级与 1 分过滤**：按当前考试阶段筛选和评分；2~5 分词进入推荐入库区，1 分词自动进入默认折叠、默认不勾选的「已过滤低分词」区，可展开检查并手动捞回。
- **可编辑 Prompt + 底层防崩协议**：内置四级核心词、六级阅读高频词、考研英语一三套模板，可新建、编辑、设为默认、恢复默认。无论评分模板怎样修改，代码仍会在 System Prompt 末尾强制追加隐藏的 JSON 输出契约。
- **结构化清洗与容错**：兼容带 `<think>...</think>` 推理段、Markdown 代码块和前后说明文字的模型回复；负责去重、校验重要度、补全例句目标词标记，并在解析失败时返回带原始响应片段的诊断信息。
- **加权抽词与粘性顽固词**：按重要度系数和错题比例加权随机抽词。答错后净错达到阈值即锁定为顽固词并异步生成助记例句；之后答对不会自动解除锁定，只有 Web 端或手动操作可以解锁。
- **下划线语境自测**：顽固词例句就绪后，第一屏仅显示带加粗下划线目标词的英文例句，点击/按键揭晓后才显示单词原形、释义和例句翻译，让记忆发生在语境中。
- **SQLite WAL 双端解耦**：Web 与桌面弹窗共享本地词库、学习进度、Prompt 模板、设置与例句状态；WAL、忙等待和主键设计支持并发读写。
- **离线也能背词**：没有 API Key、断网或模型调用失败时，桌面端仍可正常完成普通卡片的抽取与计分；后台造句失败会被安全隔离并保留旧例句。

## 系统架构

```mermaid
flowchart LR
    UI["浏览器 · 4 标签页工作台"] --> WEB["FastAPI 后端<br/>web/server.py"]
    WEB --> DB[("SQLite WAL<br/>data/vocab.db")]
    WEB --> LLM["OpenAI 兼容模型<br/>core/llm_client.py"]
    WEB --> CFG["本地配置<br/>config.json"]
    DESK["Windows 定时弹窗<br/>desktop/popup_app.py"] --> DB
    DESK -.-> LLM
    DESK -.-> CFG
```

**核心分层**

- `core/db.py`：SQLite 建表、迁移、词条 CRUD、设置、模板、加权抽词与顽固词状态机。
- `core/config.py`：`config.json` 读写、模型回退、API Key 脱敏。
- `core/prompts.py`：三套内置评分模板、隐藏 JSON 输出协议与造句系统提示词。
- `core/llm_client.py`：OpenAI 兼容调用、JSON 解析清洗、助记例句生成和数据库联动。
- `web/`：FastAPI REST API 与单页工作台（Tailwind CSS CDN + 原生 ES6）。
- `desktop/`：Tkinter 桌面主面板、Windows 开机启动/互斥锁工具、定时弹窗与语境卡片。

## 目录结构

```text
ai_word/
├── SPEC.md                  # 技术规范（唯一事实源）
├── README.md
├── requirements.txt
├── config.example.json      # 脱敏配置模板
├── config.json              # 本地真实配置（运行后生成，已忽略）
├── run_web.py               # Web 工作台启动脚本
├── 背单词.pyw               # Windows 无黑框双击入口
├── core/
│   ├── __init__.py
│   ├── config.py
│   ├── db.py
│   ├── prompts.py
│   └── llm_client.py
├── web/
│   ├── __init__.py
│   ├── server.py
│   └── static/
│       ├── index.html
│       └── app.js
├── desktop/
│   ├── __init__.py
│   ├── win_utils.py
│   └── popup_app.py
├── tests/
│   ├── test_core.py
│   ├── test_llm_client.py
│   ├── test_web.py
│   └── test_desktop.py
├── legacy/                  # 原版参考代码，仅本地留存（已忽略）
├── data/                    # 运行时自动创建（已忽略）
│   └── vocab.db
└── progress.json            # 旧版进度文件（仅首次只读迁移，已忽略）
```

## 环境要求

- Windows 10/11（桌面弹窗与 Windows 登录自启依赖 Windows API）。
- Python 3.10 及以上；Windows 上建议使用官方 Python 安装包，并统一使用 `py -3` 调用（其自带的 Tkinter 可直接运行桌面端）。
- 首次安装依赖时需要可访问 PyPI；导词、造句与连通性测试需要可访问你配置的 OpenAI 兼容服务。
- 不需要 Node.js；前端使用 Tailwind CSS CDN 与原生 ES6，直接由 FastAPI 提供静态资源。

## 安装

在项目根目录打开 PowerShell：

```powershell
py -3 -m pip install -r requirements.txt
Copy-Item config.example.json config.json
```

也可以先不创建 `config.json`：首次访问设置或启动时，系统会按默认结构自动生成，已有配置不会被覆盖。

## 快速开始

### 1. 配置模型

推荐启动 Web 工作台后，在「设置」标签页填写并点击 **测试连接**。也可以直接编辑根目录的 `config.json`：

```json
{
  "vision_model": {
    "base_url": "https://api.deepseek.com/v1",
    "api_key": "sk-你的主模型Key",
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

`sentence_model` 的 `api_key` 或 `model` 任一为空时，会自动复用 `vision_model`。不配置 Key 也能离线使用桌面背词，只是无法调用 AI 导词、造句和连通性测试。

### 2. 启动 Web 工作台

```powershell
py -3 run_web.py
```

脚本默认监听 `http://127.0.0.1:8765`，延迟约 1 秒后自动打开默认浏览器。可选参数：

```powershell
py -3 run_web.py --no-browser
py -3 run_web.py --port 8766
```

本地接口文档可在服务启动后访问 `http://127.0.0.1:8765/docs`。

### 3. 启动桌面弹窗

```powershell
py -3 背单词.pyw
```

也可以直接双击项目根目录的 `背单词.pyw`。双击脚本会使用 Windows 的 `pythonw` 打开，不出现黑色控制台窗口。

首次进入主面板后，确认频率与屏幕角落，点击 **开始运行**。Windows 下可勾选「Windows 登录时自动运行（前 5 分钟免打扰）」。命令行附加 `--login` 供开机自启使用。

### 4. 推荐首次使用流程

1. 在「设置」填写模型配置并测试连接。
2. 到「Prompt 工坊」选择或调整适用于当前阶段的评分模板。
3. 回到「AI 导词」粘贴文章或拖入截图，完成分级预览并确认导入。
4. 打开桌面端点击「开始运行」，按 `1`（认识）/ `2`（不认识）完成两段式自测。

## 功能一览

### Web 工作台（4 个标签页）

| 标签页 | 主要能力 |
| --- | --- |
| AI 导词 | 选择/临时微调模板，文本与图片输入（点击选择、拖拽、`Ctrl+V` 粘贴截图），预览分级结果，编辑释义与分数，一键导入 |
| 词库与顽固词 | 统计卡、搜索、重要度/错词/顽固词筛选、批量删除、TXT/CSV 导入、编辑释义与分数、顽固词开关、生成/换一句例句 |
| Prompt 工坊 | 新建、编辑、设为默认、恢复内置默认、删除自定义模板 |
| 设置 | 主模型与造句模型配置、测试连接、API Key 脱敏与防误清空、弹窗参数与顽固词阈值 |

### 桌面端

- 主面板展示：单词、重要度、净错、错/对、顽固标记；支持按错误/净错排序、只看错词、`Ctrl`/`Shift` 多选、复制错词、批量删除、旧版 TXT/CSV 导入。
- 每次弹题前实时读取最新设置并抽词；主面板获得焦点及每 2 秒自动刷新，与 Web 端改动保持同步。
- 0.5 秒防误触与 `held` 防长按连发；弹窗为两段式按键：先揭晓，再按 `1`/`2` 计分。
- 直接关闭卡片会暂停计时，不计入本次答题。
- 四个屏幕角落定位会读取 Windows 工作区，避开任务栏；登录启动后有前 5 分钟免打扰。
- 主面板提供「打开 Web 工作台」按钮，便于一键跳转管理。

## 核心机制

### 加权抽词

重要度系数 `k` 与错题比例共同决定权重：

```text
W = k(importance) × (1 + 2 × (wrong + 1) / (correct + 1))
k = {1: 0.4, 2: 0.6, 3: 1.0, 4: 1.5, 5: 2.2}
```

重要度越高、历史错误越多，被抽中的概率越大；1 分词以 0.4 系数参与，适合手动捞回后的复习。

### 顽固词状态机

- 净错 `wrong - correct`；答错写入 `wrong += 1` 后，若当前未锁定且净错达到 `stubborn_threshold`，立即锁定并把例句状态置为 `pending`。
- 锁定后答对只增加 `correct`，不会自动解除锁定。
- 例句 `ready` 时使用下划线语境自测卡片；`pending`/`failed`/`none` 时自动降级为普通单词卡片。
- 对状态为 `failed` 或 `none` 的顽固词，会先在后台静默尝试补造句一次；同一词的并发请求由带锁 `generating_keys` 去重。
- 造句线程是 daemon 线程，且在内部捕获所有异常；断网、未配置 Key 或解析失败都不会影响正常背词。

### Prompt 双保险

发给模型的 System Prompt 由「用户可编辑的评分模板」+「底层不可编辑的 JSON 输出契约」组成。后者要求只输出 `{"items":[{"word","meaning","importance","reason"}]}`，并明确告知 1 分代表过于基础或不符合当前阶段的词。前端的 1 分折叠区与底层协议共同防止输出失控。

### 数据同步

- SQLite 使用 WAL 模式、`busy_timeout=5000` 与每次连接启用外键检查。
- 桌面端不读写 `progress.json`；首次初始化空数据库时只读取旧进度并导入，不修改或删除源文件。
- Web 导出、修改设置、切换 Prompt 默认值或更新例句状态后，桌面端在下一次刷新/抽词时读取最新结果。

## 模型配置说明

- **协议**：OpenAI 兼容的 Chat Completions 接口。
- **主多模态模型 `vision_model`**：用于导词与 API 连通性测试；导词内容可同时包含文本和图片，图片以 `image_url` 的 Data URL 形式传入。
- **造句模型 `sentence_model`**：只用于生成顽固词助记例句。其 `api_key` 或 `model` 为空时自动回退到主模型。
- **顶层 `timeout_seconds`**：所有模型调用的超时秒数。
- **API Key 安全**：Web 的 `GET /api/settings` 只返回 `api_key_masked` 与 `has_api_key`，不会下发或回显明文 Key。表单提交留空且未显式清空时保留已保存 Key。
- **恢复自动回退**：可传 `sentence_model.clear_api_key: true`，或将 `sentence_model` 三个字段全部清空；之后造句使用主模型配置。
- **连通性测试**：只需极短的 `max_tokens=16` 请求；表单 Key 留空时会使用对应角色已保存的 Key，并返回状态、提示与延迟。

> 请勿把 `config.json`、`.env`、`data/`、`progress.json` 或 `legacy/` 提交到公开仓库；它们已在 `.gitignore` 中排除。

## 测试

全量测试命令：

```powershell
py -3 -m pytest -v
```

测试设计遵循以下原则：

- 所有数据库与配置用例使用 `pytest` 的 `tmp_path` 隔离，不触碰真实 `data/vocab.db`、`config.json` 或 `progress.json`。
- Web 与 LLM 测试使用 `TestClient` 与 `unittest.mock` 模拟模型响应，**不发起真实外网请求**。
- 桌面端测试不创建真实 Tk 窗口：覆盖例句高亮解析、卡片模式决策、后台造句去重锁与异常隔离；发版前仍建议按下方清单在真实 Windows 桌面走一遍交互。

当前测试分为四组：`tests/test_core.py`（配置与 SQLite 核心）、`tests/test_llm_client.py`（多模态调用与容错）、`tests/test_web.py`（REST API 与密钥脱敏）、`tests/test_desktop.py`（桌面端纯逻辑）。

### 桌面端手动验收建议

1. `py -3 run_web.py`，在设置页配置模型并测试连接；准备一个顽固词：Web 端词库页手动锁定，或让某词净错达到阈值。
2. 将该词的状态设为 `ready`，并确保例句包含 `[[目标词]]`；启动 `py -3 背单词.pyw`，点击「开始运行」，临时把间隔改为「秒」以快速验收。
3. 验证第一屏只出现带加粗下划线目标词的英文例句；按 `1` 或 `2` 后出现原形、释义、翻译和「记对了按 1 / 记错了按 2」，再次按才计分。
4. 在 Web 端切换角落、修改阈值或增减词条，不要重启桌面端：主面板应自动刷新，下一次弹窗应使用新设置。
5. 断网或使用无效 Key 触发造句/换一句：桌面端应能正常继续背词，旧例句不被清空；网络恢复后可在词库页手动重新生成。

## 常见问题

**Q：桌面端点击开始没有弹窗？**

确认词库不为空；如果是登录自启动，前 5 分钟内会处于免打扰倒计时，这是正常行为。

**Q：修改了句子模型字段后仍提示复用主模型？**

`sentence_model` 需要同时填写 `model` 和 `api_key` 才会独立生效；否则按设计自动回退到 `vision_model`。

**Q：Web 上修改了释义/设置，桌面端何时生效？**

主面板获得焦点会立即刷新，后台也每 2 秒刷新一次；此外每次弹题前都会重新读取 SQLite 中的最新设置并抽词。

**Q：为什么 1 分词没有进入默认勾选列表？**

这是 1 分过滤协议：它们仍会完整返回并展示在折叠区，但默认不勾选，需要你主动展开检查并捞回。

## 开发约定

- 以 `SPEC.md` 为架构与业务规则的事实源；接口细节可结合各模块的类型签名和测试了解。
- 任何新模型调用、数据库迁移或前端交互改动都应同时补充对应测试与本文档。
- 本地 `legacy/` 仅作原版交互参照，不参与运行，也不进入版本控制。
