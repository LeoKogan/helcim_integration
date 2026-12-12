"""Install the Frappe stand-in before any test imports the app."""

from tests.fake_frappe import install

install()
