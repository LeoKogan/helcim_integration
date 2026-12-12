"""One row per Helcim webhook-id so retries do not apply the same event twice."""

from frappe.model.document import Document


class HelcimWebhookReceipt(Document):
	pass
