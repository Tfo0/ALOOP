"""Aloop 主循环: 一句话目标 → agent 循环干活 → 目录验收达标才停。

核心模型: 单一入口的事件循环。每次迭代只看 queue/ 的几个目录:

  todo 非空且有并发空位 → 派出 worker(todo/ → doing/)
  todo 空               → 派 plan agent 看全局(input//cache//disk//output//doing//done/)写新待办
                          (唯一的补货条件; worker 在跑也照派, 落地时新待办已排好)
  doing 有残留           → loop 收尸: 归档 done/(每 20 个一组) + 卡末 "原因: xxx" 行, 永不机械重派

队列单向流动: todo → doing → done。目录布局见 workspace.py, 角色提示词见 prompts.py。
目标以 input/goal.md 为准, 每轮派发时重读, 运行中修改即生效。

停止条件: 验收通过, 或 Ctrl-C; 另有可选的 --max-agents 预算护栏。

故障处理:
- 单 agent 超时/异常 → 终止, 卡片原名归档 + 卡末 原因: 行, 是否重提由 plan 决定
- worker 连续失败(API 配额耗尽等) → 指数退避, 恢复后自动续跑
- 长时间零进展 → 不停机, 下次派 plan 时提示换思路
- 迭代内任何代码异常(Windows 文件锁等) → 打日志, 30s 后继续
- 磁盘将满 / 验收命令超时 → 告警或按未达标处理
- 全部输出写 ./loop.log

用法:
    pip install claude-agent-sdk          # 还需要本机已登录的 claude CLI
    cd 你的项目目录                         # 工作目录就是 cwd, 不再套一层 workspace/
    在 ./input/ 写目标与约束, 在 ./output/ 写结束标准
    python /path/to/loop.py --count 3
    python /path/to/loop.py --verify "your-shell-check-command"
"""

import argparse
import asyncio
import pathlib
import re
import shutil
import sys
import time

from agent import heartbeat, kill_all_agents, run_agent
from goal import objective_done, progress_signature
from log import init_log, log
from prompts import PLAN_PROMPT, WATCHDOG_PROMPT, WORK_PROMPT
from workspace import Workspace

WATCHDOG_INTERVAL_SEC = 1800   # 整理员定时节拍: 每 30min 派一次
WATCHDOG_COOLDOWN_SEC = 1200   # 两次整理最短间隔, 防事件风暴反复重组
WATCHDOG_DUP_TRIGGER = 3       # dup 收尸累计到这个数加派一次整理员
FAIL_BACKOFF_BASE = 30         # worker 连续失败的退避基数(秒), 逐次翻倍
FAIL_BACKOFF_MAX = 1800        # 退避上限 30 分钟
DISK_WARN_FREE_GB = 1          # 磁盘剩余低于该值告警
STALL_HINT_IDLE_SEC = 1800     # 无文件变化超过该时长, 下次派 plan 时提示换思路
TICK_SEC = 3                   # 事件循环节拍


_SEQ_RE = re.compile(r"^\d{4}-")          # loop 打的序号(认领后才有)
_NUM_RE = re.compile(r"^\d{1,4}-")        # 任何编号前缀, 含 agent 自己写的

_REAP_REASON = {
    "timeout": "timeout(超时终止)",
    "error": "error(异常终止)",
    "dup": "dup(与在途 job 同名, 未派发)",
}


def _strip_num(name: str) -> str:
    """剥掉开头所有编号前缀(agent 叠过好几层的也一起剥)。"""
    while _NUM_RE.match(name):
        name = _NUM_RE.sub("", name, count=1)
    return name


def _next_seq(ws: Workspace) -> str:
    """卡片的递增序号: 进 doing/ 与入 done/ 时由 loop 各打一次。
    计数器落盘 queue/.seq, 但以盘面实际最大序号为准 —— agent 误写 .seq 也不会重号。"""
    try:
        n = int(ws.seq_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        n = 0
    seen = 0
    for p in list(ws.queue_todo.glob("*.md")) + list(ws.queue_doing.glob("*.md")):
        if s := _seq_of(p.name):
            seen = max(seen, int(s))
    for p in ws.done_dir.rglob("*.md"):
        if s := _seq_of(p.name):
            seen = max(seen, int(s))
    n = max(n, seen) + 1
    ws.seq_file.write_text(str(n), encoding="utf-8")
    return f"{n:04d}"


def _seq_of(name: str) -> str:
    """卡名的四位序号; worker 归档会改名但序号不动, 认领/孤儿判定都按它对。"""
    m = _SEQ_RE.match(name)
    return m.group(0)[:-1] if m else ""


def _bare_name(name: str) -> str:
    """剥掉开头的编号前缀(loop 的 0042- 或 agent 自写的 03-), 用于重复卡比对。"""
    return _strip_num(name)


DONE_GROUP = 20   # done/ 每 20 个归档一组: 进子目录 ls 正好 20 个


def _group_dirs(ws: Workspace) -> list[pathlib.Path]:
    """已有的组目录(0001, 0002, ...), 按序号排序。"""
    return sorted((p for p in ws.done_dir.iterdir()
                   if p.is_dir() and p.name.isdigit()), key=lambda p: int(p.name))


def _current_group(ws: Workspace) -> pathlib.Path:
    """当前可写入的组目录: 最后一组不满 20 就用它, 满了开新组。"""
    dirs = _group_dirs(ws)
    if dirs and len(list(dirs[-1].glob("*.md"))) < DONE_GROUP:
        return dirs[-1]
    nxt = int(dirs[-1].name) + 1 if dirs else 1
    d = ws.done_dir / f"{nxt:04d}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _group_done(ws: Workspace) -> None:
    """done/ 根目录的散文件按归档顺序归组(每组 20 个; 幂等, 启动时跑一次)。"""
    for p in sorted(ws.done_dir.glob("*.md"),
                    key=lambda x: int(_seq_of(x.name) or 0)):
        p.rename(_unique_target(_current_group(ws), p.name))


def _unique_target(dir_: pathlib.Path, name: str) -> pathlib.Path:
    """dir_ 下的不冲突目标名: 已存在就追加 -2/-3 序号。
    (Windows 下 rename 到已存在文件会抛 FileExistsError)"""
    target = dir_ / name
    n = 2
    while target.exists():
        target = dir_ / f"{target.stem}-{n}{target.suffix}"
        n += 1
    return target


def _reap_card(ws: Workspace, src: pathlib.Path, reason: str | None) -> None:
    """loop 侧归档: 重打序号后移入 done/<组>/, reason 非空时卡末追加一行。
    序号在归档时重打: done 的序号 = 归档顺序(时间日志); 认领号可能乱序完成, 不能当顺序。
    worker 死前写的笔记全保留; 是否重做归 plan 判断。"""
    ws.done_dir.mkdir(parents=True, exist_ok=True)
    if reason:
        with src.open("a", encoding="utf-8") as f:
            f.write(f"\n原因: {_REAP_REASON.get(reason, reason)}\n")
    seq = _next_seq(ws)
    src = src.rename(src.with_name(f"{seq}-{_strip_num(src.name)}"))
    src.rename(_unique_target(_current_group(ws), src.name))


def _claim(ws: Workspace, todo_file: pathlib.Path) -> pathlib.Path:
    """todo/ → doing/, 序号只由 loop 在此重发; 卡名上任何既有编号一律剥掉。"""
    name = f"{_next_seq(ws)}-{_strip_num(todo_file.name)}"
    doing_file = ws.queue_doing / name
    todo_file.rename(doing_file)
    return doing_file


def _requeue(ws: Workspace, doing_file: pathlib.Path) -> None:
    """外部中断(loop 停止/重启/崩溃)的 job 退回 todo/, 等 worker 重新认领。
    卡片内容(含已写笔记)原样保留; 认领时会重发序号。"""
    target = ws.queue_todo / doing_file.name
    n = 2
    while target.exists():
        target = ws.queue_todo / f"{target.stem}-{n}{target.suffix}"
        n += 1
    doing_file.rename(target)


def _read_goal(ws: Workspace) -> str:
    """input/goal.md 内容, 每次派发重读(人随时可能改); 缺失时注入占位提示。"""
    try:
        return ws.goal_file.read_text(encoding="utf-8").strip()
    except OSError:
        return "(缺失: input/goal.md 不存在, 目标待人工补写)"


async def main() -> None:
    args = parse_args()
    ws = Workspace(pathlib.Path.cwd())
    ws.ensure()
    _group_done(ws)   # 旧盘面迁移: done/ 根目录散文件按归档顺序归组(幂等)
    init_log(ws.root / "loop.log")
    if args.goal and not ws.goal_file.exists():
        ws.goal_file.write_text(args.goal.strip() + "\n", encoding="utf-8")
        log(f"input/goal.md 已按 --goal 创建")
    elif args.goal:
        log("input/goal.md 已存在, 以文件为准(--goal 忽略)")
    if not ws.goal_file.exists():
        log("!!! input/goal.md 不存在, {goal} 注入的将是占位提示 !!!")
    state: dict = {"extra": ""}   # 不占待办卡片的 agent(plan/整理员), 心跳报出来
    asyncio.create_task(heartbeat(ws.queue_doing, ws.output, state))

    running: dict[asyncio.Task, pathlib.Path] = {}  # 在跑的 worker: task → doing/ 卡片
    planning: asyncio.Task | None = None            # 在跑的 plan agent(同时最多一个)
    watching: asyncio.Task | None = None            # 在跑的整理员(同时最多一个)
    fail_streak = 0          # worker 连续失败计数 → 指数退避
    backoff_until = 0.0      # 退避到这个时间点之前不派新工、不派 plan
    sig = progress_signature(ws.root)
    last_progress = time.monotonic()
    last_plan_sig: tuple | None = None  # 上次派 plan 时的盘面指纹(None=还没派过)
    last_disk_warn = 0.0     # 磁盘告警节流: 最多每 10 分钟一次
    last_watchdog = time.monotonic()  # 上次派整理员的时间(定时节拍 + 冷却都看它)
    dup_since_watchdog = 0   # 距上次整理以来 dup 收尸数(整理员的事件加码)
    agents_spawned = 0       # 累计派出的 agent 数(预算护栏 + 心跳用)

    while True:
        try:
            # 1. 磁盘守卫: 写满了 agent 会全体失败, 提前喊(节流, 否则每次迭代刷一条)
            now = time.monotonic()
            free_gb = shutil.disk_usage(ws.root).free / 2**30
            if free_gb < DISK_WARN_FREE_GB and now - last_disk_warn > 600:
                log(f"!!! 磁盘只剩 {free_gb:.1f}GB, 来清理, 否则 agent 写不动文件 !!!")
                last_disk_warn = now

            # 1b. 预算护栏: 派工数到顶就停, 防止验收永不达标时无限空转
            if args.max_agents is not None and agents_spawned >= args.max_agents:
                log(f"*** 预算到顶(已派 {agents_spawned} 个 agent), 停止 ***")
                if running:
                    kill_all_agents()
                break

            # 2. 收割完成的 worker: 没搬走的卡(超时/异常/忘搬)由 loop 收尸
            for task in [t for t in running if t.done()]:
                doing_file = running.pop(task)
                out, why = ("", "error") if task.cancelled() else task.result()
                # worker 改了名还没搬走 → 按序号找回
                card = doing_file if doing_file.exists() else next(
                    ws.queue_doing.glob(f"{_seq_of(doing_file.name)}-*.md"), None)
                if card is not None:
                    _reap_card(ws, card, None if out else why)
                    note = "worker 未搬卡, 代归档" if out else f"loop 收尸(原因: {why})"
                    log(f"[{card.name}] {note}")
                if out:
                    log(f"[{doing_file.name}] {out[:300]}")
                    fail_streak = 0
                    backoff_until = 0.0
                else:
                    fail_streak += 1
                    backoff = min(FAIL_BACKOFF_BASE * 2 ** (fail_streak - 1), FAIL_BACKOFF_MAX)
                    backoff_until = now + backoff
                    log(f"--- worker 连续失败 {fail_streak} 个, 退避 {backoff}s(疑似 API 故障) ---")

            # 2b. 孤儿 job: 启动残留/外部中断, 退回 todo/ 等重新认领(不是失败, 不进 done)
            tracked = {_seq_of(p.name) for p in running.values()}
            for orphan in ws.queue_doing.glob("*.md"):
                if _seq_of(orphan.name) not in tracked:
                    _requeue(ws, orphan)
                    log(f"--- 孤儿 job: {orphan.name} 无 task 认领, 退回 todo/ 等重新认领 ---")

            # 3. 收割 plan / 整理员(失败同样进退避, 防止 API 故障时空转刷请求)
            if planning is not None and planning.done():
                out, _ = planning.result()
                log((out or "[plan 无输出]")[:500])
                planning = None
                state["extra"] = ""
                if not out:
                    fail_streak += 1
                    backoff = min(FAIL_BACKOFF_BASE * 2 ** (fail_streak - 1), FAIL_BACKOFF_MAX)
                    backoff_until = now + backoff
            if watching is not None and watching.done():
                watching = None
                state["extra"] = ""

            # 4. 整理员: 定时 1h 兜底 + 重复卡事件加码, 共用 45min 冷却
            since_wd = now - last_watchdog
            wd_reason = None
            if since_wd >= WATCHDOG_INTERVAL_SEC:
                wd_reason = "定时例行整理"
            elif dup_since_watchdog >= WATCHDOG_DUP_TRIGGER and since_wd >= WATCHDOG_COOLDOWN_SEC:
                wd_reason = (f"最近有 {dup_since_watchdog} 张待办卡因与在跑卡撞名被收尸(原因: dup), "
                             "重点查重 cache/ 与 done/, 帮 planner 少走回头路")
            if wd_reason and watching is None:
                log(f"--- watchdog: {wd_reason} ---")
                state["extra"] = "整理员在收拾 cache/"
                watching = asyncio.create_task(run_agent(
                    WATCHDOG_PROMPT + f"\n\n本次触发原因: {wd_reason}",
                    ws.root, args.model, args.timeout))
                last_watchdog = now
                dup_since_watchdog = 0
                agents_spawned += 1

            # 5. 验收: 代码检查 output/, 不看模型说什么
            if objective_done(args, ws.root):
                log("*** 验收通过, 目标达成 ***")
                if running:
                    log(f"--- 还有 {len(running)} 个 worker 在跑, 杀掉退出; "
                        "卡片下次启动时按孤儿收尸 ---")
                    kill_all_agents()
                break

            # 6. 单一入口的四种情况
            todos = sorted(ws.queue_todo.glob("*.md"))
            free = args.parallel - len(running)
            if todos and free > 0 and now >= backoff_until:
                dispatched = 0
                in_flight = {_bare_name(p.name) for p in ws.queue_doing.glob("*.md")}
                for todo_file in todos[:free]:
                    if _bare_name(todo_file.name) in in_flight:
                        # 与在跑卡同名 → 收尸留痕, 不派发
                        _reap_card(ws, todo_file, "dup")
                        dup_since_watchdog += 1
                        log(f"--- 重复待办(与在跑卡同名): {todo_file.name} 收尸留痕 ---")
                        continue
                    doing_file = _claim(ws, todo_file)
                    prompt = WORK_PROMPT.format(
                        goal=_read_goal(ws),
                        job_path=f"queue/doing/{doing_file.name}",
                        job=doing_file.read_text(encoding="utf-8"),
                        timeout=args.timeout,
                    )
                    running[asyncio.create_task(
                        run_agent(prompt, ws.root, args.model, args.timeout))] = doing_file
                    dispatched += 1
                if dispatched:
                    agents_spawned += dispatched
                    log(f"=== 派出 {dispatched} 个 worker"
                        f"(在跑 {len(running)}, 排队 {len(todos) - dispatched}) ===")
            elif not todos and planning is None and now >= backoff_until:
                # todo 空 → 补货; 盘面没变就不重复规划: 同样的输入只会得到同样的结论
                stalled = now - last_progress > STALL_HINT_IDLE_SEC
                if last_plan_sig is None or sig != last_plan_sig or stalled:
                    hint = ""
                    if stalled:
                        hint = ("\n注意: 很长时间没有任何新进展, 不要重复旧方向, "
                                "换一批思路(更宽或更深)。")
                        last_progress = now
                        log("!!! 长时间零进展, 提示 plan 换思路 !!!")
                    log("=== 待办空了, 派 plan agent 看全局想新方向 ===")
                    state["extra"] = "plan agent 在想方向"
                    planning = asyncio.create_task(run_agent(
                        PLAN_PROMPT.format(goal=_read_goal(ws)) + hint, ws.root,
                        args.plan_model or args.model, args.timeout))
                    last_plan_sig = sig
                    agents_spawned += 1
            # 其余情况(plan 在飞 / 退避期): 什么都不派, 下一次迭代再来看

            # 7. 进展指纹(只看 cache/disk/output/queue-done, todo/doing 抖动不算进展): 变了刷新时间戳
            cur = progress_signature(ws.root)
            if cur != sig:
                sig = cur
                last_progress = time.monotonic()

            state["spawned"] = agents_spawned   # 心跳报预算用
            await asyncio.sleep(TICK_SEC)
        except Exception as exc:
            # 迭代级兜底: Windows 文件锁/编码错误等任何意外都不许杀死 loop
            log(f"[迭代异常, 30s 后继续] {type(exc).__name__}: {exc}")
            await asyncio.sleep(30)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Aloop: 目标驱动 agent 死循环")
    p.add_argument("--goal", default=None,
                   help="目标一句话; 仅当 input/goal.md 不存在时用它创建, "
                        "文件已存在则以文件为准(改目标直接改文件)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--count", type=int, help="验收: output/ 下一级子目录数 >= N 即达标(一个子目录 = 一份成果)")
    g.add_argument("--verify", help="验收: 自定义 shell 命令, 退出码 0 即达标")
    p.add_argument("--parallel", type=int, default=6, help="最大并发 agent 数, 默认 6")
    p.add_argument("--model", default="deepseek-flash",
                   help="执行类 agent(worker/整理员)用的模型, 默认 deepseek-flash")
    p.add_argument("--plan-model", dest="plan_model", default=None,
                   help="plan agent(规划方向)用的模型, 默认同 --model; 规划是全局判断, 值得用更强的模型")
    p.add_argument("--timeout", type=int, default=25,
                   help="单个 agent 的超时分钟数, 超时终止并归档, 默认 25")
    p.add_argument("--max-agents", type=int, default=None,
                   help="预算护栏: 累计派出 N 个 agent 停止, 默认不限; "
                        "验收条件无法达成时防止无限空转")
    return p.parse_args()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        # Ctrl-C = 你主动停。状态全在磁盘上, 重跑即续。
        kill_all_agents()   # 连带杀掉在跑的 claude CLI 进程树, 不留孤儿
        print("\n已停止。重跑同样的命令即可从断点继续。")
        sys.exit(130)
