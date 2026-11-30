import os
import sys
import json
import re
import threading
from typing import Optional, Literal, Annotated
from hmac import compare_digest
from pathlib import Path
from collections import deque
from datetime import datetime
from fastapi import FastAPI, Request, Header, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StringConstraints
import time
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Ensure project root is on sys.path
_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from backend.rag.generator import generate_stream
from backend.rag.prompt import build_prompt, extract_sources
from backend.retrieval.hybrid import retrieve

app = FastAPI(title="GitLab Knowledge API")

# Dynamic CORS: allow configured frontend origin, or all in dev
_ALLOWED_ORIGINS = os.environ.get("CORS_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_FEEDBACK_PATH = _DATA_DIR / "feedback.jsonl"
_QUERY_LOG_PATH = _DATA_DIR / "query_log.jsonl"

# ---------------------------------------------------------------------------
# Rate Limiter — protects the free-tier quota
# ---------------------------------------------------------------------------
class RateLimiter:
    """Simple in-memory sliding-window rate limiter."""

    def __init__(self, max_per_minute: int = 10, max_per_day: int = 1400):
        self.max_per_minute = max_per_minute
        self.max_per_day = max_per_day
        self._lock = threading.Lock()
        self._minute_window: deque = deque()
        self._day_window: deque = deque()

    def _cleanup(self):
        now = time.monotonic()
        while self._minute_window and now - self._minute_window[0] > 60:
            self._minute_window.popleft()
        while self._day_window and now - self._day_window[0] > 86400:
            self._day_window.popleft()

    def check(self) -> Optional[str]:
        """Returns None if allowed, or an error message if rate-limited."""
        self._cleanup()
        if len(self._minute_window) >= self.max_per_minute:
            wait = int(61 - (time.monotonic() - self._minute_window[0]))
            return f"Rate limit: Too many requests. Please wait ~{wait}s before trying again (max {self.max_per_minute} requests/min)."
        if len(self._day_window) >= self.max_per_day:
            return f"Daily limit reached: You've used all {self.max_per_day} daily requests. The rolling 24-hour window will clear gradually."
        return None

    def reserve(self) -> Optional[str]:
        with self._lock:
            error = self.check()
            if error:
                return error
            now = time.monotonic()
            self._minute_window.append(now)
            self._day_window.append(now)
            return None

    @property
    def usage(self) -> dict:
        with self._lock:
            self._cleanup()
            return {
                "requests_this_minute": len(self._minute_window),
                "requests_today": len(self._day_window),
                "limit_per_minute": self.max_per_minute,
                "limit_per_day": self.max_per_day,
            }


_rate_limiter = RateLimiter()


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start_time = time.time()
    response = await call_next(request)
    process_time = time.time() - start_time
    logger.info(f"{request.method} {request.url.path} - {response.status_code} - {process_time:.4f}s")
    return response


QueryText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
HistoryText = Annotated[str, StringConstraints(max_length=12000)]


class ChatRequest(BaseModel):
    query: QueryText
    history: list[tuple[HistoryText, HistoryText]] = Field(default_factory=list, max_length=4)


class FeedbackRequest(BaseModel):
    query: str = Field(max_length=2000)
    answer: str = Field(max_length=12000)
    rating: Literal["up", "down"]
    comment: str = Field(default="", max_length=1000)


def require_admin(authorization: Optional[str] = Header(default=None)):
    token = os.environ.get("ADMIN_TOKEN", "")
    if not token or not authorization or not compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(status_code=403, detail="Admin access required")


# ---------------------------------------------------------------------------
# Response parser — extracts metadata & suggestions from LLM output
# ---------------------------------------------------------------------------
def _parse_llm_response(full_text: str) -> dict:
    """Parse the structured LLM response into metadata, answer, and suggestions.

    Expected format:
        <<<META>>>
        {"confidence": 85, "answer_type": "factual", "guardrail_note": ""}
        <<<END_META>>>
        <answer text>
        <<<SUGGESTIONS>>>
        ["q1", "q2", "q3"]
        <<<END_SUGGESTIONS>>>
    """
    result = {
        "metadata": {"confidence": -1, "answer_type": "unknown", "guardrail_note": ""},
        "answer": full_text,
        "suggestions": [],
    }

    # Extract metadata block
    meta_match = re.search(
        r"<<<META>>>\s*(.*?)\s*<<<END_META>>>", full_text, re.DOTALL
    )
    if meta_match:
        try:
            meta = json.loads(meta_match.group(1).strip())
            if isinstance(meta, dict):
                confidence = meta.get("confidence")
                answer_type = meta.get("answer_type")
                note = meta.get("guardrail_note")
                result["metadata"] = {
                    "confidence": confidence if type(confidence) is int and 0 <= confidence <= 100 else -1,
                    "answer_type": answer_type if answer_type in ("factual", "inferential", "insufficient") else "unknown",
                    "guardrail_note": note[:500] if isinstance(note, str) else "",
                }
        except json.JSONDecodeError:
            logger.warning("[PARSER] Failed to parse metadata JSON")

    # Extract suggestions block
    sug_match = re.search(
        r"<<<SUGGESTIONS>>>\s*(.*?)\s*<<<END_SUGGESTIONS>>>", full_text, re.DOTALL
    )
    if sug_match:
        try:
            suggestions = json.loads(sug_match.group(1).strip())
            if isinstance(suggestions, list):
                result["suggestions"] = [q.strip()[:200] for q in suggestions if isinstance(q, str) and q.strip()][:3]
        except json.JSONDecodeError:
            logger.warning("[PARSER] Failed to parse suggestions JSON")

    # Extract clean answer (everything between the blocks)
    answer = full_text
    # Remove meta block
    answer = re.sub(r"<<<META>>>.*?<<<END_META>>>", "", answer, flags=re.DOTALL)
    # Remove suggestions block
    answer = re.sub(r"<<<SUGGESTIONS>>>.*?<<<END_SUGGESTIONS>>>", "", answer, flags=re.DOTALL)
    answer = re.sub(r"<<<(?:META|SUGGESTIONS)>>>.*$", "", answer, flags=re.DOTALL)
    result["answer"] = answer.strip()

    return result


# ---------------------------------------------------------------------------
# Retrieval transparency — enrich source data with chunk-level details
# ---------------------------------------------------------------------------
def _build_retrieval_details(chunks: list) -> list:
    """Build detailed retrieval info for the transparency panel."""
    details = []
    for i, chunk in enumerate(chunks):
        details.append({
            "rank": i + 1,
            "title": chunk.get("page_title", "Untitled"),
            "heading": chunk.get("heading_path", ""),
            "url": chunk.get("source_url", ""),
            "rrf_score": round(chunk.get("rrf_score", 0.0), 4),
            "snippet": (chunk.get("text", "")[:150] + "...") if len(chunk.get("text", "")) > 150 else chunk.get("text", ""),
        })
    return details


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@app.get("/health")
def health_check():
    return {"status": "healthy"}


@app.get("/api/usage")
def usage_stats():
    """Show current API usage against rate limits."""
    return _rate_limiter.usage


@app.post("/api/feedback")
async def feedback_endpoint(req: FeedbackRequest):
    """Log user feedback on a response (thumbs up/down)."""
    try:
        entry = {
            "timestamp": datetime.utcnow().isoformat(),
            "rating": req.rating,
        }
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
        with open(_FEEDBACK_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        logger.info("[FEEDBACK] %s", req.rating)
        return {"status": "recorded"}
    except Exception as e:
        logger.error(f"[FEEDBACK] Error saving feedback: {e}")
        return JSONResponse(status_code=500, content={"detail": "Failed to save feedback"})


@app.post("/api/chat")
def chat_endpoint(req: ChatRequest):
    try:
        # --- rate-limit guard ---
        rate_msg = _rate_limiter.reserve()
        if rate_msg:
            logger.warning(f"Rate limited: {_rate_limiter.usage}")
            def rate_limit_stream():
                yield f"data: {json.dumps({'type': 'sources', 'sources': []})}\n\n"
                yield f"data: {json.dumps({'type': 'retrieval_details', 'details': []})}\n\n"
                yield f"data: {json.dumps({'type': 'metadata', 'metadata': {'confidence': -1, 'answer_type': 'rate_limited', 'guardrail_note': ''}})}\n\n"
                yield f"data: {json.dumps({'type': 'content', 'text': rate_msg})}\n\n"
                yield f"data: {json.dumps({'type': 'suggestions', 'suggestions': []})}\n\n"
                yield 'data: {"type": "done"}\n\n'
            return StreamingResponse(rate_limit_stream(), media_type="text/event-stream")

        # --- retrieval ---
        chunks = retrieve(req.query)
        sources = extract_sources(chunks)
        retrieval_details = _build_retrieval_details(chunks)

        # --- log query ---
        try:
            _DATA_DIR.mkdir(parents=True, exist_ok=True)
            with open(_QUERY_LOG_PATH, "a", encoding="utf-8") as f:
                log_entry = {
                    "timestamp": datetime.utcnow().isoformat(),
                    "num_sources": len(sources),
                    "top_source": sources[0]["title"] if sources else "",
                }
                f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

        prompt = build_prompt(
            query=req.query,
            chunks=chunks,
            history=req.history,
        )

        def stream_generator():
            # Send sources immediately
            yield f"data: {json.dumps({'type': 'sources', 'sources': sources})}\n\n"
            # Send retrieval transparency details
            yield f"data: {json.dumps({'type': 'retrieval_details', 'details': retrieval_details})}\n\n"

            full_text = ""
            # ----------------------------------------------------------
            # Approach: Buffer the full LLM response, parse out the
            # structured blocks (META/SUGGESTIONS), then send the clean
            # answer to the frontend. This is bulletproof against marker
            # leaking — no partial <<<META>>> or <<<SUGGESTIONS>>> can
            # ever reach the client.
            # ----------------------------------------------------------

            try:
                for chunk_text in generate_stream(prompt):
                    full_text += chunk_text

            except Exception as gen_err:
                logger.error(f"LLM generation error: {gen_err}")
                error_msg = str(gen_err)
                if "429" in error_msg or "ResourceExhausted" in error_msg or "quota" in error_msg.lower():
                    user_msg = "API Rate Limit Reached -- The LLM API free-tier quota has been exhausted. Please wait a few minutes and try again."
                else:
                    user_msg = "Generation failed. Please try again later."
                yield f"data: {json.dumps({'type': 'content', 'text': user_msg})}\n\n"
                yield 'data: {"type": "done"}\n\n'
                return

            # Parse the complete response
            parsed = _parse_llm_response(full_text)

            # Send metadata
            yield f"data: {json.dumps({'type': 'metadata', 'metadata': parsed['metadata']})}\n\n"

            # Send clean answer as content
            yield f"data: {json.dumps({'type': 'content', 'text': parsed['answer']})}\n\n"

            # Send suggested follow-up questions
            yield f"data: {json.dumps({'type': 'suggestions', 'suggestions': parsed['suggestions']})}\n\n"

            yield 'data: {"type": "done"}\n\n'

        return StreamingResponse(stream_generator(), media_type="text/event-stream")
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JSONResponse(status_code=503, content={"detail": "Retrieval temporarily unavailable"})


# ---------------------------------------------------------------------------
# Admin analytics endpoint
# ---------------------------------------------------------------------------
from collections import Counter

@app.get("/api/admin/analytics")
def admin_analytics():
    """Return aggregate analytics: query count, topics, feedback, timeline."""
    queries = []
    if _QUERY_LOG_PATH.exists():
        for line in _QUERY_LOG_PATH.read_text(encoding="utf-8").strip().split("\n"):
            if line.strip():
                try:
                    queries.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

    feedbacks = []
    if _FEEDBACK_PATH.exists():
        for line in _FEEDBACK_PATH.read_text(encoding="utf-8").strip().split("\n"):
            if line.strip():
                try:
                    feedbacks.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

    # Top queried topics (top source pages)
    source_counts = Counter(q.get("top_source", "Unknown") for q in queries if q.get("top_source"))
    top_topics = [{"topic": k, "count": v} for k, v in source_counts.most_common(10)]

    # Feedback breakdown
    up = sum(1 for f in feedbacks if f.get("rating") == "up")
    down = sum(1 for f in feedbacks if f.get("rating") == "down")

    # Queries per day
    day_counts = Counter(q.get("timestamp", "")[:10] for q in queries)
    daily_volume = [{"date": k, "count": v} for k, v in sorted(day_counts.items())]

    # Recent queries
    recent = []  # Never expose another user's raw query.

    return {
        "total_queries": len(queries),
        "total_feedback": len(feedbacks),
        "feedback_up": up,
        "feedback_down": down,
        "top_topics": top_topics,
        "daily_volume": daily_volume,
        "recent_queries": recent,
    }


# ---------------------------------------------------------------------------
# Scheduled re-ingestion endpoint
# ---------------------------------------------------------------------------
_ingest_status = {
    "running": False,
    "last_run": None,
    "last_result": None,
    "stages_completed": [],
    "error": None,
}
_ingest_lock = threading.Lock()


def _run_ingestion_pipeline(stages: list[str]):
    """Run ingestion stages in background thread."""
    from backend.ingestion.run_ingest import STAGE_FUNCS
    import time as _time

    _ingest_status["stages_completed"] = []
    _ingest_status["error"] = None
    t0 = _time.monotonic()

    try:
        for stage_name in stages:
            logger.info(f"[REINGEST] Starting stage: {stage_name}")
            STAGE_FUNCS[stage_name]()
            _ingest_status["stages_completed"].append(stage_name)
            logger.info(f"[REINGEST] Completed stage: {stage_name}")

        elapsed = round(_time.monotonic() - t0, 1)
        _ingest_status["last_result"] = f"Success — {len(stages)} stages in {elapsed}s"
        logger.info(f"[REINGEST] Pipeline finished in {elapsed}s")
    except Exception as e:
        _ingest_status["error"] = str(e)
        _ingest_status["last_result"] = f"Failed at stage '{_ingest_status['stages_completed'][-1] if _ingest_status['stages_completed'] else stages[0]}': {e}"
        logger.error(f"[REINGEST] Pipeline error: {e}")
    finally:
        _ingest_status["running"] = False
        _ingest_status["last_run"] = datetime.utcnow().isoformat()


@app.post("/api/admin/reingest", dependencies=[Depends(require_admin)])
def trigger_reingest(stages: str = "walk,chunk,embed,index"):
    """Trigger a re-ingestion pipeline run in the background.

    Query param `stages` is a comma-separated list of stages to run.
    Default: walk,chunk,embed,index (skips clone).
    """
    valid_stages = ["clone", "walk", "chunk", "embed", "index"]
    requested = [s.strip() for s in stages.split(",") if s.strip()]
    for s in requested:
        if s not in valid_stages:
            return JSONResponse(status_code=400, content={"detail": f"Invalid stage: {s}"})

    with _ingest_lock:
        if _ingest_status["running"]:
            return JSONResponse(status_code=409, content={"detail": "Ingestion already running", "status": _ingest_status})
        _ingest_status["running"] = True

    thread = threading.Thread(target=_run_ingestion_pipeline, args=(requested,), daemon=True)
    thread.start()

    return {"message": f"Ingestion started with stages: {requested}", "status": _ingest_status}


@app.get("/api/admin/reingest/status", dependencies=[Depends(require_admin)])
def reingest_status():
    """Check the status of the re-ingestion pipeline."""
    return _ingest_status


# ---------------------------------------------------------------------------
# Auto-suggest endpoint
# ---------------------------------------------------------------------------
_BUILTIN_SUGGESTIONS = [
    "What are GitLab's core values?",
    "How does remote work function at GitLab?",
    "What is the product development flow?",
    "How are performance reviews conducted?",
    "What are the security practices for code review?",
    "Explain the significance of async communication.",
    "How does GitLab handle incident management?",
    "What is the handbook-first approach?",
    "How are engineering team retrospectives run?",
    "What is GitLab's approach to transparency?",
]

@app.get("/api/suggest")
def suggest(q: str = ""):
    """Return up to 6 typeahead suggestions matching the query prefix."""
    prefix = q.strip().lower()
    if not prefix:
        return {"suggestions": []}

    candidates = _BUILTIN_SUGGESTIONS
    seen = set()
    matches = []
    for c in candidates:
        low = c.lower()
        if low in seen or not c.strip():
            continue
        seen.add(low)
        if prefix in low:
            matches.append(c)
        if len(matches) >= 6:
            break

    return {"suggestions": matches}


# ---------------------------------------------------------------------------
# Serve frontend static files in production (Docker / HuggingFace Spaces)
# The React build output lives at frontend/dist after `npm run build`.
# ---------------------------------------------------------------------------
_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if _FRONTEND_DIR.exists():
    # Serve static assets (JS, CSS, images)
    app.mount("/assets", StaticFiles(directory=str(_FRONTEND_DIR / "assets")), name="static-assets")

    # SPA fallback: any non-API route serves index.html
    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        # If a specific static file exists, serve it
        file_path = (_FRONTEND_DIR / full_path).resolve()
        if full_path.startswith('api/') or not file_path.is_relative_to(_FRONTEND_DIR.resolve()):
            raise HTTPException(status_code=404)
        if full_path and file_path.exists() and file_path.is_file():
            return FileResponse(str(file_path))
        # Otherwise serve index.html (SPA routing) — no-cache to prevent stale builds
        return FileResponse(
            str(_FRONTEND_DIR / "index.html"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    logger.info(f"[FRONTEND] Serving static files from {_FRONTEND_DIR}")
else:
    logger.info("[FRONTEND] No frontend/dist found — API-only mode")


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("backend.main:app", host="0.0.0.0", port=port, reload=(port == 8000))
