# Copyright (c) 2024, Labeeb Mattra and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from exampro.exam_pro.doctype.exam_submission.exam_submission import terminate_exam


class ExamMessages(Document):

	def after_insert(self):
		self.notify_realtime()

		# update critical warning error
		wc = frappe.db.get_value("Exam Submission", self.exam_submission, "warning_count") or 0
		new_wc = wc + 1
		frappe.db.set_value(
			"Exam Submission", self.exam_submission, "warning_count", new_wc
		)

		if self.type_of_message == "Warning":
			exam = frappe.get_cached_value("Exam Submission", self.exam_submission, "exam")
			max_warning = frappe.get_cached_value("Exam", exam, "max_warning_count")
			if new_wc > max_warning:
				terminate_exam(self.exam_submission, check_permission=False)

	def notify_realtime(self):
		"""Tell the candidate and the assigned proctor that a message was added.

		The event is only a signal carrying the submission name: clients react
		by calling the existing `exam_messages` endpoint, so the permission
		checks and the message format stay in one place. It is sent after
		commit so that fetch always sees the new row. Delivery is best-effort;
		clients keep a slow fallback poll.
		"""
		candidate, proctor = frappe.db.get_value(
			"Exam Submission", self.exam_submission, ["candidate", "assigned_proctor"]
		) or (None, None)
		payload = {
			"exam_submission": self.exam_submission,
			"type_of_message": self.type_of_message,
		}
		for user in {candidate, proctor}:
			if user:
				frappe.publish_realtime(
					"exam_message", message=payload, user=user, after_commit=True
				)
