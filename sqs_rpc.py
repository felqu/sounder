"""SQS request/reply transport. The S3 key namespace is derived from the correlation ID."""

import json
import logging
import os
import time
from contextlib import closing, contextmanager
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from threading import Event, Thread
from uuid import UUID

from billing import InputError
from bot_media import run_job

PREFIX = "voice-rpc"
MAX_OUTPUT = 50 * 1024 * 1024


def correlation(value):
    if UUID(value).hex != value:
        raise ValueError("Invalid correlation ID")
    return value


class SqsRpc:
    def __init__(self):
        import boto3
        from botocore.config import Config

        self.requests = os.environ["SQS_REQUEST_URL"]
        self.replies = os.environ["SQS_REPLY_URL"]
        if self.requests == self.replies or not all(url.startswith("https://") for url in (self.requests, self.replies)):
            raise ValueError("Укажите разные HTTPS URL для двух очередей SQS.")
        self.bucket = os.environ["S3_BUCKET"]
        cfg = Config(connect_timeout=5, read_timeout=30, retries={"mode": "standard", "total_max_attempts": 3})
        self.sqs = boto3.client("sqs", config=cfg)
        self.s3 = boto3.client("s3", config=cfg)

    def put(self, job_id, folder):
        for name in ("source", "sample"):
            path = folder / name
            if path.exists():
                with path.open("rb") as body:
                    self.s3.put_object(Bucket=self.bucket, Key=f"{PREFIX}/{job_id}/{name}", Body=body)

    def submit(self, job):
        body = {key: job[key] for key in ("id", "service", "max_ms", "voice", "deadline")}
        self.send(self.requests, body)

    def send(self, queue, body):
        self.sqs.send_message(QueueUrl=queue, MessageBody=json.dumps(body))

    def receive(self, queue, wait=20):
        result = self.sqs.receive_message(QueueUrl=queue, WaitTimeSeconds=wait, VisibilityTimeout=120,
                                          MaxNumberOfMessages=1)
        return result.get("Messages", [])

    def ack(self, queue, message):
        self.sqs.delete_message(QueueUrl=queue, ReceiptHandle=message["ReceiptHandle"])

    def cleanup(self, job_id):
        for name in ("source", "sample", "result"):
            self.s3.delete_object(Bucket=self.bucket, Key=f"{PREFIX}/{job_id}/{name}")

    def result(self, job_id, destination):
        obj = self.s3.get_object(Bucket=self.bucket, Key=f"{PREFIX}/{job_id}/result")

        with closing(obj["Body"]) as body:
            if obj["Metadata"]["status"] == "error":
                raise InputError(body.read(2048).decode())
            if obj["ContentLength"] > MAX_OUTPUT:
                raise InputError("Результат больше 50 МБ. Разделите материал на части.")
            with destination.open("wb") as target:
                copyfileobj(body, target)
        return int(obj["Metadata"]["duration-ms"])

    @contextmanager
    def lease(self, message):
        stop = Event()

        def renew():
            while not stop.wait(45):
                try:
                    self.sqs.change_message_visibility(QueueUrl=self.requests,
                        ReceiptHandle=message["ReceiptHandle"], VisibilityTimeout=120)
                except Exception:
                    logging.exception("Could not extend request visibility")

        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    def produce(self, job, folder):
        from botocore.exceptions import ClientError

        job_id = job["id"]
        key = f"{PREFIX}/{job_id}/result"
        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True  # Published before a previous worker lost its SQS receipt.
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise

        names = ("source", "sample") if job["service"] == "clone" else ("source",)
        for name in names:
            try:
                self.s3.download_file(self.bucket, f"{PREFIX}/{job_id}/{name}", str(folder / name))
            except ClientError as exc:
                if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                    # The bot removes inputs only after consuming the reply or expiring the job.
                    return False
                raise
        try:
            path, ms = run_job(job, folder)
            if path.stat().st_size > MAX_OUTPUT:
                raise InputError("Результат больше 50 МБ. Разделите материал на части.")
            metadata = {"status": "ok", "duration-ms": str(ms)}
        except Exception as exc:
            if not isinstance(exc, InputError):
                logging.exception("Inference failed for %s", job_id)
            path = folder / "error.txt"
            path.write_text(str(exc) if isinstance(exc, InputError) else "Ошибка обработки модели.", encoding="utf-8")
            metadata = {"status": "error"}
        if time.time() >= job["deadline"]:
            return False
        try:
            with path.open("rb") as data:
                self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, Metadata=metadata, IfNoneMatch="*")
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
        return True

    def work(self, message):
        job = json.loads(message["Body"])
        job_id = correlation(job["id"])
        if time.time() < job["deadline"]:
            with self.lease(message), TemporaryDirectory(prefix="voice-worker-") as tmp:
                if self.produce(job, Path(tmp)):
                    self.send(self.replies, {"id": job_id})
        self.ack(self.requests, message)


def main():
    from dotenv import load_dotenv
    from model_runtime import check_cuda, cuda_requested
    from voice import PROJECT

    load_dotenv(PROJECT / ".env")
    logging.basicConfig(level=logging.INFO)
    if cuda_requested():
        check_cuda()
    rpc = SqsRpc()
    while True:
        try:
            for message in rpc.receive(rpc.requests):
                rpc.work(message)
        except Exception:
            logging.exception("Ошибка обработки SQS. Сообщение останется доступно для повтора.")
            time.sleep(2)


if __name__ == "__main__":
    main()
