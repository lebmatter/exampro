# Copyright (c) 2024, Labeeb Mattra and contributors
# For license information, please see license.txt

import random
import base64
import os
import requests
import secrets
import time
import uuid
from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now
from werkzeug.utils import secure_filename

from exampro.exam_pro.doctype.exam_schedule.exam_schedule import get_schedule_status
from exampro.exam_pro.api.examops import evaluation_values
from exampro.exam_pro.api.utils import calculate_attention_score

import boto3
from botocore.client import Config

# Max size of a single video chunk uploaded by the browser. The proctor recorder
# emits ~10s webm chunks; 10 MB is a generous safety cap.
MAX_VIDEO_CHUNK_BYTES = 10 * 1024 * 1024
# Presigned POST lifetime (seconds). Short — minted every chunk.
VIDEO_UPLOAD_URL_TTL = 60
# Minimum gap (seconds) between URL mints per submission. Recorder cadence is 10s.
VIDEO_UPLOAD_URL_MIN_INTERVAL = 5

MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
SCREENSHOT_UPLOAD_URL_TTL = 60
SCREENSHOT_UPLOAD_URL_MIN_INTERVAL = 2

# Process-wide boto3 client cache. boto3 clients are thread-safe; reusing them
# across requests avoids the per-request handshake cost that previously
# bottlenecked the upload path.
_S3_CLIENT_CACHE = {}


def get_s3_client():
    """
    Return a process-cached boto3 S3 client.

    Cached by (endpoint, access key, bucket) so credential rotation in Exam
    Settings produces a fresh client without a restart.
    """
    try:
        settings = frappe.get_cached_doc("Exam Settings")
        cfdomain = settings.get_storage_endpoint()
        if not cfdomain:
            frappe.throw(_("Storage endpoint is not configured. Please check Exam Settings."))

        secret = settings.get_password("aws_secret")
        if not settings.aws_key or not secret:
            frappe.throw(_("AWS credentials are not configured. Please check Exam Settings."))

        cache_key = (cfdomain, settings.aws_key, settings.s3_bucket)
        client = _S3_CLIENT_CACHE.get(cache_key)
        if client is not None:
            return client

        client = boto3.client(
            's3',
            endpoint_url=cfdomain,
            aws_access_key_id=settings.aws_key,
            aws_secret_access_key=secret,
            config=Config(
                signature_version='s3v4',
                max_pool_connections=50,
                connect_timeout=5,
                read_timeout=60,
                retries={'max_attempts': 3},
                region_name='auto',
            ),
        )
        _S3_CLIENT_CACHE[cache_key] = client
        return client

    except frappe.ValidationError:
        raise
    except Exception as e:
        frappe.log_error(f"Failed to create S3 client: {str(e)}", "S3 Client Creation Error")
        frappe.throw(_("Unable to connect to video storage. Please check your storage configuration or contact administrator."))

# Cap for cached base64 payload size; oversize images bypass the cache so a
# single huge upload can't blow out Redis memory.
_IMAGE_B64_CACHE_MAX_BYTES = 2 * 1024 * 1024  # 2 MB encoded
# TTL for remote (http) images we don't control — re-fetch occasionally so a
# replaced image eventually propagates.
_IMAGE_B64_REMOTE_TTL = 6 * 60 * 60  # 6 hours


def _resolve_local_image_path(image_path):
    """Return the on-disk path for a Frappe file URL, or None if not local."""
    if image_path.startswith('/files/'):
        return frappe.get_site_path('public', image_path[1:])
    if image_path.startswith('/private/files/'):
        return frappe.get_site_path('private', image_path[9:])
    if image_path.startswith('file://') or not image_path.startswith('http'):
        local_path = image_path.replace('file://', '')
        if not os.path.isabs(local_path):
            local_path = frappe.get_site_path('public', 'files', local_path)
        return local_path
    return None


def convert_image_to_base64(image_path):
    """
    Return a base64 string for an image referenced by Frappe file URL, local
    path, or HTTP(S) URL.

    Cached in Redis. Cache key for local files includes mtime+size so the cache
    invalidates automatically when the underlying file is replaced; remote URLs
    cache for a fixed TTL.
    """
    if not image_path:
        return None

    # Already-encoded data URIs are returned as-is, no caching needed.
    if image_path.startswith('data:'):
        return image_path

    try:
        cache = frappe.cache()

        local_path = _resolve_local_image_path(image_path)
        if local_path is not None:
            try:
                st = os.stat(local_path)
            except FileNotFoundError:
                frappe.log_error(
                    f"Image file not found: {local_path} (original path: {image_path})",
                    "convert_image_to_base64",
                )
                return None

            cache_key = f"exampro:imgb64:local:{local_path}:{int(st.st_mtime)}:{st.st_size}"
            cached = cache.get_value(cache_key)
            if cached is not None:
                return cached

            with open(local_path, 'rb') as image_file:
                image_data = image_file.read()
            b64 = base64.b64encode(image_data).decode('utf-8')

            if len(b64) <= _IMAGE_B64_CACHE_MAX_BYTES:
                cache.set_value(cache_key, b64, expires_in_sec=86400)
            return b64

        # Remote HTTP(S) URL
        cache_key = f"exampro:imgb64:remote:{image_path}"
        cached = cache.get_value(cache_key)
        if cached is not None:
            return cached

        response = requests.get(image_path, timeout=10)
        if response.status_code != 200:
            frappe.log_error(
                f"Failed to fetch image from URL: {image_path}, Status: {response.status_code}",
                "convert_image_to_base64",
            )
            return None

        b64 = base64.b64encode(response.content).decode('utf-8')
        if len(b64) <= _IMAGE_B64_CACHE_MAX_BYTES:
            cache.set_value(cache_key, b64, expires_in_sec=_IMAGE_B64_REMOTE_TTL)
        return b64

    except Exception as e:
        frappe.log_error(
            f"Error converting image to base64: {image_path}, Error: {str(e)}",
            "convert_image_to_base64",
        )
        return None

def resolve_question_image(image_path):
	"""
	Return a browser-loadable reference for a question image.

	"Attach Image" fields store a file URL. Handing that URL back lets the
	browser fetch and cache the image once, instead of re-downloading a base64
	blob inlined into every get_question response (which inflates the payload by
	~33% and slows question transitions).

	Public files and remote URLs are returned as-is. Private files — which the
	candidate's session may not be able to fetch directly — fall back to base64
	so they keep rendering. Data URIs pass through unchanged.
	"""
	if not image_path:
		return None
	# Already-inlined data URI: pass through.
	if image_path.startswith("data:"):
		return image_path
	# Private files may not be directly fetchable by the candidate; inline them.
	if image_path.startswith("/private/"):
		return convert_image_to_base64(image_path)
	# Public file URL or remote http(s) URL: hand back the reference so the
	# browser can fetch and cache it across question navigations.
	return image_path


def create_website_user(full_name, email):
    # Check if the user already exists
    if frappe.db.exists("User", email):
        return email

    # Split full name into first name and last name
    name_parts = full_name.split()
    first_name = name_parts[0]
    last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""
    
    # Create a new user
    user = frappe.get_doc({
        "doctype": "User",
        "email": email,
        "first_name": first_name,
        "last_name": last_name,
		"full_name": full_name,
        "enabled": 1,
        "user_type": "Website User",
		"send_welcome_email": 0
    })
    
    # Save the user
    user.insert(ignore_permissions=True)
    return email


def generate_short_uuid():
	"""Generate a short UUID (8 characters)"""
	return str(uuid.uuid4()).replace('-', '')[:8]

class ExamSubmission(Document):

	def can_start_exam(self):
		scheduled_start = frappe.get_cached_value(
		"Exam Schedule", self.exam_schedule, "start_date_time"
		)
		if self.exam_started_time:
			frappe.throw("Exam already started at {}".format(self.exam_started_time))

		start_time = datetime.strptime(now(), '%Y-%m-%d %H:%M:%S.%f')
		if start_time < scheduled_start:
			frappe.throw("This exam can be started only after {}".format(scheduled_start))

		return start_time
	
	def on_trash(self):
		frappe.db.delete("Exam Messages", {"exam_submission": self.name})
		frappe.db.delete("Exam Certificate", {"exam_submission": self.name})

		# Only attempt to clean up S3 files if the exam used video proctoring or screen recording.
		exam_doc = frappe.db.get_value("Exam", self.exam, ["enable_video_proctoring", "enable_screen_recording"], as_dict=True)
		if not exam_doc or (not exam_doc.enable_video_proctoring and not exam_doc.enable_screen_recording):
			return

		try:
			settings = frappe.get_cached_doc("Exam Settings")
			s3_client = get_s3_client()

			paginator = s3_client.get_paginator('list_objects_v2')
			for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=self.name):
				if 'Contents' in page:
					objects_to_delete = [{'Key': obj['Key']} for obj in page['Contents']]
					if objects_to_delete:
						s3_client.delete_objects(
							Bucket=settings.s3_bucket,
							Delete={'Objects': objects_to_delete}
						)
		except Exception as e:
			frappe.log_error(
				message=f"Error deleting videos for exam submission {self.name}: {str(e)}",
				title="exam_submission_video_cleanup",
			)

	
	def before_save(self):
		# if frappe.db.exists(
		# 	"Exam Submission",
		# 	{"candidate": self.candidate, "exam_schedule": self.exam_schedule}
		# ):
		# 	frappe.throw("Duplicate submission exists for {} - {}".format(self.candidate, self.exam_schedule))

		# If this is a new submission, make sure the candidate has the Exam Candidate role
		if self.candidate:
			user = frappe.get_doc("User", self.candidate)
			roles = [ro.role for ro in user.roles]
			if "Exam Candidate" not in roles:
				user.add_roles("Exam Candidate")
				user.save(ignore_permissions=True)

		sched = frappe.get_doc("Exam Schedule", self.exam_schedule)
		if sched.examiners:
			# Check if exam needs proctoring and evaluation before assigning
			exam_doc = frappe.get_doc("Exam", self.exam)
			needs_proctoring = getattr(exam_doc, 'needs_proctoring', True)
			needs_evaluation = exam_doc.question_type != "Choices"
			
			# Only assign if needed and not already assigned
			if (needs_proctoring and not self.assigned_proctor) or (needs_evaluation and not self.assigned_evaluator):
				self.assign_proctor_evaluator()

	def on_update(self):
		if self.has_value_changed("status"):
			notify_proctor_status(self.name, self.status, self.assigned_proctor)

	def assign_proctor_evaluator(self):
		"""
		Assign a proctor and evaluator keeping round robin distribution
		Only assign if proctoring/evaluation is required
		"""
		sched = frappe.get_doc("Exam Schedule", self.exam_schedule)
		
		# Check if exam needs proctoring and evaluation
		exam_doc = frappe.get_doc("Exam", self.exam)
		needs_proctoring = getattr(exam_doc, 'needs_proctoring', True)  # Default to True if field doesn't exist
		needs_evaluation = exam_doc.question_type != "Choices"  # Non-choice questions need manual evaluation
		
		if not needs_proctoring and not needs_evaluation:
			return  # No assignment needed
		
		# Get current assignment counts from database dynamically
		current_counts = get_examiner_assignment_counts(self.exam_schedule)
		
		# Proctor assignment
		if needs_proctoring and not self.assigned_proctor:
			proctors = [ex.examiner for ex in sched.examiners if ex.can_proctor]
			if proctors:
				# Find proctor with least assignments
				next_proctor = min(proctors, key=lambda x: current_counts.get(x, {}).get('proctoring_count', 0))
				self.assigned_proctor = next_proctor

		# Evaluator assignment
		if needs_evaluation and not self.assigned_evaluator:
			evaluators = [ex.examiner for ex in sched.examiners if ex.can_evaluate]
			if evaluators:
				# Find evaluator with least assignments
				next_evaluator = min(evaluators, key=lambda x: current_counts.get(x, {}).get('evaluation_count', 0))
				self.assigned_evaluator = next_evaluator

	def before_insert(self):
		# Check if there are any existing submissions for the same candidate and schedule
		# that are NOT in ["Terminated", "Submitted"]
		existing_doctypes = frappe.get_all(
			"Exam Submission",
			filters={
				"candidate": self.candidate,
				"exam_schedule": self.exam_schedule,
				"status": ("not in", ["Terminated", "Submitted"])
			}
		)
		if existing_doctypes:
			frappe.throw("An active submission already exists for this candidate and schedule.")
			return


		if not self.short_uuid:
			self.short_uuid = generate_short_uuid()

		last_login = frappe.db.get_value("User", self.candidate, "last_login")
		if not last_login:
			self.new_user = 1
			self.reset_password_key = frappe.db.get_value("User", self.candidate, "reset_password_key")

		self.submitted_answers = []


_NO_PROCTOR = object()


def notify_proctor_status(exam_submission, status, proctor=_NO_PROCTOR):
	"""Signal the assigned proctor that a submission changed status.

	Lets the proctor page refresh its candidate lists when a candidate starts,
	submits or is terminated instead of waiting for its next poll. Sent after
	commit; best-effort, the page still polls as a fallback. Call this
	explicitly wherever status is written with frappe.db.set_value, since that
	bypasses the document's on_update.
	"""
	if proctor is _NO_PROCTOR:
		proctor = frappe.db.get_value("Exam Submission", exam_submission, "assigned_proctor")
	if not proctor:
		return
	frappe.publish_realtime(
		"exam_submission_status",
		message={"exam_submission": exam_submission, "status": status},
		user=proctor,
		after_commit=True,
	)


@frappe.whitelist()
def prepare_submission_doc(exam_submission):
	if frappe.db.exists("Exam Answer", {"parent": exam_submission}):
		return

	sub = frappe.db.get_value(
		"Exam Submission", exam_submission, ["exam", "candidate"], as_dict=True
	)
	if not sub:
		frappe.throw("Invalid exam submission.")

	questions = frappe.get_all(
		"Exam Added Question",
		filters={"parent": sub.exam},
		fields=["exam_question"],
		order_by="idx asc",
	)
	if not questions:
		return

	if frappe.get_cached_value("Exam", sub.exam, "randomize_questions"):
		random.shuffle(questions)

	now_ts = frappe.utils.now()
	user = frappe.session.user or "Administrator"

	fields = [
		"name", "creation", "modified", "modified_by", "owner",
		"docstatus", "idx",
		"parent", "parentfield", "parenttype",
		"seq_no", "exam_question", "evaluation_status",
		"marked_for_later", "is_correct", "mark",
	]

	values = []
	for idx, qs in enumerate(questions):
		seq_no = idx + 1
		values.append((
			frappe.generate_hash(length=10),
			now_ts, now_ts, user, user,
			0,
			seq_no,
			exam_submission, "submitted_answers", "Exam Submission",
			seq_no,
			qs["exam_question"],
			"Not Attempted",
			0,
			0,
			0.0,
		))

	frappe.db.bulk_insert("Exam Answer", fields=fields, values=values)
	frappe.db.commit()


@frappe.whitelist()
def get_examiner_assignment_counts(exam_schedule):
	"""
	Get the current assignment counts for all examiners for a specific exam schedule.
	Args:
		exam_schedule (str): The exam schedule name		
	Returns:
		dict: Dictionary with examiner as key and counts as value
			  Format: {examiner_id: {'proctoring_count': int, 'evaluation_count': int}}
	"""
	# Get proctoring counts
	proctor_counts = frappe.db.sql("""
		SELECT assigned_proctor, COUNT(*) as count
		FROM `tabExam Submission`
		WHERE exam_schedule = %s 
		AND assigned_proctor IS NOT NULL 
		AND assigned_proctor != ''
		GROUP BY assigned_proctor
	""", (exam_schedule,), as_dict=True)
	
	# Get evaluation counts
	evaluator_counts = frappe.db.sql("""
		SELECT assigned_evaluator, COUNT(*) as count
		FROM `tabExam Submission`
		WHERE exam_schedule = %s 
		AND assigned_evaluator IS NOT NULL 
		AND assigned_evaluator != ''
		GROUP BY assigned_evaluator
	""", (exam_schedule,), as_dict=True)
	
	# Build the result dictionary
	result = {}
	
	# Add proctoring counts
	for row in proctor_counts:
		examiner = row['assigned_proctor']
		if examiner not in result:
			result[examiner] = {'proctoring_count': 0, 'evaluation_count': 0}
		result[examiner]['proctoring_count'] = row['count']
	
	# Add evaluation counts
	for row in evaluator_counts:
		examiner = row['assigned_evaluator']
		if examiner not in result:
			result[examiner] = {'proctoring_count': 0, 'evaluation_count': 0}
		result[examiner]['evaluation_count'] = row['count']
	
	return result

def can_process_question(doc, member=None):
	"""
	validatior function to run before getting or updating a question
	"""
	if doc.status == "Submitted":
		frappe.throw("Exam submitted!")
	elif doc.status == "Started":
		# check if the exam is ended, if so, submit the exam
		exam_ended, end_time = has_submission_ended(
			doc.name,
			schedule=doc.exam_schedule,
			additional_time_given=doc.additional_time_given,
			submission_status=doc.status,
			sub_started_time=doc.exam_started_time,
		)
		if exam_ended:
			doc.status = "Submitted"
			doc.save(ignore_permissions=True)
			frappe.throw("This exam has ended at {}".format(end_time))
	elif doc.status == "Terminated":
		frappe.throw("Exam is terminated.")
	else:
		frappe.throw("Exam is not started yet.")
	if doc.candidate != (member or frappe.session.user):
		frappe.throw("Invalid exam requested.")


def _validate_submission_writable(exam_submission, candidate, status, member=None,
								   schedule=None, additional_time_given=None,
								   submission_status=None, sub_started_time=None):
	"""
	Lighter version of can_process_question that operates on raw fields, so
	the hot answer-submit path doesn't have to load the full Exam Submission
	doc (which pulls all child Exam Answer rows).

	If the exam window has elapsed, the submission is flipped to Submitted via
	frappe.db.set_value — skipping before_save is safe here because the
	candidate/role/examiner assignment hooks have already run on start_exam.
	"""
	if status == "Submitted":
		frappe.throw("Exam submitted!")
	elif status == "Terminated":
		frappe.throw("Exam is terminated.")
	elif status != "Started":
		frappe.throw("Exam is not started yet.")
	else:
		exam_ended, end_time = has_submission_ended(
			exam_submission,
			schedule=schedule,
			additional_time_given=additional_time_given,
			submission_status=submission_status,
			sub_started_time=sub_started_time,
		)
		if exam_ended:
			frappe.db.set_value("Exam Submission", exam_submission, "status", "Submitted")
			frappe.db.commit()
			frappe.throw("This exam has ended at {}".format(end_time))

	if candidate != (member or frappe.session.user):
		frappe.throw("Invalid exam requested.")


# Minimum gap (seconds) between tracking-info flushes triggered from
# submit_question_response. Without this, every keystroke-driven answer
# save would run calculate_attention_score on the full retina log.
_TRACKING_INFO_MIN_INTERVAL = 30


def _maybe_save_tracking_info(exam_submission):
	"""Persist tracking metrics at most once per _TRACKING_INFO_MIN_INTERVAL.

	end_exam still calls save_tracking_info directly so the final state is
	always captured regardless of this throttle.
	"""
	cache_key = f"tracking_flush:{exam_submission}"
	if frappe.cache().get_value(cache_key):
		return False
	frappe.cache().set_value(
		cache_key, 1, expires_in_sec=_TRACKING_INFO_MIN_INTERVAL
	)
	# Proctoring metrics must never break answer submission. Swallow and log any
	# failure so a bad tracking flush can't surface as an internal error to the
	# candidate mid-exam.
	try:
		return save_tracking_info(exam_submission)
	except Exception:
		frappe.log_error(
			f"save_tracking_info failed for {exam_submission}",
			"exam tracking flush",
		)
		return False

def get_submitted_questions(exam_submission, fields=["exam_question"]):
	all_submitted = frappe.db.get_all(
		"Exam Answer",
		filters={"parent": exam_submission, "evaluation_status": ("!=", "Not Attempted")},
		fields=fields,
		order_by="seq_no asc"
	)

	return all_submitted

def get_current_qs(exam_submission):
	"""
	Current qs: last qs attempted
	Next qs: next valid qs
	"""
	all_attempted = frappe.db.get_all(
		"Exam Answer",
		filters={"parent": exam_submission, "evaluation_status": ("!=", "Not Attempted")},
		fields=["exam_question", "seq_no"],
		order_by="seq_no asc"
	)
	if all_attempted:
		attempted_qs = all_attempted[-1]["exam_question"]
		qs_no = all_attempted[-1]["seq_no"]
		
		return attempted_qs, qs_no
	else:
		return None, None
	

@frappe.whitelist()
def start_exam(exam_submission=None):
	"""
	Mark an exam as started and return the end time.

	Uses lightweight db.set_value instead of a full doc.save() to avoid
	loading and re-saving all child Exam Answer rows — critical when 100+
	candidates start the same exam simultaneously.
	"""
	assert exam_submission
	sub = frappe.db.get_value(
		"Exam Submission", exam_submission,
		["candidate", "status", "exam_schedule", "exam_started_time", "additional_time_given"],
		as_dict=True,
	)
	if not sub:
		frappe.throw("Invalid exam submission.")
	if sub.status == "Started":
		return True

	if frappe.session.user != sub.candidate:
		raise PermissionError("Incorrect exam for the user.")

	scheduled_start = frappe.get_cached_value(
		"Exam Schedule", sub.exam_schedule, "start_date_time"
	)
	if sub.exam_started_time:
		frappe.throw("Exam already started at {}".format(sub.exam_started_time))

	start_time = datetime.strptime(now(), '%Y-%m-%d %H:%M:%S.%f')
	if start_time < scheduled_start:
		frappe.throw("This exam can be started only after {}".format(scheduled_start))

	frappe.db.set_value("Exam Submission", exam_submission, {
		"status": "Started",
		"exam_started_time": start_time,
	})
	notify_proctor_status(exam_submission, "Started")
	frappe.db.commit()

	sched = frappe.get_cached_value(
		"Exam Schedule", sub.exam_schedule,
		["start_date_time", "duration"],
		as_dict=True,
	)

	end_time = sched.start_date_time + timedelta(minutes=sched.duration) + \
		timedelta(minutes=sub.additional_time_given)

	return {"end_time": end_time}


@frappe.whitelist()
def end_exam(exam_submission=None):
	"""
	Submit Candidate exam.

	Uses lightweight queries instead of a full doc.save() to avoid
	loading and re-saving all child Exam Answer rows.
	"""
	assert exam_submission
	sub = frappe.db.get_value(
		"Exam Submission", exam_submission,
		["candidate", "status", "exam"],
		as_dict=True,
	)
	if not sub:
		frappe.throw("Invalid exam submission.")

	if frappe.session.user != sub.candidate:
		raise PermissionError("You don't have access to this exam.")

	if sub.status == "Started":
		try:
			save_tracking_info(exam_submission)
		except Exception:
			frappe.log_error(
				f"save_tracking_info failed during end_exam for {exam_submission}",
				"exam tracking flush",
			)

		answers = frappe.get_all(
			"Exam Answer",
			filters={"parent": exam_submission},
			fields=["mark", "is_correct", "evaluation_status"],
		)
		total_marks, evaluation_status, result_status = evaluation_values(
			sub.exam, answers
		)
		frappe.db.set_value("Exam Submission", exam_submission, {
			"status": "Submitted",
			"exam_submitted_time": frappe.utils.now(),
			"total_marks": total_marks,
			"evaluation_status": evaluation_status,
			"result_status": result_status,
		})

		cache_key = f"tracking_data:{exam_submission}"
		frappe.cache().delete_value(cache_key)

		notify_proctor_status(exam_submission, "Submitted")
		frappe.db.commit()

	exam = frappe.get_cached_value(
		"Exam", sub.exam,
		["show_result", "question_type"],
		as_dict=True
	)
	if exam["question_type"] == "Choices" \
		and exam["show_result"] == "After Exam Submission":
		return {"show_result": 1}

	return {"show_result": 0}

@frappe.whitelist()
def _get_submission_question_count(exam_submission):
	"""Actual number of Exam Answer rows for this submission, cached in Redis."""
	cache_key = f"submission_qs_count:{exam_submission}"
	count = frappe.cache().get_value(cache_key)
	if count is None:
		count = frappe.db.count("Exam Answer", {"parent": exam_submission})
		frappe.cache().set_value(cache_key, count, expires_in_sec=21600)
	return count


@frappe.whitelist()
def get_question(exam_submission=None, qsno=1):
	"""
	Single function to fetch a new question or a submitted one.
	> get qs from cache, if not there, get from db
	"""
	assert exam_submission
	qs_no = int(qsno)

	sub_status, exam_schedule, exam, additional_time_given, exam_started_time = frappe.db.get_value(
		"Exam Submission", exam_submission,
		["status", "exam_schedule", "exam", "additional_time_given", "exam_started_time"],
	)
	if get_schedule_status(exam_schedule) != "Ongoing":
		frappe.throw("Exam is not ongoing or has ended.")

	if sub_status != "Started":
		frappe.throw("Exam is not started yet.")
	exam_ended, _ = has_submission_ended(
		exam_submission,
		schedule=exam_schedule,
		additional_time_given=additional_time_given,
		submission_status=sub_status,
		sub_started_time=exam_started_time,
	)
	if exam_ended:
		frappe.throw("Exam has ended.")

	total_qs = _get_submission_question_count(exam_submission)
	if qs_no < 1 or qs_no > total_qs:
		frappe.throw("Invalid question number requested: {}".format(qs_no))

	answer_doc = frappe.db.get_value("Exam Answer", {"parent": exam_submission, "seq_no": qs_no}, "*")
	if not answer_doc:
		frappe.throw("Invalid question requested.")

	try:
		question_doc = frappe.get_cached_doc("Exam Question", answer_doc["exam_question"])
	except frappe.DoesNotExistError:
		frappe.throw("Invalid question requested.")

	help_show = question_doc.help_show or "Do not show"
	help_type = question_doc.help_type or "Text"
	help_quiz = []
	if help_show != "Do not show":
		help_quiz = [
			{
				"quiz_question": r.quiz_question,
				"choice_1": r.choice_1,
				"choice_2": r.choice_2,
				"choice_3": r.choice_3,
				"correct_choice": r.correct_choice,
			}
			for r in (question_doc.help_quiz or [])
		]

	help_embed_url = ""
	if help_type == "YouTube Video" and question_doc.help_link:
		from exampro.exam_pro.doctype.exam_question.exam_question import extract_youtube_id
		vid = extract_youtube_id(question_doc.help_link)
		if vid:
			help_embed_url = f"https://www.youtube-nocookie.com/embed/{vid}"
	elif help_type == "Google Slides" and question_doc.help_link:
		link = (question_doc.help_link or "").strip().rstrip("/")
		if "/embed" not in link:
			link = link.replace("/edit", "").replace("/pub", "") + "/embed"
		help_embed_url = link

	res = {
		"question": question_doc.question,
		"qs_no": answer_doc["seq_no"],
		"name": question_doc.name,
		"type": question_doc.type,
		"description_image": resolve_question_image(question_doc.description_image),
		"option_1": question_doc.option_1,
		"option_2": question_doc.option_2,
		"option_3": question_doc.option_3,
		"option_4": question_doc.option_4,
		"option_1_image": resolve_question_image(question_doc.option_1_image),
		"option_2_image": resolve_question_image(question_doc.option_2_image),
		"option_3_image": resolve_question_image(question_doc.option_3_image),
		"option_4_image": resolve_question_image(question_doc.option_4_image),
		"multiple": question_doc.multiple,
		# submitted answer
		"marked_for_later": answer_doc["marked_for_later"],
		"answer": answer_doc["answer"],
		# optional training help text
		"help_show": help_show,
		"help_type": help_type,
		"help_minimum_reading_time": (
			frappe.db.get_value("Exam Question Category", question_doc.category, "help_minimum_reading_time") or 0
		) if question_doc.category else 0,
		"help_text": question_doc.help_text or "",
		"help_embed_url": help_embed_url,
		"helper_text_image": resolve_question_image(question_doc.helper_text_image),
		"help_quiz": help_quiz,
	}

	return res


@frappe.whitelist()
def submit_question_response(exam_submission=None, qs_name=None, answer="", markdflater=0, qs_no=None):
	"""
	Submit response and add marks if applicable
	"""
	assert exam_submission, qs_name

	# Pull only the fields needed for validation. Avoids loading the parent
	# Exam Submission doc with all its child Exam Answer rows on every save.
	sub = frappe.db.get_value(
		"Exam Submission",
		exam_submission,
		["candidate", "status", "exam_schedule", "additional_time_given", "exam_started_time"],
		as_dict=True,
	)
	if not sub:
		raise PermissionError("Invalid submission.")
	if frappe.session.user != sub.candidate:
		raise PermissionError("You don't have access to submit and answer.")

	_validate_submission_writable(
		exam_submission, sub.candidate, sub.status,
		schedule=sub.exam_schedule,
		additional_time_given=sub.additional_time_given,
		submission_status=sub.status,
		sub_started_time=sub.exam_started_time,
	)
	_maybe_save_tracking_info(exam_submission)

	# A question can be added to an exam at multiple positions, so the same
	# exam_question may map to multiple Exam Answer rows. Disambiguate by seq_no.
	answer_filters = {"parent": exam_submission, "exam_question": qs_name}
	if qs_no:
		answer_filters["seq_no"] = int(qs_no)
	answer_docname = frappe.db.get_value("Exam Answer", answer_filters, "name")
	if not answer_docname:
		frappe.throw("Invalid question requested.")

	result_doc = frappe.get_doc("Exam Answer", answer_docname)
	result_doc.answer = answer
	result_doc.marked_for_later = markdflater
	result_doc.evaluation_status = "Pending"
	result_doc.save(ignore_permissions=True)

	return {
		"qs_name": qs_name,
		"qs_no": result_doc.seq_no,
		# 0/1 for Choices (set by ExamAnswer.before_save), None for User Input
		"is_correct": result_doc.is_correct,
	}


@frappe.whitelist()
def post_exam_message(exam_submission=None, message=None, type_of_message="General", warning_type="other"):
	"""
	Submit response and add marks if applicable
	"""
	assert exam_submission
	assert message

	doc = frappe.get_doc("Exam Submission", exam_submission)

	# check of the logged in user is same as exam submission candidate
	if frappe.session.user not in [doc.candidate, doc.assigned_proctor]:
		raise PermissionError("You don't have access to post messages.")

	type_of_user = "System"
	if frappe.session.user == doc.assigned_proctor:
		type_of_user = "Proctor"
	elif frappe.session.user == doc.candidate:
		type_of_user = "Candidate"

	tnow = frappe.utils.now()
	msg_doc = frappe.get_doc({
		"doctype": "Exam Messages",
		"exam_submission": exam_submission,
		"timestamp": tnow,
		"from": type_of_user,
		"from_user": frappe.session.user,
		"message": message,
		"type_of_message": type_of_message,
		"warning_type": warning_type
	})
	msg_doc.insert(ignore_permissions=True)

	# Check if the warning is for tab change and update the warning count
	if warning_type == "tabchange":
		# Count the number of tabchange warnings for this exam submission
		warning_count = frappe.db.count("Exam Messages", 
			filters={"exam_submission": exam_submission, "warning_type": "tabchange"})

		# Get the max_warning_count from Exam
		max_warning_count = frappe.get_value("Exam", doc.exam, "max_warning_count")

		# If warning count exceeds max_warning_count, terminate the exam
		if warning_count >= max_warning_count:
			doc.reload()
			# Never override a finished/terminated exam. A late tab-change
			# warning (e.g. the unload that fires on the post-submit redirect)
			# must not flip a Submitted exam to Terminated.
			if doc.status not in ("Terminated", "Submitted"):
				doc.status = "Terminated"
				doc.save(ignore_permissions=True)
				frappe.db.commit()

				# Add a message for exam termination
				terminate_msg = frappe.get_doc({
					"doctype": "Exam Messages",
					"exam_submission": exam_submission,
					"timestamp": frappe.utils.now(),
					"from": "System",
					"from_user": "Administrator",
					"message": "Exam terminated due to excessive tab changes.",
					"type_of_message": "Critical",
					"warning_type": "other"
				})
				terminate_msg.insert(ignore_permissions=True)
	
	# Terminate when webcam has been disconnected for the full grace period
	elif warning_type == "nowebcamtimeout":
		doc.reload()
		if doc.status not in ("Terminated", "Submitted"):
			doc.status = "Terminated"
			doc.save(ignore_permissions=True)
			frappe.db.commit()

			terminate_msg = frappe.get_doc({
				"doctype": "Exam Messages",
				"exam_submission": exam_submission,
				"timestamp": frappe.utils.now(),
				"from": "System",
				"from_user": "Administrator",
				"message": "Exam terminated due to webcam disconnection for 60 seconds.",
				"type_of_message": "Critical",
				"warning_type": "nowebcamtimeout"
			})
			terminate_msg.insert(ignore_permissions=True)

	# Terminate when no face has been visible for the full grace period
	elif warning_type == "nofacetimeout":
		doc.reload()
		if doc.status not in ("Terminated", "Submitted"):
			doc.status = "Terminated"
			doc.save(ignore_permissions=True)
			frappe.db.commit()

			terminate_msg = frappe.get_doc({
				"doctype": "Exam Messages",
				"exam_submission": exam_submission,
				"timestamp": frappe.utils.now(),
				"from": "System",
				"from_user": "Administrator",
				"message": "Exam terminated because no face was visible to the camera for 60 seconds.",
				"type_of_message": "Critical",
				"warning_type": "nofacetimeout"
			})
			terminate_msg.insert(ignore_permissions=True)

	return {"status": 1}

@frappe.whitelist()
def terminate_exam(exam_submission, check_permission=True):
	doc = frappe.get_doc("Exam Submission", exam_submission)
	# only proctor can terminate exam
	if check_permission:
		if frappe.session.user != doc.assigned_proctor:
			raise PermissionError("No permission to terminate this exam.")
	doc.status = "Terminated"
	doc.save(ignore_permissions=True)
	frappe.db.commit()

	# add a message
	post_exam_message(
		exam_submission,
		message="Exam is terminated.",
		type_of_message="Critical"
	)

	return {"status": "Terminated"}



@frappe.whitelist()
def exam_messages(exam_submission=None):
	"""
	Get messages
	"""
	assert exam_submission
	doc = frappe.get_doc("Exam Submission", exam_submission, ignore_permissions=True)

	is_manager = "Exam Manager" in frappe.get_roles()
	if frappe.session.user not in [doc.candidate, doc.assigned_proctor] and not is_manager:
		raise PermissionError("You don't have access to view messages.")

	res = frappe.get_all(
		"Exam Messages", filters={
		"exam_submission": exam_submission
		}, fields=["creation", "from", "message", "type_of_message"],
		ignore_permissions=True
	)
	for idx, msg in enumerate(res):
		res[idx]["creation"] = res[idx]["creation"].isoformat()

	# sort by datetime
	res = sorted(res, key=lambda x: x['creation'])

	return {"messages": res}


@frappe.whitelist()
def exam_overview(exam_submission=None):
	"""
	return list of questions and its status
	"""
	assert exam_submission

	# Restrict to the candidate (or assigned proctor for live monitoring)
	candidate, assigned_proctor = frappe.db.get_value(
		"Exam Submission", exam_submission, ["candidate", "assigned_proctor"]
	) or (None, None)
	if frappe.session.user not in [candidate, assigned_proctor]:
		raise PermissionError("You don't have access to view this exam overview.")

	all_submitted = get_submitted_questions(
		exam_submission, fields=["marked_for_later", "exam_question", "answer", "seq_no"]
	)
	total_questions = _get_submission_question_count(exam_submission)
	res = {
		"exam_submission": exam_submission,
		"submitted": {},
		"total_questions": total_questions,
		"total_answered": 0,
		"total_marked_for_later": 0,
		"total_not_attempted": 0
	}

	for idx, resitem in enumerate(all_submitted):
		res["submitted"][resitem["seq_no"]] = {
			"name": resitem["exam_question"],
			"marked_for_later": resitem["marked_for_later"],
			"answer": resitem["answer"]
			}
		if resitem["marked_for_later"]:
			res["total_marked_for_later"] += 1
		elif resitem["answer"]:
			res["total_answered"] += 1

	# find total non-attempted
	res["total_not_attempted"] = res["total_questions"] - \
		res["total_answered"] - res["total_marked_for_later"]

	return res

def get_videos(exam_submission, ttl=None):
	"""
	Get list of videos. Optional cache the urls with ttl
	"""
	cache_key = f"exampro:video_list:{exam_submission}"
	cached_response = frappe.cache().get_value(cache_key, expires=True)
	if cached_response:
		return cached_response

	try:
		settings = frappe.get_cached_doc("Exam Settings")
		s3_client = get_s3_client()
		res = {"videos": {}}

		paginator = s3_client.get_paginator('list_objects_v2')
		for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=exam_submission):
			if 'Contents' in page:
				for obj in page['Contents']:
					if not obj['Key'].endswith('.webm'):
						continue

					filetimestamp = obj['Key'].split("/")[-1][:-4]
					cached_url = frappe.cache().get_value(obj['Key'], expires=True)
					if not cached_url:
						presigned_url = s3_client.generate_presigned_url(
							'get_object', Params={
								'Bucket': settings.s3_bucket,
								'Key': obj['Key']},
								ExpiresIn=ttl
						)
						res["videos"][filetimestamp] = presigned_url
						if ttl:
							frappe.cache().set_value(obj['Key'], presigned_url, expires_in_sec=ttl)
					else:
						res["videos"][filetimestamp] = cached_url

		frappe.cache().set_value(cache_key, res, expires_in_sec=15)
		return res
	except Exception as e:
		# Log the specific error for debugging
		frappe.log_error(f"S3 connection error in get_videos for {exam_submission}: {str(e)}", "S3 Connection Error")
		
		# Check for common botocore/S3 connection issues
		error_msg = str(e).lower()
		if any(keyword in error_msg for keyword in ['connection', 'timeout', 'network', 'botocore', 'endpoint']):
			frappe.logger().warning(f"S3 connectivity issue for exam_submission {exam_submission}: {str(e)}")
		
		# Return empty videos dict instead of crashing
		return {"videos": {}}

@frappe.whitelist()
def exam_video_list(exam_submission):
	"""
	Get the list of videos from s3
	"""
	assert exam_submission
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Please login to access this page."))

	exam = frappe.db.get_value("Exam Submission", exam_submission, "exam")
	if not frappe.db.get_value("Exam", exam, "enable_video_proctoring"):
		return {"videos": {}}

	try:
		res = get_videos(exam_submission)
	except Exception:
		frappe.log_error("Error retrieving videos for exam submission", "exam_video_list error")
		res = {"videos": {}}

	return res

#########################
### Examiner APIs ########
#########################
@frappe.whitelist()
def proctor_video_list(exam_submission=None):
	"""Get the list of videos from s3."""
	assert exam_submission
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Please login to access this page."))

	assigned_proctor = frappe.get_cached_value(
		"Exam Submission", exam_submission, "assigned_proctor"
	)
	is_manager = "Exam Manager" in frappe.get_roles()
	if frappe.session.user != assigned_proctor and not is_manager:
		raise frappe.PermissionError(_("No permission to access this exam."))

	exam = frappe.get_cached_value(
		"Exam Submission", exam_submission, "exam"
	)
	if not frappe.get_cached_value("Exam", exam, "enable_video_proctoring"):
		return {"videos": {}}

	ttl = frappe.get_cached_value("Exam", exam, "duration") * 60 + 900

	try:
		res = get_videos(exam_submission, ttl)
	except Exception as e:
		frappe.log_error(f"Error retrieving videos for exam submission {exam_submission}: {str(e)}", "proctor_video_list error")
		# Return empty video list instead of failing
		res = {"videos": {}}
		
		# Check if it's a botocore connection error specifically
		if "botocore" in str(type(e).__module__) and ("connection" in str(e).lower() or "timeout" in str(e).lower()):
			frappe.msgprint(_("Unable to connect to video storage. Videos may be temporarily unavailable."), 
							title=_("Storage Connection Error"), indicator="orange")

	return res


@frappe.whitelist()
def proctor_video_list_batch(exam_submissions=None):
	"""Get video lists for multiple submissions in one call."""
	if not exam_submissions:
		return {"results": {}}
	if isinstance(exam_submissions, str):
		exam_submissions = frappe.parse_json(exam_submissions)

	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Please login to access this page."))

	is_manager = "Exam Manager" in frappe.get_roles()

	rows = frappe.db.sql(
		"""SELECT name, assigned_proctor, exam
		   FROM `tabExam Submission`
		   WHERE name IN %s""",
		[exam_submissions],
		as_dict=True,
	)
	submission_map = {r.name: r for r in rows}

	results = {}
	for name in exam_submissions:
		row = submission_map.get(name)
		if not row:
			continue
		if not is_manager and frappe.session.user != row.assigned_proctor:
			continue
		if not frappe.get_cached_value("Exam", row.exam, "enable_video_proctoring"):
			results[name] = {"videos": {}}
			continue

		ttl = frappe.get_cached_value("Exam", row.exam, "duration") * 60 + 900
		try:
			results[name] = get_videos(name, ttl)
		except Exception as e:
			frappe.log_error(
				f"Error retrieving videos for {name}: {e!s}",
				"proctor_video_list_batch error",
			)
			results[name] = {"videos": {}}

	return {"results": results}


@frappe.whitelist()
def get_submission_gaze_data(exam_submission=None):
	"""Return gaze / attention metrics for the proctor archive and modal charts."""
	assert exam_submission
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Please login to access this page."))

	assigned_proctor = frappe.get_cached_value(
		"Exam Submission", exam_submission, "assigned_proctor"
	)
	is_manager = "Exam Manager" in frappe.get_roles()
	if frappe.session.user != assigned_proctor and not is_manager:
		raise frappe.PermissionError(_("No permission to access this exam."))

	fields = [
		"retina_location_log", "face_count_changes",
		"total_away_time", "total_distracted_time",
		"attention_score", "exam_started_time", "exam_submitted_time",
	]
	data = frappe.db.get_value("Exam Submission", exam_submission, fields, as_dict=True)
	return data or {}

def _human_size(num_bytes):
	"""Render a byte count as a short human-readable string (e.g. 1.2 MB)."""
	try:
		size = float(num_bytes)
	except (TypeError, ValueError):
		return "-"
	for unit in ("B", "KB", "MB", "GB", "TB"):
		if size < 1024 or unit == "TB":
			return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
		size /= 1024

@frappe.whitelist()
def inspect_video_files(exam_submission=None):
	"""
	List the raw proctoring video objects stored under this submission's prefix
	in S3/R2, with metadata (key, size, last-modified) and a short-lived
	presigned download URL. Powers the desk "Inspect video files" action.

	Desk-only: gated on read permission for the Exam Submission record.
	"""
	assert exam_submission
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Please login to access this page."))
	if not frappe.has_permission("Exam Submission", "read", doc=exam_submission):
		raise frappe.PermissionError(_("No permission to access this exam submission."))

	settings = frappe.get_cached_doc("Exam Settings")
	files = []
	try:
		s3_client = get_s3_client()
		paginator = s3_client.get_paginator('list_objects_v2')
		for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=exam_submission):
			for obj in page.get('Contents', []):
				key = obj['Key']
				last_modified = obj.get('LastModified')
				url = s3_client.generate_presigned_url(
					'get_object',
					Params={'Bucket': settings.s3_bucket, 'Key': key},
					ExpiresIn=900,  # 15 min — enough to open/download for inspection
				)
				files.append({
					"key": key,
					"filename": key.split("/")[-1],
					"size": obj.get('Size', 0),
					"size_human": _human_size(obj.get('Size', 0)),
					"last_modified": last_modified.isoformat() if last_modified else None,
					"url": url,
				})
	except Exception as e:
		frappe.log_error(
			f"Error inspecting video files for {exam_submission}: {str(e)}",
			"inspect_video_files error",
		)
		frappe.throw(_("Unable to list video files. Please check storage configuration."))

	# Oldest first — keys are `{submission}/{ms_timestamp}-{rand}.webm`, so a
	# lexical sort on the key is also chronological.
	files.sort(key=lambda f: f["key"])
	return {
		"bucket": settings.s3_bucket,
		"prefix": exam_submission,
		"count": len(files),
		"files": files,
	}

def _assert_can_upload_media(exam_submission, feature_field="enable_video_proctoring"):
	"""
	Authorize the current session to upload a proctoring artifact for this submission.
	Returns the submission row (dict) on success; raises otherwise.

	All checks are performed against the database, not client-supplied data,
	so a tampered browser cannot bypass them by sending fake fields.
	"""
	if not exam_submission:
		raise frappe.PermissionError(_("Submission is required."))
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Please login to access this page."))

	sub = frappe.db.get_value(
		"Exam Submission",
		exam_submission,
		["candidate", "status", "exam", "exam_schedule", "additional_time_given", "exam_started_time"],
		as_dict=True,
	)
	if not sub:
		raise frappe.PermissionError(_("Invalid exam submission."))
	if sub.candidate != frappe.session.user:
		raise frappe.PermissionError(_("Exam does not belong to the user."))
	if sub.status != "Started":
		raise frappe.PermissionError(_("Exam is not active."))
	if not frappe.get_cached_value("Exam", sub.exam, feature_field):
		raise frappe.PermissionError(_("{0} is not enabled for this exam.").format(feature_field))

	ended, _end_time = has_submission_ended(
		exam_submission,
		schedule=sub.exam_schedule,
		additional_time_given=sub.additional_time_given,
		submission_status=sub.status,
		sub_started_time=sub.exam_started_time,
	)
	if ended:
		raise frappe.PermissionError(_("Exam has ended."))

	return sub


@frappe.whitelist()
def get_video_upload_url(exam_submission=None, chunk_size=None):
	"""
	Mint a short-lived, single-key presigned PUT so the browser can upload one
	proctoring chunk directly to S3/R2, bypassing the Frappe request path.

	Tamper-proofing:
	- Auth/state checks against DB on every mint.
	- The S3 key is server-generated (submission prefix + ms timestamp + random
	  suffix). The candidate cannot choose it, predict future keys, or
	  overwrite past keys.
	- Content-Type is signed and pinned to video/webm.
	- chunk_size is required, server-validated against MAX_VIDEO_CHUNK_BYTES,
	  and signed into the URL as Content-Length. The browser auto-sets
	  Content-Length from the actual body, so a tampered client can't send
	  more bytes than declared without breaking the signature.
	- Per-submission rate limit (5s) prevents URL-mint flooding.
	- 60s URL TTL.
	"""
	_assert_can_upload_media(exam_submission, "enable_video_proctoring")

	# Validate declared size up-front so we never sign a URL that allows an
	# oversize upload.
	if chunk_size is None:
		frappe.throw(_("chunk_size is required."))
	try:
		chunk_size = int(chunk_size)
	except (TypeError, ValueError):
		frappe.throw(_("chunk_size must be an integer."))
	if chunk_size < 1 or chunk_size > MAX_VIDEO_CHUNK_BYTES:
		frappe.throw(
			_("chunk_size must be between 1 and {0} bytes.").format(MAX_VIDEO_CHUNK_BYTES)
		)

	cache = frappe.cache()
	rate_key = f"video_upload_url_mint:{exam_submission}"
	last = cache.get_value(rate_key)
	now_ts = time.time()
	if last is not None:
		try:
			elapsed = now_ts - float(last)
		except (TypeError, ValueError):
			elapsed = VIDEO_UPLOAD_URL_MIN_INTERVAL
		if elapsed < VIDEO_UPLOAD_URL_MIN_INTERVAL:
			frappe.throw(
				_("Upload URL requested too frequently."),
				frappe.TooManyRequestsError,
			)
	cache.set_value(rate_key, now_ts, expires_in_sec=60)

	settings = frappe.get_cached_doc("Exam Settings")
	bucket = settings.s3_bucket
	if not bucket:
		frappe.throw(_("Storage bucket is not configured."))

	# Server-controlled key. Random suffix makes it unguessable so previous
	# chunks cannot be overwritten by replaying a stale URL request.
	key = "{sub}/{ts}-{rand}.webm".format(
		sub=exam_submission,
		ts=int(now_ts * 1000),
		rand=secrets.token_hex(4),
	)

	content_type = "video/webm"
	s3_client = get_s3_client()
	try:
		url = s3_client.generate_presigned_url(
			ClientMethod="put_object",
			Params={
				"Bucket": bucket,
				"Key": key,
				"ContentType": content_type,
				"ContentLength": chunk_size,
			},
			ExpiresIn=VIDEO_UPLOAD_URL_TTL,
			HttpMethod="PUT",
		)
	except Exception as e:
		frappe.log_error(
			f"Failed to mint presigned PUT for {exam_submission}: {e}",
			"Video upload URL error",
		)
		frappe.throw(_("Unable to prepare video upload. Please retry."))

	return {
		"url": url,
		"method": "PUT",
		"key": key,
		"headers": {"Content-Type": content_type},
		"expected_size": chunk_size,
		"max_bytes": MAX_VIDEO_CHUNK_BYTES,
		"expires_in": VIDEO_UPLOAD_URL_TTL,
	}

@frappe.whitelist()
def get_screenshot_upload_url(exam_submission=None, file_size=None):
	"""
	Mint a presigned PUT URL for uploading a screenshot to S3/R2.
	Same security model as get_video_upload_url but for JPEG screenshots.
	"""
	_assert_can_upload_media(exam_submission, "enable_screen_recording")

	if file_size is None:
		frappe.throw(_("file_size is required."))
	try:
		file_size = int(file_size)
	except (TypeError, ValueError):
		frappe.throw(_("file_size must be an integer."))
	if file_size < 1 or file_size > MAX_SCREENSHOT_BYTES:
		frappe.throw(
			_("file_size must be between 1 and {0} bytes.").format(MAX_SCREENSHOT_BYTES)
		)

	cache = frappe.cache()
	rate_key = f"screenshot_upload_url_mint:{exam_submission}"
	last = cache.get_value(rate_key)
	now_ts = time.time()
	if last is not None:
		try:
			elapsed = now_ts - float(last)
		except (TypeError, ValueError):
			elapsed = SCREENSHOT_UPLOAD_URL_MIN_INTERVAL
		if elapsed < SCREENSHOT_UPLOAD_URL_MIN_INTERVAL:
			frappe.throw(
				_("Upload URL requested too frequently."),
				frappe.TooManyRequestsError,
			)
	cache.set_value(rate_key, now_ts, expires_in_sec=60)

	settings = frappe.get_cached_doc("Exam Settings")
	bucket = settings.s3_bucket
	if not bucket:
		frappe.throw(_("Storage bucket is not configured."))

	key = "{sub}/screenshots/{ts}-{rand}.jpg".format(
		sub=exam_submission,
		ts=int(now_ts * 1000),
		rand=secrets.token_hex(4),
	)

	content_type = "image/jpeg"
	s3_client = get_s3_client()
	try:
		url = s3_client.generate_presigned_url(
			ClientMethod="put_object",
			Params={
				"Bucket": bucket,
				"Key": key,
				"ContentType": content_type,
				"ContentLength": file_size,
			},
			ExpiresIn=SCREENSHOT_UPLOAD_URL_TTL,
			HttpMethod="PUT",
		)
	except Exception as e:
		frappe.log_error(
			f"Failed to mint presigned PUT for screenshot {exam_submission}: {e}",
			"Screenshot upload URL error",
		)
		frappe.throw(_("Unable to prepare screenshot upload. Please retry."))

	return {
		"url": url,
		"method": "PUT",
		"key": key,
		"headers": {"Content-Type": content_type},
	}


@frappe.whitelist()
def get_screenshot_list(exam_submission=None):
	"""
	List screenshot files stored under {submission}/screenshots/ in S3/R2,
	returning presigned GET URLs for the desk-form gallery viewer.
	"""
	assert exam_submission
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Please login to access this page."))
	if not frappe.has_permission("Exam Submission", "read", doc=exam_submission):
		raise frappe.PermissionError(_("No permission to access this exam submission."))

	settings = frappe.get_cached_doc("Exam Settings")
	screenshots = []
	prefix = f"{exam_submission}/screenshots/"
	try:
		s3_client = get_s3_client()
		paginator = s3_client.get_paginator("list_objects_v2")
		for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=prefix):
			for obj in page.get("Contents", []):
				key = obj["Key"]
				filename = key.split("/")[-1]
				url = s3_client.generate_presigned_url(
					"get_object",
					Params={"Bucket": settings.s3_bucket, "Key": key},
					ExpiresIn=900,
				)
				screenshots.append({
					"key": key,
					"filename": filename,
					"size": obj.get("Size", 0),
					"url": url,
				})
	except Exception as e:
		frappe.log_error(
			f"Error listing screenshots for {exam_submission}: {e}",
			"get_screenshot_list error",
		)
		return {"screenshots": []}

	screenshots.sort(key=lambda s: s["key"])
	return {"screenshots": screenshots}


def val_secs(securities):
	for row in securities:
		print(row["qty"], row["isin"])
	return {"done": 1}

@frappe.whitelist()
def ping(securities):
	return val_secs(securities)


# def send_registration_email(uname, uemail, exam_name, sched_time, duration):
# 		context = {
# 			"exam": exam_name,
# 			"scheduled_time": self.start_date_time
# 		}
# 		# Retrieve the email template document
# 		email_template = frappe.get_doc("Email Template", "Exam Proctor Assignment")

# 		# Render the subject and message
# 		subject = frappe.render_template(email_template.subject, context)
# 		message = frappe.render_template(email_template.response, context)

# 		member_email = frappe.db.get_value("User", self.examiner, "email")
# 		frappe.sendmail(
# 			recipients=[user_email],
# 			subject=subject,
# 			message=message,
# 		)
# 		frappe.db.set_value("Examiner", examiner.name, "notification_sent", 1)


@frappe.whitelist()
def register_candidate(schedule='', user_email='', user_name=''):
	"""
	External API to register candidate
	Create the user if nit exists

	# TODO
	# validate email
	# assert schedule is valid, public, can register
	"""
	assert schedule, "Exam schedule is required."
	assert user_email, "User email is required."
	assert user_name, "User name is required."


	assert frappe.db.exists("Exam Schedule", schedule), "Invalid exam schedule."
	create_website_user(user_name, user_email)
	user = frappe.get_doc("User", user_email)
	roles = [ro.role for ro in user.roles]
	if "Exam Candidate" not in roles:
		user.add_roles("Exam Candidate")
		user.save(ignore_permissions=True)
		frappe.db.commit()

	if not frappe.db.exists({"doctype": "Exam Submission", "candidate": user_email, "exam_schedule": schedule}):
		new_submission = frappe.get_doc(
			{"doctype": "Exam Submission", "candidate": user_email, "exam_schedule": schedule}
		)
		new_submission.insert(ignore_permissions=True)
		frappe.db.commit()


def has_submission_ended(exam_submission, schedule=None, additional_time_given=None, submission_status=None, sub_started_time=None):
	"""
	End time is schedule start time + duration + additional time given
	returns True, end_time if exam has ended
	"""
	if schedule is None or additional_time_given is None:
		schedule, additional_time_given = frappe.get_cached_value("Exam Submission", exam_submission, ["exam_schedule", "additional_time_given"])
	if submission_status is None or sub_started_time is None:
		submission_status, sub_started_time = frappe.get_cached_value("Exam Submission", exam_submission, ["status", "exam_started_time"])
	scheduled_start, duration, schedule_type = frappe.get_cached_value(
	"Exam Schedule", schedule, ["start_date_time", "duration", "schedule_type"]
	)
	if submission_status != "Started":
		frappe.throw(_("Exam is not started yet."))

	if schedule_type == "Flexible":
		end_time = sub_started_time + timedelta(minutes=duration) + \
			timedelta(minutes=additional_time_given)
	else:
		end_time = scheduled_start + timedelta(minutes=duration) + \
			timedelta(minutes=additional_time_given)

	current_time = datetime.strptime(now(), '%Y-%m-%d %H:%M:%S.%f')

	if current_time >= end_time:
		return True, end_time
	
	return False, end_time

@frappe.whitelist()
def post_tracking_info(info=None):
	"""
	Save tracking information for exam operations.
	"""
	assert info, "Tracking info is required"

	info = frappe.parse_json(info)
	exam_submission = info.get("exam_submission")
	if not exam_submission:
		return

	# Only the candidate may post tracking data for their own submission
	candidate = frappe.db.get_value("Exam Submission", exam_submission, "candidate")
	if not candidate or frappe.session.user != candidate:
		raise PermissionError("You don't have access to post tracking data for this exam.")

	# Extract only the required tracking values
	face_count_changes = info.get("faceCountChanges", 0)
	total_away_time = info.get("totalAwayTime", 0)
	total_distracted_time = info.get("totalDistractedTime", 0)
	retina_locations = info.get("retinaLocations", [])

	# Get cache key for this exam submission
	cache_key = f"tracking_data:{exam_submission}"

	# Get existing cache data or initialize with zeros
	existing_data = frappe.cache().get_value(cache_key) or {
		"face_count_changes": 0,
		"total_away_time": 0.0,
		"total_distracted_time": 0.0,
		"retina_locations": []
	}
	
	# Add new tracking data to existing data
	existing_data["face_count_changes"] += face_count_changes
	existing_data["total_away_time"] += total_away_time
	existing_data["total_distracted_time"] += total_distracted_time
	existing_data["retina_locations"].extend(retina_locations)
	
	# Safety TTL for abandoned exams — resets on every post_tracking_info call,
	# so it only expires after 6h of client inactivity, not during active exams.
	frappe.cache().set_value(cache_key, existing_data, expires_in_sec=21600)
	
	return {"status": "success", "cached_data": existing_data}


def save_tracking_info(exam_submission):
	"""
	Save accumulated tracking metrics from cache to exam submission doctype.
	"""
	# Get cache key for this exam submission
	cache_key = f"tracking_data:{exam_submission}"
	
	# Get cached tracking data
	cached_data = frappe.cache().get_value(cache_key)
	if not cached_data:
		return False

	# Get existing retina location log from database
	existing_retina_log = frappe.db.get_value("Exam Submission", exam_submission, "retina_location_log")
	
	# Parse existing log or initialize empty list
	if existing_retina_log:
		try:
			retina_locations = frappe.parse_json(existing_retina_log) if isinstance(existing_retina_log, str) else existing_retina_log
			if not isinstance(retina_locations, list):
				retina_locations = []
		except Exception:
			retina_locations = []
	else:
		retina_locations = []
	
	# Add new retina locations from cache
	if cached_data.get("retina_locations"):
		retina_locations.extend(cached_data["retina_locations"])

	# Update the exam submission document directly using frappe.db.set_value
	update_data = {
		"face_count_changes": cached_data.get("face_count_changes", 0),
		"total_away_time": cached_data.get("total_away_time", 0.0),
		"total_distracted_time": cached_data.get("total_distracted_time", 0.0),
		"retina_location_log": frappe.as_json(retina_locations)
	}
	
	frappe.db.set_value("Exam Submission", exam_submission, update_data)

	frappe.db.commit()
	frappe.cache().delete_value(cache_key)
	calculate_attention_score(exam_submission)

	return True