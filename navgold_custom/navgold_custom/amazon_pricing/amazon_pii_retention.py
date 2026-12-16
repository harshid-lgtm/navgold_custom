# Copyright (c) 2026, developers@buildwithhussain.com and contributors
# For license information, please see license.txt

"""Retention of Amazon buyer PII held in ERPNext.

Amazon's Data Protection Policy requires buyer PII to be deleted within 30 days of delivery.
``create_customer`` / ``create_address`` in ``amazon_repository`` copy the buyer's name, address,
phone and email into Customer, Contact, Address and into the Sales Order (and its downstream
documents). Submitted orders feed stock, GL and VAT, so they are anonymised, not deleted.

Unit of work: one Customer. A Customer is only scrubbed once *every* document that points at it is
an Amazon order that is old enough and in a final state, so a repeat buyer is never half-scrubbed.
Per customer, in one savepoint:

1. blank the PII fields on Sales Order / Delivery Note / Sales Invoice / Pick List;
2. delete the Address and Contact records that belong only to that Customer;
3. rename the Customer to ``AMZ-ANON-<random>`` (links everywhere follow the rename);
4. remove the Version / Comment rows that still carry the old values.

Safety: ``dry_run`` defaults to True and writes nothing. The daily schedule only goes live when the
site config has ``amazon_pii_purge_live: 1``; until then it logs what it *would* do.
B2B orders are skipped (UK VAT may require the buyer's details on those invoices - confirm first).
"""

from __future__ import annotations

import frappe
from frappe.utils import add_days, getdate, nowdate

RETENTION_DAYS = 21  # from transaction_date; Amazon's limit is 30 days after delivery
MAX_CUSTOMERS_PER_RUN = 1000
BATCH_SIZE = 100  # customers per commit

# A purged order can no longer be fulfilled, so only final states qualify.
PURGE_STATUSES = ("Shipped", "Shipped - Picked Up", "Canceled", "Unfulfillable")
SKIPPED_CUSTOMER_TYPES = ("B2B",)

ANON_PREFIX = "AMZ-ANON-"
ANON_NAME = "Amazon Customer"

# doctype -> fields that hold buyer PII (only those present on the doctype are touched)
TEXT_FIELDS = (
	"customer_name",
	"address_display",
	"shipping_address",
	"dispatch_address",
	"contact_display",
	"contact_phone",
	"contact_mobile",
	"contact_email",
	"shipping_address_line_1",
	"shipping_city",
	"shipping_postcode",
)
LINK_FIELDS = ("customer_address", "shipping_address_name", "contact_person")
DOCTYPES_WITH_PII = ("Sales Order", "Delivery Note", "Sales Invoice", "Pick List")


def is_anonymised(customer: str | None) -> bool:
	return bool(customer) and customer.startswith(ANON_PREFIX)


def is_order_eligible(order: dict, cutoff) -> bool:
	"""True when one Sales Order no longer needs its buyer's PII. Pure function, no DB access."""
	if not order.get("amazon_order_id"):
		return False  # not an Amazon order: never ours to scrub
	if order.get("amazon_order_status") not in PURGE_STATUSES:
		return False
	if (order.get("amazon_customer_type") or "") in SKIPPED_CUSTOMER_TYPES:
		return False
	date = order.get("transaction_date")
	return bool(date) and getdate(date) < getdate(cutoff)


def customer_is_eligible(orders: list[dict], cutoff) -> bool:
	"""A customer qualifies only if it has orders and every one of them is eligible."""
	return bool(orders) and all(is_order_eligible(o, cutoff) for o in orders)


def candidate_customers(cutoff, limit: int) -> list[str]:
	return frappe.db.sql_list(
		"""
		SELECT customer FROM `tabSales Order`
		WHERE IFNULL(amazon_order_id, '') != ''
		  AND amazon_order_status IN %(statuses)s
		  AND IFNULL(amazon_customer_type, '') NOT IN %(skipped)s
		  AND transaction_date < %(cutoff)s
		  AND customer NOT LIKE %(anon)s
		GROUP BY customer
		ORDER BY MIN(transaction_date)
		LIMIT %(limit)s
		""",
		{
			"statuses": PURGE_STATUSES,
			"skipped": SKIPPED_CUSTOMER_TYPES,
			"cutoff": cutoff,
			"anon": f"{ANON_PREFIX}%",
			"limit": limit,
		},
	)


def customer_orders(customer: str) -> list[dict]:
	return frappe.get_all(
		"Sales Order",
		filters={"customer": customer},
		fields=["name", "amazon_order_id", "amazon_order_status", "amazon_customer_type", "transaction_date"],
		limit_page_length=0,
	)


def purge_buyer_pii(dry_run: bool = True, retention_days: int = RETENTION_DAYS, limit: int = MAX_CUSTOMERS_PER_RUN) -> dict:
	"""Anonymise buyer PII for eligible customers. Returns counts only - never values."""
	cutoff = add_days(nowdate(), -retention_days)
	stats = {
		"dry_run": bool(dry_run),
		"cutoff": str(cutoff),
		"candidates": 0,
		"customers_scrubbed": 0,
		"skipped_not_eligible": 0,
		"failed": 0,
		"orders_scrubbed": 0,
		"addresses_deleted": 0,
		"contacts_deleted": 0,
	}

	for index, customer in enumerate(candidate_customers(cutoff, limit), start=1):
		stats["candidates"] += 1
		orders = customer_orders(customer)
		if not customer_is_eligible(orders, cutoff):
			stats["skipped_not_eligible"] += 1
			continue

		if dry_run:
			stats["customers_scrubbed"] += 1
			stats["orders_scrubbed"] += len(orders)
			continue

		frappe.db.savepoint("amazon_pii_purge")
		try:
			result = scrub_customer(customer)
		except Exception:
			frappe.db.rollback(save_point="amazon_pii_purge")
			stats["failed"] += 1
			# the traceback can echo field values; log the error without the customer name
			frappe.log_error(title="Amazon PII purge: customer failed")
			continue

		stats["customers_scrubbed"] += 1
		stats["orders_scrubbed"] += len(orders)
		stats["addresses_deleted"] += result["addresses"]
		stats["contacts_deleted"] += result["contacts"]

		if index % BATCH_SIZE == 0:
			frappe.db.commit()  # nosemgrep

	if not dry_run:
		frappe.db.commit()  # nosemgrep
	return stats


def linked_records(doctype: str, customer: str) -> list[str]:
	"""Address/Contact records linked to this customer *and to nothing else*."""
	names = frappe.get_all(
		"Dynamic Link",
		filters={"parenttype": doctype, "link_doctype": "Customer", "link_name": customer},
		pluck="parent",
	)
	only_ours = []
	for name in set(names):
		others = frappe.db.count(
			"Dynamic Link",
			{"parenttype": doctype, "parent": name, "link_name": ["!=", customer]},
		)
		if not others:
			only_ours.append(name)
	return only_ours


def scrub_customer(customer: str) -> dict:
	addresses = linked_records("Address", customer)
	contacts = linked_records("Contact", customer)

	# 1. blank PII on the transaction documents (db.set_value: submitted docs cannot be saved)
	touched: dict[str, list[str]] = {}
	for doctype in DOCTYPES_WITH_PII:
		meta = frappe.get_meta(doctype)
		if not meta.has_field("customer"):
			continue
		values = {f: ANON_NAME if f == "customer_name" else None for f in TEXT_FIELDS if meta.has_field(f)}
		values.update({f: None for f in LINK_FIELDS if meta.has_field(f)})
		names = frappe.get_all(doctype, filters={"customer": customer}, pluck="name", limit_page_length=0)
		if names and values:
			frappe.db.set_value(doctype, {"name": ["in", names]}, values, update_modified=False)
		touched[doctype] = names

	# 2. delete the Address / Contact rows (permanently: no Deleted Document copy)
	for name in addresses:
		frappe.delete_doc("Address", name, force=True, ignore_permissions=True, delete_permanently=True)
		touched.setdefault("Address", []).append(name)
	for name in contacts:
		frappe.delete_doc("Contact", name, force=True, ignore_permissions=True, delete_permanently=True)
		touched.setdefault("Contact", []).append(name)

	# 3. rename the Customer; links in every doctype follow
	frappe.db.set_value("Customer", customer, "customer_name", ANON_NAME, update_modified=False)
	new_name = f"{ANON_PREFIX}{frappe.generate_hash(length=12)}"
	frappe.rename_doc("Customer", customer, new_name, force=True, ignore_permissions=True, show_alert=False, rebuild_search=False)
	touched["Customer"] = [customer, new_name]  # rename adds a comment that quotes the old name

	# 4. history rows that still hold the old values
	for doctype, names in touched.items():
		if not names:
			continue
		frappe.db.delete("Version", {"ref_doctype": doctype, "docname": ["in", names]})
		frappe.db.delete("Comment", {"reference_doctype": doctype, "reference_name": ["in", names]})

	return {"addresses": len(addresses), "contacts": len(contacts)}


def scheduled_purge_buyer_pii() -> None:
	"""Daily. Dry-run unless the site config sets amazon_pii_purge_live."""
	live = bool(frappe.conf.get("amazon_pii_purge_live"))
	stats = purge_buyer_pii(dry_run=not live)
	frappe.logger("amazon_pii_purge").info(stats)
