"""将每个 case 文件夹内的交付文件重新打包为同名 zip。

用法：
    python update_zip.py                              # 扫描当前目录下所有 case
    python update_zip.py D:\your\folder               # 扫描指定目录下所有 case
    python update_zip.py D:\your\folder\case_name     # 单独打包一个 case 文件夹
"""

import os
import sys
import glob
import zipfile


# 需要打包的文件名列表
PACK_FILES = [
    "Dockerfile",
    "setup_env.sh",
    "setup_repo.sh",
    "run_verification.py",
    "code.patch",
    "test.patch",
    "final.diff",
    "trajectory.json",
    # instance json 动态匹配: {folder_name}.json
]


def is_case_folder(path: str) -> bool:
    """判断给定路径是否是一个 case 文件夹（包含同名 instance json + PACK_FILES）。"""
    if not os.path.isdir(path):
        return False
    folder_name = os.path.basename(path.rstrip(os.sep))
    return os.path.isfile(os.path.join(path, f"{folder_name}.json"))


def pack_zip(folder: str) -> bool:
    """将 folder 下的交付文件打包为 {folder_name}.zip。"""
    folder_name = os.path.basename(folder.rstrip(os.sep))
    zip_path = os.path.join(folder, f"{folder_name}.zip")

    files_to_pack = list(PACK_FILES)
    # 添加 instance json
    instance_json = f"{folder_name}.json"
    if os.path.isfile(os.path.join(folder, instance_json)):
        files_to_pack.append(instance_json)

    missing = [f for f in files_to_pack if not os.path.isfile(os.path.join(folder, f))]
    if missing:
        print(f"  [SKIP]  {folder_name} (missing: {', '.join(missing)})")
        return False

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files_to_pack:
            zf.write(os.path.join(folder, f), arcname=f)

    print(f"  [OK]    {folder_name} -> {folder_name}.zip ({len(files_to_pack)} files)")
    return True


def main():
    if len(sys.argv) > 1:
        base = os.path.abspath(sys.argv[1])
    else:
        base = os.getcwd()

    # 如果传入的路径本身就是一个 case 文件夹，直接打包它
    if is_case_folder(base):
        ok = pack_zip(base)
        print(f"\nDone. OK: {1 if ok else 0}, Failed: {0 if ok else 1}")
        return

    # 否则扫描目录下所有 case 子文件夹
    json_files = sorted(glob.glob(os.path.join(base, "*", "*.json")))
    # 过滤掉 trajectory.json，只保留 instance json（与文件夹同名）
    folders = set()
    for jf in json_files:
        folder = os.path.dirname(jf)
        folder_name = os.path.basename(folder)
        if os.path.basename(jf) == f"{folder_name}.json":
            folders.add(folder)

    if not folders:
        print("未找到 case 文件夹（以 {name}/{name}.json 结构为准）")
        return

    ok = 0
    fail = 0
    for folder in sorted(folders):
        if pack_zip(folder):
            ok += 1
        else:
            fail += 1

    print(f"\nDone. OK: {ok}, Failed: {fail}")


if __name__ == "__main__":
    main()
