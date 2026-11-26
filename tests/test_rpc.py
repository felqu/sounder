import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from billing import InputError, Store
from sqs_rpc import SqsRpc
from telegram_bot import VoiceBot

try:
    from moto import mock_aws
except ImportError:
    mock_aws = None


@unittest.skipUnless(mock_aws, "Install moto[s3,sqs] for AWS integration tests")
class RequestReply(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(os.environ, AWS_DEFAULT_REGION="us-east-1", AWS_ACCESS_KEY_ID="testing",
                         AWS_SECRET_ACCESS_KEY="testing", S3_BUCKET="test-voice-rpc")
        env.start()
        self.addCleanup(env.stop)
        aws = mock_aws()
        aws.start()
        self.addCleanup(aws.stop)
        import boto3
        sqs = boto3.client("sqs")
        os.environ["SQS_REQUEST_URL"] = sqs.create_queue(QueueName="requests")["QueueUrl"]
        os.environ["SQS_REPLY_URL"] = sqs.create_queue(QueueName="replies")["QueueUrl"]
        self.rpc = SqsRpc()
        self.rpc.s3.create_bucket(Bucket=self.rpc.bucket)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "db")
        self.app = SimpleNamespace(bot=AsyncMock())
        self.client = VoiceBot(self.store, None, self.rpc, 12000, 60)

    async def stage(self):
        message = SimpleNamespace(chat_id=123, message_id=5, text="Привет", reply_text=AsyncMock(),
                                  voice=None, audio=None, video=None, document=None)

        def capture(task, update):
            self.processing = task

        context = SimpleNamespace(application=SimpleNamespace(create_task=capture), bot=SimpleNamespace(id=9))
        await self.client.receive(SimpleNamespace(message=message), context)
        await self.processing
        return self.store.pending()[0]

    async def test_recovery_duplicate_requests_replies_and_delivery(self):
        job = await self.stage()
        self.assertEqual(job["state"], "queued")
        # A fresh bot process owns the persisted outbox and receives the response.
        self.client = VoiceBot(Store(self.store.path), None, self.rpc, 12000, 60)
        await self.client.dispatch_pending(self.app)
        self.rpc.submit(job)

        def infer(request, folder):
            self.assertEqual(request["voice"], "vivian")
            self.assertEqual((folder / "source").read_text(), "Привет")
            path = folder / "speech.mp3"
            path.write_bytes(b"audio")
            return path, 29001

        with patch("sqs_rpc.run_job", side_effect=infer) as inference:
            for _ in range(2):
                self.rpc.work(self.rpc.receive(self.rpc.requests, 0)[0])
            inference.assert_called_once()
        for _ in range(2):
            reply = self.rpc.receive(self.rpc.replies, 0)[0]
            self.assertEqual(json.loads(reply["Body"]), {"id": job["id"]})
            await self.client.handle_reply(self.app, reply)
        self.assertEqual(self.store.remaining_today(123)["speech"], 1)
        self.app.bot.send_audio.assert_awaited_once()
        self.assertEqual(self.store.lookup(job["id"])["state"], "done")
        self.assertEqual(self.rpc.s3.list_objects_v2(Bucket=self.rpc.bucket)["KeyCount"], 0)
        self.rpc.submit(job)
        self.rpc.work(self.rpc.receive(self.rpc.requests, 0)[0])
        self.assertEqual(self.rpc.receive(self.rpc.replies, 0), [])

    async def test_transient_delivery_failure_retries_without_double_counting(self):
        from telegram.error import NetworkError

        job = await self.stage()
        await self.client.dispatch_pending(self.app)
        def infer(request, folder):
            return folder / "source", 1000

        with patch("sqs_rpc.run_job", side_effect=infer):
            self.rpc.work(self.rpc.receive(self.rpc.requests, 0)[0])
        reply = self.rpc.receive(self.rpc.replies, 0)[0]
        self.app.bot.send_audio.side_effect = NetworkError("offline")
        with self.assertRaises(NetworkError):
            await self.client.handle_reply(self.app, reply)
        self.assertEqual(self.store.remaining_today(123)["speech"], 2)
        self.assertEqual(self.store.lookup(job["id"])["state"], "sent")
        self.rpc.sqs.change_message_visibility(QueueUrl=self.rpc.replies,
                                               ReceiptHandle=reply["ReceiptHandle"], VisibilityTimeout=0)
        self.app.bot.send_audio.side_effect = None
        await self.client.handle_reply(self.app, self.rpc.receive(self.rpc.replies, 0)[0])
        self.assertEqual(self.store.remaining_today(123)["speech"], 1)

    async def test_model_error(self):
        job = await self.stage()
        await self.client.dispatch_pending(self.app)
        with patch("sqs_rpc.run_job", side_effect=InputError("Слишком длинная запись")):
            self.rpc.work(self.rpc.receive(self.rpc.requests, 0)[0])
        await self.client.handle_reply(self.app, self.rpc.receive(self.rpc.replies, 0)[0])
        self.assertEqual(self.store.lookup(job["id"])["state"], "failed")
        self.assertEqual(self.store.remaining_today(123)["speech"], 2)
        self.app.bot.send_message.assert_awaited_once_with(123, "Слишком длинная запись")

    async def test_timeout_without_worker(self):
        job = await self.stage()
        await self.client.dispatch_pending(self.app)
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET deadline=0")
        await self.client.dispatch_pending(self.app)
        self.assertEqual(self.store.lookup(job["id"])["state"], "failed")
        self.assertEqual(self.store.remaining_today(123)["speech"], 2)
        self.assertEqual(self.rpc.s3.list_objects_v2(Bucket=self.rpc.bucket)["KeyCount"], 0)
