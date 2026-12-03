"""Source-level regression coverage for responsive administrator UI wiring."""

from __future__ import annotations

import re
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = PROJECT_ROOT / "app" / "templates"
STYLES = PROJECT_ROOT / "app" / "static" / "css"


class AdminResponsiveUiTests(unittest.TestCase):
    def test_shared_sidebar_wires_mobile_drawer_controls_and_close_behaviour(self) -> None:
        sidebar = (TEMPLATES / "_admin_sidebar.html").read_text(encoding="utf-8")
        script = (PROJECT_ROOT / "app" / "static" / "js" / "admin-navigation.js").read_text(encoding="utf-8")
        css = (STYLES / "dashboard.css").read_text(encoding="utf-8")

        self.assertIn('id="admin-navigation-toggle"', sidebar)
        self.assertIn('<details class="navigation" id="admin-navigation" open>', sidebar)
        self.assertIn('aria-controls="admin-navigation-links"', sidebar)
        self.assertIn('class="mobile-nav-close"', sidebar)
        self.assertIn('class="mobile-nav-backdrop"', sidebar)
        self.assertIn("/js/admin-navigation.js", sidebar)
        self.assertIn('backdrop.addEventListener("click"', script)
        self.assertIn('closeButton?.addEventListener("click"', script)
        self.assertIn('links.addEventListener("click"', script)
        self.assertIn('event.key === "Escape"', script)
        self.assertIn("admin-navigation-open", script)
        self.assertIn("body.admin-navigation-open { overflow: hidden", css)
        self.assertIn("@media (max-width: 860px)", css)
        self.assertIn(".navigation[open] > nav { position: fixed", css)
        self.assertIn(".mobile-nav-backdrop:not([hidden])", css)
        self.assertIn(".navigation:not([open]) > nav { display: block; }", css)
        self.assertIn("body.admin-navigation-open .navigation[open] > nav { display: block; }", css)
        self.assertIn("navigation.open = !mobileViewport.matches;", script)

    def test_property_listings_keep_all_fields_and_have_scroll_and_mobile_layouts(self) -> None:
        template = (TEMPLATES / "properties.html").read_text(encoding="utf-8")
        dashboard_css = (STYLES / "dashboard.css").read_text(encoding="utf-8")
        properties_css = (STYLES / "properties.css").read_text(encoding="utf-8")

        self.assertEqual(len(re.findall(r"<td\b(?=[^>]*\bdata-label=)[^>]*>", template)), 12)
        self.assertIn('role="region" aria-label="Property listings" tabindex="0"', template)
        self.assertIn(".table-region { max-width: 100%; overflow-x: auto", dashboard_css)
        self.assertIn("@media (max-width: 1050px)", properties_css)
        self.assertIn("@media (max-width: 480px)", properties_css)
        self.assertIn(".availability-control button { min-height: 44px", properties_css)

    def test_data_review_loads_shared_filter_styles_and_responsive_controls(self) -> None:
        template = (TEMPLATES / "data_review.html").read_text(encoding="utf-8")
        properties_css = (STYLES / "properties.css").read_text(encoding="utf-8")
        features_css = (STYLES / "admin-features.css").read_text(encoding="utf-8")

        self.assertIn("/css/properties.css", template)
        self.assertIn("/css/admin-features.css", template)
        for selector in (".filter-panel", ".filter-field select", ".apply-filters", ".clear-filters"):
            self.assertIn(selector, properties_css)
        self.assertIn(".data-review-filters input:focus", features_css)
        self.assertIn("@media (max-width: 760px)", features_css)
        self.assertIn(".review-record-summary { grid-template-columns: minmax(0, 1fr)", features_css)

    def test_dashboard_pages_share_navigation_and_keyboard_scroll_regions(self) -> None:
        page_templates = (
            "dashboard.html",
            "properties.html",
            "data_review.html",
            "admin_management.html",
            "admin_interests.html",
            "account_applications.html",
            "pending_reviews.html",
            "property_status_list.html",
            "property_detail.html",
        )
        for name in page_templates:
            with self.subTest(page=name):
                page = (TEMPLATES / name).read_text(encoding="utf-8")
                self.assertIn("_admin_sidebar.html", page)
                self.assertIn("viewport", page)

        for name in (
            "dashboard.html",
            "properties.html",
            "admin_management.html",
            "admin_interests.html",
            "pending_reviews.html",
            "property_status_list.html",
        ):
            with self.subTest(table_page=name):
                page = (TEMPLATES / name).read_text(encoding="utf-8")
                self.assertIn('role="region"', page)
                self.assertIn('tabindex="0"', page)

        sidebar = (TEMPLATES / "_admin_sidebar.html").read_text(encoding="utf-8")
        self.assertIn('class="nav-link disabled"', sidebar)
        self.assertIn("Administrator profile", sidebar)


if __name__ == "__main__":
    unittest.main()
