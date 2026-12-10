import base64
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
ZHUZHU_DIR = APP_DIR / "zhuzhu"
for p in (str(APP_DIR), str(ZHUZHU_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import generate_vertex
from image_gen import ImageGenerator


def _make_jpeg_bytes(size=(64, 80), color=(120, 80, 160)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


class TestVertexBanana3Provider(unittest.TestCase):
    def test_aspect_ratio_resolution(self):
        self.assertEqual(generate_vertex.resolve_aspect_ratio("1536x2048"), "3:4")
        self.assertEqual(generate_vertex.resolve_aspect_ratio("1024x1024"), "1:1")
        self.assertEqual(generate_vertex.resolve_aspect_ratio("2048x1536"), "4:3")
        self.assertEqual(generate_vertex.resolve_aspect_ratio("16:9"), "16:9")
        self.assertEqual(generate_vertex.resolve_aspect_ratio(""), "3:4")

    def test_generate_image_bytes_sends_ordered_references_and_decodes_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            ref1 = Path(tmp) / "outfit.jpg"
            ref2 = Path(tmp) / "face.jpg"
            ref1.write_bytes(_make_jpeg_bytes((120, 160), (200, 100, 100)))
            ref2.write_bytes(_make_jpeg_bytes((100, 100), (100, 200, 100)))
            out_bytes = _make_jpeg_bytes((1752, 2336), (50, 50, 200))

            fake_resp = mock.MagicMock()
            fake_resp.status_code = 200
            fake_resp.json.return_value = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "inlineData": {
                                        "mimeType": "image/jpeg",
                                        "data": base64.b64encode(out_bytes).decode("ascii"),
                                    }
                                }
                            ]
                        }
                    }
                ]
            }

            info = {}
            with mock.patch.object(generate_vertex, "get_access_token", return_value="fake-token"), mock.patch.object(
                generate_vertex.requests, "post", return_value=fake_resp
            ) as post_mock:
                raw, elapsed, ext = generate_vertex.generate_image_bytes(
                    "test scene",
                    size="1536x2048",
                    image_size="2K",
                    ref_image=str(ref1),
                    ref_images=[str(ref1), str(ref2)],
                    project_id="proj-123",
                    model="gemini-nano-banana-3",
                    request_info=info,
                )

            self.assertEqual(raw, out_bytes)
            self.assertEqual(ext, ".jpg")
            self.assertEqual(info["model_name"], "gemini-nano-banana-3")
            self.assertEqual(info["image_size"], "2K")
            self.assertEqual(info["aspect_ratio"], "3:4")
            self.assertEqual(info["reference_count"], 2)
            self.assertEqual(info["resolved_size"], "1752x2336")

            sent_payload = post_mock.call_args.kwargs["json"]
            parts = sent_payload["contents"][0]["parts"]
            self.assertEqual(len(parts), 3)
            self.assertIn("inlineData", parts[0])
            self.assertIn("inlineData", parts[1])
            self.assertEqual(parts[2]["text"], "test scene")
            self.assertEqual(sent_payload["generationConfig"]["imageConfig"]["imageSize"], "2K")

    def test_image_generator_fallback_marker_and_effective_engine(self):
        trans = ImageGenerator._fallback_transition("Vertex AI Nano Banana 3 failed, falling back to GPT Image")
        self.assertEqual(trans, ("vertex", "gptimage"))


if __name__ == "__main__":
    unittest.main()
