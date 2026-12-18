<div align="center">

# aloop

`while (!done()) agent()`

**The loop is all you need. Everything is a file.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue)

</div>

Claude Code pursues a goal as **loop + LLM**: one context accumulates until it has to be compacted.

aloop turns that into **loop + agent**: every iteration spawns a fresh, zero-context agent (a brand-new claude session), and the disk is the only memory. No conversation history, no compaction, no context rot — the context-management problem flips from "what do we do when it's full" to "**what should each fresh agent see when it wakes up**".

Everything else follows from that inversion.

## Skeleton: ReAct, with the call unit upgraded from LLM to agent

```
planner = Thought      when the queue runs dry, reads the whole board and writes new todos
worker  = Act          claims one card and works: conclusions into cache/, details into disk/
disk    = Observation  observations don't go into a transcript — they go into the filesystem
```

When observations live on disk instead of in a transcript, **fidelity** becomes the core problem: if records are false, messy, or unfindable, every plan is built on sand. Hence the write discipline (filename = one-sentence conclusion; raw signals with evidence stay in the card) and the watchdog (periodic curation; it fixes records and never picks directions — except when the board is deadlocked, where it may open 1–2 new directions).

The classic death of such loops is task-list drift. Three mechanisms address it directly: **dedup discipline** against repetition, **output/ acceptance** against drift, **watchdog** against record rot.

## Layout: interface layer and system layer

The workspace **is the current working directory** — no wrapper directory. `cd` into your project and run the loop there:

```
your-project/
├── input/     interface   the goal & constraints, written by a human (read by every agent)
├── output/    interface   deliverables; acceptance only looks here
│
├── queue/     system      todo/ → doing/: cards in flight; the loop numbers them on claim
├── done/      system      time log: reaped cards, grouped 20 per dir (0001/, 0002/, …);
│                          filename = intent→result; the loop owns numbering and archiving
├── cache/     system      hot memory: shared conclusions, filename = one-sentence conclusion (by direction)
└── disk/      system      cold memory: raw details, process notes, scripts — unbounded
```

The top half is what a human touches; the bottom half is what the loop and its agents touch. `cache/` is a cache in the honest sense: it holds conclusions and pointers, while `disk/` holds the backing store. Agents read `cache/` first and follow pointers into `disk/` only when they need detail.

**Naming is the view.** `cache/` filenames are global state (what is known, one conclusion per name, by direction); `done/` filenames are local events (what was tried and how it turned out, `intent→result`, by time). The planner reads the whole board with two `ls` calls — `ls -lt cache/` and `ls -lt done/<latest group>/`; recency is mtime. There is no separate state file and nothing is injected.

A job card has two halves, one per role:

```
# planner
## 目标
## 引用
# worker
## 结果
## 观测
```

The planner writes direction only — no steps, commands, or red lines (constraints live in `input/` and `cache/`). The worker chooses its own method, writes raw observations with evidence, writes the conclusion into `cache/`, and renames the card to `意图→结果`; the loop archives it into `done/`.

## Mapping to Claude Code

| Claude Code | aloop |
|---|---|
| system prompt | three prompts in `prompts.py` (worker / planner / watchdog) |
| CLAUDE.md + memory | `input/` (the goal, live-editable) + `cache/` (index, filename = conclusion) |
| conversation history ("what just happened") | `done/` time log: newest group first, one `intent→result` filename per job; `cache/` for what is known |
| compaction | the watchdog agent: merges/corrects index entries by evidence, moves raw text into `disk/` |
| subagents | workers: zero context in, only what hit the disk comes back |
| human-in-the-loop corrections | human edits files: delete from `output/` = reject; edit `input/*.md` = change the goal mid-run; any `人工*`-prefixed dir in `cache/` = veto list |

The split of labor: **deterministic things belong to code** (acceptance, dispatch, sequencing, reaping), **judgment belongs to the model** (direction, truth, curation).

## Usage

```bash
pip install claude-agent-sdk   # also requires a working claude CLI (or compatible gateway)

cd your-project                 # the current directory IS the workspace
# write the goal into ./input/goal.md and the finish criteria into ./output/ (or pass --goal)
python /path/to/loop.py --count 3
python /path/to/loop.py --verify "your-shell-check-command"
python /path/to/loop.py --goal "one-sentence goal" --count 3
```

**The model produces; the code judges.** Acceptance is executed by code: `--count N` counts first-level subdirectories under `output/` (one directory = one deliverable, attachments included), or `--verify` runs any shell command. Only two ways to stop: acceptance passes, or Ctrl-C.

The goal lives in `input/goal.md`: `--goal` only seeds that file when it is missing; if the file exists it wins. The goal and the finish criteria are files written by a human: every agent reads `input/` and `output/` on start, so you can rewrite the goal while the loop is running.

## The loop

```
while not accepted:
    todos exist     → dispatch workers (concurrent, free slots refill)
    todos exhausted → dispatch the planner to read the board and write new todos
    every 30 min    → dispatch the watchdog to curate the board (and, if deadlocked,
                      to write 1–2 new-direction todos)
```

The queue flows one way: `todo → doing → done`. Nothing is ever mechanically retried. The loop strips any number prefix the agents wrote, stamps a fresh sequence on claim and again on archive (so `done/` numbers are archive order), and groups `done/` 20 cards per directory.

All the "orchestration logic" is the three prompts in `prompts.py`. To change behavior, edit that file — don't add code.

## Intervening

No UI. Intervening = editing files:

- write `queue/todo/xxx.md` → executed next tick
- edit `input/*.md` → the goal changes from the next dispatch onward
- delete a deliverable from `output/` → sent back for a redo
- move it into any `人工*`-prefixed dir under `cache/` → permanently vetoed, never touched or proposed again
- Ctrl-C → stop (all agent processes are killed with it); rerun the same command to resume from disk

## Parameters

| flag | default | meaning |
|---|---|---|
| `--count` / `--verify` | one required | acceptance: count first-level dirs under `output/`, or run a command (exit 0) |
| `--goal` | none | seed `input/goal.md` if missing; an existing file always wins |
| `--parallel` | 6 | max concurrent agents |
| `--model` / `--plan-model` | `deepseek-flash` | model for workers / planner; planning deserves a stronger one |
| `--timeout` | 25 min | per-agent timeout; fresh sessions are cheap, long ones rot |
| `--max-agents` | unlimited | budget fuse: stop after N total dispatches |

## Limitations

- `bypassPermissions`: agents hold full file permissions inside the workspace — **do not run it in directories containing important data**
- `--count` counts directories, not quality; use `--verify` when it matters
- does not make the model smarter: the ceiling is the model, and the precision of your goal

## Files

6 Python files, ~700 lines, sole dependency `claude-agent-sdk`:

`loop.py` main loop · `prompts.py` the three prompts · `agent.py` SDK layer · `workspace.py` directory layout · `goal.py` acceptance · `log.py` logging

## Credits

- artex — the subject of this analysis: it proved the capability ceiling of this shape; this project merely explains where the ceiling comes from
- [karpathy/llama2.c](https://github.com/karpathy/llama2.c) — the reference for "explain one thing with a minimal implementation"
- built on [claude-agent-sdk](https://github.com/anthropics/claude-agent-sdk-python)

## License

MIT
