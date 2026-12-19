import asyncio
import unittest

from api.observability import RequestContextMiddleware


class MissingHeadersTest(unittest.TestCase):
    def test_start_message_without_headers_key(self):
        sent = []

        async def app(scope, receive, send):
            # 'headers' is optional per the ASGI spec
            await send({"type": "http.response.start", "status": 204})
            await send({"type": "http.response.body", "body": b""})

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        mw = RequestContextMiddleware(app)
        scope = {"type": "http", "method": "GET", "path": "/x", "headers": []}
        asyncio.run(mw(scope, receive, send))
        self.assertEqual(sent[0]["status"], 204)
        names = [k for k, _ in sent[0]["headers"]]
        self.assertIn(b"x-request-id", names)


if __name__ == "__main__":
    unittest.main()
