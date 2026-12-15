import json
import sys

import frappe
from frappe.utils.password import update_password

data = json.load(sys.stdin)
frappe.init(site=data["site"], sites_path=".")
try:
    frappe.connect()
    update_password("Administrator", data["password"], logout_all_sessions=True)
    frappe.db.commit()
finally:
    frappe.destroy()
