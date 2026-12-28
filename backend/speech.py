"""Nova's voice: text to speech with Azure Speech."""

import os
import time
from xml.sax.saxutils import escape

import httpx

# A child's voice, because Nova is an eight year old.
VOICE = "en-US-AnaNeural"
MAX_ATTEMPTS = 2
# Azure answers 429 during bursts, so an immediate retry would fail too.
RETRY_DELAY_SECONDS = 0.5

# On failure the frontend shows the text without audio, so a stalled request must
# not keep Nova's line hidden for long.
client = httpx.Client(timeout=10)


def synthesize(text: str) -> bytes:
    """Return the text spoken by Nova, as MP3."""
    region = os.environ["AZURE_SPEECH_REGION"]
    ssml = (
        '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="en-US">'
        f'<voice name="{VOICE}">{escape(text)}</voice></speak>'
    )
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client.post(
                f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1",
                content=ssml.encode(),
                headers={
                    "Ocp-Apim-Subscription-Key": os.environ["AZURE_SPEECH_KEY"].strip(),
                    "Content-Type": "application/ssml+xml",
                    "X-Microsoft-OutputFormat": "audio-24khz-96kbitrate-mono-mp3",
                    "User-Agent": "tts",
                },
            )
            response.raise_for_status()
            if not response.content:
                raise httpx.DecodingError("Speech response is empty")
            return response.content
        except httpx.HTTPError:
            if attempt == MAX_ATTEMPTS:
                raise
            time.sleep(RETRY_DELAY_SECONDS)
