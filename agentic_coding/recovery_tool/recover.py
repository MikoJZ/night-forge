#!/usr/bin/env python3
"""Recover agent_io_log.json and agent_prompt_info.json from the 4 surviving files.

Usage:
    python recover.py <input_dir> [output_dir] [options]

Input directory must contain:
    - api_conversation_history.json
    - ui_messages.json
    - task_metadata.json
    - focus_chain_taskid_*.md

Output (default: same as input_dir):
    - agent_io_log.json
    - agent_prompt_info.json

Options:
    --working-dir PATH    Working directory path (e.g. /testbed/dj-stripe).
                          Auto-detected from api_conversation_history.json.
    --project-name NAME   Project name. Derived from working-dir if not set.
    --task-id ID          Task ID. Auto-detected from focus_chain filename.
    --os-info STRING      OS info string (e.g. "Linux 6.6").
                          Auto-detected from task_metadata.json.
    --ide-name NAME       IDE name (e.g. "Visual Studio Code").
                          Auto-detected from task_metadata.json.
    --home-dir PATH       Home directory path. Default: /root.
    --shell-path PATH     Default shell path. Default: /bin/bash.
"""

import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent

# ── placeholder defaults (overridable via CLI) ──────────────────────────
_DEFAULT_HOME_DIR = "/root"
_DEFAULT_SHELL_PATH = "/bin/bash"


# ── helpers ─────────────────────────────────────────────────────────────

def load_json(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_text(path: Path) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def find_focus_chain(input_dir: Path) -> Path | None:
    for p in input_dir.glob("focus_chain_taskid_*.md"):
        return p
    return None


def timestamp_to_iso(ts_ms: int) -> str:
    dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


# ── auto-detection from source files ────────────────────────────────────

def extract_working_dir(api_messages: list) -> str | None:
    """Extract the working directory from the first user message's
    environment_details block in api_conversation_history.json."""
    if not api_messages:
        return None
    for part in api_messages[0].get("content", []):
        if part.get("type") == "text":
            m = re.search(r"Current Working Directory\s*\(([^)]+)\)", part["text"])
            if m:
                return m.group(1).strip()
            m = re.search(r"Current Working Directory:\s*(\S+)", part["text"])
            if m:
                return m.group(1).strip()
    return None


def extract_os_info(task_metadata: dict) -> str:
    """Build OS info string from task_metadata environment_history."""
    env = (task_metadata.get("environment_history") or [{}])[0]
    os_name = env.get("os_name", "Linux")
    os_ver = env.get("os_version", "")
    short_ver = os_ver.split(".")[0] if os_ver else ""
    major_minor = ".".join(os_ver.split(".")[:2]) if os_ver else ""
    ver_part = major_minor if major_minor else short_ver
    if ver_part:
        return f"{os_name.title()} {ver_part}"
    return os_name.title()


def extract_ide_name(task_metadata: dict) -> str:
    """Extract IDE / host name from task_metadata."""
    env = (task_metadata.get("environment_history") or [{}])[0]
    return env.get("host_name", "Visual Studio Code")


def extract_task_id(focus_chain_path: Path | None, input_dir: Path) -> str:
    if focus_chain_path is not None:
        m = re.search(r"taskid_(\d+)", focus_chain_path.name)
        if m:
            return m.group(1)
    m = re.search(r"(\d{10,})", str(input_dir))
    if m:
        return m.group(1)
    return "unknown"


def detect_thinking_mode(api_messages: list) -> str:
    for msg in api_messages:
        if msg.get("role") == "assistant":
            for part in msg.get("content", []):
                if part.get("type") == "thinking":
                    return "slow"
    return "fast"


# ── template handling ───────────────────────────────────────────────────

def apply_substitutions(text: str, params: dict) -> str:
    """Replace {{PLACEHOLDER}} tokens in *text* with values from *params*."""
    result = text
    for key, value in params.items():
        result = result.replace("{{" + key + "}}", value)
    return result


def load_tools_template(params: dict) -> list:
    """Load tools_template.json and apply placeholder substitutions."""
    raw = load_text(_SCRIPT_DIR / "tools_template.json")
    substituted = apply_substitutions(raw, params)
    return json.loads(substituted)


def load_system_prompt(params: dict) -> str:
    """Load system_prompt.txt template and apply placeholder substitutions."""
    raw = load_text(_SCRIPT_DIR / "system_prompt.txt")
    return apply_substitutions(raw, params)


# ── request reconstruction ──────────────────────────────────────────────

def build_api_req_index(ui_messages: list) -> list[dict]:
    events = []
    for msg in ui_messages:
        if msg.get("type") == "say" and msg.get("say") == "api_req_started":
            events.append(msg)
    return events


def build_model_usage_map(task_metadata: dict) -> dict:
    mapping = {}
    for entry in task_metadata.get("model_usage", []):
        ts = entry.get("ts")
        if ts is not None:
            mapping[ts] = {
                "model_id": entry.get("model_id", ""),
                "provider_id": entry.get("model_provider_id", ""),
                "mode": entry.get("mode", ""),
            }
    return mapping


def find_model_info_for_request(req_idx: int, api_req_events: list,
                                model_usage_map: dict) -> dict:
    if req_idx < len(api_req_events):
        mi = api_req_events[req_idx].get("modelInfo", {})
        if mi:
            return {
                "model_id": mi.get("modelId", "unknown"),
                "provider_id": mi.get("providerId", "unknown"),
                "mode": mi.get("mode", "act"),
            }
    for _ts, info in sorted(model_usage_map.items()):
        return {
            "model_id": info.get("model_id", "unknown"),
            "provider_id": info.get("provider_id", "unknown"),
            "mode": info.get("mode", "act"),
        }
    return {"model_id": "unknown", "provider_id": "unknown", "mode": "act"}


def add_message_timestamps(api_messages: list, api_req_events: list) -> list:
    enriched = []
    req_idx = 0
    for msg in api_messages:
        new_msg = dict(msg)
        if msg["role"] == "user":
            if req_idx < len(api_req_events):
                new_msg["ts"] = api_req_events[req_idx]["ts"]
        else:
            if req_idx < len(api_req_events):
                new_msg["modelInfo"] = {
                    "modelId": api_req_events[req_idx].get("modelInfo", {}).get("modelId", ""),
                    "providerId": api_req_events[req_idx].get("modelInfo", {}).get("providerId", ""),
                    "mode": api_req_events[req_idx].get("modelInfo", {}).get("mode", ""),
                }
            new_msg["metrics"] = {}
        enriched.append(new_msg)
        if msg["role"] == "assistant":
            req_idx += 1
    return enriched


def build_agent_io_log(api_messages, api_req_events, model_usage_map,
                       task_id, tools, system_prompt) -> dict:
    enriched = add_message_timestamps(api_messages, api_req_events)
    requests = []

    for i, msg in enumerate(enriched):
        if msg["role"] != "user":
            continue

        assistant_msg = None
        for j in range(i + 1, len(enriched)):
            if enriched[j]["role"] == "assistant":
                assistant_msg = enriched[j]
                break
        if assistant_msg is None:
            break

        messages = enriched[: i + 1]
        req_number = len(requests) + 1
        mi = find_model_info_for_request(req_number - 1, api_req_events, model_usage_map)

        ts_ms = msg.get("ts", 0)
        timestamp = timestamp_to_iso(ts_ms) if ts_ms else ""

        response = {
            "role": "assistant",
            "content": assistant_msg.get("content", []),
            "modelInfo": {
                "modelId": mi["model_id"],
                "providerId": mi["provider_id"],
                "mode": mi["mode"],
            },
            "metrics": assistant_msg.get("metrics", {}),
        }
        if not response["metrics"]:
            response["metrics"] = {}

        requests.append({
            "request_number": req_number,
            "timestamp": timestamp,
            "provider": mi["provider_id"],
            "model": mi["model_id"],
            "mode": mi["mode"],
            "system_prompt": system_prompt,
            "messages": messages,
            "tools": tools,
            "response": response,
        })

    return {
        "task_id": task_id,
        "total_requests": len(requests),
        "requests": requests,
    }


def build_agent_prompt_info(system_prompt: str, thinking_mode: str) -> dict:
    return {
        "coding_agent_system_prompt": system_prompt,
        "thinking_mode": thinking_mode,
    }


# ── main ────────────────────────────────────────────────────────────────

def recover(input_dir: str, output_dir: str | None = None,
            working_dir: str | None = None,
            project_name: str | None = None,
            task_id_override: str | None = None,
            os_info: str | None = None,
            ide_name: str | None = None,
            home_dir: str | None = None,
            shell_path: str | None = None) -> None:
    """Main recovery routine."""
    in_dir = Path(input_dir)
    out_dir = Path(output_dir) if output_dir else in_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    # Locate source files
    api_path = in_dir / "api_conversation_history.json"
    ui_path = in_dir / "ui_messages.json"
    meta_path = in_dir / "task_metadata.json"
    focus_path = find_focus_chain(in_dir)

    missing = []
    for name, p in [("api_conversation_history.json", api_path),
                     ("ui_messages.json", ui_path),
                     ("task_metadata.json", meta_path)]:
        if not p.is_file():
            missing.append(name)
    if missing:
        print(f"ERROR: Missing source files: {', '.join(missing)}")
        sys.exit(1)

    print(f"Input directory : {in_dir}")
    print(f"Output directory: {out_dir}")
    print()

    # Load sources
    print("Loading source files...")
    api_messages = load_json(api_path)
    ui_messages = load_json(ui_path)
    task_metadata = load_json(meta_path)

    # ── resolve parameters (auto-detect → CLI override → default) ──

    # working_dir
    if not working_dir:
        working_dir = extract_working_dir(api_messages)
    if not working_dir:
        print("WARNING: Could not auto-detect working directory. Use --working-dir to specify.")
        working_dir = "/testbed/unknown"
    print(f"  working_dir  = {working_dir}")

    # project_name (derived from working_dir basename)
    if not project_name:
        project_name = working_dir.rstrip("/").rsplit("/", 1)[-1]
    print(f"  project_name = {project_name}")

    # task_id
    task_id = task_id_override or extract_task_id(focus_path, in_dir)
    print(f"  task_id      = {task_id}")

    # OS / IDE info
    if not os_info:
        os_info = extract_os_info(task_metadata)
    if not ide_name:
        ide_name = extract_ide_name(task_metadata)
    if not home_dir:
        home_dir = _DEFAULT_HOME_DIR
    if not shell_path:
        shell_path = _DEFAULT_SHELL_PATH

    print(f"  os_info      = {os_info}")
    print(f"  ide_name     = {ide_name}")
    print(f"  home_dir     = {home_dir}")
    print(f"  shell_path   = {shell_path}")

    # thinking mode
    thinking_mode = detect_thinking_mode(api_messages)
    print(f"  thinking_mode = {thinking_mode}")
    print()

    # Build template params
    template_params = {
        "WORKING_DIR": working_dir,
        "PROJECT_NAME": project_name,
        "OS_INFO": os_info,
        "IDE_NAME": ide_name,
        "HOME_DIR": home_dir,
        "SHELL_PATH": shell_path,
    }

    # Load templates with substitutions
    tools = load_tools_template(template_params)
    system_prompt = load_system_prompt(template_params)

    # Build agent_io_log.json
    print("Building agent_io_log.json ...")
    api_req_events = build_api_req_index(ui_messages)
    model_usage_map = build_model_usage_map(task_metadata)
    io_log = build_agent_io_log(api_messages, api_req_events, model_usage_map,
                                task_id, tools, system_prompt)
    io_path = out_dir / "agent_io_log.json"
    with open(io_path, "w", encoding="utf-8") as f:
        json.dump(io_log, f, ensure_ascii=False, indent=2)
    print(f"  -> {io_path}")
    print(f"     total_requests: {io_log['total_requests']}")
    n_tools = len(io_log['requests'][0]['tools']) if io_log['requests'] else 0
    print(f"     tools count: {n_tools}")

    # Build agent_prompt_info.json
    print("Building agent_prompt_info.json ...")
    prompt_info = build_agent_prompt_info(system_prompt, thinking_mode)
    pi_path = out_dir / "agent_prompt_info.json"
    with open(pi_path, "w", encoding="utf-8") as f:
        json.dump(prompt_info, f, ensure_ascii=False, indent=2)
    print(f"  -> {pi_path}")
    print(f"     coding_agent_system_prompt: {len(prompt_info['coding_agent_system_prompt'])} chars")
    print(f"     thinking_mode: {prompt_info['thinking_mode']}")

    print()
    print("Recovery complete!")


def _parse_args():
    p = argparse.ArgumentParser(
        description="Recover agent_io_log.json and agent_prompt_info.json",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("input_dir", help="Directory containing the 4 source files")
    p.add_argument("output_dir", nargs="?", default=None,
                   help="Output directory (default: same as input_dir)")
    p.add_argument("--working-dir", default=None,
                   help="Working directory path (e.g. /testbed/dj-stripe)")
    p.add_argument("--project-name", default=None,
                   help="Project name (derived from working-dir if omitted)")
    p.add_argument("--task-id", default=None,
                   help="Task ID (auto-detected from focus_chain filename)")
    p.add_argument("--os-info", default=None,
                   help="OS info string (e.g. 'Linux 6.6')")
    p.add_argument("--ide-name", default=None,
                   help="IDE name (e.g. 'Visual Studio Code')")
    p.add_argument("--home-dir", default=None,
                   help=f"Home directory (default: {_DEFAULT_HOME_DIR})")
    p.add_argument("--shell-path", default=None,
                   help=f"Default shell path (default: {_DEFAULT_SHELL_PATH})")
    return p.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    recover(
        input_dir=args.input_dir,
        output_dir=args.output_dir,
        working_dir=args.working_dir,
        project_name=args.project_name,
        task_id_override=args.task_id,
        os_info=args.os_info,
        ide_name=args.ide_name,
        home_dir=args.home_dir,
        shell_path=args.shell_path,
    )
