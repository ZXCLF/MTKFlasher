# -*- coding: utf-8 -*-
"""界面状态机：只有「空闲 / 操作中」两个状态。

preloader 的握手窗口只有约 0.3 秒，连接能否建立、之后怎么复用，都由
mtkclient 内部处理，GUI 层既观测不到也不需要知道。因此在界面层维护
「已连接」之类的持久状态没有意义——设备重启或重新插拔后它就不再反映
真实情况。这里只回答一个问题：当前能不能发起操作。

    IDLE     空闲，可以发起操作
    WORKING  操作中，需要禁用操作按钮并允许中止
"""
from enum import Enum


class AppState(Enum):
    IDLE = "idle"
    WORKING = "working"

    @property
    def label(self):
        return "空闲" if self is AppState.IDLE else "操作中"


# 每个状态下允许点击的按钮 key。
STATE_RULES = {
    AppState.IDLE: frozenset({"connect", "refresh", "gpt", "read", "write",
                              "erase", "reset", "settings"}),
    AppState.WORKING: frozenset({"abort"}),
}


class StateMachine(object):
    """持有当前状态；状态变化时回调订阅者，由界面刷新按钮可用性。"""

    def __init__(self):
        self._state = AppState.IDLE
        self._subscribers = []

    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, value):
        if value is self._state:
            return
        self._state = value
        self._emit()

    def subscribe(self, callback):
        """登记回调并立即用当前状态调用一次，便于界面初始化。"""
        self._subscribers.append(callback)
        callback(self._state)

    def _emit(self):
        for callback in list(self._subscribers):
            try:
                callback(self._state)
            except Exception:
                pass

    def allowed(self, keys):
        """返回 keys 中在当前状态下可用的子集。"""
        rule = STATE_RULES.get(self._state)
        if rule is None:
            return set(keys)
        return set(keys) & rule
