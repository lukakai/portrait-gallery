"""GPT outfit+identity requests: identity prep and role text (offline, no network)."""
import hashlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

APP = Path(__file__).resolve().parents[1] / "app"
for p in (str(APP), str(APP / "zhuzhu")):
    if p not in sys.path:
        sys.path.insert(0, p)

import generate as generate_module  # noqa: E402
import generate_gptimage as gpt  # noqa: E402
from settings import XIAOHONGSHU_OUTFIT_REFERENCE_MARKER as MARKER  # noqa: E402


class _Stop(Exception):
    pass


def png(path: Path, size) -> str:
    Image.new("RGB", size, "white").save(path)
    return str(path)


class GptIdentityReferenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.outfit = png(root / "outfit.png", (1080, 1440))
        self.face = png(root / "face.png", (512, 512))

    def capture(self, prompt, refs, precise_edit=False):
        captured = {}

        def fake_post(endpoint, **kwargs):
            captured["files"] = kwargs.get("files") or []
            captured["prompt"] = (kwargs.get("data") or {}).get("prompt", "")
            raise _Stop()

        with patch.object(gpt.REQUEST_SESSION, "post", side_effect=fake_post):
            gpt._generate_via_images_api(prompt, refs[0], "1536x2048", "https://img.test/v1",
                                         precise_edit=precise_edit, ref_images=refs, api_key="k", max_attempts=1)
        sizes = [Image.open(io.BytesIO(item[1][1])).size for item in captured.get("files", [])]
        names = [item[1][0] for item in captured.get("files", [])]
        return sizes, names, captured.get("prompt", "")

    def test_outfit_identity_request_keeps_order_and_enlarges_only_identity(self):
        before = hashlib.sha256(Path(self.face).read_bytes()).hexdigest()
        sizes, names, prompt = self.capture(f"scene {MARKER} roles", [self.outfit, self.face])
        self.assertEqual(["reference_1.png", "reference_2.png"], names)          # outfit first, identity second
        m = gpt.IMG2IMG_MAX_SIZE
        self.assertEqual((round(1080 * m / 1440), m), sizes[0])                  # Image 1 keeps the configured limit
        self.assertEqual((1024, 1024), sizes[1])                                 # identity ~1024, aspect kept
        self.assertEqual(before, hashlib.sha256(Path(self.face).read_bytes()).hexdigest())  # original untouched
        self.assertIn("replace her face completely", prompt)
        self.assertIn("Image 2 is the sole and authoritative facial identity source", prompt)
        self.assertNotIn("hairstyle styling", prompt)

    def test_other_requests_are_unchanged(self):
        m = min(512, gpt.IMG2IMG_MAX_SIZE)
        self.assertEqual((m, m), self.capture("scene", [self.outfit, self.face])[0][1])                # normal multi-ref
        self.assertEqual((m, m), self.capture(f"scene {MARKER}", [self.outfit, self.face], True)[0][1])  # precision edit
        self.assertEqual([(m, m)], self.capture(f"scene {MARKER}", [self.face])[0])                   # single image

    def test_upscale_preserves_aspect_and_never_exceeds_max(self):
        img = gpt._upscale_identity_image(Image.new("RGB", (400, 600)), 1024)
        self.assertEqual(1024, max(img.size))
        self.assertAlmostEqual(400 / 600, img.width / img.height, places=2)
        self.assertEqual((2000, 1000), gpt._upscale_identity_image(Image.new("RGB", (2000, 1000)), 1024).size)
        self.assertEqual(0, gpt._identity_upscale_target(0, True))
        self.assertEqual(0, gpt._identity_upscale_target(1, False))
        self.assertEqual(1024, gpt._identity_upscale_target(1, True))  # independent of img2img_max_size

    def test_role_text_makes_image_2_the_face_and_hairline_source(self):
        roles = generate_module.XIAOHONGSHU_GPT_REFERENCE_ROLES
        self.assertIn("Image 1 (Picture 1) is only a mannequin", roles)
        self.assertIn("face shape, eyes, eyebrows, nose, mouth, jaw and hairline come only from Image 2", roles)
        self.assertIn("styling only and must not override Image 2's face or hairline", roles)
        self.assertNotIn("styling, hairstyle, pose", roles)  # old contradiction removed
        # Qwen fallback still strips the GPT role block before adding its own.
        stripped = generate_module._strip_gpt_reference_roles(f"scene text {MARKER} {roles} tail")
        self.assertEqual("scene text tail", stripped)


if __name__ == "__main__":
    unittest.main()
