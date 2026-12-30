"""Offer the Helcim payment method on the POS Profiles of sites that have the app already."""

from helcim_integration.pos_profiles import add_to_all_profiles


def execute():
	add_to_all_profiles()
