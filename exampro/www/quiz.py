import frappe


def get_context(context):
	context.no_cache = 1

	short_uuid = frappe.form_dict.get("short_uuid", "")
	path = frappe.request.path.rstrip("/")
	is_host = path.endswith("/host")
	is_leaderboard = path.endswith("/leaderboard")

	context.short_uuid = short_uuid
	context.is_host = is_host
	context.is_leaderboard = is_leaderboard

	if is_host:
		if "Exam Manager" not in frappe.get_roles():
			frappe.throw("Not authorized", frappe.PermissionError)
