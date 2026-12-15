"""Redis-backed job queue as a FastAPI plug-in.

Usage:

    jq = JobQueue("redis://localhost:6379/0", workers=3)
    app = FastAPI()

    @app.post("/ocr")
    @jq.queued                      # must sit *below* the route decorator
    def ocr(file: UploadFile = File(...)) -> dict:
        ...

    jq.init_app(app)                # adds GET /jobs/{id}, WS /jobs/ws/{id}, starts workers

Calling POST /ocr now returns {"job_id": ..., "status": "queued"} at once;
the original function runs in a worker and its return value is stored in Redis.

Job record (Redis hash  jq:job:{id}):
    func, status (queued | running | done | failed), payload, result, error,
    created_at, started_at, finished_at
Completion is announced on pub/sub channel  jq:done:{id}, so a WebSocket
served by any API process gets notified, whichever process ran the job.
"""

import asyncio
import base64
import functools
import inspect
import json
import logging
import pickle
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Callable, Dict, Optional, Union

import redis.asyncio as aioredis
from fastapi import APIRouter, FastAPI, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel
from starlette.datastructures import Headers

log = logging.getLogger("jq")

FINISHED = ("done", "failed")


class JobAccepted(BaseModel):
    job_id: str
    status: str


@dataclass
class _FrozenUpload:
    """An UploadFile read into memory so it can be pickled into Redis."""

    filename: Optional[str]
    content_type: Optional[str]
    data: bytes

    def thaw(self) -> UploadFile:
        headers = Headers({"content-type": self.content_type or "application/octet-stream"})
        return UploadFile(file=BytesIO(self.data), filename=self.filename, headers=headers)


async def _freeze(value: Any) -> Any:
    if isinstance(value, UploadFile):
        return _FrozenUpload(value.filename, value.content_type, await value.read())
    if isinstance(value, list):
        return [await _freeze(v) for v in value]
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, _FrozenUpload):
        return value.thaw()
    if isinstance(value, list):
        return [_thaw(v) for v in value]
    return value


class JobQueue:

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379/0",
        workers: int = 1,
        prefix: str = "/jobs",
        namespace: str = "jq",
        ttl: int = 24 * 3600,
    ):
        self.redis = aioredis.from_url(redis_url, decode_responses=True)
        self.workers = workers
        self.prefix = prefix
        self.ns = namespace
        self.ttl = ttl
        self.funcs: Dict[str, Callable] = {}

    # ---------- registration ----------

    def queued(self, func: Callable) -> Callable:
        """Turn a route function into "enqueue and return job_id"."""
        name = f"{func.__module__}.{func.__qualname__}"
        self.funcs[name] = func

        @functools.wraps(func)
        async def enqueue(**kwargs):
            frozen = {k: await _freeze(v) for k, v in kwargs.items()}
            try:
                payload = pickle.dumps(frozen)
            except Exception as e:
                raise TypeError(
                    f"arguments of queued function {name} must be picklable: {e}"
                ) from e
            job_id = await self.enqueue(name, payload)
            return JobAccepted(job_id=job_id, status="queued")

        # FastAPI reads parameters from the original function (via __wrapped__),
        # but the response is now JobAccepted, not the original return type.
        enqueue.__signature__ = inspect.signature(func).replace(
            return_annotation=JobAccepted
        )
        return enqueue

    def init_app(self, app: Union[FastAPI, APIRouter]) -> None:
        """Add the job endpoints and run `workers` workers inside the app's lifespan.

        Also accepts an APIRouter: call this before the router is included in the
        app, and FastAPI merges the router's lifespan into the app's.
        """
        app.include_router(self._router())
        if self.workers <= 0:
            return

        target = app.router if isinstance(app, FastAPI) else app
        app_lifespan = target.lifespan_context

        @asynccontextmanager
        async def lifespan(app_: FastAPI):
            runner = asyncio.create_task(self.run_workers(self.workers))
            try:
                async with app_lifespan(app_) as state:
                    yield state
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                await self.redis.aclose()

        target.lifespan_context = lifespan

    # ---------- redis records ----------

    def _job_key(self, job_id: str) -> str:
        return f"{self.ns}:job:{job_id}"

    def _done_channel(self, job_id: str) -> str:
        return f"{self.ns}:done:{job_id}"

    @property
    def _queue_key(self) -> str:
        return f"{self.ns}:queue"

    async def enqueue(self, func_name: str, payload: bytes) -> str:
        job_id = uuid.uuid4().hex
        key = self._job_key(job_id)
        async with self.redis.pipeline(transaction=True) as p:
            p.hset(key, mapping={
                "func": func_name,
                "status": "queued",
                "payload": base64.b64encode(payload).decode(),
                "created_at": time.time(),
            })
            p.expire(key, self.ttl)
            p.lpush(self._queue_key, job_id)
            await p.execute()
        return job_id

    async def get_job(self, job_id: str) -> Optional[dict]:
        raw = await self.redis.hgetall(self._job_key(job_id))
        if not raw:
            return None
        job = {"job_id": job_id, "status": raw["status"]}
        if "result" in raw:
            job["result"] = json.loads(raw["result"])
        if "error" in raw:
            job["error"] = raw["error"]
        return job

    # ---------- worker ----------

    async def run_workers(self, n: int) -> None:
        """Run n concurrent workers. Also usable alone: asyncio.run(jq.run_workers(3))."""
        await asyncio.gather(*(self._worker() for _ in range(n)))

    async def _worker(self) -> None:
        while True:
            try:
                # Short block, then loop: redis-py's socket timeout (5s by default)
                # would otherwise break an indefinite BRPOP.
                popped = await self.redis.brpop(self._queue_key, timeout=1)
                if popped:
                    await self._run_job(popped[1])
            except asyncio.CancelledError:
                raise
            except Exception:
                log.error("worker error\n%s", traceback.format_exc())
                await asyncio.sleep(1)

    async def _run_job(self, job_id: str) -> None:
        key = self._job_key(job_id)
        func_name, payload = await self.redis.hmget(key, "func", "payload")
        if func_name is None:  # expired before it was picked up
            return
        await self.redis.hset(key, mapping={"status": "running", "started_at": time.time()})

        try:
            func = self.funcs.get(func_name)
            if func is None:
                raise LookupError(f"function {func_name} is not registered in this worker")
            kwargs = {k: _thaw(v) for k, v in pickle.loads(base64.b64decode(payload)).items()}
            if inspect.iscoroutinefunction(func):
                result = await func(**kwargs)
            else:
                result = await asyncio.to_thread(func, **kwargs)
            outcome = {"status": "done", "result": json.dumps(jsonable_encoder(result))}
        except Exception as e:
            log.error("job %s (%s) failed\n%s", job_id, func_name, traceback.format_exc())
            outcome = {"status": "failed", "error": f"{type(e).__name__}: {e}"}

        async with self.redis.pipeline(transaction=True) as p:
            p.hset(key, mapping={**outcome, "finished_at": time.time()})
            p.hdel(key, "payload")
            p.expire(key, self.ttl)
            p.publish(self._done_channel(job_id), outcome["status"])
            await p.execute()

    # ---------- endpoints ----------

    def _router(self) -> APIRouter:
        router = APIRouter(prefix=self.prefix, tags=["jobs"])

        @router.get("/{job_id}")
        async def job_status(job_id: str):
            job = await self.get_job(job_id)
            if job is None:
                raise HTTPException(404, "job not found")
            return job

        @router.websocket("/ws/{job_id}")
        async def job_ws(websocket: WebSocket, job_id: str):
            await websocket.accept()
            pubsub = self.redis.pubsub()
            try:
                # Subscribe before reading the status, so a job that finishes
                # in between is never missed.
                await pubsub.subscribe(self._done_channel(job_id))
                job = await self.get_job(job_id)
                if job is None:
                    await websocket.send_json({"job_id": job_id, "status": "not found"})
                    return
                while job["status"] not in FINISHED:
                    # Poll in short slices for the same socket-timeout reason as BRPOP.
                    await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    job = await self.get_job(job_id)
                    if job is None:  # expired while waiting
                        await websocket.send_json({"job_id": job_id, "status": "not found"})
                        return
                await websocket.send_json(job)
            except WebSocketDisconnect:
                pass
            finally:
                await pubsub.aclose()
                try:
                    await websocket.close()
                except Exception:  # client already closed after reading the result
                    pass

        return router
