import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dealradar.amazing import run_daily
from dealradar.core import History
from dealradar.hunter import channel_key
from dealradar.showcase import item_key, mark_item


def product(product_id, *, incredible=True, status="marketable", discount=8):
    return dict(id=product_id, title_fa=f"Product <{product_id}>", status=status,
                price=dict(selling_price=12500, discount_percent=discount, order_limit=5,
                           is_incredible=incredible, discount_timer=600))


def page(*products):
    listing = dict(pager=dict(total_pages=2), widgets=[dict(type="product", data=p) for p in products])
    return json.dumps(dict(data=dict(widgets=[dict(type="vertical_product_listing", data=listing)])))


class DailyAmazingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = dict(_base=Path(directory.name), timezone="Asia/Tehran", database="history.sqlite3",
                           output_dir="output", telegram={})
        env = patch.dict("os.environ", {"TELEGRAM_CHAT_ID": "@test", "TELEGRAM_BOT_TOKEN": "test-token"})
        env.start()
        self.addCleanup(env.stop)
        sleep = patch("dealradar.amazing.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def run_with(self, first, second, *, send=True, rejection=None):
        with patch("dealradar.amazing.fetch", side_effect=[page(*first), page(*second)]) as fetch, \
                patch("dealradar.amazing.urllib.request.urlopen", side_effect=rejection,
                      return_value=io.BytesIO(b'{"ok":true,"result":{"message_id":123}}')) as telegram:
            report = run_daily(self.config, send=send)
        self.assertIn("page=2", fetch.call_args_list[1].args[0])
        return report, telegram

    def test_only_new_active_amazing_products_are_sent_and_receipts_survive_restart(self):
        first, telegram = self.run_with([product(1), product(2, incredible=False)],
                                        [product(1), product(3), product(4, status="out_of_stock")])
        self.assertEqual(first["amazing_coverage"], dict(pages_expected=2, pages_read=2, cards_read=5,
                                                        active=2, already_seen=0, new=2))
        self.assertEqual(first["telegram_delivery"], {"status": "sent", "sent": 2})
        telegram.assert_called_once()
        request = telegram.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/sendDocument"))
        self.assertIn(b"Product &lt;1&gt;", request.data)
        self.assertIn(b"Product &lt;3&gt;", request.data)
        self.assertNotIn(b"Product &lt;2&gt;", request.data)
        self.assertEqual(first["advertised_offers"][0]["candidate"]["price_toman"], 1250)

        second, telegram = self.run_with([product(1, discount=90)], [product(3), product(5)])
        self.assertEqual([row["candidate"]["product_id"] for row in second["advertised_offers"]], [5])
        telegram.assert_called_once()
        third, telegram = self.run_with([product(1)], [product(3), product(5)])
        self.assertEqual(third["telegram_delivery"]["reason"], "no_new_offers")
        telegram.assert_not_called()
        self.assertTrue((self.config["_base"] / "output" / "index.html").is_file())

    def test_daily_outputs_order_new_offers_by_descending_discount(self):
        report, telegram = self.run_with([product(1, discount=8), product(3, discount=41.5)],
                                         [product(2, discount=65)])
        self.assertEqual([row["candidate"]["discount_percent"] for row in report["advertised_offers"]],
                         [65, 41.5, 8])
        destination = self.config["_base"] / "output"
        outputs = [(destination / name).read_bytes() for name in ("index.html", "latest.md", "latest.json")]
        outputs.append(telegram.call_args.args[0].data)
        for output in outputs:
            self.assertLess(output.index(b"dkp-2/"), output.index(b"dkp-3/"))
            self.assertLess(output.index(b"dkp-3/"), output.index(b"dkp-1/"))

    def test_old_showcase_delivery_is_recognized_across_a_variant_change(self):
        history = History(self.config["_base"] / self.config["database"])
        historical = dict(product_key="dkp:1", variant_key="blue", warranty_key="standard")
        when = "2026-12-01T10:00:00+00:00"
        mark_item(history, channel_key(self.config), item_key(historical), 1250, when)
        history.db.execute("INSERT INTO prices VALUES (?,?,?)", (
            json.dumps([*historical.values(), "seller:1"]), when, 1250))
        history.db.commit()
        history.close()
        report, telegram = self.run_with([product(1)], [product(2)], send=False)
        self.assertEqual([row["candidate"]["product_id"] for row in report["advertised_offers"]], [2])
        self.assertEqual(report["telegram_delivery"]["status"], "preview")
        telegram.assert_not_called()
        report, _ = self.run_with([product(1)], [product(2)])
        self.assertEqual(report["telegram_delivery"]["sent"], 1)

    def test_timeout_keeps_uncertain_products_from_being_posted_again(self):
        report, _ = self.run_with([product(1)], [], rejection=TimeoutError())
        self.assertEqual(report["telegram_delivery"]["status"], "failed")
        report, telegram = self.run_with([product(1)], [product(2)])
        self.assertEqual(report["telegram_delivery"]["sent"], 1)
        self.assertNotIn(b"Product &lt;1&gt;", telegram.call_args.args[0].data)

    def test_partial_source_failure_preserves_the_report(self):
        with patch("dealradar.amazing.fetch", side_effect=[
                page(product(1)), TimeoutError("page timed out"), TimeoutError("page timed out")]):
            report = run_daily(self.config, send=False)
        self.assertEqual(report["amazing_coverage"]["pages_read"], 1)
        self.assertEqual(report["amazing_coverage"]["new"], 1)
        self.assertIn("Digikala Amazing page 2: page timed out", report["errors"])

    def test_a_failed_page_is_retried_after_the_first_pass(self):
        with patch("dealradar.amazing.fetch", side_effect=[page(product(1)), TimeoutError(), page(product(2))]):
            report = run_daily(self.config, send=False)
        self.assertEqual(report["amazing_coverage"]["pages_read"], 2)
        self.assertEqual(report["amazing_coverage"]["new"], 2)
        self.assertEqual(report["errors"], [])


if __name__ == "__main__":
    unittest.main()
