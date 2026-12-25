"""Smoke tests for Step 4.1 minimal Twilio Conversation Relay echo app."""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health():
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


def test_twiml_uses_forwarded_host():
    res = client.post("/twiml", headers={"x-forwarded-host": "demo.trycloudflare.com"})
    assert res.status_code == 200
    assert "application/xml" in res.headers["content-type"]
    assert 'url="wss://demo.trycloudflare.com/ws"' in res.text
    assert "<ConversationRelay" in res.text


def test_websocket_echo_dtmf_and_goodbye():
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "setup", "callSid": "CA123"})
        ws.send_json({"type": "prompt", "voicePrompt": "Testing one two three"})
        reply = ws.receive_json()
        assert reply["type"] == "text"
        assert "Testing one two three" in reply["token"]
        assert reply["last"] is True

        ws.send_json({"type": "dtmf", "digit": "5"})
        dtmf_reply = ws.receive_json()
        assert dtmf_reply == {"type": "text", "token": "You pressed 5.", "last": True}

        ws.send_json({"type": "prompt", "voicePrompt": "Goodbye"})
        bye = ws.receive_json()
        assert bye["type"] == "text"
        end = ws.receive_json()
        assert end == {"type": "end"}
