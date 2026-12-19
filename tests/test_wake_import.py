"""Importing the wake-word module (voice/wake.py) leaves openwakeword's
verifier trainer, and the scikit-learn and scipy it needs, unloaded: they
were 4-5 s of every daemon start. A fresh interpreter, so modules other
tests loaded do not count."""

import subprocess
import sys
import unittest

PROBE = """
import sys
from omarchy_ai.voice import wake
import openwakeword
from openwakeword.custom_verifier_model import train_custom_verifier
print(sorted(m for m in ("sklearn", "scipy") if m in sys.modules))
print(callable(train_custom_verifier), openwakeword.Model is wake.Model)
"""


class WakeImportTests(unittest.TestCase):
    def test_the_verifier_trainer_is_not_imported_with_the_wake_word(self):
        result = subprocess.run(
            [sys.executable, "-c", PROBE],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        self.assertEqual(result.stdout.split("\n")[:2], ["[]", "True True"])
