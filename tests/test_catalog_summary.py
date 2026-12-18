import unittest

from omarchy_ai.execution import catalog


class CatalogSummaryTests(unittest.TestCase):
    def test_picker_summary_keeps_later_display_capabilities(self):
        description = (
            "Design and print 3D parts, search libraries, slice models and manage print jobs. "
            "Monitor temperatures, inspect the camera and answer printer questions. "
            "Show a model on the HY300 Pro projector through Fully Kiosk."
        )
        self.assertEqual(catalog._summary({"description": description}), description)
