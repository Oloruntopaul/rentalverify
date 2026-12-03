"""Unit tests for Gemini-only preference extraction."""

import json
import os
import unittest
from unittest.mock import Mock, patch

from app.services import renter_search
from app.services.renter_search import SearchPreferences, parse_budget


class RenterSearchParserTests(unittest.TestCase):
    def test_nigerian_budget_formats(self):
        for value in ("800000", "800,000", "₦800,000", "NGN 800000"):
            self.assertEqual(parse_budget(value), 800000)
        for value in ("0", "-800000", "NGN 10,00", "10000000000", "free"):
            self.assertIsNone(parse_budget(value))

    def test_extracts_valid_json_preferences_with_multiple_locations(self):
        text = json.dumps({"locations":["Bodija","Akobo"],"maximum_budget":"₦800,000","rent_period":"yearly","property_type":"flat","bedrooms":2,"facilities":["parking"],"clarification":None})
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"candidates":[{"content":{"parts":[{"text":text}]}}]}
        with patch.dict(os.environ,{"GEMINI_API_KEY":"test-key","GEMINI_OCR_MODEL":"test-model"}), patch.object(renter_search.requests,"post",return_value=response):
            result = renter_search.interpret_search("Bodija or Akobo 2 bedroom flat under 800k yearly, parking")
        self.assertEqual(result.locations,["Bodija","Akobo"])
        self.assertEqual(result.maximum_budget,800000)
        self.assertEqual(result.rent_period,"Yearly")
        self.assertEqual(result.property_type,"flat")
        self.assertEqual(result.bedrooms,2)
        self.assertEqual(result.facilities,["parking"])

    def test_missing_fields_and_ambiguous_property_type_are_preserved_for_clarification(self):
        response=Mock(); response.raise_for_status.return_value=None
        response.json.return_value={"candidates":[{"content":{"parts":[{"text":json.dumps({"locations":[],"maximum_budget":None,"rent_period":None,"property_type":"castle","bedrooms":None,"facilities":[],"clarification":"property_type"})}]}}]}
        with patch.dict(os.environ,{"GEMINI_API_KEY":"test-key","GEMINI_OCR_MODEL":"test-model"}), patch.object(renter_search.requests,"post",return_value=response):
            result=renter_search.interpret_search("Need something unusual")
        self.assertEqual(result.clarification,"property_type")
        self.assertIsNone(result.maximum_budget)
        self.assertEqual(result.locations,[])

    def test_invalid_json_api_failure_and_missing_key_fall_back(self):
        response=Mock(); response.raise_for_status.return_value=None
        response.json.return_value={"candidates":[{"content":{"parts":[{"text":"not json"}]}}]}
        with patch.dict(os.environ,{"GEMINI_API_KEY":"test-key","GEMINI_OCR_MODEL":"test-model"}), patch.object(renter_search.requests,"post",return_value=response):
            self.assertIsNone(renter_search.interpret_search("Long renter search request with budget and bedrooms"))
        with patch.dict(os.environ,{"GEMINI_API_KEY":"test-key","GEMINI_OCR_MODEL":"test-model"}), patch.object(renter_search.requests,"post",side_effect=TimeoutError()):
            self.assertIsNone(renter_search.interpret_search("Long renter search request with budget and bedrooms"))
        with patch.dict(os.environ,{"GEMINI_API_KEY":"","GEMINI_OCR_MODEL":"test-model"}):
            self.assertIsNone(renter_search.interpret_search("Long renter search request with budget and bedrooms"))

    def _interpret_mocked(self, message, value):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]
        }
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_OCR_MODEL": "test-model"}), patch.object(
            renter_search.requests, "post", return_value=response
        ):
            return renter_search.interpret_search(message)

    def test_open_budget_is_flexible_even_if_gemini_returns_a_number(self):
        result = self._interpret_mocked(
            "Hi, I need an apartment in Jericho and my budget is open.",
            {
                "intent": "property_search",
                "locations": ["Jericho"],
                "maximum_budget": 500000,
                "budget_mode": "maximum",
                "rent_period": None,
                "property_type": "apartment",
                "bedrooms": None,
                "facilities": [],
                "quality_preference": None,
                "clarification": None,
            },
        )
        self.assertEqual(result.locations, ["Jericho"])
        self.assertEqual(result.property_type, "apartment")
        self.assertEqual(result.budget_mode, "flexible")
        self.assertIsNone(result.maximum_budget)

    def test_missing_budget_stays_unspecified_instead_of_becoming_zero(self):
        result = self._interpret_mocked(
            "I need a place in Ibadan.",
            {
                "intent": "property_search",
                "locations": ["Ibadan"],
                "maximum_budget": None,
                "budget_mode": "unspecified",
                "rent_period": None,
                "property_type": None,
                "bedrooms": None,
                "facilities": [],
                "quality_preference": None,
                "clarification": None,
            },
        )
        self.assertEqual(result.budget_mode, "unspecified")
        self.assertIsNone(result.maximum_budget)
        self.assertEqual(result.locations, ["Ibadan"])

    def test_subjective_quality_is_not_added_to_property_features(self):
        result = self._interpret_mocked(
            "Money is not really an issue. I just need somewhere nice around Jericho.",
            {
                "intent": "property_search",
                "locations": ["Jericho"],
                "maximum_budget": None,
                "budget_mode": "flexible",
                "rent_period": None,
                "property_type": None,
                "bedrooms": None,
                "facilities": ["nice", "parking"],
                "quality_preference": "somewhere nice",
                "clarification": None,
            },
        )
        self.assertEqual(result.budget_mode, "flexible")
        self.assertIsNone(result.maximum_budget)
        self.assertEqual(result.quality_preference, "somewhere nice")
        self.assertEqual(result.facilities, ["parking"])

    def test_greeting_intent_is_not_a_search(self):
        result = self._interpret_mocked(
            "Good morning.",
            {"intent": "other", "locations": [], "maximum_budget": None},
        )
        self.assertIsNone(result)

    def test_flexible_budget_phrases_are_recognized_without_a_numeric_cap(self):
        for phrase in (
            "budget is open",
            "My budget is flexible",
            "Money is not really an issue",
            "No fixed budget limit",
            "My budget is 800k",
        ):
            with self.subTest(phrase=phrase):
                flexible = renter_search.is_flexible_budget_request(phrase)
                self.assertEqual(flexible, phrase != "My budget is 800k")


if __name__ == "__main__":
    unittest.main()
