from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from ecoute import cli


class TestMemoireWhisper(unittest.TestCase):
    def test_transcrire_vide_cache_sans_decharger_modele(self):
        class FakeHolder:
            model = object()
            model_path = "mlx-community/whisper-large-v3-turbo"

        cleared = []
        fake_mx = types.SimpleNamespace(clear_cache=lambda: cleared.append("cleared"))
        fake_mlx = types.SimpleNamespace(core=fake_mx)
        fake_transcribe_mod = types.SimpleNamespace(ModelHolder=FakeHolder)
        fake_mlx_whisper = types.SimpleNamespace(
            transcribe=lambda *a, **kw: {
                "segments": [{"text": "bonjour", "no_speech_prob": 0.0, "avg_logprob": -0.1}]
            }
        )

        with patch.dict(
            sys.modules,
            {
                "mlx": fake_mlx,
                "mlx.core": fake_mx,
                "mlx_whisper": fake_mlx_whisper,
                "mlx_whisper.transcribe": fake_transcribe_mod,
            },
        ):
            res = cli.transcrire(Path("/tmp/fake.wav"))

        self.assertEqual(res, "bonjour")
        self.assertIsNotNone(FakeHolder.model)
        self.assertEqual(FakeHolder.model_path, "mlx-community/whisper-large-v3-turbo")
        self.assertEqual(cleared, ["cleared"])

    def test_transcrire_audio_decharge_modele_et_vide_cache_meme_sur_erreur(self):
        class FakeHolder:
            model = object()
            model_path = "mlx-community/whisper-large-v3-mlx"

        cleared = []
        fake_mx = types.SimpleNamespace(clear_cache=lambda: cleared.append("cleared"))
        fake_mlx = types.SimpleNamespace(core=fake_mx)
        fake_transcribe_mod = types.SimpleNamespace(ModelHolder=FakeHolder)

        def boom(*a, **kw):
            raise RuntimeError("boom")

        fake_mlx_whisper = types.SimpleNamespace(transcribe=boom)

        with patch.dict(
            sys.modules,
            {
                "mlx": fake_mlx,
                "mlx.core": fake_mx,
                "mlx_whisper": fake_mlx_whisper,
                "mlx_whisper.transcribe": fake_transcribe_mod,
            },
        ):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                cli.transcrire_audio(Path("/tmp/fake.wav"))

        self.assertIsNone(FakeHolder.model)
        self.assertIsNone(FakeHolder.model_path)
        self.assertGreaterEqual(len(cleared), 1)


if __name__ == "__main__":
    unittest.main()
