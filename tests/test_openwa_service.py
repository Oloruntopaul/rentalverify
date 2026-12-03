"""Request-shape tests for outbound OpenWA messages."""

from __future__ import annotations

import base64
import unittest
from unittest.mock import Mock, patch

from app.services import openwa_service


class OpenWAServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = (
            patch.object(openwa_service, "BASE_URL", "https://wa.example.test"),
            patch.object(openwa_service, "SESSION_ID", "test-session"),
            patch.object(openwa_service, "API_KEY", "test-api-key"),
        )
        for item in self.config:
            item.start()

    def tearDown(self) -> None:
        for item in reversed(self.config):
            item.stop()

    def test_sends_base64_photo_to_openwa_image_route(self) -> None:
        response = Mock()
        response.json.return_value = {"messageId": "test-message"}
        image_bytes = b"test-image-bytes"

        with patch.object(openwa_service.requests, "post", return_value=response) as post:
            result = openwa_service.send_whatsapp_image(
                "2348012345678@c.us", image_bytes, "image/jpeg", "Property photo"
            )

        self.assertEqual(result, {"messageId": "test-message"})
        post.assert_called_once_with(
            "https://wa.example.test/api/sessions/test-session/messages/send-image",
            headers={
                "X-API-Key": "test-api-key",
                "Content-Type": "application/json",
            },
            json={
                "chatId": "2348012345678@c.us",
                "base64": base64.b64encode(image_bytes).decode("ascii"),
                "mimetype": "image/jpeg",
                "caption": "Property photo",
            },
            timeout=45,
        )
        response.raise_for_status.assert_called_once_with()

    def test_does_not_duplicate_api_path_when_configured_base_includes_it(self) -> None:
        self.assertEqual(
            openwa_service.openwa_api_base_url("https://wa.example.test/api/"),
            "https://wa.example.test/api",
        )

