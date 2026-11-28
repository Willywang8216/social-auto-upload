"""One resolver decides an account's audience language.

``routing_audit`` used to read ``accounts.config_json.audience_language`` raw
while ``publish_services._account_audience_language`` fell back to the profile
default. Accounts with no explicit value were audited against an empty token
set - and ``routing_audit.accepts`` treats empty as "never filtered" - so the
zh/en isolation rule was audited as passing on exactly the accounts that had
no rule. These tests pin the resolution order both sides now share.
"""

from __future__ import annotations

import unittest

from myUtils import content_language


class AudienceLanguageResolutionTests(unittest.TestCase):
    def test_explicit_account_value_wins(self) -> None:
        self.assertEqual(
            content_language.audience_language(
                {"audience_language": "zh-Hant"},
                profile_settings={"default_language": "en"},
                profile_default_language="en",
            ),
            "zh-Hant",
        )

    def test_camel_case_key_is_honoured(self) -> None:
        self.assertEqual(
            content_language.audience_language(
                {"audienceLanguage": "en"}, profile_default_language="zh-Hant"
            ),
            "en",
        )

    def test_profile_settings_default_is_the_fallback(self) -> None:
        self.assertEqual(
            content_language.audience_language(
                {},
                profile_settings={"default_language": "zh-Hant"},
                profile_default_language="en",
            ),
            "zh-Hant",
        )

    def test_profile_column_is_the_last_fallback(self) -> None:
        self.assertEqual(
            content_language.audience_language(
                {}, profile_settings={}, profile_default_language="zh-Hant"
            ),
            "zh-Hant",
        )

    def test_bilingual_account_may_declare_both(self) -> None:
        # A shared account that really serves both languages says so itself;
        # the resolver must not collapse it to the profile default.
        self.assertEqual(
            content_language.audience_language(
                {"audience_language": "en,zh-Hant"}, profile_default_language="en"
            ),
            "en,zh-Hant",
        )

    def test_nothing_configured_is_empty_not_a_guess(self) -> None:
        self.assertEqual(content_language.audience_language({}), "")
        self.assertEqual(content_language.audience_language(None), "")
        self.assertEqual(
            content_language.audience_language(
                {"audience_language": "   "},
                profile_settings={"default_language": "  "},
                profile_default_language=None,
            ),
            "",
        )

    def test_blank_explicit_value_does_not_mask_the_fallback(self) -> None:
        self.assertEqual(
            content_language.audience_language(
                {"audience_language": ""}, profile_default_language="en"
            ),
            "en",
        )


class AcceptsContractTests(unittest.TestCase):
    """The token matching the audit applies on top of the resolved value."""

    def test_unclassified_account_is_never_filtered(self) -> None:
        from myUtils import routing_audit

        self.assertTrue(routing_audit.accepts("zh", routing_audit._account_tokens("")))

    def test_language_prefixes_match(self) -> None:
        from myUtils import routing_audit

        tokens = routing_audit._account_tokens("zh-Hant,en")
        self.assertTrue(routing_audit.accepts("zh", tokens))
        self.assertTrue(routing_audit.accepts("en", tokens))

    def test_single_language_account_rejects_the_other(self) -> None:
        from myUtils import routing_audit

        tokens = routing_audit._account_tokens("zh-Hant")
        self.assertFalse(routing_audit.accepts("en", tokens))


if __name__ == "__main__":
    unittest.main()
