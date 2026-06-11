"""Tests for the Claude synthesis layer. Mocks the Anthropic client — no live calls.

Verifies: prompt-caching params are set correctly, notes persist, graceful
no-key fallback, cost computation. Isolated temp DB.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import tempfile
import lib.config as config
import lib.snapshots as snapshots
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
config.DB_PATH = Path(_tmp.name)
snapshots.DB_PATH = Path(_tmp.name)
with snapshots.connect() as _c:
    _resolved = _c.execute("PRAGMA database_list").fetchone()[2]
assert str(_tmp.name) in str(_resolved), "ai_synth test DB isolation failed"

import lib.ai_synth as ai_synth  # noqa: E402


class _FakeUsage:
    input_tokens = 5000
    output_tokens = 800
    cache_read_input_tokens = 1200


class _FakeBlock:
    type = "text"
    text = "TSLA is in a positive GEX regime; the $435 wall is a magnet from below."


class _FakeResp:
    model = "claude-sonnet-4-6"
    content = [_FakeBlock()]
    usage = _FakeUsage()


class TestNoKeyFallback(unittest.TestCase):
    def test_no_key_returns_none(self):
        with mock.patch.object(ai_synth, "ANTHROPIC_API_KEY", ""):
            self.assertIsNone(ai_synth._client())
            self.assertFalse(ai_synth.ai_available())
            self.assertIsNone(ai_synth.generate_morning_brief({"date": "2026-05-26"}))


class TestSynthesisCall(unittest.TestCase):
    def setUp(self):
        with snapshots.connect() as c:
            c.execute("DELETE FROM ai_notes")

    def _patched_client(self):
        fake_client = mock.MagicMock()
        fake_client.messages.create.return_value = _FakeResp()
        return fake_client

    def test_morning_brief_calls_claude_and_persists(self):
        fake = self._patched_client()
        with mock.patch.object(ai_synth, "ANTHROPIC_API_KEY", "sk-test"), \
             mock.patch.object(ai_synth, "_client", return_value=fake):
            result = ai_synth.generate_morning_brief({"date": "2026-05-26", "indices": {}})
        self.assertIsNotNone(result)
        self.assertIn("TSLA", result["text"])
        self.assertEqual(result["model"], "claude-sonnet-4-6")
        # Persisted?
        note = ai_synth.latest_note("morning_brief")
        self.assertIsNotNone(note)
        self.assertEqual(note["kind"], "morning_brief")

    def test_prompt_caching_param_present(self):
        """The stable system prompt must carry cache_control, and the model/
        thinking/effort params must match our cost-optimized config."""
        fake = self._patched_client()
        with mock.patch.object(ai_synth, "ANTHROPIC_API_KEY", "sk-test"), \
             mock.patch.object(ai_synth, "_client", return_value=fake):
            ai_synth.explain_ticker("TSLA", {"ticker": "TSLA", "regime": "positive"})
        _, kwargs = fake.messages.create.call_args
        # Model + cost params
        self.assertEqual(kwargs["model"], "claude-sonnet-4-6")
        self.assertEqual(kwargs["thinking"], {"type": "disabled"})
        self.assertEqual(kwargs["output_config"], {"effort": "low"})
        # System prompt cached
        self.assertEqual(kwargs["system"][0]["cache_control"], {"type": "ephemeral"})
        # Volatile data is in the user message, NOT the (cached) system prompt
        self.assertIn("TSLA", kwargs["messages"][0]["content"])
        self.assertNotIn("TSLA", kwargs["system"][0]["text"])

    def test_cost_computed(self):
        fake = self._patched_client()
        with mock.patch.object(ai_synth, "ANTHROPIC_API_KEY", "sk-test"), \
             mock.patch.object(ai_synth, "_client", return_value=fake):
            result = ai_synth.generate_eod_review({"date": "2026-05-26"})
        # 5000*3/1e6 + 800*15/1e6 + 1200*0.3/1e6 = 0.015 + 0.012 + 0.00036
        self.assertAlmostEqual(result["cost_usd"], 0.02736, places=4)

    def test_explain_persists_per_ticker(self):
        fake = self._patched_client()
        with mock.patch.object(ai_synth, "ANTHROPIC_API_KEY", "sk-test"), \
             mock.patch.object(ai_synth, "_client", return_value=fake):
            ai_synth.explain_ticker("NVDA", {"ticker": "NVDA"})
        note = ai_synth.latest_note("explain", ticker="NVDA")
        self.assertIsNotNone(note)
        self.assertEqual(note["ticker"], "NVDA")
        # Different ticker → no note
        self.assertIsNone(ai_synth.latest_note("explain", ticker="AAPL"))

    def test_api_failure_returns_none(self):
        fake = mock.MagicMock()
        fake.messages.create.side_effect = RuntimeError("API down")
        with mock.patch.object(ai_synth, "ANTHROPIC_API_KEY", "sk-test"), \
             mock.patch.object(ai_synth, "_client", return_value=fake):
            self.assertIsNone(ai_synth.generate_morning_brief({"date": "x"}))

    def test_full_review_persists(self):
        fake = self._patched_client()
        with mock.patch.object(ai_synth, "ANTHROPIC_API_KEY", "sk-test"), \
             mock.patch.object(ai_synth, "_client", return_value=fake):
            result = ai_synth.generate_full_review({"edge": {"daytrade_setups": []}})
        self.assertIsNotNone(result)
        note = ai_synth.latest_note("full_review")
        self.assertIsNotNone(note)
        self.assertEqual(note["kind"], "full_review")
        # Full review uses a higher max_tokens
        _, kwargs = fake.messages.create.call_args
        self.assertEqual(kwargs["max_tokens"], 2000)


class TestBudget(unittest.TestCase):
    def setUp(self):
        with snapshots.connect() as c:
            c.execute("DELETE FROM ai_notes")

    def test_monthly_spend_sums_this_month(self):
        import time as _t
        with snapshots.connect() as c:
            # one this month, one last year (should be excluded)
            c.execute("INSERT INTO ai_notes (kind, created_at, text, cost_usd) VALUES ('x', ?, 't', 0.02)",
                      (_t.time(),))
            c.execute("INSERT INTO ai_notes (kind, created_at, text, cost_usd) VALUES ('x', ?, 't', 0.50)",
                      (_t.time() - 400 * 24 * 3600,))
        self.assertAlmostEqual(ai_synth.monthly_spend(), 0.02, places=3)

    def test_budget_status_over_cap(self):
        import time as _t
        with snapshots.connect() as c:
            c.execute("INSERT INTO ai_notes (kind, created_at, text, cost_usd) VALUES ('x', ?, 't', 6.0)",
                      (_t.time(),))
        with mock.patch.object(ai_synth, "AI_MONTHLY_SOFT_CAP_USD", 5.0):
            st = ai_synth.budget_status()
        self.assertTrue(st["over"])
        self.assertEqual(st["calls"], 1)
        self.assertGreater(st["pct"], 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
