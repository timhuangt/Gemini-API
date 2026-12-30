#!/usr/bin/env python3
"""
FastAPI Server for Gemini Image Generation Plugin/Extension.
Provides REST endpoints that return generated images as Base64 Data URIs.
Includes CORS support to allow seamless integrations from browsers or external extensions.
"""

import asyncio
import base64
import json
import mimetypes
import os
import sys
import tempfile
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# Add the src folder to path so we can import gemini_webapi
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from gemini_webapi import GeminiClient, logger
from gemini_webapi.types.image import GeneratedImage

# Support custom cookies file path via environment variable (useful for Docker volume mounts)
COOKIES_FILE_PATH = os.getenv("COOKIES_PATH", str(ROOT / "cookies.json"))
COOKIES_FILE = Path(COOKIES_FILE_PATH).resolve()

# ---------------------------------------------------------------------------
# Global Gemini Client State Management
# ---------------------------------------------------------------------------
class GlobalState:
    client: GeminiClient | None = None
    original_cookies: dict = {}
    cookies_updated_at: str | None = None
    cookies_lock: threading.Lock = threading.Lock()

state = GlobalState()

def load_cookies() -> dict:
    if not COOKIES_FILE.exists():
        logger.error(f"Cookies file not found at {COOKIES_FILE}.")
        return {}
    try:
        data = json.loads(COOKIES_FILE.read_text(encoding="utf-8"))
        if "cookies" in data and isinstance(data["cookies"], dict):
            updated_at = data.get("updated_at")
            if isinstance(updated_at, str) and updated_at:
                state.cookies_updated_at = updated_at
            return data["cookies"]
        elif isinstance(data, dict):
            return data
    except Exception as e:
        logger.error(f"Error loading cookies.json: {e}")
    return {}

def save_cookies_state():
    if not state.client:
        return
    with state.cookies_lock:
        if not state.client:
            return
        merged = dict(state.original_cookies)
        try:
            for cookie in state.client.cookies.jar:
                name = getattr(cookie, "name", None)
                value = getattr(cookie, "value", None)
                if isinstance(name, str) and isinstance(value, str) and value:
                    merged[name] = value
        except Exception as e:
            logger.error(f"Failed to extract cookies from client for saving: {e}")
            return

        if merged == state.original_cookies:
            return

        updated_at = datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")
        payload = {
            "updated_at": updated_at,
            "cookies": dict(sorted(merged.items())),
        }

        tmp_path: str | None = None
        try:
            COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(COOKIES_FILE.parent),
                prefix=".cookies_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                json.dump(payload, tmp_file, ensure_ascii=False, indent=2)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, COOKIES_FILE)
            tmp_path = None
            state.original_cookies = merged
            state.cookies_updated_at = updated_at
            logger.info("Automatically updated and saved refreshed cookies to cookies.json")
        except Exception as e:
            logger.error(f"Failed to write updated cookies to disk: {e}")
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- Startup ---
    logger.info("Starting Gemini API Server...")
    cookies = load_cookies()
    psid = cookies.get("__Secure-1PSID")
    psidts = cookies.get("__Secure-1PSIDTS")
    osid = cookies.get("__Secure-OSID")
    
    if not psid:
        logger.critical("Cannot initialize GeminiClient: __Secure-1PSID is missing in cookies.json.")
        state.client = None
        # We don't crash, but endpoints will report degraded state
    else:
        state.original_cookies = cookies
        gemini_proxy = os.getenv("GEMINI_PROXY")
        if gemini_proxy:
            logger.info(f"Using proxy configuration from env: {gemini_proxy}")
            
        # Load only essential auth cookies (__Secure-1PSID, __Secure-1PSIDTS, __Secure-OSID)
        client = GeminiClient(
            secure_1psid=psid,
            secure_1psidts=psidts or "",
            secure_osid=osid or None,
            proxy=gemini_proxy or None,
        )

        try:
            logger.info("Initializing connection with Google Gemini...")
            verbose_mode = os.getenv("GEMINI_VERBOSE", "").lower() in {"1", "true", "yes"}
            # auto_refresh=True keeps __Secure-1PSIDTS rotated in the background.
            # Guard startup with wait_for so a stalled upstream connection never blocks server boot indefinitely.
            await asyncio.wait_for(
                client.init(
                    timeout=45,
                    auto_close=False,
                    auto_refresh=True,
                    verbose=verbose_mode,
                ),
                timeout=60,
            )
            state.client = client
            logger.success("Gemini client successfully initialized and authenticated.")
        except asyncio.TimeoutError:
            state.client = None
            await client.close()
            logger.error("Timed out after 60s while initializing Gemini Client.")
        except Exception as e:
            state.client = None
            logger.error(f"Failed to authenticate/initialize Gemini Client: {e}")

    yield
    
    # --- Shutdown ---
    logger.info("Shutting down Gemini API Server...")
    if state.client:
        save_cookies_state()
        await state.client.close()
    logger.info("API Server shutdown complete.")


app = FastAPI(
    title="Gemini WebAPI Image Generation Server",
    description="Backend API Server providing image generation capabilities for external plugins and extensions.",
    version="1.0.0",
    lifespan=lifespan
)

# ---------------------------------------------------------------------------
# Middlewares
# ---------------------------------------------------------------------------
# Configure CORS via CORS_ORIGINS env var (comma-separated).
# Only enable allow_credentials when explicit origins are configured.
_raw_cors_origins = os.getenv("CORS_ORIGINS", "*").strip()
_cors_origins = [o.strip() for o in _raw_cors_origins.split(",") if o.strip()] or ["*"]
_allow_credentials = "*" not in _cors_origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------
class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=3, description="Prompt description for image generation.", json_schema_extra={"example": "Generate an image of a red cat."})
    no_hd: bool = Field(False, description="Disable HD original quality, download standard resolution instead.")

class ImageResponseItem(BaseModel):
    title: str
    alt: str
    base64: str = Field(..., description="Base64 Data URI of the image (data:image/...;base64,...)")

class GenerateResponse(BaseModel):
    success: bool
    text: str
    images: list[ImageResponseItem]

# ---------------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------------
@app.get("/api/status", tags=["Status"])
async def get_status():
    """
    Check the current health and Google authentication status of the backend client.
    """
    if not state.client:
        return {"status": "degraded", "detail": "Gemini client not initialized. Missing cookies.json?"}
    
    # Check current cookies status and trigger saving if refreshed
    save_cookies_state()
    
    return {
        "status": "healthy",
        "account_status": str(state.client.account_status),
        "cookies_updated_at": state.cookies_updated_at or "N/A",
    }

@app.post("/api/generate", response_model=GenerateResponse, tags=["Generation"])
async def api_generate_image(request: GenerateRequest):
    """
    Send prompt to Gemini, generate images, and return Base64 Data URIs.
    """
    if not state.client:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Gemini backend client is not initialized. Please verify cookies.json configuration."
        )

    # Automatically save refreshed cookies if changed
    save_cookies_state()

    logger.info(f"Received generation request. Prompt: '{request.prompt}'")
    
    try:
        # Ensure the prompt starts with a request for image generation
        user_prompt = request.prompt.strip()
        lower_prompt = user_prompt.lower()
        image_prefixes = (
            "generate an image of",
            "generate a photo of",
            "create an image of",
            "draw ",
            "show me a photo of",
            "show me a picture of",
        )
        if not any(lower_prompt.startswith(p) for p in image_prefixes):
            user_prompt = f"Generate an image of {user_prompt}"
            
        # Internally optimize prompt to enforce a minimal text response and focus 100% on image output
        optimized_prompt = (
            f"{user_prompt}\n\n"
            "[System Instruction: You are an image generator. Focus purely on generating the requested image. "
            "Keep any accompanying text response extremely short, concise, and under 1 sentence.]"
        )
        
        # Prompt Gemini
        response = await state.client.generate_content(optimized_prompt)
        
        # Parse output images
        result_images = []
        if response.images:
            for idx, image in enumerate(response.images):
                # Unique name generation
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                clean_prompt = "".join(c for c in request.prompt[:20] if c.isalnum() or c in (" ", "_", "-")).rstrip().replace(" ", "_")
                filename_base = f"api_{timestamp}_{clean_prompt}_{idx+1}"
                
                is_gen = isinstance(image, GeneratedImage)
                fetch_hd = is_gen and (not request.no_hd)
                
                # Setup custom arguments depending on image type
                kwargs = {}
                if is_gen:
                    kwargs["full_size"] = fetch_hd
                
                try:
                    # Save image inside a secure TemporaryDirectory which auto-deletes
                    with tempfile.TemporaryDirectory() as temp_dir:
                        abs_path_str = await image.save(
                            path=temp_dir,
                            filename=filename_base,
                            verbose=False,
                            **kwargs
                        )
                        
                        saved_path = Path(abs_path_str)
                        if saved_path.exists():
                            binary_data = saved_path.read_bytes()
                            
                            # Guess mime type based on file path
                            mime_type, _ = mimetypes.guess_type(saved_path)
                            if not mime_type:
                                mime_type = "image/png"  # Default fallback
                            
                            # Encode to base64 Data URI
                            b64_str = base64.b64encode(binary_data).decode("utf-8")
                            data_uri = f"data:{mime_type};base64,{b64_str}"
                            
                            result_images.append(
                                ImageResponseItem(
                                    title=image.title or "Image",
                                    alt=image.alt or "",
                                    base64=data_uri
                                )
                            )
                except Exception as save_err:
                    logger.error(f"Failed to process and encode image {idx+1}: {save_err}")
        
        # Trigger background saving again just in case cookies rotated during API call
        save_cookies_state()

        # Keep text response extremely brief to save payload size
        brief_text = response.text.strip()
        if len(brief_text) > 200:
            brief_text = brief_text[:197] + "..."

        return GenerateResponse(
            success=True,
            text=brief_text,
            images=result_images
        )

    except Exception:
        logger.exception("Error during generation endpoint execution")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An internal error occurred during image generation."
        )

if __name__ == "__main__":
    import uvicorn
    # Listen on all interfaces so external clients in the same LAN or proxy can call
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)
