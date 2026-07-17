#!/usr/bin/env python3
"""Add task_category from trajectory.json to {instance_id}.json for all matching folders."""

import json
import os
import sys


def main(prefix: str) -> None:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    count = 0

    for folder_name in os.listdir(base_dir):
        if not folder_name.startswith(prefix):
            continue

        folder_path = os.path.join(base_dir, folder_name)
        if not os.path.isdir(folder_path):
            continue

        trajectory_path = os.path.join(folder_path, "trajectory.json")
        instance_path = os.path.join(folder_path, f"{folder_name}.json")

        if not os.path.isfile(trajectory_path):
            print(f"[SKIP] {folder_name}: trajectory.json not found")
            continue
        if not os.path.isfile(instance_path):
            print(f"[SKIP] {folder_name}: {folder_name}.json not found")
            continue

        with open(trajectory_path, "r", encoding="utf-8") as f:
            trajectory = json.load(f)

        task_category = trajectory.get("task_category")
        if task_category is None:
            print(f"[SKIP] {folder_name}: task_category not in trajectory.json")
            continue

        with open(instance_path, "r", encoding="utf-8") as f:
            instance = json.load(f)

        if "task_category" in instance:
            print(f"[SKIP] {folder_name}: already has task_category = {instance['task_category']!r}")
            continue

        instance["task_category"] = task_category

        with open(instance_path, "w", encoding="utf-8") as f:
            json.dump(instance, f, indent=4, ensure_ascii=False)
            f.write("\n")

        print(f"[OK] {folder_name}: task_category = {task_category!r}")
        count += 1

    print(f"\nDone. Updated {count} file(s).")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: python {sys.argv[0]} <folder-prefix>")
        print(f"Example: python {sys.argv[0]} dj-stripe__dj-stripe")
        sys.exit(1)
    main(sys.argv[1])
