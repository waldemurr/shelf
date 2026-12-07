"""Unit tests for the tolerant JSON extractor."""
from app.ai.json_utils import extract_json


def test_plain_object():
    assert extract_json('{"a": 1}') == {"a": 1}


def test_markdown_fences():
    text = "Here you go:\n```json\n{\"a\": 1, \"b\": [2, 3]}\n```\nHope that helps!"
    assert extract_json(text) == {"a": 1, "b": [2, 3]}


def test_fences_without_language_tag():
    assert extract_json('```\n{"ok": true}\n```') == {"ok": True}


def test_prose_around_json():
    text = 'The answer is {"is_supplier_page": true, "confidence": 0.9} based on the text.'
    assert extract_json(text)["is_supplier_page"] is True


def test_first_brace_to_last_brace():
    text = 'prefix {"a": {"b": 2}} suffix'
    assert extract_json(text) == {"a": {"b": 2}}


def test_nested_arrays():
    assert extract_json('junk [1, [2, 3]] junk') == [1, [2, 3]]


def test_garbage_returns_none():
    assert extract_json("no json here at all") is None


def test_empty_and_none():
    assert extract_json("") is None
    assert extract_json(None) is None


def test_malformed_braces_returns_none():
    assert extract_json('{"a": 1') is None


def test_newlines_inside_json():
    assert extract_json('{"a":\n  1,\n "b": 2}') == {"a": 1, "b": 2}
