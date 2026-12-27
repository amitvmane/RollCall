"""A tap must not resize a message and move its buttons (owner, 2026-12-27)."""
import json

from chat_outbox import STEADY_WIDTH, _line_width, steady_width

KB = json.dumps({"inline_keyboard": [[{"text": "Back", "callback_data": "x"}]]})


def out(text, kb=KB):
    return steady_width({"chat_id": 1, "text": text, "reply_markup": kb})["text"]


def test_short_screens_come_out_the_same_width():
    for text in ("Select list:", "💰 *Dues*\n✅ Nobody owes", "<b>Teams</b>", "📦 Who for [Turf](https://x.y/z)?"):
        shown = out(text)
        assert max(map(_line_width, shown.split("\n"))) == STEADY_WIDTH, text
        assert shown.replace("\u2800", "") == text
        assert out(shown) == shown                     # never wider the second time


def test_left_alone():
    wide = "x" * STEADY_WIDTH + "\nshort"
    assert out(wide) == wide
    assert out("```\nab\n```") == "```\nab\n```"
    assert out("Hello", None) == "Hello"               # no buttons: an ordinary message
    assert out("Hello", json.dumps({"inline_keyboard": []})) == "Hello"
    assert steady_width(None) is None and steady_width({"chat_id": 1}) == {"chat_id": 1}


def test_the_callers_params_are_not_changed():
    p = {"text": "Hi", "reply_markup": KB}
    steady_width(p)
    assert p["text"] == "Hi"
