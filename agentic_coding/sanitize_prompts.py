"""批量清理 trajectory.json 中 prompt 的"必须通过的测试"违规段落。

将 `## 必须通过的测试` 及之后的所有内容替换为干净的模板，
使用 `git diff` 等方式让 agent 自行发现测试文件。
"""

import json
import os
import glob

# faker-866 中提取的干净后缀模板（从 ## 核心规则 到 </task>）
CLEAN_SUFFIX = """## 核心规则：禁止修改测试文件
测试文件是裁判，你不是裁判。**绝对禁止修改 `tests/` 目录下的任何文件。** 测试失败了只说明你的源码没改对——回去改源码，不要碰测试文件。这条规则在下面的每一步都适用。

## 工作流程与验证要求
你必须自己完成从分析到解决再到验证的全过程，严格遵守以下步骤：

1.  **理解问题**：仔细阅读issue描述，判断这是需要修复的bug还是待实现的功能。
2.  **了解项目**：浏览项目结构，使用 `git diff` 了解当前工作区状态，确认项目使用的测试框架。
3.  **定位代码**：深入分析相关源码，找到需要修改的位置。查看已有的测试文件了解期望的接口。
4.  **实施修改**：
    - **每次修改文件前，确认文件路径不以 `tests/` 开头。如果是，你正在违反核心规则，立即停止。**
    - 对源码做最小、最精确的修改。
    - 如果需要执行 `python -c` 命令，改为创建临时脚本文件来运行，避免命令行转义问题。
5.  **运行测试验证**：
    - 只运行与你的修改功能相关的测试，不要运行无关测试。
    - 可以用临时测试文件辅助验证，验证完成后删除。
    - 确保所有相关测试全部通过。
6.  **迭代修复**：
    - 如果测试失败，**问题一定出在你的源码修改上**，回到步骤3重新检查源码。
    - 如果你发现自己在想"把测试文件改一下就能通过"——停下来，这是错误的思路。
    - 重复直到所有测试通过。
7.  **报告**：完成后简要说明：
    - issue类型（bug/feature）
    - 修改了哪些文件及原因
    - 运行了哪些测试及结果

## 重要约束
- 只依据issue描述，不假设额外需求。
- 保持修改最小化。
- 涉及多个关联文件时，注意检查文件之间的导入关系是否完整。
</task>"""


MARKER = '## 必须通过的测试'


def sanitize_text(text: str) -> str | None:
    """替换文本中 '## 必须通过的测试' 及之后的内容为干净模板。
    返回修改后的文本，如果无需修改则返回 None。
    """
    idx = text.find(MARKER)
    if idx == -1:
        return None
    prefix = text[:idx].rstrip()
    return prefix + '\n\n' + CLEAN_SUFFIX


def sanitize_trajectory_block(block: dict) -> int:
    """对单个 trajectory block 做清理。返回修改次数。"""
    fixed = 0
    if block.get('type') == 'text':
        new_text = sanitize_text(block.get('text', ''))
        if new_text is not None:
            block['text'] = new_text
            fixed += 1
    if block.get('type') == 'thinking':
        new_thinking = sanitize_text(block.get('thinking', ''))
        if new_thinking is not None:
            block['thinking'] = new_thinking
            fixed += 1
    return fixed


def process_file(filepath: str) -> bool:
    """处理单个 trajectory.json 文件。返回 True 表示已修改。"""
    with open(filepath, 'r', encoding='utf-8') as f:
        data = json.load(f)

    modified = 0

    # 1. 修 instruction 字段
    new_instr = sanitize_text(data.get('instruction', ''))
    if new_instr is not None:
        data['instruction'] = new_instr
        modified += 1

    # 2. 修 trajectory 中所有 text/thinking block
    for msg in data.get('trajectory', []):
        content = msg.get('content')
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    modified += sanitize_trajectory_block(block)

    if modified == 0:
        return False

    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    return True


def main():
    import sys
    if len(sys.argv) > 1:
        base = sys.argv[1]
    else:
        base = os.getcwd()
    files = sorted(glob.glob(os.path.join(base, '*', 'trajectory.json')))

    modified = []
    skipped = []

    for filepath in files:
        folder = os.path.basename(os.path.dirname(filepath))
        try:
            if process_file(filepath):
                modified.append(folder)
                print(f'  [FIXED] {folder}')
            else:
                skipped.append(folder)
                print(f'  [SKIP]  {folder} (no "必须通过的测试" found)')
        except Exception as e:
            print(f'  [ERROR] {folder}: {e}')

    print(f'\nDone. Modified: {len(modified)}, Skipped: {len(skipped)}')
    if modified:
        print('Modified:')
        for m in modified:
            print(f'  - {m}')


if __name__ == '__main__':
    main()
