import pathlib
import sys

cur = pathlib.Path(__file__).resolve().parent
sys.path.append("{}/".format(cur.parent))
sys.path.append("{}/test".format(cur.parent))

import asyncio
import os

from fastapi import APIRouter, Form

from jq.redis_queue import JobQueue
from func import long_task

router = APIRouter(
    prefix="/api-async",
    tags=["async"],
)

jq = JobQueue(
    os.getenv("REDIS_URL", "redis://localhost:6379/0"),
    workers=int(os.getenv("JQ_WORKERS", "3")),
)


# long_task is `async` but blocks (time.sleep), so run it on its own loop in a
# worker thread, as the old Queuer did, instead of on the shared event loop.
@router.post("/submit-task/")
@jq.queued
def submit_task(data: str = Form(...)) -> dict:
    return asyncio.run(long_task({"data": data}))


# Adds GET /api-async/jobs/{job_id} and WS /api-async/jobs/ws/{job_id};
# the workers start with the app once app.py includes this router.
jq.init_app(router)
