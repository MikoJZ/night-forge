# Agentic Coding — 自动化测试轨迹收集与质检工具集

一套用于自动化收集 AI 编程代理（Cline）工作轨迹、并进行质量检查的工具脚本。

## 目录结构

```
├── automate.py              # 主自动化脚本（三阶段管道）
├── to_json.py               # 轨迹构建器（API 对话 → trajectory.json）
├── sanitize_prompts.py      # Prompt 批量清理工具
├── add_task_category.py     # 任务分类字段补充
├── update_zip.py            # 案例 ZIP 重新打包
├── setup.sh                 # Docker / 环境初始化脚本
├── recovery_tool/           # 数据恢复工具
├── agent-质检脚本/           # 质量检查工具
└── 脚本运行方法               # 详细使用说明
```

## 核心脚本

### `automate.py` — 三阶段自动化管道

| 阶段 | 命令 | 功能 |
|------|------|------|
| Phase1 | `python automate.py phase1 <文件夹名>` | 准备环境、构建 Docker 镜像、生成 Prompt |
| Phase2 | `python automate.py phase2 <文件夹名>` | 提取结果、生成轨迹 JSON、运行验证 |
| Phase3 | `python automate.py phase3 <文件夹名>` | 文件完整性检查、打包 ZIP、清理容器 + 质检 |

### `to_json.py` — 轨迹构建器

将 API 对话历史转换为结构化的 `trajectory.json` 文件，支持模板变量替换。

```bash
python to_json.py --project-dir <项目目录> --metadata-dir <元数据目录> --image-name <镜像名>
```

### `sanitize_prompts.py` — Prompt 清理

批量修改 `trajectory.json` 中的 prompt，将硬编码的测试列表替换为通用的自动发现指令。

```bash
python sanitize_prompts.py <工作目录>
```

### `add_task_category.py` — 任务分类补充

从 `trajectory.json` 提取 `task_category`，写入对应的 `{instance_id}.json`。

```bash
python add_task_category.py <前缀> <实例ID1> <实例ID2> ...
```

### `update_zip.py` — ZIP 重新打包

重新打包 case 文件夹，确保包含 9 个标准交付文件。

### `recovery_tool/recover.py` — 数据恢复

从 4 个源文件重建 `agent_io_log.json` 和 `agent_prompt_info.json`。

```bash
python recovery_tool/recover.py <源目录> <输出目录>
```

### `agent-质检脚本/` — 质量检查

对打包后的案例进行 11 个模块的自动化质检（M1-M11）。

```bash
cd agent-质检脚本
python main.py
```

## 工作流程

1. 将案例文件夹放在项目根目录（命名格式：`owner__repo-issue`）
2. 运行 `phase1` 准备环境和 Prompt
3. 手动在 VS Code 中使用 Cline 扩展完成编码任务
4. 运行 `phase2` 提取轨迹和验证结果
5. 运行 `phase3` 打包、质检、清理

## 环境要求

- Python 3.11+
- Docker
- VS Code + Cline 扩展
- `.env` 文件配置（参考 `.env.example`）：
  - `CLINE_API_KEY` — API 密钥
  - `CLINE_BASE_URL` — API 代理地址
  - `CLINE_MODEL` — 模型名称

## 更多说明

详见 `脚本运行方法` 文件，包含每个脚本的详细用法和示例命令。
