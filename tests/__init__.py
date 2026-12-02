import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class EnglishUiTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.ui_settings = Path(directory) / "ui.json"
        self.enterContext(patch("ui.SETTINGS_PATH", self.ui_settings))
