from __future__ import annotations

import unittest

from mangabot.command_rights import autocomplete_managed_command_names, normalize_managed_command_name


class CommandRightsTests(unittest.TestCase):
    def test_normalize_managed_command_name_supports_aliases(self) -> None:
        self.assertEqual(normalize_managed_command_name("add"), "add-manga")
        self.assertEqual(normalize_managed_command_name(" remove-manga "), "remove-manga")

    def test_normalize_managed_command_name_rejects_unknown_command(self) -> None:
        with self.assertRaisesRegex(ValueError, "Supported commands"):
            normalize_managed_command_name("publish")

    def test_autocomplete_managed_command_names_filters_results(self) -> None:
        choices = autocomplete_managed_command_names("add")
        self.assertIn("add-manga", [choice.value for choice in choices])
        self.assertIn("add-tag", [choice.value for choice in choices])
