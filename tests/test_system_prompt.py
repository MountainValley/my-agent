from datetime import UTC, datetime

from my_agent.agent import SYSTEM_PROMPT, build_system_prompt


def test_system_prompt_includes_current_time():
    now = datetime(2026, 12, 23, 8, 45, tzinfo=UTC)

    prompt = build_system_prompt(now)

    assert prompt.startswith(SYSTEM_PROMPT)
    assert "2026-12-23 16:45 星期三（Asia/Shanghai）" in prompt


def test_system_prompt_requires_search_for_care_questions():
    assert "拿不准 → 必须调用 search_memory" in SYSTEM_PROMPT
    assert "你在担心什么" in SYSTEM_PROMPT
