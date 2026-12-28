"""Provider-independent AI layer. AI_PROVIDER: anthropic | openai | gemini | emergent | none."""
import base64
import io
import logging
import os

import httpx

logger = logging.getLogger(__name__)
DEFAULT_MODELS = {"anthropic": "claude-sonnet-4-5", "openai": "gpt-4o-mini", "gemini": "gemini-2.5-flash", "emergent": "claude-sonnet-5-5"}
IMG_MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}


class AIUnavailable(Exception):
    pass


def provider():
    return (os.environ.get("AI_PROVIDER") or "none").lower()


def enabled():
    return provider() != "none"


def _model():
    return os.environ.get("AI_MODEL") or DEFAULT_MODELS[provider()]


def _images(data, ext, max_pages=3):
    """Return a list of (mime, base64) images. PDFs are rendered page by page so scanned documents work with every provider."""
    if ext in IMG_MIME:
        return [(IMG_MIME[ext], base64.b64encode(data).decode())]
    if ext != "pdf":
        raise AIUnavailable(f"Unsupported file type for AI reading: {ext}")
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(data)
    out = []
    for i in range(min(len(pdf), max_pages)):
        buf = io.BytesIO()
        pdf[i].render(scale=1.4).to_pil().convert("RGB").save(buf, "PNG", optimize=True)
        out.append(("image/png", base64.b64encode(buf.getvalue()).decode()))
    return out


async def _anthropic(prompt, imgs):
    content = [{"type": "image", "source": {"type": "base64", "media_type": m, "data": b}} for m, b in imgs] + [{"type": "text", "text": prompt}]
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post("https://api.anthropic.com/v1/messages", headers={"x-api-key": os.environ["AI_API_KEY"], "anthropic-version": "2023-06-01"},
                         json={"model": _model(), "max_tokens": 2000, "system": "Return strict JSON only.", "messages": [{"role": "user", "content": content}]})
    r.raise_for_status()
    return "".join(b.get("text", "") for b in r.json()["content"])


async def _openai(prompt, imgs):
    base = (os.environ.get("AI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    content = [{"type": "text", "text": prompt}] + [{"type": "image_url", "image_url": {"url": f"data:{m};base64,{b}"}} for m, b in imgs]
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {os.environ['AI_API_KEY']}"},
                         json={"model": _model(), "messages": [{"role": "system", "content": "Return strict JSON only."}, {"role": "user", "content": content}]})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


async def _gemini(prompt, imgs):
    parts = [{"text": prompt}] + [{"inline_data": {"mime_type": m, "data": b}} for m, b in imgs]
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post(f"https://generativelanguage.googleapis.com/v1beta/models/{_model()}:generateContent", headers={"x-goog-api-key": os.environ["AI_API_KEY"]},
                         json={"contents": [{"parts": parts}]})
    r.raise_for_status()
    return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])


def _as_png(mime, b64):
    if mime == "image/png":
        return b64
    from PIL import Image
    buf = io.BytesIO()
    Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB").save(buf, "PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode()


async def _emergent(prompt, imgs):
    from emergentintegrations.llm.chat import LlmChat, UserMessage, ImageContent
    chat = LlmChat(api_key=os.environ["EMERGENT_LLM_KEY"], session_id=f"doc_{os.urandom(6).hex()}", system_message="Return strict JSON only.").with_model("anthropic", _model())
    return str(await chat.send_message(UserMessage(text=prompt, file_contents=[ImageContent(image_base64=_as_png(m, b)) for m, b in imgs])))


PROVIDERS = {"anthropic": _anthropic, "openai": _openai, "gemini": _gemini, "emergent": _emergent}


async def read_document(prompt, data, ext):
    """Send a document plus instructions to the configured provider and return the raw text reply."""
    if not enabled():
        raise AIUnavailable("AI is disabled (AI_PROVIDER=none)")
    if provider() not in PROVIDERS:
        raise AIUnavailable(f"Unknown AI_PROVIDER '{provider()}'")
    return await PROVIDERS[provider()](prompt, _images(data, ext))
