import json
import queue
import struct
import sys
import threading
import unittest
from unittest.mock import patch

from auto_resume.domain import NotSentError, TransientError, UnsafeError, WriterConflictError
from auto_resume.live import LiveAdapter, LiveRpc
from auto_resume.protocol import DaemonPackageError, DesktopQueueRpc
from auto_resume.websocket import DaemonRpc, LocalWebSocket, MAX_MESSAGE


class BytesSocket:
    def __init__(self, incoming=b""):
        self.incoming = bytearray(incoming)
        self.outgoing = bytearray()

    def recv(self, count):
        part = bytes(self.incoming[:count])
        del self.incoming[:count]
        return part

    def sendall(self, data):
        self.outgoing.extend(data)


def frame(data, opcode=1, final=True):
    length = len(data)
    start = bytes([(0x80 if final else 0) | opcode])
    if length < 126:
        return start + bytes([length]) + data
    if length < 65536:
        return start + b"\x7e" + struct.pack("!H", length) + data
    return start + b"\x7f" + struct.pack("!Q", length) + data


class WebSocketTests(unittest.TestCase):
    def test_missing_local_socket_starts_official_daemon_before_connecting(self):
        from unittest.mock import Mock
        rpc = DaemonRpc()
        connection = Mock()
        with patch("auto_resume.websocket.LocalWebSocket", side_effect=[TransientError("Unavailable"), connection]) as connect, patch("auto_resume.websocket.start_daemon") as start, patch.object(rpc, "_call", return_value={}), patch.object(rpc, "_write"), patch.object(rpc, "_read"):
            rpc._start()
            self.assertEqual(start.call_count, 1)
            self.assertEqual(connect.call_count, 2)
        rpc.close()

    def test_untrusted_socket_is_not_bypassed_by_daemon_bootstrap(self):
        rpc = DaemonRpc()
        with patch("auto_resume.websocket.LocalWebSocket", side_effect=UnsafeError("Wrong owner")), patch("auto_resume.websocket.start_daemon") as start:
            with self.assertRaises(UnsafeError):
                rpc._start()
            self.assertFalse(start.called)

    def test_bundled_runtime_lists_conversations_and_reuses_native_queue_connection(self):
        server = """
import json
import sys

for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    result = {
        "initialize": {},
        "thread/list": {"data": [{"id": "test-thread", "name": "Example"}]},
        "thread/queue/list": {"data": []},
        "thread/queue/add": {"queuedSubmission": {"clientUserMessageId": "test-message"}},
    }[message["method"]]
    print(json.dumps({"id": message["id"], "result": result}), flush=True)
"""
        rpc = LiveRpc(timeout=5)
        with (patch("auto_resume.websocket.LocalWebSocket", side_effect=TransientError("Unavailable")) as connect,
              patch("auto_resume.websocket.start_daemon", side_effect=DaemonPackageError("bundled-codex")),
              patch("auto_resume.websocket.DesktopQueueRpc",
                    return_value=DesktopQueueRpc([sys.executable, "-u", "-c", server], timeout=5)) as desktop):
            try:
                self.assertEqual(LiveAdapter(rpc).recent_threads(), [{"id": "test-thread", "name": "Example"}])
                process = rpc.desktop_rpc.process
                self.assertEqual(rpc.call("thread/queue/list", {"threadId": "test-thread"}), {"data": []})
                queued = rpc.call("thread/queue/add", {"threadId": "test-thread", "clientUserMessageId": "test-message"})
                self.assertEqual(queued["queuedSubmission"]["clientUserMessageId"], "test-message")
                self.assertIs(rpc.desktop_rpc.process, process)
                connect.assert_called_once()
                desktop.assert_called_once_with(["bundled-codex", "app-server", "--listen", "stdio://"], timeout=5)
            finally:
                rpc.close()
        self.assertIsNotNone(process.poll())
        self.assertIsNone(rpc.desktop_rpc)

    def test_bundled_runtime_cannot_acquire_a_conversation_writer(self):
        rpc = DesktopQueueRpc()
        for method in ("thread/start", "thread/resume", "thread/queue/start", "turn/start", "account/login/start"):
            with self.subTest(method=method), self.assertRaises(UnsafeError):
                rpc.call(method)
        self.assertIsNone(rpc.process)

    def test_other_daemon_startup_errors_do_not_trigger_fallback(self):
        rpc = LiveRpc()
        with (patch("auto_resume.websocket.LocalWebSocket", side_effect=TransientError("Unavailable")),
              patch("auto_resume.websocket.start_daemon", side_effect=TransientError("Cannot start daemon")),
              patch("auto_resume.websocket.DesktopQueueRpc") as desktop):
            with self.assertRaisesRegex(TransientError, "Cannot start daemon"):
                rpc.call("thread/list")
            desktop.assert_not_called()

    def rejected(self, method, message, *, code=-32600):
        rpc = DaemonRpc(timeout=1)
        rpc._write = lambda payload: None
        rpc.responses.put({"id": 1, "error": {"code": code, "message": message}})
        return rpc._call(method, {"threadId": "invented-thread"})

    def test_only_exact_writer_refusal_selects_queue_route(self):
        with self.assertRaises(WriterConflictError):
            self.rejected("thread/resume", "thread invented-thread already has an active writer")
        with self.assertRaises(NotSentError) as captured:
            self.rejected("thread/resume", "Unrelated server error")
        self.assertNotIsInstance(captured.exception, WriterConflictError)

    def test_model_start_rejection_is_never_classified_as_unsent_restore(self):
        with self.assertRaises(UnsafeError) as captured:
            self.rejected("turn/start", "thread invented-thread already has an active writer")
        self.assertNotIsInstance(captured.exception, NotSentError)

    def test_only_internal_error_on_usage_read_is_retryable(self):
        with self.assertRaises(TransientError):
            self.rejected("account/rateLimits/read", "PRIVATE TOKEN", code=-32603)
        with self.assertRaises(UnsafeError):
            self.rejected("account/rateLimits/read", "Authentication required")
        with self.assertRaises(UnsafeError):
            self.rejected("thread/queue/add", "Delivery unknown", code=-32603)

    def client(self, incoming=b""):
        client = object.__new__(LocalWebSocket)
        client.sock = BytesSocket(incoming)
        client.send_lock = threading.Lock()
        return client

    def test_masked_client_frames_and_all_length_encodings(self):
        for count in (0, 1, 125, 126, 65535, 65536):
            with self.subTest(count=count):
                client = self.client()
                payload = b"x" * count
                client.send(payload)
                raw = client.sock.outgoing
                self.assertEqual(raw[0], 0x81)
                self.assertTrue(raw[1] & 0x80)
                offset = 2
                length = raw[1] & 127
                if length == 126:
                    length = struct.unpack("!H", raw[offset:offset + 2])[0]
                    offset += 2
                elif length == 127:
                    length = struct.unpack("!Q", raw[offset:offset + 8])[0]
                    offset += 8
                self.assertEqual(length, count)
                mask = raw[offset:offset + 4]
                decoded = bytes(value ^ mask[i % 4] for i, value in enumerate(raw[offset + 4:]))
                self.assertEqual(decoded, payload)

    def test_fragmented_message_with_interleaved_ping(self):
        incoming = frame(b'{"ok":', final=False) + frame(b"ping", opcode=9) + frame(b'true}', opcode=0)
        client = self.client(incoming)
        self.assertEqual(json.loads(client.receive()), {"ok": True})
        self.assertEqual(client.sock.outgoing[0], 0x8A)

    def test_server_close_is_transient_not_a_model_retry(self):
        with self.assertRaises(TransientError):
            self.client(frame(b"", opcode=8)).receive()

    def test_oversize_rejected_before_payload_allocation(self):
        raw = b"\x81\x7f" + struct.pack("!Q", MAX_MESSAGE + 1)
        with self.assertRaises(UnsafeError):
            self.client(raw).receive()

    def test_invalid_binary_masked_and_control_frames_rejected(self):
        for raw in (frame(b"bad", opcode=2), b"\x81\x80", frame(b"x" * 126, opcode=9)):
            with self.subTest(raw=raw[:3]), self.assertRaises(UnsafeError):
                self.client(raw).receive()

    def test_live_transport_has_no_billing_or_approval_calls(self):
        rpc = LiveRpc()
        for method in ("account/login/start", "account/logout", "account/rateLimitResetCredit/consume",
                       "item/permissions/requestApproval", "command/exec", "thread/start"):
            with self.subTest(method=method), self.assertRaises(UnsafeError):
                rpc.call(method)
        self.assertIsNone(rpc.connection)

    def test_failed_rpc_does_not_retry_and_connection_closes(self):
        class FakeConnection:
            def __init__(self, *_):
                self.messages = queue.Queue()
                self.sent = []
            def send(self, data):
                message = json.loads(data)
                self.sent.append(message)
                if message.get("method") == "initialize":
                    self.messages.put(json.dumps({"id": message["id"], "result": {}}))
            def receive(self):
                value = self.messages.get()
                if value is None:
                    raise TransientError("closed")
                return value
            def close(self):
                self.messages.put(None)
        with patch("auto_resume.websocket.LocalWebSocket", FakeConnection):
            rpc = DaemonRpc(timeout=0.01)
            with self.assertRaises(TransientError):
                rpc.call("account/read")
            self.assertIsNone(rpc.connection)


if __name__ == "__main__":
    unittest.main()
