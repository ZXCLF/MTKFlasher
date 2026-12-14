# -*- coding: utf-8 -*-
"""把耗时纯 IO 工作移出 GUI 线程的小工具。

GUI 线程里同步做 GB 级 SHA256 / sparse 展开会让窗口假死且没有任何反馈。
这里提供一个通用 QThread 包装：后台执行可调用对象，结果经
done(ok, result, error) 回传；wait_for() 用局部事件循环等待，期间 Qt 仍能
处理重绘与信号（进度条、日志照常更新），但调用方应禁用会重入的控件。
"""
from PySide6.QtCore import QEventLoop, QThread, Signal


class FuncWorker(QThread):
    """在后台线程执行一个可调用对象，结果经 done 回传。"""

    done = Signal(bool, object, str)   # (ok, result, error)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            result = self._fn()
        except Exception as e:
            self.done.emit(False, None, str(e))
        else:
            self.done.emit(True, result, "")


def wait_for(worker):
    """启动 worker 并阻塞到它结束（局部事件循环，GUI 不假死）。

    返回 {"ok", "result", "error"}。调用方应在等待前禁用会重入的控件：
    嵌套事件循环期间用户仍可点击其它窗口/页面。
    """
    loop = QEventLoop()
    outcome = {"ok": False, "result": None, "error": "任务未完成"}

    def _done(ok, result, error):
        outcome.update(ok=ok, result=result, error=error)
        loop.quit()

    worker.done.connect(_done)
    # 兜底：done 已发出但 slot 因异常未跑时，finished 仍能结束等待。
    worker.finished.connect(loop.quit)
    worker.start()
    loop.exec()
    worker.wait()
    worker.deleteLater()   # 每次等待都新建线程对象，用完交给 Qt 回收
    return outcome
