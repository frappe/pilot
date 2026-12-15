import json
import sys

import frappe
from cryptography.fernet import Fernet, MultiFernet
from frappe.installer import update_site_config

frappe.init(site=json.load(sys.stdin)["site"], sites_path=".")
try:
    frappe.connect()
    current_key = frappe.conf.get("encryption_key")
    # The new key waits in site_config.json as pending_encryption_key until the re-encrypted
    # rows are committed, so a run stopped at any point is finished by the next one.
    new_key = frappe.conf.get("pending_encryption_key")
    if not new_key:
        new_key = Fernet.generate_key().decode()
        update_site_config("pending_encryption_key", new_key)

    rows = frappe.db.sql(
        "select doctype, name, fieldname, password from `__Auth` where encrypted = 1", as_dict=True
    )
    if rows and not current_key:
        raise RuntimeError("Encrypted values exist but the site has no encryption key.")

    # Decrypts with either key, so rows already moved by a stopped run are fine.
    keys = MultiFernet([Fernet(key.encode()) for key in (new_key, current_key) if key])
    for row in rows:
        frappe.db.sql(
            "update `__Auth` set password = %s where doctype = %s and name = %s and fieldname = %s",
            (keys.rotate(row.password.encode()).decode(), row.doctype, row.name, row.fieldname),
        )
    frappe.db.commit()

    update_site_config("encryption_key", new_key)
    update_site_config("pending_encryption_key", "None")  # "None" deletes the key
finally:
    frappe.destroy()
