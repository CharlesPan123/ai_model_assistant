"""Explicit image intent and OpenAI-compatible image generation."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .base import ChatResult, Provider, ProviderError
from .openai_compat import classify_http_error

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
    r"图片链接|图像链接|图片风格|图像风格)",
    re.I,
)

# 明确图片名词；不把裸「图 / 画」作为宾语，避免「生成流程图」误判。
_IMAGE_NOUNS = r"(?:图片|图像|图画|插画|插图|海报|照片|壁纸|头像|封面)"

# 三类明确意图：
# 1) 生成/制作/设计等 + 图片名词（允许中间有少量修饰）；
# 2) 「生成一张图 / 做一幅画」这类量词 + 裸图/画，且后面是句末或标点；
# 3) 「画一只猫 / 绘制一幅插画」这类绘画动词；
# 4) 英文 generate/create/draw/make/design + image 名词。
_INTENT = re.compile(
    rf"(?:画|绘制|生成|制作|创作|设计|做)(?:一张|一个|一幅|张|幅|个|些)?"
    rf"(?:[^，。！？\n]{{0,30}}?){_IMAGE_NOUNS}"
    rf"|(?:生成|制作|创作|设计|做)(?:一张|一幅|一个|张|幅|个)(?:图|画)(?=$|[，。！？\s])"
    rf"|(?:画|绘制)(?:一张|一幅|张|幅|一个|只|位)?[^，。！？\n]{{1,60}}"
    rf"|\b(?:generate|create|draw|make|design)\s+(?:me\s+)?(?:an?\s+)?"
    rf"(?:image|picture|illustration|photo|artwork|poster|avatar|wallpaper)\b",
    re.I,
)


def image_prompt(messages: list[dict]) -> str | None:
    if not messages or messages[-1].get("role") != "user":
        return None
    text = messages[-1].get("content", "").strip()
    return text if text and not _EXCLUDE.search(text) and _INTENT.search(text) else None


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
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            policy = classify_http_error(exc.code, exc.read().decode("utf-8", errors="replace"))
            raise ProviderError(policy.message, status=exc.code, kind=policy.kind) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError("无法连接生图接口或请求超时", kind="network") from exc
        except (ValueError, UnicodeError) as exc:
            raise ProviderError("无法解析生图接口响应", kind="bad_response") from exc
        try:
            url = data["data"][0].get("url")
            if not isinstance(url, str) or urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc or any(c in url for c in "\r\n<> "):
                raise ValueError("图片地址无效或服务只返回 Base64")
            # Escape characters that would terminate a Markdown link.
            url = url.replace("(", "%28").replace(")", "%29")
            return ChatResult(content=f"图片已生成：\n\n![生成的图片]({url})", model=self.model)
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            raise ProviderError("生图接口未返回可用的图片 URL；暂不支持仅返回 Base64 的服务", kind="bad_response") from exc
