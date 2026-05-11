import logging
import uuid
import mimetypes
from typing import Literal
from fastapi import FastAPI, HTTPException, UploadFile, File, Form
import httpx
import os

# Configure logging
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Whisper Bridge",
    description="OpenAI-compatible transcription proxy for Whisper services",
    version="1.0.0",
)

WHISPER_URL = os.getenv("WHISPER_URL", "http://whisper:9000/asr")
MAX_FILE_SIZE = int(os.getenv("MAX_FILE_SIZE", 100 * 1024 * 1024))  # 100 MB default
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", 300))

AUDIO_EXTENSIONS = {
    ".aac",
    ".aiff",
    ".amr",
    ".flac",
    ".m4a",
    ".mp3",
    ".oga",
    ".ogg",
    ".opus",
    ".wav",
    ".webm",
}


def get_audio_content_type(file: UploadFile) -> str | None:
    """Return an audio content type from the upload header or filename."""
    if file.content_type and file.content_type.startswith("audio/"):
        return file.content_type

    if file.filename:
        guessed_type, _ = mimetypes.guess_type(file.filename)
        if guessed_type and guessed_type.startswith("audio/"):
            return guessed_type

        _, ext = os.path.splitext(file.filename.lower())
        if ext in AUDIO_EXTENSIONS:
            return f"audio/{ext.lstrip('.')}"

    return None


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {"status": "ok"}


@app.post("/v1/audio/transcriptions")
async def transcribe(
    file: UploadFile = File(...),
    model: str = Form(default="whisper-1"),
    language: str | None = Form(default=None),
    response_format: Literal["json", "text", "srt", "verbose_json", "vtt"] = Form(default="json"),
    temperature: float = Form(default=0.0),
):
    request_id = str(uuid.uuid4())[:8]
    logger.info(
        "[%s] Received transcription request - file: %s, model: %s, language: %s",
        request_id,
        file.filename,
        model,
        language,
    )

    audio_content_type = get_audio_content_type(file)

    # Validate content type is audio. Some OpenAI-compatible clients omit the
    # multipart part content type, so fall back to known audio file extensions.
    if not audio_content_type:
        logger.warning(
            "[%s] Invalid content type: %s for file %s (expected audio/*)",
            request_id,
            file.content_type,
            file.filename,
        )
        raise HTTPException(
            status_code=400,
            detail=f"Expected audio file, got {file.content_type or 'unknown'}",
        )
    if audio_content_type != file.content_type:
        logger.info(
            "[%s] Using inferred content type %s for file %s (upload content type: %s)",
            request_id,
            audio_content_type,
            file.filename,
            file.content_type,
        )

    params = {
        "task": "transcribe",
        "output": response_format,
    }

    if model:
        params["model"] = model

    if language:
        params["language"] = language

    if temperature != 0.0:
        params["temperature"] = temperature

    logger.debug("[%s] Request params: %s", request_id, params)

    audio = await file.read()
    if len(audio) > MAX_FILE_SIZE:
        logger.warning(
            "[%s] File size %d bytes exceeds limit %d bytes",
            request_id,
            len(audio),
            MAX_FILE_SIZE,
        )
        raise HTTPException(
            status_code=413,
            detail=f"File size {len(audio)} bytes exceeds the maximum allowed size of {MAX_FILE_SIZE} bytes",
        )
    logger.debug("[%s] Read %d bytes from uploaded file", request_id, len(audio))

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            logger.info("[%s] Sending request to Whisper service at %s", request_id, WHISPER_URL)
            r = await client.post(
                WHISPER_URL,
                params=params,
                files={
                    "audio_file": (
                        file.filename,
                        audio,
                        audio_content_type,
                    )
                },
            )
            logger.info("[%s] Whisper service responded with status %d", request_id, r.status_code)
            r.raise_for_status()
            
            # Parse JSON response with error handling for non-JSON content
            try:
                data = r.json()
            except ValueError as e:
                logger.error(
                    "[%s] Whisper service returned non-JSON response (Content-Type: %s): %s",
                    request_id,
                    r.headers.get("content-type", "unknown"),
                    r.text[:500],
                )
                raise HTTPException(
                    status_code=502,
                    detail=f"Whisper service returned invalid JSON response: {e}",
                )
            logger.info("[%s] Whisper response data keys: %s", request_id, list(data.keys()) if isinstance(data, dict) else type(data).__name__)

    except httpx.HTTPStatusError as e:
        logger.error(
            "[%s] HTTP error from Whisper service: status=%d - Response: %s",
            request_id,
            e.response.status_code,
            e.response.text,
        )
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"Whisper service error (HTTP {e.response.status_code}): {e.response.text}",
        )

    except httpx.TimeoutException:
        logger.error(
            "[%s] Timeout while connecting to Whisper service at %s",
            request_id,
            WHISPER_URL,
        )
        raise HTTPException(
            status_code=504,
            detail=f"Timeout while connecting to Whisper service at {WHISPER_URL}",
        )

    except httpx.HTTPError as e:
        logger.error(
            "[%s] HTTP error from Whisper service: %s",
            request_id,
            e,
            exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Whisper service HTTP error: {e}",
        )

    except Exception as e:
        logger.error(
            "[%s] Unexpected error during transcription: %s",
            request_id,
            e,
            exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Unexpected error during transcription: {e}",
        )

    if not isinstance(data, dict):
        logger.warning("[%s] Unexpected response format from Whisper service: %s", request_id, data)
        raise HTTPException(
            status_code=502,
            detail="Invalid response format from Whisper service",
        )

    text = data.get("text", "")
    if not text:
        logger.warning("[%s] Whisper service returned empty transcription", request_id)
        raise HTTPException(
            status_code=422,
            detail="Empty transcription from Whisper",
        )
    logger.info(
        "[%s] Transcription complete. Text length: %d characters",
        request_id,
        len(text),
    )

    return {
        "text": text,
        "model": model,
        "language": language,
    }
