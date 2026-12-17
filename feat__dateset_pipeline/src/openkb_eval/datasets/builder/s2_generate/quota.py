"""99848：请求额度持久化守卫——执行事故修复（代码层，非仅规则）。

根因（99836 事故）：
1. 执行器对非空输出目录 rmtree——重启时销毁已完成结果再重执行=双倍调用；
2. 授权额度无持久化——重跑脚本重新获得全额授权；
3. 预检打印语句消耗候选编号（alloc.next_id() 被当作展示值调用）。

修复：
① RequestQuotaLedger：额度持久化（JSON 文件），发送前原子占用，调用后结算；
   重启/脚本重跑只读账本不重获额度。发送状态不明→暂停不自动重发。
② guard_nonempty_dir：非空运行目录拒绝 rmtree/覆盖——只读账本跳过已完成。
③ 预检编号零消耗：peek_next_id() 只看不取。
④ 审计目录（provider_calls）与导出目录（交付件）分离——重建交付不删调用审计。
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class QuotaExhaustedError(RuntimeError):
    """授权额度已用尽或文件缺失——阻止发送。"""


class QuotaLedger:
    """请求额度持久化账本。

    文件格式（JSON）：
    {"authorized": int, "used": int, "reservations": {task_id: "reserved_at_iso"},
     "settled": {task_id: {"usage": int, "settled_at": "..."}}, "frozen": bool}

    - reserve(task_id): 发送前原子占用——额度+1 或 QuotaExhaustedError；
    - settle(task_id, usage): 调用完成后结算（释放 reservation 记入 settled）；
    - frozen=True 时拒绝一切 reserve（全局暂停令）。
    - 重启读同一文件：已用额度不重置、已完成任务不重复分配。
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self._data = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self._data = {"authorized": 0, "used": 0, "reservations": {}, "settled": {}, "frozen": False}

    @property
    def remaining(self) -> int:
        return self._data["authorized"] - self._data["used"] - len(self._data["reservations"])

    @property
    def frozen(self) -> bool:
        return self._data.get("frozen", False)

    def set_authorized(self, n: int, *, force: bool = False) -> None:
        """设置授权额度——仅首次或 force=True 时可设（重跑不重获）。"""
        if self._data["authorized"] > 0 and not force:
            if self._data["authorized"] != n:
                raise ValueError(
                    f"额度已设为 {self._data['authorized']}，不可改为 {n}（force=True 以显式覆盖）"
                )
            return
        self._data["authorized"] = n
        self._save()

    def freeze(self, reason: str = "") -> None:
        self._data["frozen"] = True
        self._data["freeze_reason"] = reason
        self._save()

    def unfreeze(self) -> None:
        self._data["frozen"] = False
        self._data.pop("freeze_reason", None)
        self._save()

    def reserve(self, task_id: str) -> None:
        """发送前占用一个请求额度。frozen/耗尽/已占用 → 异常。"""
        if self.frozen:
            raise QuotaExhaustedError(f"额度已冻结（{self._data.get('freeze_reason','')}）——恢复须用户明确指示")
        if task_id in self._data["settled"]:
            return  # 已完成——幂等
        if task_id in self._data["reservations"]:
            return  # 已占用——幂等（重复启动零新增）
        if self.remaining <= 0:
            raise QuotaExhaustedError(
                f"授权额度已用尽（authorized={self._data['authorized']}, "
                f"used={self._data['used']}, reserved={len(self._data['reservations'])}）"
            )
        from datetime import datetime, timezone
        self._data["reservations"][task_id] = datetime.now(timezone.utc).isoformat()
        self._save()

    def settle(self, task_id: str, usage: int | None = None) -> None:
        """调用后结算：释放 reservation，记入 settled。"""
        self._data["reservations"].pop(task_id, None)
        from datetime import datetime, timezone
        self._data["settled"][task_id] = {
            "usage": usage,
            "settled_at": datetime.now(timezone.utc).isoformat(),
        }
        self._data["used"] = len(self._data["settled"])
        self._save()

    def is_done(self, task_id: str) -> bool:
        return task_id in self._data["settled"]

    def reload(self) -> None:
        """99853：锁内重新读取账本（另一进程可能已修改）。"""
        if self.path.exists():
            self._data = json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self) -> None:
        """原子写入（临时文件→rename）——进程中断不留半写文件。"""
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, str(self.path))
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise


def guard_nonempty_dir(path: Path, *, action: str = "写入") -> None:
    """99848-①：非空运行目录禁止 rmtree 或覆盖——ValueError 阻断。

    重启只能读取目录内已有账本/结果并跳过已完成任务，不得清空重执行。
    """
    path = Path(path)
    if path.exists() and any(path.iterdir()):
        raise ValueError(
            f"运行目录非空（{path}）——禁止{action}；"
            f"已有 {sum(1 for _ in path.rglob('*') if _.is_file())} 个文件。"
            "重启应读取已有结果跳过已完成任务（guard_nonempty_dir 保护）。"
        )


def safe_output_dir(path: Path) -> Path:
    """获取输出目录：不存在则创建；非空则 ValueError（须换新目录或 guard 后恢复）。"""
    path = Path(path)
    if path.exists() and any(path.iterdir()):
        raise ValueError(
            f"输出目录非空（{path}）——避免覆盖已有结果。"
            "如需继续未完成批次，读取 checkpoint/exec_report 跳过已完成任务。"
        )
    path.mkdir(parents=True, exist_ok=True)
    return path
