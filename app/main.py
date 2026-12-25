"""Step 4.1 — Minimal Twilio Conversation Relay 'Hello World' Echo Server."""

import json
import logging
import os
from html import escape

from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("claimconnect.step4_1")

app = FastAPI(title="ClaimConnect Voice Agent", version="0.1.0-step4.1")

WELCOME_GREETING = (
    "Hi, this is Sarah with ClaimConnect A I. "
    "Your live phone connection is working! Say anything and I will repeat it back."
)


def _public_ws_url(request: Request) -> str:
    domain = os.getenv("PUBLIC_DOMAIN", "").strip()
    if domain:
        domain = domain.replace("https://", "").replace("http://", "").rstrip("/")
    else:
        domain = (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or "localhost:8000"
        )
    return f"wss://{domain}/ws"


@app.get("/health")
async def health():
    return {"status": "ok", "step": "4.1-conversation-relay-echo"}


@app.post("/twiml")
@app.get("/twiml")
async def twiml(request: Request):
    ws_url = _public_ws_url(request)
    logger.info("Serving TwiML -> %s", ws_url)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Connect>\n"
        f'    <ConversationRelay url="{escape(ws_url)}" '
        f'welcomeGreeting="{escape(WELCOME_GREETING)}" '
        'dtmfDetection="true" interruptible="true" />\n'
        "  </Connect>\n"
        "</Response>"
    )
    return Response(content=xml, media_type="application/xml")


@app.websocket("/ws")
async def conversation_relay_ws(ws: WebSocket):
    await ws.accept()
    call_sid = "unknown"
    logger.info("ConversationRelay WebSocket connected")

    try:
        while True:
            raw = await ws.receive_text()
            event = json.loads(raw)
            event_type = event.get("type")

            if event_type == "setup":
                call_sid = event.get("callSid", "unknown")
                logger.info("Call setup | callSid=%s", call_sid)

            elif event_type == "prompt":
                voice_prompt = (event.get("voicePrompt") or "").strip()
                logger.info("Caller spoke | callSid=%s | text=%r", call_sid, voice_prompt)
                if not voice_prompt:
                    continue

                lower = voice_prompt.lower()
                if any(word in lower for word in ("goodbye", "bye", "hang up")):
                    await ws.send_text(
                        json.dumps(
                            {
                                "type": "text",
                                "token": "Thanks for testing ClaimConnect A I. Goodbye!",
                                "last": True,
                            }
                        )
                    )
                    await ws.send_text(json.dumps({"type": "end"}))
                    continue

                await ws.send_text(
                    json.dumps(
                        {
                            "type": "text",
                            "token": f"I heard you say: {voice_prompt}. Say goodbye whenever you want to hang up.",
                            "last": True,
                        }
                    )
                )

            elif event_type == "interrupt":
                logger.info(
                    "Caller interrupted | callSid=%s | heard=%r",
                    call_sid,
                    event.get("utteranceUntilInterrupt"),
                )

            elif event_type == "dtmf":
                digit = event.get("digit", "")
                logger.info("Caller pressed DTMF | callSid=%s | digit=%s", call_sid, digit)
                await ws.send_text(
                    json.dumps(
                        {
                            "type": "text",
                            "token": f"You pressed {digit}.",
                            "last": True,
                        }
                    )
                )

            else:
                logger.info("Other event | callSid=%s | type=%s", call_sid, event_type)

    except WebSocketDisconnect:
        logger.info("Call disconnected | callSid=%s", call_sid)
