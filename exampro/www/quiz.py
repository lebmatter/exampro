from urllib.parse import quote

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
		if frappe.session.user == "Guest":
			frappe.local.flags.redirect_location = (
				"/login?redirect-to=" + quote(path, safe="")
			)
			raise frappe.Redirect
		if "Exam Manager" not in frappe.get_roles():
			frappe.throw("Not authorized", frappe.PermissionError)

	# Auth-mode quizzes: redirect guests to login server-side
	if not is_host and not is_leaderboard and short_uuid:
		access_type = frappe.get_value(
			"Quick Quiz",
			{"short_uuid": short_uuid, "status": "Published"},
			"access_type",
		)
		if access_type == "Auth" and frappe.session.user == "Guest":
			frappe.local.flags.redirect_location = (
				"/login?redirect-to=" + quote(path, safe="")
			)
			raise frappe.Redirect
