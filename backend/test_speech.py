"""Run from backend/ with: python -m unittest"""

import os
import unittest
from unittest import mock

import httpx

import speech


class SynthesizeTest(unittest.TestCase):
    def synthesize(self, text, *replies):
        self.requests = []
        replies = iter(replies)

        def reply(request):
            self.requests.append(request)
            result = next(replies)
            if isinstance(result, Exception):
                raise result
            return result

        env = {"AZURE_SPEECH_KEY": "key", "AZURE_SPEECH_REGION": "eastus"}
        with (
            httpx.Client(transport=httpx.MockTransport(reply)) as client,
            mock.patch.object(speech, "client", client),
            mock.patch.object(speech, "RETRY_DELAY_SECONDS", 0),
            mock.patch.dict(os.environ, env),
        ):
            return speech.synthesize(text)

    def test_returns_the_audio(self):
        audio = self.synthesize("Hi! 3 < 5 & up", httpx.Response(200, content=b"mp3"))

        self.assertEqual(audio, b"mp3")
        request = self.requests[0]
        self.assertEqual(request.url.host, "eastus.tts.speech.microsoft.com")
        self.assertEqual(request.headers["Ocp-Apim-Subscription-Key"], "key")
        self.assertIn(
            '<voice name="en-US-AnaNeural">Hi! 3 &lt; 5 &amp; up</voice>',
            request.content.decode(),
        )

    def test_tries_once_more(self):
        for failure in (
            httpx.Response(429),
            httpx.Response(200, content=b""),
            httpx.ConnectError("down"),
        ):
            with self.subTest(failure=failure):
                audio = self.synthesize(
                    "Hi", failure, httpx.Response(200, content=b"mp3")
                )
                self.assertEqual(audio, b"mp3")

    def test_fails_after_two_attempts(self):
        with self.assertRaises(httpx.HTTPStatusError) as raised:
            self.synthesize("My secret", httpx.Response(500), httpx.Response(500))
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
