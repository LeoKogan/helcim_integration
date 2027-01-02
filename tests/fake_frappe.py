"""Minimal Frappe stand-in so POS and webhook tests can run without a bench."""

from __future__ import annotations

import sys
import types
from datetime import datetime

_FRAPPE = None


class FakeDoc:
	def __init__(self, data):
		self.__dict__.update(data or {})
		if "payments" not in self.__dict__:
			self.payments = []
		if "items" not in self.__dict__:
			self.items = []

	def __getattr__(self, name):
		# Frappe Document returns the field default (usually None) for an unset field.
		if name.startswith("_"):
			raise AttributeError(name)

	def get(self, key, default=None):
		if key in self.__dict__:
			return self.__dict__[key]
		return default

	def get_password(self, fieldname, raise_exception=True):
		return self.get(fieldname) or ""

	def insert(self, ignore_permissions=True):
		frappe = _module()
		if self.get("doctype") == "Helcim Webhook Receipt":
			self.name = self.webhook_id
		elif self.get("doctype") == "Helcim Online Checkout" and not self.get("name"):
			frappe.counter += 1
			self.name = f"HOC-{frappe.counter:06d}"
		elif self.get("doctype") == "Payment Gateway" and not self.get("name"):
			self.name = self.get("gateway")
		elif not self.get("name"):
			frappe.counter += 1
			self.name = f"HCT-{frappe.counter:06d}"
		if not self.get("creation"):
			self.creation = frappe.utils.now()
		frappe.docs[(self.doctype, self.name)] = self
		return self

	def save(self, ignore_permissions=True):
		frappe = _module()
		if self.get("name"):
			frappe.docs[(self.doctype, self.name)] = self
		return self

	def db_set(self, fieldname, value=None, update_modified=True):
		if isinstance(fieldname, dict):
			for key, item in fieldname.items():
				setattr(self, key, item)
		else:
			setattr(self, fieldname, value)
		return self.save()

	def reload(self):
		stored = _module().docs.get((self.doctype, self.name))
		if stored is not None and stored is not self:
			self.__dict__.update(stored.__dict__)
		return self

	def run_method(self, method, *args, **kwargs):
		fn = getattr(self, method, None)
		if callable(fn):
			return fn(*args, **kwargs)
		return None

	def append(self, fieldname, value):
		child = value if isinstance(value, FakeDoc) else FakeDoc(value)
		rows = getattr(self, fieldname)
		rows.append(child)
		return child

	def as_dict(self):
		return {key: value for key, value in self.__dict__.items() if not key.startswith("_")}


class FakeDB:
	def exists(self, doctype, name=None):
		frappe = _module()
		if doctype == "DocType":
			return name in frappe.doctypes
		if isinstance(name, dict):
			return any(_matches(doc, name) for doc in _of_type(doctype))
		return (doctype, name) in frappe.docs

	def get_value(self, doctype, name, fieldname, as_dict=False, for_update=False):
		if for_update:
			_module().locks.append((doctype, name))
		if isinstance(name, dict):
			matches = [doc for doc in _of_type(doctype) if _matches(doc, name)]
			doc = matches[0] if matches else None
		else:
			doc = _module().docs.get((doctype, name))
		if doc is None:
			return None
		if isinstance(fieldname, (list, tuple)):
			data = {field: doc.get(field) for field in fieldname}
			return data
		return doc.get(fieldname)

	def get_single_value(self, doctype, fieldname):
		doc = _module().docs.get((doctype, doctype))
		return None if doc is None else doc.get(fieldname)

	def set_value(self, doctype, name, fieldname, value=None):
		doc = _module().docs.get((doctype, name))
		if doc is None:
			return
		if isinstance(fieldname, dict):
			for key, item in fieldname.items():
				setattr(doc, key, item)
		else:
			setattr(doc, fieldname, value)

	def commit(self):
		_module().commits += 1

	def rollback(self):
		_module().rollbacks += 1


class _Meta:
	def has_field(self, fieldname):
		return True


def install():
	"""Create the fake once, then wipe documents between tests."""
	global _FRAPPE
	if _FRAPPE is None:
		_FRAPPE = _build()
		sys.modules["frappe"] = _FRAPPE
		sys.modules["frappe.utils"] = _FRAPPE.utils
		sys.modules["frappe.auth"] = _FRAPPE.auth
	reset()
	return _FRAPPE


def reset():
	frappe = _module()
	frappe.docs = {}
	frappe.counter = 0
	frappe.commits = 0
	frappe.rollbacks = 0
	frappe.locks = []
	frappe.enqueue_error = None
	frappe.realtime = []
	frappe.errors = []
	frappe.jobs = []
	frappe.roles = ["System Manager"]
	frappe.session.user = "Administrator"
	frappe.local.request_ip = "203.0.113.10"
	frappe.local.request = None
	frappe.request = None
	frappe.form_dict = {}
	frappe.doctypes = {
		"Helcim Settings",
		"Helcim Online Checkout",
		"Helcim Terminal",
		"Helcim Transaction",
		"Helcim Webhook Receipt",
		"POS Invoice",
		"Sales Invoice",
		"Sales Invoice Payment",
		"Mode of Payment Account",
		"POS Profile User",
		"Payment Request",
		"Payment Entry",
		"Payment Entry Reference",
		"Payment Gateway",
		"Webshop Settings",
	}


def _module():
	if _FRAPPE is None:
		raise RuntimeError("fake frappe is not installed")
	return _FRAPPE


def _build():
	frappe = types.ModuleType("frappe")
	frappe._is_fake = True
	frappe.docs = {}
	frappe.counter = 0
	frappe.commits = 0
	frappe.realtime = []
	frappe.errors = []
	frappe.jobs = []
	frappe.roles = ["System Manager"]
	frappe.doctypes = set()
	frappe.db = FakeDB()
	frappe.session = types.SimpleNamespace(user="Administrator")
	frappe.local = types.SimpleNamespace(request_ip="203.0.113.10", request=None)
	frappe.flags = types.SimpleNamespace()
	frappe.request = None
	frappe.form_dict = {}
	frappe.utils = _utils_module()
	frappe.auth = _auth_module()

	class ValidationError(Exception):
		pass

	class AuthenticationError(Exception):
		pass

	class PermissionError(Exception):
		pass

	class DoesNotExistError(Exception):
		pass

	frappe.ValidationError = ValidationError
	frappe.AuthenticationError = AuthenticationError
	frappe.PermissionError = PermissionError
	frappe.DoesNotExistError = DoesNotExistError
	frappe.QueryDeadlockError = type("QueryDeadlockError", (ValidationError,), {})

	def throw(message, exc=None, title=None):
		klass = exc or ValidationError
		raise klass(str(message))

	def whitelist(*args, **kwargs):
		def decorator(fn):
			fn.whitelisted = True
			return fn

		if args and callable(args[0]) and not kwargs:
			return decorator(args[0])
		return decorator

	def get_doc(doctype, name=None, for_update=False):
		if isinstance(doctype, dict):
			return FakeDoc(doctype)
		if for_update:
			frappe.locks.append((doctype, name))
		doc = frappe.docs.get((doctype, name))
		if doc is None:
			raise DoesNotExistError(f"{doctype} {name} was not found")
		return doc

	def get_single(doctype):
		return get_doc(doctype, doctype)

	def get_all(doctype, filters=None, fields=None, limit=None, order_by=None, pluck=None):
		rows = []
		for doc in _of_type(doctype):
			if not _matches(doc, filters or {}):
				continue
			if pluck:
				rows.append(doc.get(pluck))
				continue
			data = {"name": doc.get("name")}
			for field in fields or []:
				data[field] = doc.get(field)
			rows.append(data)
		if limit:
			rows = rows[: int(limit)]
		return rows

	def get_roles(user=None):
		return list(frappe.roles)

	def has_permission(*args, **kwargs):
		return True

	def publish_realtime(event, message, **kwargs):
		frappe.realtime.append({"event": event, "message": message, **kwargs})

	def enqueue(method, **kwargs):
		if frappe.enqueue_error:
			raise frappe.enqueue_error
		frappe.jobs.append({"method": method, **kwargs})

	def log_error(title=None, message=None):
		frappe.errors.append({"title": title, "message": message})

	def get_traceback():
		return "traceback"

	def get_request_header(name):
		request = frappe.request
		headers = getattr(request, "headers", {}) if request else {}
		return headers.get(name) or headers.get(name.lower()) or headers.get(name.title()) or ""

	def get_meta(doctype):
		return _Meta()

	frappe.throw = throw
	frappe.whitelist = whitelist
	frappe.get_doc = get_doc
	frappe.get_single = get_single
	frappe.get_all = get_all
	frappe.get_roles = get_roles
	frappe.has_permission = has_permission
	frappe.publish_realtime = publish_realtime
	frappe.enqueue = enqueue
	frappe.log_error = log_error
	frappe.get_traceback = get_traceback
	frappe.get_request_header = get_request_header
	frappe.get_meta = get_meta
	return frappe


def _of_type(doctype):
	return [doc for (stored_type, _name), doc in _module().docs.items() if stored_type == doctype]


def _matches(doc, filters):
	for key, expected in filters.items():
		actual = doc.get(key)
		if isinstance(expected, (list, tuple)) and expected:
			op = expected[0]
			operand = expected[1] if len(expected) > 1 else None
			if op == "!=" and actual == operand:
				return False
			if op == "in" and actual not in (operand or []):
				return False
			if op == ">=" and str(actual or "") < str(operand or ""):
				return False
			if op == "is" and operand == "set" and not actual:
				return False
			if op == "is" and operand == "not set" and actual:
				return False
			continue
		if actual != expected and str(actual) != str(expected):
			return False
	return True


def _utils_module():
	utils = types.ModuleType("frappe.utils")

	def now():
		return "2026-12-12 18:00:00"

	def get_datetime(value):
		if isinstance(value, datetime):
			return value
		text = str(value).replace("T", " ")[:19]
		return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")

	def time_diff_in_seconds(later, earlier):
		return (get_datetime(later) - get_datetime(earlier)).total_seconds()

	def flt(value, precision=None):
		number = float(value or 0)
		if precision is None:
			return number
		return round(number, int(precision))

	def get_url(path=""):
		return "https://erp.example.com" + (path or "")

	def now_datetime():
		return get_datetime(now())

	def nowdate():
		return "2026-12-12"

	def add_days(date, days):
		return "2026-12-10" if int(days) < 0 else "2026-12-12"

	def add_to_date(date, hours=0, minutes=0, seconds=0, days=0):
		from datetime import timedelta

		return get_datetime(date) + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)

	utils.add_to_date = add_to_date
	utils.now = now
	utils.get_datetime = get_datetime
	utils.time_diff_in_seconds = time_diff_in_seconds
	utils.flt = flt
	utils.get_url = get_url
	utils.now_datetime = now_datetime
	utils.nowdate = nowdate
	utils.add_days = add_days
	return utils


def _auth_module():
	auth = types.ModuleType("frappe.auth")

	class HTTPRequest:
		def validate_csrf_token(self):
			raise AssertionError("CSRF check ran")

	auth.HTTPRequest = HTTPRequest
	return auth


def add_doc(data):
	doc = FakeDoc(data)
	if not doc.get("name"):
		doc.name = doc.get("doctype")
	_module().docs[(doc.doctype, doc.name)] = doc
	return doc
