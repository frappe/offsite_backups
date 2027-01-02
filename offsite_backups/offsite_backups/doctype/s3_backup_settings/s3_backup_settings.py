# Copyright (c) 2017, Frappe Technologies and contributors
# License: MIT. See LICENSE
import os
import os.path
from datetime import datetime

import boto3
import frappe
from botocore.exceptions import ClientError
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint
from frappe.utils.background_jobs import enqueue
from rq.timeouts import JobTimeoutException

from offsite_backups.offsite_backups.offsite_backup_utils import (
	generate_files_backup,
	get_latest_backup_file,
	send_email,
	validate_file_size,
)


class S3BackupSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		access_key_id: DF.Data
		backup_files: DF.Check
		backup_path: DF.Data | None
		bucket: DF.Data
		enable_backup_rotation: DF.Check
		enabled: DF.Check
		endpoint_url: DF.Data | None
		frequency: DF.Literal["Daily", "Weekly", "Monthly", "None"]
		notify_email: DF.Data
		retention_count: DF.Int
		secret_access_key: DF.Password
		send_email_for_successful_backup: DF.Check
	# end: auto-generated types

	def validate(self):
		if not self.enabled:
			return

		if not self.endpoint_url:
			self.endpoint_url = "https://s3.amazonaws.com"

		if self.backup_path and self.backup_path[-1] != "/":
			self.backup_path += "/"

		if self.enable_backup_rotation:
			if not self.retention_count or self.retention_count < 1:
				frappe.throw(_("Number of Backups to Keep must be at least 1"))

		conn = boto3.client(
			"s3",
			aws_access_key_id=self.access_key_id,
			aws_secret_access_key=self.get_password("secret_access_key"),
			endpoint_url=self.endpoint_url,
		)

		try:
			# Head_bucket returns a 200 OK if the bucket exists and have access to it.
			# Requires ListBucket permission
			conn.head_bucket(Bucket=self.bucket)
		except ClientError as e:
			error_code = e.response["Error"]["Code"]
			bucket_name = frappe.bold(self.bucket)
			if error_code == "403":
				msg = _("Do not have permission to access bucket {0}.").format(bucket_name)
			elif error_code == "404":
				msg = _("Bucket {0} not found.").format(bucket_name)
			else:
				msg = e.args[0]

			frappe.throw(msg)


@frappe.whitelist()
def take_backup():
	"""Enqueue longjob for taking backup to s3"""
	frappe.only_for("System Manager")
	enqueue(
		"offsite_backups.offsite_backups.doctype.s3_backup_settings.s3_backup_settings.take_backups_s3",
		queue="long",
		timeout=1500,
	)
	frappe.msgprint(_("Queued for backup. It may take a few minutes to an hour."))


def take_backups_daily():
	take_backups_if("Daily")


def take_backups_weekly():
	take_backups_if("Weekly")


def take_backups_monthly():
	take_backups_if("Monthly")


def take_backups_if(freq):
	if cint(frappe.db.get_single_value("S3 Backup Settings", "enabled")):
		if frappe.db.get_single_value("S3 Backup Settings", "frequency") == freq:
			take_backups_s3()


@frappe.whitelist()
def take_backups_s3(retry_count: int = 0):
	frappe.only_for("System Manager")
	try:
		validate_file_size()
		backup_to_s3()
		delete_old_backups_from_s3()
		send_email(True, "Amazon S3", "S3 Backup Settings", "notify_email")
	except JobTimeoutException:
		if retry_count < 2:
			args = {"retry_count": retry_count + 1}
			enqueue(
				"offsite_backups.offsite_backups.doctype.s3_backup_settings.s3_backup_settings.take_backups_s3",
				queue="long",
				timeout=1500,
				**args,
			)
		else:
			notify()
	except Exception:
		notify()


def notify():
	error_message = frappe.get_traceback()
	send_email(False, "Amazon S3", "S3 Backup Settings", "notify_email", error_message)


def backup_to_s3():
	from frappe.utils import get_backups_path
	from frappe.utils.backups import new_backup

	doc = frappe.get_single("S3 Backup Settings")
	bucket = doc.bucket
	path = doc.backup_path or ""
	backup_files = cint(doc.backup_files)

	conn = boto3.client(
		"s3",
		aws_access_key_id=doc.access_key_id,
		aws_secret_access_key=doc.get_password("secret_access_key"),
		endpoint_url=doc.endpoint_url or "https://s3.amazonaws.com",
	)

	if frappe.flags.create_new_backup:
		backup = new_backup(
			ignore_files=False,
			backup_path_db=None,
			backup_path_files=None,
			backup_path_private_files=None,
			force=True,
		)
		db_filename = os.path.join(get_backups_path(), os.path.basename(backup.backup_path_db))
		site_config = os.path.join(get_backups_path(), os.path.basename(backup.backup_path_conf))
		if backup_files:
			files_filename = os.path.join(get_backups_path(), os.path.basename(backup.backup_path_files))
			private_files = os.path.join(
				get_backups_path(), os.path.basename(backup.backup_path_private_files)
			)
	else:
		if backup_files:
			db_filename, site_config, files_filename, private_files = get_latest_backup_file(
				with_files=backup_files
			)

			if not files_filename or not private_files:
				generate_files_backup()
				db_filename, site_config, files_filename, private_files = get_latest_backup_file(
					with_files=backup_files
				)

		else:
			db_filename, site_config = get_latest_backup_file()

	folder = path + os.path.basename(db_filename)[:15] + "/"
	# for adding datetime to folder name

	upload_file_to_s3(db_filename, folder, conn, bucket)
	upload_file_to_s3(site_config, folder, conn, bucket)

	if backup_files:
		if private_files:
			upload_file_to_s3(private_files, folder, conn, bucket)

		if files_filename:
			upload_file_to_s3(files_filename, folder, conn, bucket)


def upload_file_to_s3(filename, folder, conn, bucket):
	destpath = os.path.join(folder, os.path.basename(filename))
	print("Uploading file:", filename)
	conn.upload_file(filename, bucket, destpath)  # Requires PutObject permission


def delete_s3_folder(conn, bucket, folder):
	"""Delete all objects in a folder, chunked to stay under AWS 1000-key limit.

	Args:
		conn (boto3.client): S3 client
		bucket (str): S3 bucket
		folder (str): S3 folder
	"""
	paginator = conn.get_paginator("list_objects_v2")
	pages = paginator.paginate(Bucket=bucket, Prefix=folder)

	objects_to_delete = []
	for page in pages:
		for obj in page.get("Contents", []):
			objects_to_delete.append({"Key": obj["Key"]})

	errors = []
	for i in range(0, len(objects_to_delete), 1000):
		response = conn.delete_objects(
			Bucket=bucket,
			Delete={"Objects": objects_to_delete[i : i + 1000]},
		)
		errors.extend(response.get("Errors", []))

	for err in errors:
		frappe.log_error(
			title="S3 Backup Rotation Delete Error",
			message=f"Failed to delete {err['Key']}: {err['Code']} - {err['Message']}",
		)


def delete_old_backups_from_s3() -> int:
	"""Delete backups from S3 bucket based on rotation settings

	Returns:
		int: Number of backups deleted
	"""
	doc: S3BackupSettings = frappe.get_single("S3 Backup Settings")  # type: ignore

	if not doc.enabled or not doc.enable_backup_rotation or not doc.retention_count:
		return 0

	conn = boto3.client(
		"s3",
		aws_access_key_id=doc.access_key_id,
		aws_secret_access_key=doc.get_password("secret_access_key"),
		endpoint_url=doc.endpoint_url or "https://s3.amazonaws.com",
	)

	bucket = doc.bucket
	path = doc.backup_path or ""

	# List all backup folders
	paginator = conn.get_paginator("list_objects_v2")
	pages = paginator.paginate(Bucket=bucket, Prefix=path, Delimiter="/")

	backup_folders = []
	for page in pages:
		for prefix in page.get("CommonPrefixes", []):
			folder = prefix["Prefix"]
			folder_name = folder[len(path) :]

			# Extract date from folder name (format: YYYYMMDD_HHMMSS/)
			# The folder name is 15 chars + trailing slash
			if len(folder_name) >= 15:
				date_str = folder_name[:15]
				try:
					folder_date = datetime.strptime(date_str, "%Y%m%d_%H%M%S")
					backup_folders.append((folder, folder_date))
				except ValueError:
					continue

	# Sort by date descending (newest first)
	backup_folders.sort(key=lambda x: x[1], reverse=True)

	# Keep only the most recent backups
	if len(backup_folders) <= doc.retention_count:
		return 0

	folders_to_delete = backup_folders[doc.retention_count :]

	# Delete old backups
	for folder, __ in folders_to_delete:
		delete_s3_folder(conn, bucket, folder)

	return len(folders_to_delete)
