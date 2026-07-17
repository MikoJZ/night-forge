#!/usr/bin/env python3
"""自动化脚本：分三阶段处理 agentic coding 轨迹数据收集。

用法:
  python automate.py phase1 <folder_name>    # 准备、构建、生成 prompt
  python automate.py phase2 <folder_name>    # 提取结果、验证
  python automate.py phase3 <folder_name>    # 检查、打包、清理 + 质检
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import difflib
import zipfile

# 修复 Windows 控制台 UTF-8 中文乱码
if sys.platform == "win32":
    os.system("chcp 65001 > nul")
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
RESULT_DIR = PROJECT_ROOT / "result"
PROMPTS_DIR = RESULT_DIR / "prompts"
VSIX_PATH = PROJECT_ROOT / "cline-claude.vsix"
RECOVER_SCRIPT = PROJECT_ROOT / "recovery_tool" / "recover.py"
TO_JSON_SCRIPT = PROJECT_ROOT / "to_json.py"

RUN_QC_AFTER_PHASE3 = True  # phase3 完成后是否自动运行质检脚本


def load_env():
    """从 .env 文件加载配置，返回 dict。"""
    env = {}
    env_path = PROJECT_ROOT / ".env"
    if not env_path.is_file():
        print("  [WARN] 未找到 .env 文件，Cline 配置将不会自动写入")
        return env
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env

PROMPT_TEMPLATE = """\
我当前目录下是一个Python语言的项目{repo_name}，我在使用该库的时候发现了一个issue。

以下是具体的issue描述：
{problem_statement}

## 核心规则
- **禁止修改 tests/ 目录下的任何文件。**
- 修改后必须运行全部指定测试文件，不得选择性跳过。
- 在不更改原有测试文件的前提下，允许测试预期内的失败。
- 如需执行 `python -c` 命令，创建临时脚本文件来执行。

## 工作约束
- 开始前，先了解仓库最近一次提交的内容，获取完整上下文，据此确定需要运行的测试范围。
- 只依据 issue 中的现象和预期行为，不假设额外需求。
- issue 提交者的原因分析只是参考，不一定是正确答案。
- 不能以任何方式跳过或忽略失败的测试用例（包括但不限于 -k、--deselect、xfail、skip标记等）。必须通过代码修复让全部相关测试通过。
- 保持修改最小化，改后重新读取确认写入正确。

## 完成标准
测试通过后报告：issue类型、修改了哪些文件及原因、测试结果。
"""


# ── 工具函数 ───────────────────────────────────────────


def docker_path(p):
    """将 Windows 路径转换为 Docker 可用的正斜杠格式。"""
    return str(p).replace("\\", "/")


def run_cmd(cmd, cwd=None, check=True, timeout=None):
    """运行命令并返回 CompletedProcess（捕获输出）。"""
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", cwd=str(cwd) if cwd else None,
        check=check, timeout=timeout,
    )


def run_cmd_live(cmd, cwd=None):
    """运行命令，实时输出到终端。返回 returncode。"""
    result = subprocess.run(
        cmd, cwd=str(cwd) if cwd else None,
        # 不捕获，直接流到终端
    )
    return result.returncode


def parse_folder_name(folder_name):
    """解析文件夹名，返回 (owner, repo, issue_number, instant_id, image_name)。

    >>> parse_folder_name("dj-stripe__dj-stripe-956")
    ('dj-stripe', 'dj-stripe', '956', 'dj-stripe__dj-stripe-956', 'dj-stripe__dj-stripe')
    """
    m = re.match(r'^(.+?)__(.+)-(\d+)$', folder_name)
    if not m:
        raise ValueError(f"无法解析文件夹名: {folder_name}，期望格式: owner__repo-number")
    owner, repo, issue = m.group(1), m.group(2), m.group(3)
    instant_id = folder_name
    image_name = f"{owner}__{repo}"
    return owner, repo, issue, instant_id, image_name


def read_json_field(json_path, field):
    """读取 JSON 文件中指定字段的值。"""
    if not json_path.is_file():
        return ""
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    return data.get(field, "")


def extract_test_files(verification_content):
    """从 run_verification.py 的 run_all_tests_and_get_results 函数中提取测试文件列表。"""
    func_match = re.search(
        r'def run_all_tests_and_get_results\([^)]*\)[^:]*:.*?(?=\n\S|\Z)',
        verification_content, re.DOTALL
    )
    if not func_match:
        print("  [WARN] 未找到 run_all_tests_and_get_results 函数，返回空列表")
        return []

    func_body = func_match.group()
    cmd_match = re.search(r'command\s*=\s*\[(.*?)\]', func_body, re.DOTALL)
    if not cmd_match:
        print("  [WARN] 未找到 command 列表，返回空列表")
        return []

    cmd_block = cmd_match.group(1)
    tests = re.findall(r'["\'](tests/[^"\']+\.py)["\']', cmd_block)
    return tests


def extract_test_files_from_patch(patch_path):
    """从 test.patch 的 diff header 中提取测试文件路径，作为 fallback。"""
    if not patch_path.is_file():
        return []
    content = patch_path.read_text(encoding="utf-8", errors="replace")
    tests = set()
    for m in re.finditer(r'^diff --git a/(\S+\.py) b/', content, re.MULTILINE):
        path = m.group(1)
        if '/tests/' in path or path.startswith('tests/'):
            tests.add(path)
    return sorted(tests)


def reconstruct_diff_from_history(image_name, repo_name, metadata_dir, output_path):
    """从 Cline conversation history 重建源文件 diff。

    当容器内 final.diff 丢失或不完整时（如 phase2 被重复执行后 repo 已重置），
    从 api_conversation_history.json 中提取 Cline 的 write_to_file / replace_in_file 操作，
    结合 Docker 镜像中的原始文件重建 diff。

    Returns:
        (success, diff_path_or_msg)
    """

    api_history = metadata_dir / "api_conversation_history.json"
    if not api_history.is_file():
        return False, f"未找到 api_conversation_history.json: {api_history}"

    try:
        with open(api_history, "r", encoding="utf-8") as f:
            history = json.load(f)
    except Exception as e:
        return False, f"读取对话历史失败: {e}"

    # 收集每个文件的初始内容和后续修改
    # file_bases: { rel_path: base_content }  来自 write_to_file
    # file_changes: { rel_path: [(search, replace), ...] }  来自 replace_in_file
    file_bases = {}
    file_changes = {}
    all_file_paths = set()

    for turn in history:
        for msg in turn.get("content", []):
            if msg.get("type") != "tool_use":
                continue
            name = msg.get("name", "")
            inp = msg.get("input", {})
            abs_path = inp.get("absolutePath", "") or inp.get("filePath", "")
            rel_path = abs_path.split(f"/testbed/{repo_name}/", 1)[-1] if f"/testbed/{repo_name}/" in abs_path else ""
            if not rel_path:
                continue

            if name == "write_to_file":
                content = inp.get("content", "")
                if content:
                    file_bases[rel_path] = content
                    all_file_paths.add(rel_path)
            elif name == "replace_in_file":
                diff_text = inp.get("diff", "")
                m_search = re.search(r'------- SEARCH\n(.*?)\n=======', diff_text, re.DOTALL)
                m_replace = re.search(r'=======\n(.*?)\n\+\+\+\+\+\+\+ REPLACE', diff_text, re.DOTALL)
                if m_search and m_replace:
                    if rel_path not in file_changes:
                        file_changes[rel_path] = []
                    file_changes[rel_path].append((m_search.group(1), m_replace.group(1)))
                    all_file_paths.add(rel_path)

    if not all_file_paths:
        return False, "对话历史中未找到任何文件操作"

    write_count = len(file_bases)
    replace_count = sum(len(v) for v in file_changes.values())
    print(f"  从对话历史中提取到 {write_count} 个新建文件, {replace_count} 次文件修改 ({len(all_file_paths)} 个文件)")

    # 从 Docker 镜像获取已存在文件的原始内容
    container_id = start_temp_container(image_name)
    if not container_id:
        return False, "无法启动临时容器来获取原始文件"

    try:
        diff_parts = []
        for fpath in sorted(all_file_paths):
            # 确定基准内容：优先用 write_to_file，其次从镜像读取
            if fpath in file_bases:
                original = ""
                modified = file_bases[fpath]
                if modified and not modified.endswith('\n'):
                    modified += '\n'
            else:
                container_src = f"/testbed/{repo_name}/{fpath}"
                result = subprocess.run(
                    ["docker", "exec", container_id, "cat", container_src],
                    capture_output=True,
                )
                if result.returncode != 0:
                    print(f"  [WARN] 无法从镜像读取 {fpath}: {result.stderr.decode(errors='replace')[:200]}")
                    continue
                original = result.stdout.decode("utf-8", errors="replace")
                modified = original

            # 应用 replace_in_file 修改
            for search, replace in file_changes.get(fpath, []):
                if search in modified:
                    modified = modified.replace(search, replace, 1)
                else:
                    print(f"  [WARN] {fpath} 中未找到匹配的搜索块，跳过")

            # 清理 agent 可能误嵌入的 diff 头
            modified = re.sub(r'\n?diff --git a/.*$', '', modified, flags=re.MULTILINE)
            if not modified.endswith('\n'):
                modified += '\n'

            if modified == original and original != "":
                continue

            # 生成 unified diff
            fromfile = f"a/{fpath}" if original else "/dev/null"
            udiff = difflib.unified_diff(
                original.splitlines(keepends=True) if original else [],
                modified.splitlines(keepends=True),
                fromfile=fromfile,
                tofile=f"b/{fpath}",
            )
            diff_text = "".join(udiff)
            if diff_text.strip():
                git_header = f"diff --git a/{fpath} b/{fpath}\n--- a/{fpath}\n+++ b/{fpath}\n"
                # 如果是新文件（无原始内容），修正 --- 行
                if not original:
                    diff_text = diff_text.replace(f"--- /dev/null\n", "")
                    diff_text = diff_text.replace(f"+++ b/{fpath}\n", "")
                    git_header = f"diff --git a/{fpath} b/{fpath}\nnew file mode 100644\n--- /dev/null\n+++ b/{fpath}\n"
                else:
                    diff_text = diff_text.replace(f"--- a/{fpath}\n", "").replace(f"+++ b/{fpath}\n", "")
                part = git_header + diff_text
                if not part.endswith('\n'):
                    part += '\n'
                diff_parts.append(part)

        if not diff_parts:
            return False, "未能从对话历史重建任何有效 diff"

        final_content = "".join(diff_parts)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        final_content = final_content.replace('\r\n', '\n')
        output_path.write_text(final_content, encoding="utf-8", newline='\n')
        print(f"  [OK] 从对话历史重建 final.diff ({len(final_content)} 字节, {len(diff_parts)} 个文件)")
        return True, str(output_path)

    finally:
        stop_container(container_id)


def start_temp_container(image_name):
    """启动临时容器用于提取文件。返回 container_id 或空字符串。"""
    result = subprocess.run(
        ["docker", "run", "-d", "--rm", image_name, "sleep", "300"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"  [WARN] 启动临时容器失败: {result.stderr.strip()}")
        return ""
    return result.stdout.strip()


def stop_container(container_id):
    """停止并删除临时容器。"""
    if container_id:
        subprocess.run(
            ["docker", "stop", container_id],
            capture_output=True,
            timeout=30,
        )
        subprocess.run(
            ["docker", "rm", container_id],
            capture_output=True,
            timeout=30,
        )


def extract_repo_dir(setup_repo_path):
    """从 setup_repo.sh 中提取容器内仓库目录名（git clone 的目标目录）。

    >>> extract_repo_dir(Path("joke2k__faker-770/setup_repo.sh"))
    'joke'
    >>> extract_repo_dir(Path("joke2k__faker-759/setup_repo.sh"))
    'faker'
    """
    if not setup_repo_path.is_file():
        return ""
    content = setup_repo_path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'git\s+clone\s+\S+\s+/testbed/(\S+)', content)
    if m:
        return m.group(1).rstrip("/")
    return ""


def extract_pkg_name(code_patch_path):
    """从 code.patch 中提取包目录名。

    启发式规则：
    1. 收集所有 diff 路径的顶层目录（排除 docs/ tests/ examples/ 等非包目录）
    2. 返回出现次数最多的目录名
    3. 如果无法确定，返回空字符串（调用方会用 repo 名作为 fallback）
    """
    if not code_patch_path.is_file():
        return ""
    content = code_patch_path.read_text(encoding="utf-8", errors="replace")

    NON_PKG_DIRS = {"docs", "tests", "test", "examples", "example", "scripts", "tools", "benchmarks", "ci"}

    dir_counts: dict[str, int] = {}
    for m in re.finditer(r'^diff --git a/(.+) b/', content, re.MULTILINE):
        path = m.group(1)
        if '/' in path:
            top_dir = path.split('/')[0]
            if top_dir not in NON_PKG_DIRS:
                dir_counts[top_dir] = dir_counts.get(top_dir, 0) + 1

    if dir_counts:
        # 返回出现次数最多的目录
        return max(dir_counts, key=lambda k: dir_counts[k])
    return ""


def modify_verification_script(verification_path):
    """将 run_verification.py 中 code.patch 替换为 final.diff。"""
    content = verification_path.read_text(encoding="utf-8")
    count = content.count("code.patch")
    if count > 0:
        content = content.replace("code.patch", "final.diff")
        print(f"  [OK] 已替换 {count} 处 code.patch -> final.diff")
    else:
        print("  (code.patch 未出现，跳过替换)")
    verification_path.write_text(content, encoding="utf-8", newline='\n')


def generate_prompt(instant_id, repo_name, problem_statement):
    """生成 prompt 文件并返回文件路径。"""
    PROMPTS_DIR.mkdir(parents=True, exist_ok=True)

    prompt_content = PROMPT_TEMPLATE.format(
        repo_name=repo_name,
        problem_statement=problem_statement,
    )

    prompt_path = PROMPTS_DIR / f"{instant_id}_prompt.txt"
    prompt_path.write_text(prompt_content, encoding="utf-8")
    print(f"  [OK] Prompt 已生成: {prompt_path}")
    return prompt_path


def open_file(filepath):
    """在系统默认编辑器中打开文件。"""
    if sys.platform == "win32":
        os.startfile(str(filepath))
    elif sys.platform == "darwin":
        subprocess.run(["open", str(filepath)])
    else:
        subprocess.run(["xdg-open", str(filepath)])


def check_docker():
    """检查 Docker 是否可用，不可用时尝试启动 Docker Desktop。"""
    result = run_cmd(["docker", "info"], check=False)
    if result.returncode == 0:
        print("  [OK] Docker 已运行")
        return True

    print("  Docker 未运行，尝试启动 Docker Desktop...")
    if sys.platform == "win32":
        possible_paths = [
            r"C:\Program Files\Docker\Docker\Docker Desktop.exe",
            r"C:\Program Files (x86)\Docker\Docker\Docker Desktop.exe",
        ]
        for p in possible_paths:
            if os.path.exists(p):
                subprocess.Popen([p], shell=True)
                break
        else:
            print("  [FAIL] 未找到 Docker Desktop，请手动启动")
            return False
    else:
        print("  [FAIL] 非 Windows 系统，请手动启动 Docker")
        return False

    print("  等待 Docker 启动...", end="", flush=True)
    for _ in range(60):
        time.sleep(2)
        r = run_cmd(["docker", "info"], check=False)
        if r.returncode == 0:
            print(" 就绪")
            return True
        print(".", end="", flush=True)
    print(" 超时")
    return False


def docker_build(image_name, build_dir):
    """构建 Docker 镜像（实时输出）。"""
    print(f"  构建镜像 {image_name}（这可能需要几分钟）...")
    print("─" * 50)
    rc = run_cmd_live(["docker", "build", ".", "-t", image_name], cwd=build_dir)
    print("─" * 50)
    if rc != 0:
        print("  [FAIL] 构建失败")
        return False
    print(f"  [OK] 镜像 {image_name} 构建完成")
    return True


def docker_run(container_name, image_name, instant_dir):
    """启动容器并返回容器 ID。"""
    test_patch_mount = f"{docker_path(instant_dir / 'test.patch')}:/testbed/test.patch"
    verification_mount = f"{docker_path(instant_dir / 'run_verification.py')}:/testbed/run_verification.py"
    vsix_mount = f"{docker_path(VSIX_PATH)}:/testbed/cline-claude.vsix"

    cmd = [
        "docker", "run", "-dit",
        "--name", container_name,
        "-v", test_patch_mount,
        "-v", verification_mount,
        "-v", vsix_mount,
        image_name,
    ]
    print(f"  启动容器 {container_name}...")
    result = run_cmd(cmd, check=False)
    if result.returncode != 0:
        print(f"  [FAIL] 启动失败:\n{result.stderr[-500:]}")
        return None
    container_id = result.stdout.strip()
    print(f"  [OK] 容器已启动: {container_id[:12]}")
    return container_id


def docker_exec(container_name, bash_cmd):
    """在容器内执行 bash 命令，返回 (success, output)。"""
    result = run_cmd(
        ["docker", "exec", container_name, "bash", "-c", bash_cmd],
        check=False,
    )
    return result.returncode == 0, (result.stdout + result.stderr)


def docker_cp(src, dest):
    """在宿主机和容器之间拷贝文件（双向，自动处理 Windows 路径）。"""
    result = run_cmd(["docker", "cp", docker_path(src), docker_path(dest)], check=False)
    return result.returncode == 0


def write_cline_config(container_name, api_key, base_url, model):
    """在容器内写入 Cline 的 secrets.json 和 globalState.json，免去手动配置。"""

    print("  写入 Cline 配置...")

    # secrets.json
    secrets = json.dumps({"apiKey": api_key})
    mkdir_cmd = "mkdir -p /root/.cline/data"
    success, _ = docker_exec(container_name, mkdir_cmd)
    if not success:
        print("  [WARN] 创建 /root/.cline/data 目录失败")
        return

    secrets_cmd = f"echo '{secrets}' > /root/.cline/data/secrets.json"
    success, _ = docker_exec(container_name, secrets_cmd)
    if success:
        print("  [OK] secrets.json 已写入")
    else:
        print("  [WARN] secrets.json 写入失败")

    # globalState.json
    global_state = json.dumps({
        "planModeApiProvider": "anthropic",
        "actModeApiProvider": "anthropic",
        "anthropicBaseUrl": base_url,
        "planModeApiModelId": model,
        "actModeApiModelId": model,
        "planModeThinkingBudgetTokens": 1024,
        "actModeThinkingBudgetTokens": 1024,
        "planModeReasoningEffort": "high",
        "actModeReasoningEffort": "high",
    })
    gs_cmd = f"echo '{global_state}' > /root/.cline/data/globalState.json"
    success, _ = docker_exec(container_name, gs_cmd)
    if success:
        print("  [OK] globalState.json 已写入")
    else:
        print("  [WARN] globalState.json 写入失败")


def flatten_tasks_dir(tasks_dir):
    """如果 tasks_dir 内只有一个子目录（数字名），将其内容上移一层并删除空目录。"""
    subdirs = [d for d in tasks_dir.iterdir() if d.is_dir()]
    if len(subdirs) == 1:
        inner = subdirs[0]
        print(f"  检测到嵌套目录: {inner.name}，正在展平...")
        for item in inner.iterdir():
            dest = tasks_dir / item.name
            shutil.move(str(item), str(dest))
        inner.rmdir()
        print(f"  [OK] 已展平，移除了嵌套目录 {inner.name}")
    else:
        print(f"  (tasks 目录下包含 {len(subdirs)} 个子目录，跳过展平)")


def run_to_json_conversion(project_dir, metadata_dir, image_name):
    """调用 to_json.py 生成 trajectory.json。"""
    if not TO_JSON_SCRIPT.is_file():
        print(f"  [FAIL] 未找到 to_json.py: {TO_JSON_SCRIPT}")
        return False

    api_history = metadata_dir / "api_conversation_history.json"

    # agent_prompt_info.json 和 agent_io_log.json 为可选，to_json.py 会用生成默认值
    if not api_history.is_file():
        print(f"  [FAIL] 缺少输入文件: api_conversation_history.json，无法运行 to_json.py")
        return False

    print(f"  运行 to_json.py ...")
    print(f"    project_dir  = {project_dir}")
    print(f"    metadata_dir = {metadata_dir}")
    print(f"    image_name   = {image_name}")

    cmd = [
        sys.executable, str(TO_JSON_SCRIPT),
        "--project-dir", str(project_dir),
        "--metadata-dir", str(metadata_dir),
        "--image-name", image_name,
    ]

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env,
    )
    if result.returncode != 0:
        print(f"  [FAIL] to_json.py 执行失败:\n{result.stderr[-500:]}")
        return False
    print(result.stdout)
    return True


# ── 回归验证工具函数 ───────────────────────────────────


def regression_verify(container_name, instant_dir, repo):
    """用已有容器做回归验证，逻辑与 M8 完全一致。

    1. 从 run_verification.py 提取 pass_list + skip_cases，拼出 pytest 命令
    2. 从 test.patch 提取测试文件，用 M8 的 re.sub 逻辑适配命令
    3. 打 test.patch → 跑测试 → 预期失败（bug 复现）
    4. 打 test.patch + final.diff → 跑测试 → 预期通过（修复成功）

    Returns:
        True: 验证通过, False: 验证失败或跳过
    """
    final_diff = instant_dir / "final.diff"
    if not final_diff.is_file() or final_diff.stat().st_size == 0:
        print("  [WARN] final.diff 不存在或为空，跳过回归验证")
        return False

    # 从 test.patch 提取测试文件（等同 M8 extract_test_files）
    test_files = extract_test_files_from_patch(instant_dir / "test.patch")
    if not test_files:
        print("  [WARN] 无法从 test.patch 提取测试文件，跳过回归验证")
        return False
    test_files_str = " ".join(test_files)

    # 从 run_verification.py 提取 pass_list 和 skip_cases
    verification_path = instant_dir / "run_verification.py"
    pass_list = []
    skip_args = []
    if verification_path.is_file():
        content = verification_path.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'pass_list\s*=\s*(\[.*?\])', content, re.DOTALL)
        if m:
            try:
                pass_list = eval(m.group(1))
            except Exception:
                pass
        m = re.search(r'skip_cases\s*=\s*(\[.*?\])', content, re.DOTALL)
        if m:
            try:
                skip_args = eval(m.group(1))
            except Exception:
                pass

    # 回退：部分 run_verification.py 不定义 pass_list 变量，而是把测试目标
    # 直接写进 command = [...] 列表（command 直书风格）。这种情况下用从
    # test.patch 提取到的 test_files 兜底，并尝试捞出未注释的 -k 过滤表达式。
    if not pass_list:
        if verification_path.is_file():
            for km in re.finditer(
                r'^[^#\n]*["\']-k["\']\s*,\s*["\'](.+?)["\']', content, re.MULTILINE
            ):
                skip_args += ["-k", km.group(1)]
        if test_files:
            print(f"  [INFO] run_verification.py 未定义 pass_list，改用 test.patch 测试文件: {test_files_str}")
        else:
            print("  [WARN] 无法提取 pass_list 且无 test_files，跳过回归验证")
            return False

    # 拼出 pytest 命令（等同 run_verification.py，不加 -q 等额外参数）
    cmd_parts = ["pytest"] + skip_args + pass_list + ["--junitxml=/tmp/m8_regression.xml"]
    extracted_cmd = " ".join(cmd_parts)

    # M8 适配逻辑：re.sub 替换测试文件路径
    base_cmd = re.sub(r'[^\s]*tests/[^\s]+', test_files_str, extracted_cmd)
    if base_cmd == extracted_cmd:
        pytest_cmd = f"{extracted_cmd} {test_files_str}"
    else:
        pytest_cmd = base_cmd
    print(f"  pytest: {pytest_cmd}")

    # 从 setup_repo.sh 提取 base commit
    setup_repo = instant_dir / "setup_repo.sh"
    base_commit = ""
    if setup_repo.is_file():
        m = re.search(r'git checkout (\S+)', setup_repo.read_text(encoding="utf-8", errors="replace"))
        if m:
            base_commit = m.group(1)

    reset_cmd = f"cd /testbed/{repo} && git reset --hard {base_commit} && git clean -fd" if base_commit else f"cd /testbed/{repo} && git checkout -- ."
    conda_activate = "source /opt/miniconda3/etc/profile.d/conda.sh 2>/dev/null; conda activate testbed 2>/dev/null || true; "

    # 1. bug 复现
    docker_exec(container_name, reset_cmd)
    ok, out = docker_exec(
        container_name,
        f"{conda_activate} cd /testbed/{repo} && git apply ../test.patch && pip install --no-build-isolation -e . >/dev/null 2>&1 && {pytest_cmd}",
    )
    if ok:
        print("  [FAIL] bug 未复现（test.patch 后测试意外通过）")
        print(f"  pytest 输出:\n{out[-600:]}")
        return False
    print("  [OK] bug 已复现")

    # 2. 修复验证
    docker_exec(container_name, reset_cmd)
    ok, out = docker_exec(
        container_name,
        f"{conda_activate} cd /testbed/{repo} && git apply ../test.patch && git apply ../final.diff && pip install --no-build-isolation -e . >/dev/null 2>&1 && {pytest_cmd}",
    )
    if ok:
        print("  [OK] 修复验证通过")
        return True
    else:
        print("  [FAIL] 修复验证失败")
        print(f"  pytest 输出:\n{out[-600:]}")
        return False


# ── 阶段一 ─────────────────────────────────────────────


def phase1(folder_name):
    """阶段一：准备环境、构建镜像、启动容器、生成 prompt。"""
    instant_dir = PROJECT_ROOT / folder_name
    if not instant_dir.is_dir():
        print(f"错误：文件夹不存在: {instant_dir}")
        sys.exit(1)

    # 1. 解析文件夹名
    owner, repo, issue, instant_id, image_name = parse_folder_name(folder_name)
    image_name = image_name.lower()
    container_name = instant_id.lower()
    # 从 setup_repo.sh 提取容器内实际的仓库目录名（覆盖解析值）
    repo = extract_repo_dir(instant_dir / "setup_repo.sh") or repo
    print(f"解析文件夹名: owner={owner}, repo={repo}, issue={issue}")
    print(f"  instant_id     = {instant_id}")
    print(f"  image_name     = {image_name}")
    print(f"  container_name = {container_name}")

    # 2. 读取 problem_statement
    json_file = instant_dir / f"{instant_id}.json"
    problem_statement = read_json_field(json_file, "problem_statement")
    if not problem_statement:
        print("  [WARN] 警告: 未找到 problem_statement，prompt 中该字段将为空")
    else:
        print(f"  [OK] 已读取 problem_statement（{len(problem_statement)} 字符）")

    # 3. 修改 run_verification.py (code.patch -> final.diff) 并提取测试文件
    verification_path = instant_dir / "run_verification.py"
    if not verification_path.is_file():
        print(f"错误：未找到 run_verification.py: {verification_path}")
        sys.exit(1)

    modify_verification_script(verification_path)
    verification_content = verification_path.read_text(encoding="utf-8")
    test_files = extract_test_files(verification_content)
    if test_files:
        print(f"  [OK] 从 run_verification.py 提取到 {len(test_files)} 个测试文件:")
        for tf in test_files:
            print(f"      - {tf}")
    else:
        # Fallback: 从 test.patch 的 diff header 中解析
        print("  [WARN] 未能从 run_verification.py 提取测试文件，尝试从 test.patch 解析...")
        test_files = extract_test_files_from_patch(instant_dir / "test.patch")
        if test_files:
            print(f"  [OK] 从 test.patch 提取到 {len(test_files)} 个测试文件:")
            for tf in test_files:
                print(f"      - {tf}")
        else:
            print("  [WARN] 仍未能提取测试文件，请手动填写 prompt 中的测试文件列表")

    # 4. 提取包目录名
    code_patch_path = instant_dir / "code.patch"
    pkg_name = extract_pkg_name(code_patch_path)
    if pkg_name:
        print(f"  [OK] 包目录名: {pkg_name}")
    else:
        print("  [WARN] 未能提取包目录名（code.patch 不存在或格式异常）")

    # 5. 生成 prompt
    prompt_path = generate_prompt(instant_id, repo, problem_statement)
    open_file(prompt_path)

    # 6. 检查 Docker
    if not check_docker():
        sys.exit(1)

    # 7. 构建镜像（实时输出）
    if not docker_build(image_name, instant_dir):
        sys.exit(1)

    # 8. 启动容器
    container_id = docker_run(container_name, image_name, instant_dir)
    if not container_id:
        sys.exit(1)

    # 9. 容器内打 test 补丁并提交（让工作区干净，agent 的 git diff 看不到未提交变更）
    print(f"  应用 test.patch 并提交...")
    success, output = docker_exec(
        container_name,
        f"cd /testbed/{repo} && git config user.email 'agent@testbed.local' && git config user.name 'Agent' && git apply -v ../test.patch && git commit -a --quiet -m \"setup project environment\""
    )
    if success:
        print(f"  [OK] test.patch 已应用并提交")
    else:
        print(f"  [WARN] test.patch 应用可能失败:\n{output[-300:]}")

    # 10. 写入 Cline 配置
    env = load_env()
    api_key = env.get("CLINE_API_KEY", "")
    base_url = env.get("CLINE_BASE_URL", "https://api.anthropic.com")
    model = env.get("CLINE_MODEL", "claude-opus-4-6")
    if api_key:
        write_cline_config(container_name, api_key, base_url, model)
    else:
        print("  [WARN] CLINE_API_KEY 未配置，跳过 Cline 自动配置。请手动在 Cline 中输入 API Key")

    # 11. 打印手动步骤
    print(f"""
{'='*60}
  阶段一完成！容器 {container_name} 正在后台运行。

  请按以下步骤手动操作：
  ┌─────────────────────────────────────────────────────┐
  │ 1. 在 VS Code 左侧 "Containers" 面板中               │
  │    右键容器 {container_name} -> "Attach Visual Studio Code"│
  │                                                      │
  │ 2. 在新 VS Code 窗口中，打开 /testbed/{repo} 目录     │
  │                                                      │
  │ 3. 打开已弹出的 prompt 文件复制内容                     │
  │    （或手动打开: {str(prompt_path)}）│
  │                                                      │
  │ 4. 在 Cline 中先用 Plan 模式输入 prompt               │
  │                                                      │
  │ 5. 确认方案后用 Act 模式执行修改                       │
  │                                                      │
  │ 6. 完成后务必点击 "Start New Task" 按钮               │
  │                                                      │
  │ 7. 回到本窗口，按 Enter 继续执行阶段二                  │
  └─────────────────────────────────────────────────────┘
{'='*60}
""")

    input("按 Enter 键开始阶段二...")

    # 自动进入阶段二
    phase2(folder_name, owner, repo, issue, instant_id, image_name, pkg_name, container_name)

    # 阶段二完成后暂停，按 Enter 进入阶段三
    input(f"\n{'='*60}\n  phase2 完成。按 Enter 继续执行 phase3...")
    phase3(folder_name, owner, repo, issue, instant_id, image_name, container_name)


# ── 阶段二 ─────────────────────────────────────────────


def phase2(folder_name, owner=None, repo=None, issue=None,
           instant_id=None, image_name=None, pkg_name=None,
           container_name=None):
    """阶段二：提取结果、重置仓库、恢复文件、运行验证、生成 trajectory。"""
    # 如果从命令行直接调用 phase2，需要先解析参数
    if instant_id is None:
        instant_dir = PROJECT_ROOT / folder_name
        if not instant_dir.is_dir():
            print(f"错误：文件夹不存在: {instant_dir}")
            sys.exit(1)
        owner, repo, issue, instant_id, image_name = parse_folder_name(folder_name)
        image_name = image_name.lower()
        container_name = instant_id.lower()
        pkg_name = extract_pkg_name(instant_dir / "code.patch")
    else:
        instant_dir = PROJECT_ROOT / folder_name

    # 从 setup_repo.sh 提取容器内实际的仓库目录名（覆盖解析值）
    repo = extract_repo_dir(instant_dir / "setup_repo.sh") or repo

    metadata_dir = RESULT_DIR / instant_id

    print(f"\n{'='*60}")
    print(f"  阶段二：提取结果 ({instant_id})")
    print(f"{'='*60}")

    if not pkg_name:
        pkg_name = repo
        print(f"  使用 repo 名作为包目录名: {pkg_name}")

    # ── Step 1: 提取 tasks 并展平 ──
    # 必须在获取 final.diff 之前执行：git diff HEAD 可能因 repo 已 reset 而变空，
    # 此时回退到 reconstruct_diff_from_history 需要本地的 api_conversation_history.json
    print("\n[Step 1/5] 提取 Cline tasks 文件夹...")
    tasks_src = f"{container_name}:/root/.vscode-server/data/User/globalStorage/saoudrizwan.claude-dev/tasks/."
    tasks_dest = metadata_dir
    tasks_dest.mkdir(parents=True, exist_ok=True)
    if docker_cp(tasks_src, str(tasks_dest)):
        file_count = len(list(tasks_dest.rglob("*"))) if tasks_dest.is_dir() else 0
        print(f"  [OK] tasks -> {tasks_dest} ({file_count} 个文件/目录)")
        flatten_tasks_dir(tasks_dest)
    else:
        print("  [WARN] 拷贝 tasks 失败（容器内可能不存在该目录）")

    # ── Step 2: 获取 final.diff ──
    local_final = instant_dir / "final.diff"
    step = 2
    print(f"\n[Step {step}/5] 获取 final.diff...")

    if local_final.is_file() and local_final.stat().st_size > 0:
        print(f"  [OK] 使用本地已有 final.diff ({local_final.stat().st_size} 字节)")
    else:
        # 从容器生成 final.diff
        # 先清理 agent 可能误写入文件内容的 diff 头，再生成干净的 diff
        success, output = docker_exec(
            container_name,
            f"cd /testbed/{repo} && "
            f"git add -A && "
            f"git diff --cached --name-only -- '{pkg_name}/' ':(exclude,glob)**/tests/**' | "
            f"while read f; do [ -f \"$f\" ] && sed -i 's/diff --git.*//g' \"$f\"; done && "
            f"git add -A && "
            f"git diff --cached -- '{pkg_name}/' ':(exclude,glob)**/tests/**' > ../final.diff && "
            f"git reset HEAD > /dev/null 2>&1"
        )
        if success:
            print("  [OK] final.diff 已在容器内生成")
        else:
            print(f"  [WARN] git diff 可能失败:\n{output[-300:]}")
        if docker_cp(f"{container_name}:/testbed/final.diff", str(local_final)):
            size = local_final.stat().st_size if local_final.is_file() else 0
            print(f"  [OK] final.diff -> {local_final} ({size} 字节)")
        else:
            print("  [FAIL] 拷贝 final.diff 失败")

    # 校验 final.diff 合法性（还原被修改文件后检查，不 clean 避免误删 egg-info 等）
    if local_final.is_file() and local_final.stat().st_size > 0:
        check_ok, check_out = docker_exec(
            container_name,
            f"cd /testbed/{repo} && git checkout -- . && "
            f"git apply --check ../final.diff"
        )
        if not check_ok:
            print(f"  [WARN] final.diff 校验失败: {check_out.strip()[-200:]}")
            print("  [INFO] 尝试从对话历史重建...")
            success, msg = reconstruct_diff_from_history(
                image_name, repo, metadata_dir, local_final
            )
            if not success:
                print(f"  [WARN] 重建失败: {msg}")
        else:
            print("  [OK] final.diff 校验通过")
    else:
        # final.diff 为空或不存在 → 尝试从对话历史重建
        print("  [WARN] final.diff 为空或不存在，尝试从对话历史重建...")
        success, msg = reconstruct_diff_from_history(
            image_name, repo, metadata_dir, local_final
        )
        if not success:
            print(f"  [WARN] 重建失败: {msg}")

    # 推送到容器（重建或校验通过后的最终版本）
    if local_final.is_file() and local_final.stat().st_size > 0:
        docker_cp(str(local_final), f"{container_name}:/testbed/final.diff")

    # ── Step 3: 生成 trajectory.json ──
    step += 1
    print(f"\n[Step {step}/5] 生成 trajectory.json...")
    run_to_json_conversion(instant_dir, metadata_dir, image_name)

    # ── Step 4: 运行验证 ──
    step += 1
    print(f"\n[Step {step}/5] 运行验证脚本...")
    print(f"{'='*60}")
    success, output = docker_exec(
        container_name,
        "source /opt/miniconda3/etc/profile.d/conda.sh 2>/dev/null; "
        "conda activate testbed 2>/dev/null || true; "
        "cd /testbed && python run_verification.py"
    )
    sys.stdout.buffer.write((output + '\n').encode('utf-8', errors='replace'))

    # ── Step 5: 回归验证 ──
    step += 1
    print(f"\n[Step {step}/5] 回归验证（test.patch → final.diff）...")
    print(f"{'='*60}")
    if not regression_verify(container_name, instant_dir, repo):
        print(f"\n{'='*60}")
        print("  回归验证未通过，终止流程。请检查 final.diff 是否正确。")
        print(f"{'='*60}")
        sys.exit(1)

    # ── 打印摘要 ──
    results_json = instant_dir / "results.json"
    trajectory_json = instant_dir / "trajectory.json"
    print(f"""
{'='*60}
  阶段二完成！
  --------------------------------------------------
  输出文件:
    * final.diff        -> {instant_dir / 'final.diff'}
    * Cline tasks       -> {tasks_dest}
    * agent 配置文件     -> {metadata_dir}/
    * trajectory.json   -> {trajectory_json}
    * results.json      -> {results_json}
    * 验证结果           -> 见上方控制台输出

  容器 {container_name} 已保留，可继续调试。
  如需删除容器，请手动执行:
    docker stop {container_name}
    docker rm {container_name}
{'='*60}
""")


def phase3(folder_name, owner=None, repo=None, issue=None,
           instant_id=None, image_name=None, container_name=None):
    """阶段三：检查、打包、清理。可独立执行，不依赖 phase1/phase2。"""
    instant_dir = PROJECT_ROOT / folder_name
    if not instant_dir.is_dir():
        print(f"错误：文件夹不存在: {instant_dir}")
        sys.exit(1)

    if instant_id is None:
        owner, repo, issue, instant_id, image_name = parse_folder_name(folder_name)
        container_name = instant_id.lower()

    instance_json_path = instant_dir / f"{instant_id}.json"
    results_json_path = instant_dir / "results.json"
    trajectory_json_path = instant_dir / "trajectory.json"

    all_ok = True

    print(f"\n{'='*60}")
    print(f"  阶段三：检查、打包、清理 ({instant_id})")
    print(f"{'='*60}")

    # ── 检查 0: 必要文件是否存在 ──
    # check 0: 只检查必须存在于本地的文件（results.json 可从容器获取）
    for p, label in [
        (instance_json_path, f"{instant_id}.json"),
        (trajectory_json_path, "trajectory.json"),
    ]:
        if not p.is_file():
            print(f"  [FAIL] 缺少文件: {label}")
            all_ok = False

    if not all_ok:
        print("\n[ABORT] 缺少必要文件，请检查后重试。")
        sys.exit(1)

    # ── 检查 1: FAIL_TO_PASS / PASS_TO_PASS 数量一致 ──
    print("\n[检查 1] FAIL_TO_PASS / PASS_TO_PASS 数量校验...")

    # results.json 由验证脚本在容器内生成，始终从容器获取最新版本
    print("  从容器获取最新 results.json...")
    if docker_cp(f"{container_name}:/testbed/results.json", str(results_json_path)):
        print("  [OK] 已从容器拷贝 results.json")
    else:
        print("  [FAIL] 无法获取 results.json（容器可能已删除）")
        all_ok = False

    with open(instance_json_path, encoding="utf-8") as f:
        instance_data = json.load(f)

    if results_json_path.is_file():
        with open(results_json_path, encoding="utf-8") as f:
            results_data = json.load(f)
    else:
        results_data = {}

    expected_ftp = instance_data.get("FAIL_TO_PASS", [])
    expected_ptp = instance_data.get("PASS_TO_PASS", [])
    expected_ftf = instance_data.get("FAIL_TO_FAIL", [])
    expected_ptf = instance_data.get("PASS_TO_FAIL", [])

    result_entry = results_data.get(instant_id, {})
    tests_status = result_entry.get("tests_status", {})

    actual_ftp_success = tests_status.get("FAIL_TO_PASS", {}).get("success", [])
    actual_ptp_success = tests_status.get("PASS_TO_PASS", {}).get("success", [])

    checks = [
        ("FAIL_TO_PASS", len(expected_ftp), len(actual_ftp_success)),
        ("PASS_TO_PASS", len(expected_ptp), len(actual_ptp_success)),
    ]
    if expected_ftf:
        actual_ftf_fail = tests_status.get("FAIL_TO_FAIL", {}).get("failure", [])
        checks.append(("FAIL_TO_FAIL", len(expected_ftf), len(actual_ftf_fail)))
    if expected_ptf:
        actual_ptf_fail = tests_status.get("PASS_TO_FAIL", {}).get("failure", [])
        checks.append(("PASS_TO_FAIL", len(expected_ptf), len(actual_ptf_fail)))

    for label, expected, actual in checks:
        match = expected == actual
        status = "[OK]" if match else "[FAIL]"
        print(f"  {status} {label}: 期望 {expected} 个, 实际 {actual} 个")
        if not match:
            if label == "FAIL_TO_PASS":
                print(f"      期望: {sorted(expected_ftp)}")
                print(f"      实际: {sorted(actual_ftp_success)}")
            elif label == "PASS_TO_PASS":
                print(f"      期望: {sorted(expected_ptp)}")
                print(f"      实际: {sorted(actual_ptp_success)}")
            all_ok = False

    # ── 检查 2: trajectory.json 字段非空 ──
    print("\n[检查 2] trajectory.json 字段校验...")
    with open(trajectory_json_path, encoding="utf-8") as f:
        traj_data = json.load(f)

    metadata = traj_data.get("metadata", {})
    prompt = metadata.get("coding_agent_system_prompt", "")
    tools = metadata.get("tools", [])

    if prompt and str(prompt).strip():
        print(f"  [OK] coding_agent_system_prompt: {len(str(prompt))} 字符")
    else:
        print(f"  [FAIL] coding_agent_system_prompt 为空")
        all_ok = False

    if tools and isinstance(tools, list) and len(tools) > 0:
        print(f"  [OK] tools: {len(tools)} 个")
    else:
        print(f"  [FAIL] tools 为空")
        all_ok = False

    # ── 检查 3: task_category 值合法 ──
    print("\n[检查 3] task_category 值校验...")
    task_category = traj_data.get("task_category", "")
    if task_category in ("bug_fix", "feature"):
        print(f"  [OK] task_category: {task_category}")
    else:
        print(f"  [FAIL] task_category 值非法: '{task_category}'（必须为 bug_fix 或 feature）")
        all_ok = False

    # ── 检查 4: 文件名与 instance_id 一致 ──
    print("\n[检查 4] 文件名与 instance_id 一致性校验...")
    file_instance_id = instance_data.get("instance_id", "")
    if file_instance_id == instant_id:
        print(f"  [OK] 文件名与 instance_id 一致: {instant_id}")
    else:
        print(f"  [FAIL] 文件名: {instant_id}, 文件内 instance_id: {file_instance_id}")
        all_ok = False

    # ── 检查 5: final.diff 必须是 LF 换行符 ──
    print("\n[检查 5] final.diff 换行符检查...")
    final_diff_path = instant_dir / "final.diff"
    if final_diff_path.is_file():
        raw = final_diff_path.read_bytes()
        if b"\r\n" in raw or b"\r" in raw:
            fixed = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            final_diff_path.write_bytes(fixed)
            crlf_count = raw.count(b"\r\n")
            cr_count = raw.count(b"\r") - crlf_count  # standalone CR
            print(f"  [FIXED] 已转换换行符为 LF（{crlf_count} 处 CRLF, {cr_count} 处 CR）")
        else:
            print(f"  [OK] final.diff 换行符为 LF")
    else:
        print(f"  [FAIL] final.diff 文件不存在")
        all_ok = False

    # ── 汇总 ──
    if not all_ok:
        print(f"\n{'='*60}")
        print(f"  [ABORT] 检查未通过，请修复以上问题后重试。")
        sys.exit(1)

    print(f"\n  [OK] 所有检查通过！")

    # ── 打包 ──
    print(f"\n{'='*60}")
    print(f"  打包")
    print(f"{'='*60}")

    required_files = {
        f"{instant_id}.json",
        "code.patch",
        "Dockerfile",
        "final.diff",
        "run_verification.py",
        "setup_env.sh",
        "setup_repo.sh",
        "test.patch",
        "trajectory.json",
    }

    deleted = []
    for item in sorted(instant_dir.iterdir()):
        if item.name not in required_files:
            if item.is_file() or item.is_symlink():
                item.unlink()
                deleted.append(item.name)
            elif item.is_dir():
                shutil.rmtree(item)
                deleted.append(item.name + "/")

    if deleted:
        print(f"  已删除 {len(deleted)} 个非必要项:")
        for d in deleted:
            print(f"      - {d}")
    else:
        print("  无多余文件需要删除")

    zip_name = f"{instant_id}.zip"
    zip_path = PROJECT_ROOT / zip_name
    with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(instant_dir.iterdir()):
            arcname = f"{instant_dir.name}/{item.name}"
            zf.write(str(item), arcname=arcname)
    print(f"  [OK] 已打包为: {zip_name}")
    for item in sorted(instant_dir.iterdir()):
        print(f"      - {item.name}")

    # ── 清理容器 ──
    print(f"\n{'='*60}")
    print(f"  清理容器")
    print(f"{'='*60}")

    print("\n  删除容器中的 Cline 插件...")
    cline_paths = [
        "/root/.vscode-server/extensions/saoudrizwan.claude-dev-*",
        "/root/.vscode-server/data/User/globalStorage/saoudrizwan.claude-dev",
        "/testbed/cline-claude.vsix",
    ]
    for pattern in cline_paths:
        success, output = docker_exec(container_name, f"rm -rf {pattern}")
        if success:
            print(f"  [OK] 已删除: {pattern}")

    # ── 删除容器 ──
    print(f"\n  停止并删除容器: {container_name}")
    subprocess.run(["docker", "stop", container_name],
                   capture_output=True, timeout=30)
    subprocess.run(["docker", "rm", container_name],
                   capture_output=True, timeout=30)
    print(f"  [OK] 容器 {container_name} 已删除")

    print(f"""
{'='*60}
  阶段三完成！
  --------------------------------------------------
  打包文件:  {zip_name}
{'='*60}
""")

    # ── 质检 ──
    if RUN_QC_AFTER_PHASE3:
        run_quality_check(folder_name)


# ── 质检函数 ─────────────────────────────────────────────


def run_quality_check(folder_name):
    """对 phase3 生成的 zip 包运行质检脚本。"""
    import importlib.util as _iu

    qc_dir = PROJECT_ROOT / "agent-质检脚本"
    qc_main = qc_dir / "main.py"
    qc_data = qc_dir / "data"
    zip_path = PROJECT_ROOT / f"{folder_name}.zip"

    if not zip_path.is_file():
        print(f"  [WARN] 未找到 zip 文件 {zip_path}，跳过质检")
        return

    if not qc_main.is_file():
        print(f"  [WARN] 未找到质检脚本 {qc_main}，跳过质检")
        return

    # 1. 复制 zip 到质检 data 目录
    qc_data.mkdir(parents=True, exist_ok=True)
    dest = qc_data / zip_path.name
    shutil.copy2(str(zip_path), str(dest))
    print(f"\n  [OK] 已将 {zip_path.name} 复制到质检数据目录")

    # 2. 运行质检脚本（实时输出）
    print(f"\n{'='*60}")
    print(f"  开始质检: {folder_name}")
    print(f"{'='*60}\n")

    rc = subprocess.run(
        [sys.executable, str(qc_main)],
        cwd=str(qc_dir),
    )

    # 3. 清理 data 目录中的临时 zip
    if dest.exists():
        dest.unlink()
        print(f"\n  [OK] 已清理质检数据目录中的临时文件")

    # 4. 清理 Docker 镜像（dockerbuild.py 构建后从不删除）
    #    镜像名 = issue_number（由 IMAGE_NAME_TEMPLATE="{pr_id}" 决定）
    owner, repo, issue, _, _ = parse_folder_name(folder_name)
    image_to_remove = issue
    print(f"\n  清理 Docker 镜像: {image_to_remove}")
    spec = _iu.spec_from_file_location(
        "delete_images",
        str(qc_dir / "delete_images.py"),
    )
    if spec and spec.loader:
        di = _iu.module_from_spec(spec)
        spec.loader.exec_module(di)
        di.delete_docker([image_to_remove])
    else:
        print(f"  [WARN] 无法加载 delete_images.py，跳过镜像清理")

    # 5. 汇总
    print(f"\n{'='*60}")
    if rc.returncode == 0:
        print(f"  质检流程结束")
    else:
        print(f"  质检流程结束 (exit code: {rc.returncode})")
    print(f"{'='*60}")


# ── 入口 ───────────────────────────────────────────────


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        print("用法:")
        print("  python automate.py phase1 <folder_name>")
        print("  python automate.py phase2 <folder_name>")
        print("  python automate.py phase3 <folder_name>")
        sys.exit(1)

    command = sys.argv[1]
    folder = sys.argv[2]

    if command == "phase1":
        phase1(folder)
    elif command == "phase2":
        phase2(folder)
        try:
            input(f"\n{'='*60}\n  phase2 完成。确认结果无误后按 Enter 执行 phase3（清理打包）...")
        except EOFError:
            pass
        phase3(folder)
    elif command == "phase3":
        phase3(folder)
    else:
        print(f"未知命令: {command}，请使用 phase1 / phase2 / phase3")
        sys.exit(1)
