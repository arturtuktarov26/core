import asyncio
import io
import secrets
import wave
from typing import Literal

import uvicorn
from django.conf import settings as django_settings
from django.core.asgi import get_asgi_application
from django.core.exceptions import RequestDataTooBig
from django.http import HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.urls import re_path
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shared.settings import settings


class SpeechRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    text: str = Field(min_length=1, max_length=2000)
    format: Literal["wav"] = "wav"
    sample_rate: Literal[8000, 24000, 48000] = 24000


def chunks(text):
    remaining = " ".join(text.split())
    while len(remaining) > 180:
        prefix = remaining[:180]
        end = max(prefix.rfind(mark) for mark in (". ", "! ", "? ", "; "))
        if end < 80:
            end = prefix.rfind(" ")
        cut = end + 1 if end > 0 else len(prefix)
        yield prefix[:cut].rstrip()
        remaining = remaining[cut:].lstrip()
    if remaining:
        yield remaining


async def synthesize(request):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if request.content_type != "application/json":
        return JsonResponse({"error": "expected_json"}, status=415)
    try:
        data = SpeechRequest.model_validate_json(request.body)
    except RequestDataTooBig:
        return JsonResponse({"error": "body_too_large"}, status=413)
    except ValidationError:
        return JsonResponse({"error": "invalid_request"}, status=400)

    service = request.scope["tts_service"]
    if service.http_slots.locked():
        return JsonResponse({"error": "busy"}, status=429)

    output = io.BytesIO()
    try:
        async with service.http_slots, asyncio.timeout(settings.tts_http_timeout):
            with wave.open(output, "wb") as wav:
                wav.setparams((1, 2, data.sample_rate, 0, "NONE", "not compressed"))
                for part in chunks(data.text):
                    pcm = await service.synthesize_chunk(part, data.sample_rate)
                    if output.tell() + len(pcm) > 16 * 1024 * 1024:
                        return JsonResponse({"error": "audio_too_large"}, status=413)
                    wav.writeframesraw(pcm)
    except TimeoutError:
        return JsonResponse({"error": "timeout"}, status=504)
    except RuntimeError:
        return JsonResponse({"error": "synthesis_failed"}, status=503)

    return HttpResponse(output.getvalue(), content_type="audio/wav", headers={
        "Content-Disposition": 'attachment; filename="speech.wav"',
        "Cache-Control": "no-store",
    })


urlpatterns = [re_path(r"^api/v1/tts/synthesize/?$", synthesize)]


def create_app(service):
    if not django_settings.configured:
        django_settings.configure(
            SECRET_KEY=secrets.token_urlsafe(48),
            ROOT_URLCONF=__name__,
            DATA_UPLOAD_MAX_MEMORY_SIZE=65536,
            ALLOWED_HOSTS=["*"],
        )
    django_app = get_asgi_application()

    async def app(scope, receive, send):
        await django_app({**scope, "tts_service": service}, receive, send)

    return app


async def serve(service):
    config = uvicorn.Config(
        create_app(service), host=settings.tts_http_host, port=settings.tts_http_port,
        lifespan="off", ws="none",
    )
    await uvicorn.Server(config).serve()
