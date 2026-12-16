"""Move Amazon SP API Settings.refresh_token from plaintext tabSingles into encrypted __Auth.

Run once, after the field becomes a Password field. Idempotent: skips if already migrated.
"""
import frappe
from frappe.utils.password import get_decrypted_password, set_encrypted_password

DT = "Amazon SP API Settings"


def execute():
	try:
		if get_decrypted_password(DT, DT, "refresh_token", raise_exception=False):
			return  # already in __Auth
	except Exception:
		pass
	value = frappe.db.sql(
		"select value from tabSingles where doctype=%s and field='refresh_token'", DT
	)
	token = value[0][0] if value else None
	if not token or set(token) == {"*"}:
		return
	set_encrypted_password(DT, DT, token, "refresh_token")
	frappe.db.sql(
		"update tabSingles set value='*****' where doctype=%s and field='refresh_token'", DT
	)
