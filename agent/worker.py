"""
THE WORKER: the process that actually runs workflows and activities.

Temporal server = the durable memory (stores every event).
Worker          = the muscle (runs the code). You can kill it at any time;
                  when it comes back it asks Temporal "what was I doing?" and continues.

    docker compose kill incident-worker      # crash it mid-investigation
    docker compose start incident-worker     # it resumes where it stopped
"""
import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor

from temporalio.client import Client
from temporalio.worker import Worker

from activities import ALL_ACTIVITIES
from workflows import IncidentWorkflow

TEMPORAL_ADDRESS = os.getenv("TEMPORAL_ADDRESS", "temporal:7233")
TASK_QUEUE = "incidents"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


async def connect() -> Client:
    for attempt in range(30):  # Temporal may still be starting
        try:
            return await Client.connect(TEMPORAL_ADDRESS)
        except Exception as e:  # noqa: BLE001
            logging.info("waiting for Temporal at %s (%s)", TEMPORAL_ADDRESS, type(e).__name__)
            await asyncio.sleep(2)
    raise RuntimeError("could not connect to Temporal")


async def main() -> None:
    client = await connect()
    worker = Worker(client, task_queue=TASK_QUEUE, workflows=[IncidentWorkflow], activities=ALL_ACTIVITIES,
                    activity_executor=ThreadPoolExecutor(max_workers=10))  # our activities are normal (sync) code
    logging.info("worker started, listening on task queue %r", TASK_QUEUE)
    await worker.run()


if __name__ == "__main__":
    asyncio.run(main())