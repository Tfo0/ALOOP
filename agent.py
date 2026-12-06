"""agent 调用层: 一次调用 = 一个全新 session 的独立 agent。"""

import asyncio
import os
import pathlib
import re
import signal
import subprocess
import sys

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, HookMatcher

from log import log

_active_clients: set = set()   # 在跑的 CLI client, 退出时一锅端

_PROGRAM_DIR = str(pathlib.Path(__file__).resolve().parent).lower()

# Bash 硬拦截(匹配前先 lower): 按进程名杀会连坐调度器; 动 aloop 程序本身同理
_DENY_BASH = [
    (r"\b(?:pkill|killall)\b", "禁止按进程名杀进程(pkill/killall), 只能 kill 具体 pid"),
    (r"taskkill[^\n]*/im\b", "禁止 taskkill /IM 按映像名杀进程, 只能 /PID 具体进程"),
    (r"\bstop-process\b[^\n]*-name\b", "禁止 Stop-Process -Name, 只能按 Id"),
    (r"\bwmic\b[^\n]*\bdelete\b", "禁止 wmic 批量删进程"),
    (r"\bkill\b[^\n]*(?:\$\(|`|\bpgrep\b)", "只能 kill 具体 pid, 禁止 kill $(pgrep ...)"),
    (r"\b(?:rm|rmdir|mv|truncate)\b[^\n]*\baloop\b", "禁止删除/移动 aloop 程序"),
    (r"\b(?:rm|rmdir|mv|truncate)\b[^\n]*" + re.escape(_PROGRAM_DIR), "禁止删除/移动 aloop 程序"),
]


async def _guard_bash(input_data, tool_use_id, context):
    """PreToolUse hook: 拦截会杀死调度器或毁掉 aloop 程序的 Bash 命令。"""
    cmd = str((input_data.get("tool_input") or {}).get("command", "")).lower()
    for pattern, reason in _DENY_BASH:
        if re.search(pattern, cmd):
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"已拦截: {reason}",
            }}
    return {}


def kill_all_agents() -> None:
    """Ctrl-C/验收退出时兜底: 把所有在跑的 CLI 进程树杀干净, 不留孤儿 claude 进程。
    只杀本 loop 自己拉起的, 不碰终端里别的 claude 实例。"""
    for client in list(_active_clients):
        _kill_tree(client)


async def heartbeat(queue_doing: pathlib.Path, output_dir: pathlib.Path,
                    state: dict) -> None:
    """每 2 分钟打一行心跳: 在跑的 worker、output/ 份数。
    agent 干活期间主流程静默, 心跳用于确认存活。
    state["extra"] 由主循环设置: plan/watchdog 这类不占卡片的 agent 也报出来。"""
    while True:
        await asyncio.sleep(120)
        doing = [p.name for p in queue_doing.glob("*.md")]
        done = sum(1 for p in output_dir.iterdir() if p.is_dir())  # 与验收口径一致: 数一级子目录
        extra = f" + {state['extra']}" if state.get("extra") else ""
        spawned = state.get("spawned")
        budget = f", 累计已派 {spawned} 个 agent" if spawned else ""
        log(f"心跳: {len(doing)} 个 worker 在跑 {doing}{extra}, output/ 已有 {done} 份{budget}")


def _kill_tree(client: ClaudeSDKClient) -> None:
    """超时/异常后兜底: 拿到这次调用的 CLI 子进程 pid, 整棵树一起杀。
    SDK 的 close() 会终止 CLI 进程本身, 但 Windows 上不连带它拉起的
    node/cmd 子进程。只杀本次调用的那棵树, 拿不到 pid 则跳过。"""
    proc = getattr(getattr(client, "_transport", None), "_process", None)
    pid = getattr(proc, "pid", None)
    if pid is None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True)
        else:
            os.kill(pid, signal.SIGKILL)
            subprocess.run(["pkill", "-KILL", "-P", str(pid)], capture_output=True)
    except Exception:
        pass   # 进程可能已死, 尽力而为


async def run_agent(prompt: str, workspace: pathlib.Path, model: str,
                    timeout_minutes: int) -> tuple[str, str]:
    """起一个 agent 在 workspace 里干活, 返回 (最终输出文本, 失败原因)。

    成功 → (文本, ""); 超时 → ("", "timeout"); 异常 → ("", "error")。
    每次调用都是零上下文的全新 session。失败只打日志不外抛 ——
    卡留在 doing/ 由 loop 收尸, 单次故障不应终止主循环:
    - 超时 → wait_for 取消 + 杀整棵进程树
    - 异常(网络/SDK/CLI) → 同样清理
    """
    options = ClaudeAgentOptions(
        model=model,                         # 本次任务用的模型, 不影响用户目录的全局配置
        # 这个 agent 能用哪些工具
        allowed_tools=["Read", "Write", "Edit", "Bash", "Glob", "Grep", "WebSearch", "WebFetch"],
        cwd=str(workspace),                  # 它的工作目录 = workspace
        permission_mode="bypassPermissions", # 全自动, 不逐条请求权限
        # 不读用户/项目 settings: 防止人机 CLI 配置(网关/env)劫持 agent
        setting_sources=[],
        # Bash 硬拦截: 杀调度器/删 aloop 程序的命令直接拒
        hooks={"PreToolUse": [HookMatcher(matcher="Bash", hooks=[_guard_bash])]},
    )
    client = ClaudeSDKClient(options=options)
    _active_clients.add(client)
    try:
        async with client:
            await client.query(prompt)

            async def _collect() -> str:
                final = ""
                async for message in client.receive_response():
                    result = getattr(message, "result", None)  # 流式消息里只留最终结果
                    if result:
                        final = result
                return final

            return await asyncio.wait_for(
                _collect(), timeout=timeout_minutes * 60), ""
    except asyncio.TimeoutError:
        log(f"[agent 超时 {timeout_minutes} 分钟, 杀掉进程树]")
        _kill_tree(client)
        return "", "timeout"
    except Exception as exc:
        log(f"[agent 异常, 杀掉进程树] {type(exc).__name__}: {exc}")
        _kill_tree(client)
        return "", "error"
    finally:
        _active_clients.discard(client)
