"""workspace: 黑板目录布局 —— 系统的全部状态就是磁盘上这几个目录。

接口层(人的世界):
  input/        目标与约束(人写, agent 自己读)
  output/       结束标准 + 成果: 验收只看这里(数一级子目录)

内部层(系统的世界):
  queue/todo/   待办池: 一个文件 = 一条待办
  queue/doing/  进行中: loop 派发时打递增序号并移入 (= 认领)
  queue/done/   终态: 归档的 job 卡(worker 归档的已改名为结论; loop 收尸的原名+原因行)
  cache/        索引: agent 沉淀的一句话结论, 细节指向 disk/
  disk/         冷存储: 原始细节/过程/脚本/下载, 自建主题子目录, 无上限

删文件 = 打回重做, 改文件 = 人工提示, 重启程序 = 断点续跑。
"""

import pathlib


class Workspace:
    """一个 workspace 目录下的全部已知路径。"""

    def __init__(self, root: pathlib.Path):
        self.root = root
        self.input = root / "input"
        self.goal_file = self.input / "goal.md"   # {goal} 注入的唯一来源
        self.queue = root / "queue"
        self.queue_todo = self.queue / "todo"
        self.queue_doing = self.queue / "doing"
        self.queue_done = self.queue / "done"
        self.cache = root / "cache"
        self.disk = root / "disk"
        self.output = root / "output"
        self.seq_file = self.queue / ".seq"

    def ensure(self) -> None:
        """建目录; 旧布局(goal//cache/done)存在时自动迁移。"""
        self.queue.mkdir(parents=True, exist_ok=True)   # 迁移目标的父目录先就位
        old_goal = self.root / "goal"
        if old_goal.is_dir() and not self.output.exists():
            old_goal.rename(self.output)
        old_done = self.cache / "done"
        if old_done.is_dir() and not self.queue_done.exists():
            old_done.rename(self.queue_done)
        for d in (self.input, self.queue_todo, self.queue_doing,
                  self.queue_done, self.cache, self.disk, self.output):
            d.mkdir(parents=True, exist_ok=True)
