# Copyright (c) 2026, developers@buildwithhussain.com and contributors
# For license information, please see license.txt

from frappe.tests import IntegrationTestCase

from navgold_custom.navgold_custom.amazon_pricing.amazon_pii_retention import (
	ANON_PREFIX,
	customer_is_eligible,
	is_anonymised,
	is_order_eligible,
)

CUTOFF = "2026-11-10"


def order(**kw):
	base = {
		"amazon_order_id": "203-1111111-2222222",
		"amazon_order_status": "Shipped",
		"amazon_customer_type": "B2C",
		"transaction_date": "2026-11-01",
	}
	base.update(kw)
	return base


class TestAmazonPiiRetention(IntegrationTestCase):
	def test_old_shipped_b2c_order_is_eligible(self):
		self.assertTrue(is_order_eligible(order(), CUTOFF))

	def test_order_inside_the_window_is_kept(self):
		self.assertFalse(is_order_eligible(order(transaction_date="2026-11-10"), CUTOFF))
		self.assertFalse(is_order_eligible(order(transaction_date="2026-11-25"), CUTOFF))

	def test_open_orders_are_never_purged(self):
		for status in ("Pending", "Unshipped", "PartiallyShipped", "PendingAvailability", ""):
			self.assertFalse(is_order_eligible(order(amazon_order_status=status), CUTOFF), status)

	def test_final_states_are_purged(self):
		for status in ("Shipped", "Shipped - Picked Up", "Canceled", "Unfulfillable"):
			self.assertTrue(is_order_eligible(order(amazon_order_status=status), CUTOFF), status)

	def test_b2b_orders_are_skipped(self):
		self.assertFalse(is_order_eligible(order(amazon_customer_type="B2B"), CUTOFF))

	def test_non_amazon_orders_are_never_touched(self):
		self.assertFalse(is_order_eligible(order(amazon_order_id=""), CUTOFF))
		self.assertFalse(is_order_eligible(order(amazon_order_id=None), CUTOFF))

	def test_missing_date_is_not_eligible(self):
		self.assertFalse(is_order_eligible(order(transaction_date=None), CUTOFF))

	def test_repeat_buyer_waits_for_the_newest_order(self):
		old, recent = order(), order(transaction_date="2026-11-25")
		self.assertTrue(customer_is_eligible([old, old], CUTOFF))
		self.assertFalse(customer_is_eligible([old, recent], CUTOFF))

	def test_customer_with_no_orders_is_not_eligible(self):
		self.assertFalse(customer_is_eligible([], CUTOFF))

	def test_customer_with_a_non_amazon_order_is_not_eligible(self):
		self.assertFalse(customer_is_eligible([order(), order(amazon_order_id="")], CUTOFF))

	def test_anonymised_marker(self):
		self.assertTrue(is_anonymised(f"{ANON_PREFIX}abc123"))
		self.assertFalse(is_anonymised("Jane Buyer"))
		self.assertFalse(is_anonymised(None))
