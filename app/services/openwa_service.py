
"""Send WhatsApp messages through OpenWA."""

import base64
import os
import requests

from dotenv import load_dotenv

load_dotenv()

BASE_URL = os.getenv("OPENWA_BASE_URL", "").rstrip("/")
SESSION_ID = os.getenv("OPENWA_SESSION_ID", "")
API_KEY = os.getenv("OPENWA_API_KEY", "")


def openwa_api_base_url(base_url: str) -> str:
    """Return the OpenWA API root for a configured server URL."""
    base_url = (base_url or "").rstrip("/")
    if base_url and not base_url.endswith("/api"):
        base_url += "/api"
    return base_url


def send_whatsapp_message(chat_id: str, message: str) -> dict:
    """Send a text message to a WhatsApp chat through OpenWA."""

    if not BASE_URL or not SESSION_ID or not API_KEY:
        raise RuntimeError("OpenWA configuration is incomplete.")

    if not chat_id or not message.strip():
        raise ValueError("Recipient and message are required.")

    url = (
        f"{openwa_api_base_url(BASE_URL)}/sessions/{SESSION_ID}"
        "/messages/send-text"
    )

    headers = {
        "X-API-Key": API_KEY,
        "Content-Type": "application/json",
    }

    payload = {
        "chatId": chat_id,
        "text": message,
    }

    response = requests.post(
        url,
        headers=headers,
        json=payload,
        timeout=30,
    )

    response.raise_for_status()
    return response.json()


def send_whatsapp_image(chat_id: str, image_bytes: bytes, mime_type: str, caption: str) -> dict:
    """Send one base64-backed image using OpenWA's documented send-image route."""
    if not BASE_URL or not SESSION_ID or not API_KEY:
        raise RuntimeError("OpenWA configuration is incomplete.")
    if not chat_id or not image_bytes or mime_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise ValueError("A valid recipient and property image are required.")
    response = requests.post(
        f"{openwa_api_base_url(BASE_URL)}/sessions/{SESSION_ID}/messages/send-image",
        headers={"X-API-Key": API_KEY, "Content-Type": "application/json"},
        json={"chatId": chat_id, "base64": base64.b64encode(image_bytes).decode("ascii"), "mimetype": mime_type, "caption": caption[:1024]},
        timeout=45,
    )
    response.raise_for_status()
    return response.json()
