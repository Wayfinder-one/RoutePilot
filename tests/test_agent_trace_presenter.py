"""Agent 二值问题的展示契约（spec §9.1/§9.2，Task 3）。

Agent question 事件的 ports 是互补布尔、没有 p_top：通用 selected 分支会把
概率渲染成「—」。展示层必须给出 是/否 答案标签 + P(yes) + margin + 耗时；
失败波次绝不显示编造的 是/否 答案；展示字段绝不携带工具名/参数/结果。
"""
from __future__ import annotations

import json

from router.api.trace_presenter import present_trace

_DISPLAY_FIELDS = {"phase", "label", "cell", "summary", "facts", "tone", "kind_label"}


def _display_text(event: dict) -> str:
    return json.dumps({key: event[key] for key in _DISPLAY_FIELDS},
                      ensure_ascii=False)


def test_agent_trace_shows_binary_answer_and_probability():
    events = present_trace([{
        "event": "question", "wave": 1, "node_id": "q-agent",
        "question_type": "agent", "ports": {"yes": True, "no": False},
        "selected": "yes", "noul": 0.86, "margin": 0.72,
        "duration_ms": 12.0, "usage": {},
    }])
    text = json.dumps(events[0], ensure_ascii=False)
    assert "是" in text
    assert "0.86" in text
    assert "0.72" in text
    assert "Read" not in text


def test_existing_noul_trace_still_shows_numeric_probabilities():
    events = present_trace([{
        "event": "question", "wave": 1, "node_id": "q-noul",
        "ports": {"yes": 0.8, "no": 0.2}, "duration_ms": 12.0,
    }])
    assert "P(yes)" in json.dumps(events[0], ensure_ascii=False)


def test_agent_no_answer_shows_no_label_and_negative_margin():
    event = present_trace([{
        "event": "question", "wave": 1, "node_id": "q-agent",
        "question_type": "agent", "ports": {"yes": False, "no": True},
        "selected": "no", "noul": 0.1, "margin": -0.8,
        "duration_ms": 12.0, "usage": {},
    }])[0]
    assert event["summary"]["zh"] == "q-agent：否（P(yes) 0.1，margin -0.8）"
    assert event["summary"]["en"] == "q-agent: No (P(yes) 0.1, margin -0.8)"
    # 只展示答案标签、P(yes)、margin、耗时：布尔端口不进入概率行。
    assert [pair[0]["zh"] for pair in event["facts"]] == ["判断", "P(yes)", "Margin", "耗时"]
    assert event["facts"][0] == [{"zh": "判断", "en": "Answer"},
                                 {"zh": "否", "en": "No"}]
    assert event["facts"][1] == [{"zh": "P(yes)", "en": "P(yes)"}, "0.1"]
    assert event["facts"][2] == [{"zh": "Margin", "en": "Margin"}, "-0.8"]
    assert event["facts"][3] == [{"zh": "耗时", "en": "Duration"}, "12 ms"]
    assert event["cell"] == {"zh": "已回答", "en": "Answered"}
    assert event["tone"] == "hit"


def test_agent_missing_or_invalid_selected_never_fabricates_no():
    """P1 加固：selected 缺失或非法时显示中性标签，绝不伪造「否」。

    合法 trace 必带有效 selected（evaluator 仅在成功时发 question_type=agent
    且同时写 selected）；此用例只防御损坏/手改的 trace（spec §7：非法答案永不
    为否）。展示字段不得出现「否」/「No」。
    """
    for selected in (None, "maybe", ""):
        event = present_trace([{
            "event": "question", "wave": 1, "node_id": "q-agent",
            "question_type": "agent", "ports": {"yes": True, "no": False},
            "selected": selected, "noul": 0.86, "margin": 0.72,
            "duration_ms": 12.0, "usage": {},
        }])[0]
        assert event["summary"]["zh"] == "q-agent：未知（P(yes) 0.86，margin 0.72）"
        assert event["summary"]["en"] == "q-agent: Unknown (P(yes) 0.86, margin 0.72)"
        assert event["facts"][0] == [{"zh": "判断", "en": "Answer"},
                                     {"zh": "未知", "en": "Unknown"}]
        display = _display_text(event)
        assert "否" not in display, selected
        assert "No" not in display, selected


def test_agent_presentation_keeps_machine_fields_and_hides_tool_content():
    raw = {
        "event": "question", "wave": 1, "node_id": "q-agent",
        "question_type": "agent", "ports": {"yes": True, "no": False},
        "selected": "yes", "noul": 0.86, "margin": 0.72,
        "duration_ms": 12.0, "usage": {},
    }
    event = present_trace([raw])[0]
    # 机器字段原样保留：展示层只追加字段，不改写契约。
    assert {key: event[key] for key in raw} == raw
    # 隐私边界：展示字段只有答案/概率/margin/耗时，绝无工具内容。
    display = _display_text(event).lower()
    for forbidden in ("read", "tool", "iscputils", "system", "prompt", "path"):
        assert forbidden not in display, forbidden


def test_failed_agent_wave_never_fabricates_yes_or_no():
    """JEV 失败 → 失败波次 + 兜底：展示路由失败/兜底，绝不显示 是/否。"""
    events = present_trace([
        {"event": "wave", "wave": 1, "questions": ["q-agent"],
         "duration_ms": 12.0, "failed": True, "error": "JEV timeout"},
        {"event": "fallback", "target_id": "safe", "reason": "JEV timeout"},
        {"event": "final", "target_id": "safe", "kind": "error_fallback",
         "priority": 0, "candidates": []},
    ])
    wave, fallback, final = events
    assert wave["cell"] == {"zh": "调用失败", "en": "Call failed"}
    assert wave["tone"] == "bad"
    assert fallback["tone"] == "warn"
    assert final["cell"] == {"zh": "兜底目标", "en": "Fallback target"}
    for event in events:
        display = _display_text(event)
        assert "是" not in display, event["event"]
        assert "否" not in display, event["event"]
