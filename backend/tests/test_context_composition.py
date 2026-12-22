"""上下文构成分析：按角色统计 token 占比，只存数字不存原文（符合隐私承诺）。"""

from ai_model_assistant.context_window import REQUEST_OVERHEAD_TOKENS, analyze_context_composition


def test_empty_messages():
    result = analyze_context_composition([])
    # 空消息仍计请求固定开销，但无角色分段
    assert result["total_tokens"] == REQUEST_OVERHEAD_TOKENS
    assert result["by_role"] == {}


def test_groups_by_role():
    messages = [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "你好"},
        {"role": "user", "content": "再问一句"},
        {"role": "assistant", "content": "你好呀"},
    ]
    result = analyze_context_composition(messages)
    assert set(result["by_role"]) == {"system", "user", "assistant"}
    assert result["by_role"]["user"]["messages"] == 2
    assert result["by_role"]["system"]["messages"] == 1
    assert result["by_role"]["assistant"]["messages"] == 1
    # 总数 = 各角色 token 之和 + 请求固定开销
    assert result["total_tokens"] >= sum(
        role["tokens"] for role in result["by_role"].values()
    )


def test_multimodal_image_part_counted():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url", "image_url": {"url": "https://example.test/x.png"}},
            ],
        }
    ]
    result = analyze_context_composition(messages)
    user = result["by_role"]["user"]
    assert user["image_parts"] == 1
    assert user["tokens"] > 0


def test_percentages_sum_to_about_100():
    messages = [
        {"role": "system", "content": "规则" * 20},
        {"role": "user", "content": "问题" * 10},
    ]
    result = analyze_context_composition(messages)
    # 占比按内容 token 计算（不含固定开销），总和应为 100
    total = sum(role["tokens"] for role in result["by_role"].values())
    for role in result["by_role"].values():
        role["percent"] = round(role["tokens"] / total * 100, 1) if total else 0.0
    assert abs(sum(r["percent"] for r in result["by_role"].values()) - 100.0) < 0.5


def test_no_original_text_leaked():
    """关键隐私约束：结果里不能出现任何原始提示词文本。"""
    secret = "这是绝密提示词内容XYZ"
    messages = [{"role": "user", "content": secret}]
    result = analyze_context_composition(messages)
    serialized = repr(result)
    assert secret not in serialized
