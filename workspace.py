"""workspace: 黑板目录布局 —— 系统的全部状态就是磁盘上这几个目录。

接口层(人的世界):
  input/        目标与约束(人写, agent 自己读)
  output/       结束标准 + 成果: 验收只看这里(数一级子目录)

内部层(系统的世界):
  queue/todo/   待办池: 一个文件 = 一条待办
  queue/doing/  进行中: loop 派发时打递增序号并移入 (= 认领)
  done/         时间日志: 归档的 job 卡, loop 归档, 每 20 个一组(0001/, 0002/, ...);
                文件名=意图→结果(worker 收尾改名, loop 移入)
  cache/        黑板: agent 沉淀的一句话结论(按方向组织), 细节指向 disk/
  disk/         证据层: 原始细节/过程/脚本/下载, 自建主题子目录, 无上限

cache 按主题, done 按时间 —— 两个维度分开, 不重复维护。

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
        self.done_dir = root / "done"             # 时间日志: loop 归档, 每 20 个一组
        self.cache = root / "cache"
        self.disk = root / "disk"
        self.output = root / "output"
        self.seq_file = self.queue / ".seq"

    def ensure(self) -> None:
        """建目录; 旧布局(goal//cache/done/queue/done)存在时自动迁移。"""
        self.queue.mkdir(parents=True, exist_ok=True)   # 迁移目标的父目录先就位
        old_goal = self.root / "goal"
        if old_goal.is_dir() and not self.output.exists():
            old_goal.rename(self.output)
        for old_done in (self.cache / "done", self.queue / "done"):
            if old_done.is_dir() and not self.done_dir.exists():
                old_done.rename(self.done_dir)
        for d in (self.input, self.queue_todo, self.queue_doing,
                  self.done_dir, self.cache, self.disk, self.output):
            d.mkdir(parents=True, exist_ok=True)
