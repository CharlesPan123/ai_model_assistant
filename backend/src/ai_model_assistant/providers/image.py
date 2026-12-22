"""Explicit image intent and OpenAI-compatible image generation."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from ..error_policy import (
    ErrorPolicy,
    classify_error_payload,
    classify_http_error,
    parse_retry_after,
    policy_for_kind,
)
from .base import ChatResult, Provider, ProviderError

# Keep this conservative: discussion of prompts is not a request to generate an image.
# 排除「流程图 / 图片描述 / 封面文案」这类文本或图表请求，避免误走生图接口。
_EXCLUDE = re.compile(
    r"(?:提示词|提示语|prompt|文案|教程|代码|如何|怎么|怎样|能否|能不能|可以吗|原理|"
    r"画重点|划重点|"
    r"流程图|架构图|思维导图|示意图|统计图|关系图|拓扑图|时序图|甘特图|"
    r"类图|用例图|状态图|部署图|数据流图|泳道图|序列图|活动图|组件图|"
    r"组织架构图|UML|ER\s*图|E-R\s*图|"
    r"饼图|柱状图|折线图|图表|表格|图例|"
    r"图片描述|图像描述|画面描述|图片说明|图像说明|图片分析|图像分析|"
    r"图片链接|图像链接|图片风格|图像风格|"
    r"flowchart|mind\s*map|er\s*diagram|pie\s*chart|bar\s*chart|line\s*chart|"
    r"how\s+to|tutorial|source\s*code)",
    re.I,
)

# 明确图片名词；不把裸「图 / 画」作为宾语，避免「生成流程图」误判。
_IMAGE_NOUNS = r"(?:图片|图像|图画|插画|插图|海报|照片|壁纸|头像|封面)"
_EN_IMAGE_NOUNS = (
    r"(?:image|picture|illustration|photo|photograph|artwork|poster|avatar|wallpaper|drawing|painting)"
)
_EN_DRAW_VERBS = r"(?:draw|paint|sketch|render)"

# 明确意图：
# 1) 生成/制作/设计等 + 图片名词（允许中间有少量修饰）；
# 2) 「生成一张图 / 做一幅画 / 来一张猫的图」这类量词 + 裸图/画，且后面是句末或标点；
# 3) 「画一只猫 / 绘制一幅插画」这类绘画动词；
# 4) 英文 generate/create/make/design/render + image 名词（允许少量修饰）；
# 5) 英文 draw/paint/sketch + 任意对象（绘画动词几乎只用于出图）。
_INTENT = re.compile(
    rf"(?:画|绘制|生成|制作|创作|设计|做)(?:一张|一个|一幅|张|幅|个|些)?"
    rf"(?:[^，。！？\n]{{0,30}}?){_IMAGE_NOUNS}"
    rf"|(?:生成|制作|创作|设计|做|来)(?:一张|一幅|一个|张|幅|个)(?:[^，。！？\n]{{0,30}}?)(?:图|画)(?=$|[，。！？\s])"
    rf"|(?:画|绘制)(?:一张|一幅|张|幅|一个|只|位)?[^，。！？\n]{{1,60}}"
    rf"|\b(?:generate|create|make|design|render)\s+(?:me\s+)?(?:an?\s+)?"
    rf"[\w\s-]{{0,30}}?{_EN_IMAGE_NOUNS}\b"
    rf"|\b{_EN_DRAW_VERBS}\s+(?:me\s+)?(?:an?\s+)?[^，。！？\n]{{1,60}}"
    rf"(?:{_EN_IMAGE_NOUNS}|\b(?:cat|dog|flower|landscape|person|animal|bird|house)\b)",
    re.I,
)


def image_prompt(messages: list[dict]) -> str | None:
    if not messages or messages[-1].get("role") != "user":
        return None
    content = messages[-1].get("content", "")
    if isinstance(content, list):
        # 多模态消息（含 image_url）是视觉问答，不是生图请求：交给聊天模型处理。
        # 生图接口只接受文本 prompt，把图片消息发过去会丢失图片、答非所问。
        if any(isinstance(p, dict) and p.get("type") in ("image_url", "input_image") for p in content):
            return None
        text = "\n".join(
            p["text"]
            for p in content
            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
        ).strip()
    elif isinstance(content, str):
        text = content.strip()
    else:
        return None
    return text if text and not _EXCLUDE.search(text) and _INTENT.search(text) else None


def _image_http_policy(
    status: int, body: str, retry_after: float | None = None
) -> ErrorPolicy:
    """把生图接口的 HTTP 错误映射为策略。

    模型是否支持生图由厂商决定：除内容审核外的 4xx（400/404/405/415/422 等）一律视为
    「该模型不支持或无法生图」（``unsupported``），交给路由层换下一个模型并记录生图冷却，
    而不是当成用户请求错误直接拒掉。
    """
    policy = classify_http_error(status, body, retry_after=retry_after)
    if policy.kind == "content_filter":
        return policy
    if (
        policy.kind in ("invalid_request", "unknown", "context_overflow")
        or status in (404, 405, 415, 501)
    ):
        return policy_for_kind("unsupported", message=policy.message)
    return policy


def _payload_policy(payload: object) -> ErrorPolicy:
    """200 响应里携带 ``error`` 对象时的策略：除额度/鉴权/限流/内容审核外都按「不支持生图」处理。"""
    policy = classify_error_payload(payload)
    if policy.kind in ("quota", "auth", "rate_limit", "content_filter"):
        return policy
    return policy_for_kind("unsupported", message=policy.message)


class ImageProvider(Provider):
    def __init__(self, *, base_url: str, api_key: str, model: str, timeout: float = 60):
        super().__init__(base_url=base_url, api_key=api_key, model=model)
        self.timeout = timeout

    def complete(self, messages: list[dict]) -> ChatResult:
        prompt = image_prompt(messages)
        if not prompt:
            raise ProviderError("没有可用的生图描述", kind="bad_request")
        request = urllib.request.Request(
            f"{self.base_url}/images/generations",
            data=json.dumps({"model": self.model, "prompt": prompt, "n": 1}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            retry_after = None
            if exc.headers is not None:
                try:
                    retry_after = parse_retry_after(exc.headers.get("Retry-After"))
                except Exception:
                    retry_after = None
            policy = _image_http_policy(exc.code, body, retry_after)
            raise ProviderError(
                policy.message, status=exc.code, kind=policy.kind, retry_after=policy.retry_after
            ) from exc
        except TimeoutError as exc:
            raise ProviderError("生图接口请求超时", kind="timeout") from exc
        except urllib.error.URLError as exc:
            if isinstance(getattr(exc, "reason", None), TimeoutError):
                raise ProviderError("生图接口请求超时", kind="timeout") from exc
            raise ProviderError("无法连接生图接口", kind="network") from exc
        except OSError as exc:
            raise ProviderError("无法连接生图接口", kind="network") from exc
        except UnicodeError as exc:
            raise ProviderError("无法解析生图接口响应", kind="bad_response") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ProviderError("无法解析生图接口响应", kind="bad_response") from exc
        if isinstance(data, dict) and data.get("error") and not data.get("data"):
            policy = _payload_policy(data["error"])
            raise ProviderError(
                policy.message, kind=policy.kind, retry_after=policy.retry_after
            )
        try:
            url = data["data"][0].get("url")
        except (KeyError, IndexError, TypeError, AttributeError):
            url = None
        if (
            not isinstance(url, str)
            or urlsplit(url).scheme not in ("http", "https")
            or not urlsplit(url).netloc
            or any(c in url for c in "\r\n<> ")
        ):
            raise ProviderError(
                "生图接口未返回可用的图片 URL；暂不支持仅返回 Base64 的服务",
                kind="unsupported",
            )
        # Escape characters that would terminate a Markdown link.
        url = url.replace("(", "%28").replace(")", "%29")
        return ChatResult(content=f"图片已生成：\n\n![生成的图片]({url})", model=self.model)
