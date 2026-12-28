# -*- coding: utf-8 -*-
"""ui.state 的单测：状态枚举、状态机订阅与按钮可用性。"""
from ui.state import AppState, STATE_RULES, StateMachine


def test_initial_state_is_idle():
    sm = StateMachine()
    assert sm.state is AppState.IDLE


def test_labels():
    assert AppState.IDLE.label == "空闲"
    assert AppState.WORKING.label == "操作中"


def test_state_rules_idle_allows_operations():
    assert STATE_RULES[AppState.IDLE] >= {"connect", "read", "write", "erase"}
    assert "abort" not in STATE_RULES[AppState.IDLE]


def test_state_rules_working_only_allows_abort():
    assert STATE_RULES[AppState.WORKING] == {"abort"}


def test_setter_notifies_subscribers():
    sm = StateMachine()
    seen = []
    sm.subscribe(seen.append)
    assert seen == [AppState.IDLE]          # 订阅时立即回调一次
    sm.state = AppState.WORKING
    sm.state = AppState.WORKING             # 相同状态不重复通知
    assert seen == [AppState.IDLE, AppState.WORKING]


def test_subscriber_exception_is_swallowed():
    sm = StateMachine()
    calls = []

    def flaky(state):
        calls.append(state)
        if state is AppState.WORKING:
            raise RuntimeError("boom")

    sm.subscribe(flaky)                     # 首次回调传入 IDLE，不抛
    sm.state = AppState.WORKING             # 通知时抛错应被吞掉，且不影响其它订阅者
    assert calls == [AppState.IDLE, AppState.WORKING]
    assert sm.state is AppState.WORKING


def test_allowed_returns_intersection():
    sm = StateMachine()
    assert sm.allowed({"read", "write", "abort"}) == {"read", "write"}
    sm.state = AppState.WORKING
    assert sm.allowed({"read", "write", "abort"}) == {"abort"}
