from datetime import datetime, timedelta
from frappe.utils import now

import frappe
from frappe import _

def get_proctor_upcoming_events(proctor=None):
	"""
	Get upcoming proctoring events for the next 7 days
	"""
	proctor = proctor or frappe.session.user
	
	# Get current time and 7 days from now
	current_time = frappe.utils.now_datetime()
	week_later = current_time + timedelta(days=7)
	
	# Get upcoming exam schedules where user is assigned as proctor
	upcoming_schedules = frappe.get_all(
		"Exam Schedule",
		filters={
			"start_date_time": ["between", [current_time, week_later]]
		},
		fields=[
			"name",
			"exam",
			"start_date_time",
			"duration"
		],
		order_by="start_date_time"
	)
	
	upcoming_events = []
	for schedule in upcoming_schedules:
		# Count assigned candidates for this proctor in this schedule
		candidate_count = frappe.db.count(
			"Exam Submission",
			{
				"exam_schedule": schedule.name,
				"assigned_proctor": proctor,
				"status": ["not in", ["Registration Cancelled", "Aborted"]]
			}
		)
		
		if candidate_count > 0:
			exam_title = frappe.db.get_value("Exam", schedule.exam, "title")
			upcoming_events.append({
				"schedule_name": schedule.name,
				"exam_title": exam_title,
				"start_time": schedule.start_date_time,
				"duration": schedule.duration,
				"candidate_count": candidate_count
			})
	
	return upcoming_events

def _compute_schedule_status(start_date_time, duration, schedule_type, schedule_expire_in_days, additional_time=0):
	if not isinstance(start_date_time, datetime):
		from dateutil.parser import parse
		start_date_time = parse(start_date_time) if start_date_time else None

	if not start_date_time:
		return "Upcoming"

	if not additional_time:
		if schedule_type == "Fixed":
			max_end = start_date_time + timedelta(minutes=duration or 0)
		else:
			max_end = start_date_time + timedelta(minutes=duration or 0, days=schedule_expire_in_days or 0)
		if max_end.date() < datetime.fromisoformat(now().split(".")[0]).date():
			return "Completed"

	current_time = datetime.fromisoformat(now().split(".")[0])

	if schedule_type == "Fixed":
		end_time = start_date_time + timedelta(minutes=duration or 0)
	else:
		end_time = start_date_time + timedelta(minutes=duration or 0, days=schedule_expire_in_days or 0)

	if additional_time:
		end_time += timedelta(minutes=additional_time)

	if current_time < start_date_time:
		return "Upcoming"
	elif start_date_time <= current_time <= end_time:
		return "Ongoing"
	else:
		return "Completed"


def get_proctor_live_exams(proctor=None, skip_submitted=False, include_latest_message=False):
	"""
	Get upcoming/ongoing exam of a proctor.

	Check if current time is inbetween start and end time
	Function returns only one live/upcoming exam details
	even if multiple entries are there.
	"""
	res = {"live_submissions":[], "pending_candidates": [], "terminated_candidates": []}

	excluded_statuses = ["Registration Cancelled", "Aborted"]
	if skip_submitted:
		excluded_statuses.append("Submitted")

	submissions = frappe.get_all(
		"Exam Submission",
		{
			"assigned_proctor": proctor or frappe.session.user,
			"status": ["not in", excluded_statuses],
		},
		[
			"name",
			"candidate_name",
			"exam_schedule",
			"exam",
			"status",
			"exam_started_time",
			"exam_submitted_time",
			"additional_time_given",
			"attention_score",
		],
	)

	if not submissions:
		return res

	sched_names = list({s["exam_schedule"] for s in submissions})
	scheds = frappe.get_all(
		"Exam Schedule",
		{"name": ["in", sched_names]},
		["name", "start_date_time", "duration", "schedule_type", "schedule_expire_in_days"],
	)
	sched_map = {s.name: s for s in scheds}

	exam_names = list({s["exam"] for s in submissions})
	exams = frappe.get_all(
		"Exam",
		{"name": ["in", exam_names]},
		["name", "enable_video_proctoring", "enable_chat"],
	)
	exam_map = {e.name: e for e in exams}

	live_submission_names = []
	tnow = datetime.strptime(now(), '%Y-%m-%d %H:%M:%S.%f')

	for submission in submissions:
		sched = sched_map.get(submission["exam_schedule"])
		if not sched:
			continue

		status = _compute_schedule_status(
			sched.start_date_time, sched.duration,
			sched.schedule_type, sched.schedule_expire_in_days,
			additional_time=submission["additional_time_given"],
		)
		if status == "Completed":
			continue

		end_time = sched.start_date_time + timedelta(minutes=sched.duration) + \
			timedelta(minutes=submission["additional_time_given"])

		if sched.start_date_time <= tnow <= end_time:
			exam = exam_map.get(submission["exam"]) or {}
			userdata = {
				"name": submission["name"],
				"candidate_name": submission["candidate_name"],
				"status": submission["status"],
				"enable_video_proctoring": exam.get("enable_video_proctoring", 0),
				"enable_chat": exam.get("enable_chat", 0),
				"attention_score": submission.get("attention_score", 0) or 0,
				"warning_message_count": 0,
			}
			live_submission_names.append(submission["name"])

			if submission["status"] == "Started":
				res["live_submissions"].append(userdata)
			elif submission["status"] == "Terminated":
				res["terminated_candidates"].append(userdata)
			elif submission["status"] == "Registered":
				res["pending_candidates"].append(userdata)

	if live_submission_names:
		all_live = res["live_submissions"] + res["pending_candidates"] + res["terminated_candidates"]
		userdata_map = {u["name"]: u for u in all_live}

		warning_counts = frappe.db.sql("""
			SELECT exam_submission, COUNT(*) as cnt
			FROM `tabExam Messages`
			WHERE exam_submission IN %(names)s AND type_of_message IN ('Warning', 'Critical')
			GROUP BY exam_submission
		""", {"names": live_submission_names}, as_dict=True)
		for row in warning_counts:
			if row.exam_submission in userdata_map:
				userdata_map[row.exam_submission]["warning_message_count"] = row.cnt

		if include_latest_message:
			latest_msgs = frappe.db.sql("""
				SELECT em.exam_submission, em.message
				FROM `tabExam Messages` em
				INNER JOIN (
					SELECT exam_submission, MAX(creation) as max_creation
					FROM `tabExam Messages`
					WHERE exam_submission IN %(names)s
					GROUP BY exam_submission
				) latest ON em.exam_submission = latest.exam_submission
					AND em.creation = latest.max_creation
				WHERE em.exam_submission IN %(names)s
			""", {"names": live_submission_names}, as_dict=True)
			msg_map = {r.exam_submission: r.message for r in latest_msgs}
			for u in all_live:
				u["latest_message"] = msg_map.get(u["name"])

	return res

@frappe.whitelist()
def get_proctor_candidates(proctor=None):
	return get_proctor_live_exams(proctor=proctor, skip_submitted=True)

@frappe.whitelist()
def get_latest_messages(proctor=None):
	"""Get latest messages from all candidates being proctored by the current proctor"""
	result = []
	sub = get_proctor_live_exams(proctor, include_latest_message=True)["live_submissions"]
	if not sub:
		return result

	for submission in sub:
		msg_text = "Exam not started"
		if submission["status"] == "Started":
			msg_text = "Exam started"
		elif submission["status"] == "Terminated":
			msg_text = "Exam terminated"
		elif submission["status"] == "Submitted":
			msg_text = "Exam submitted. Schedule ongoing."
		if submission.get("latest_message"):
			msg_text = submission["latest_message"]

		result.append({
			"exam_submission": submission["name"],
			"candidate_name": submission["candidate_name"],
			"message": msg_text,
			"status": submission["status"],
			"enable_video_proctoring": submission.get("enable_video_proctoring", 0),
			"enable_chat": submission.get("enable_chat", 0),
			"warning_message_count": submission.get("warning_message_count", 0)
		})

	return result

def get_context(context):
	"""
	Get the active exams the logged-in user proctoring
	"""
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Please login to access this page."))
	
	if "Exam Proctor" not in frappe.get_roles():
		raise frappe.PermissionError("You are not authorized to access this page")

	context.no_cache = 1

	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login"
		raise frappe.Redirect

	context.page_context = {}
	proctor_list = get_proctor_live_exams(skip_submitted=True, include_latest_message=True)

	context.submissions = proctor_list["live_submissions"]
	context.pending_candidates = proctor_list["pending_candidates"]
	context.terminated_candidates = proctor_list["terminated_candidates"]

	latest_messages = []
	for submission in proctor_list["live_submissions"]:
		msg_text = "Exam started" if submission["status"] == "Started" else "Exam not started"
		if submission.get("latest_message"):
			msg_text = submission["latest_message"]
		latest_messages.append({
			"exam_submission": submission["name"],
			"candidate_name": submission["candidate_name"],
			"message": msg_text,
			"status": submission["status"],
			"enable_video_proctoring": submission.get("enable_video_proctoring", 0),
			"enable_chat": submission.get("enable_chat", 0),
			"warning_message_count": submission.get("warning_message_count", 0),
		})
	context.latest_messages = latest_messages
	
	# Get upcoming events for alert — only show when no live candidates
	has_live_candidates = (
		proctor_list["live_submissions"]
		or proctor_list["pending_candidates"]
		or proctor_list["terminated_candidates"]
	)
	upcoming_events = get_proctor_upcoming_events()
	if upcoming_events and not has_live_candidates:
		next_24_hours = frappe.utils.now_datetime() + timedelta(hours=24)
		urgent_events = [e for e in upcoming_events if e['start_time'] <= next_24_hours]

		if urgent_events:
			total_candidates = sum(e['candidate_count'] for e in urgent_events)
			context.alert = {
				"title": f"Upcoming Proctoring Session{'' if len(urgent_events) == 1 else 's'}",
				"text": f"You have {len(urgent_events)} proctoring session{'' if len(urgent_events) == 1 else 's'} scheduled in the next 24 hours with {total_candidates} assigned candidate{'' if total_candidates == 1 else 's'}. Please ensure you're prepared and available at the scheduled time."
			}
	
	context.upcoming_events = upcoming_events

