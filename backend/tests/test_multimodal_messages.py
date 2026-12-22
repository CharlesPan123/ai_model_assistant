"""多模态消息透传：normalize_messages 不得静默丢弃 image_url 分段。"""

from ai_model_assistant.server import _image_failures_all_unsupported, normalize_messages


def _image_part(url: str = "https://example.test/cat.png") -> dict:
    return {"type": "image_url", "image_url": {"url": url}}


def test_pure_text_list_still_joined():
    """纯文本分段数组保持旧行为：拼接为字符串（兼容性）。"""
    messages, error = normalize_messages(
        [{"role": "user", "content": [{"type": "text", "text": "line1"}, {"type": "text", "text": "line2"}]}]
    )
    assert error is None
    assert messages == [{"role": "user", "content": "line1\nline2"}]


def test_image_url_part_is_preserved():
    """带图片的 content 不再被删图，保留为标准 OpenAI 分段数组。"""
    raw = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "这是什么？"},
                _image_part(),
            ],
        }
    ]
    messages, error = normalize_messages(raw)
    assert error is None
    assert messages == raw


def test_image_only_part_is_preserved():
    raw = [{"role": "user", "content": [_image_part()]}]
    messages, error = normalize_messages(raw)
    assert error is None
    assert messages == raw


def test_data_url_image_is_preserved():
    raw = [{"role": "user", "content": [_image_part("data:image/png;base64,AAAA")]}]
    messages, error = normalize_messages(raw)
    assert error is None
    assert messages == raw


def test_image_part_without_url_is_rejected():
    """image_url 结构非法时明确报错，不静默吞掉。"""
    raw = [{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]
    messages, error = normalize_messages(raw)
    assert messages is None
    assert error is not None


def test_mixed_system_user_assistant_roles_preserved():
    raw = [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": [{"type": "text", "text": "看图"}, _image_part()]},
        {"role": "assistant", "content": "好的"},
    ]
    messages, error = normalize_messages(raw)
    assert error is None
    assert messages == raw


def test_invalid_part_type_is_rejected():
    raw = [{"role": "user", "content": [{"type": "audio", "audio": {"data": "x"}}]}]
    messages, error = normalize_messages(raw)
    assert messages is None
    assert error is not None


def test_image_fallback_guard():
    """只有"不支持生图"类失败才回退聊天；额度/网络等真实故障不回退。"""
    assert _image_failures_all_unsupported(
        [{"status": "error", "error_kind": "image_unsupported"}]
    )
    assert _image_failures_all_unsupported(
        [
            {"status": "error", "error_kind": "image_unsupported"},
            {"status": "error", "error_kind": "unsupported"},
        ]
    )
    # 额度 / 网络 / 内容审核失败不回退
    assert not _image_failures_all_unsupported([{"status": "error", "error_kind": "quota"}])
    assert not _image_failures_all_unsupported([{"status": "error", "error_kind": "network"}])
    assert not _image_failures_all_unsupported(
        [
            {"status": "error", "error_kind": "image_unsupported"},
            {"status": "error", "error_kind": "quota"},
        ]
    )
    # 空 / 仅跳过不算
    assert not _image_failures_all_unsupported([])
    assert not _image_failures_all_unsupported([{"status": "skipped", "error_kind": "cooldown"}])
