"""Names keep their underscores without a backslash wherever they are drawn."""
import random

import chat_outbox
from utils.text import esc_md, shown_markdown


def telegram(text):
    """What Telegram shows for Markdown v1; ValueError when it refuses it
    (td MessageEntity.cpp parse_markdown: raw until the closing mark)."""
    out, i = "", 0
    while i < len(text):
        c = text[i]
        if c == "\\" and text[i + 1:i + 2] in ("_", "*", "`", "["):
            out += text[i + 1]
            i += 2
        elif c not in "_*`[":
            out += c
            i += 1
        else:
            mark = "```" if text.startswith("```", i) else c
            end = "]" if c == "[" else mark
            stop = text.find(end, i + len(mark))
            if stop < 0:
                raise ValueError(text)
            out += text[i + len(mark):stop]
            i = stop + len(end)
            if c == "[" and text.startswith("(", i):
                i = text.index(")", i) + 1
    return out


def test_the_reported_line():
    line = f"🟡 *{esc_md('late_short')}* ₹50: {esc_md('a_b')}"
    assert "\\" in telegram(line)                                  # what the owner saw
    assert telegram(shown_markdown(line)) == "🟡 late_short ₹50: a_b"


def test_every_name_in_every_place():
    rnd = random.Random(7)
    for _ in range(4000):
        name = "".join(rnd.choice("ab_*[]`(). ") for _ in range(rnd.randint(1, 9)))
        safe = esc_md(name)
        for wrap in ("{}", "*{}*", "_{}_", "x *{}* _y_ {}"):
            text = wrap.replace("{}", safe)
            assert telegram(shown_markdown(text)) == telegram(wrap.replace("{}", "§")).replace("§", name), (name, wrap)
        link = telegram(shown_markdown(f"[{safe}](tg://user?id=1_2) *ok*"))
        assert "\\" not in link and link.endswith(" ok")
    assert shown_markdown("`amit\\_k@okaxis`") == "`amit_k@okaxis`"      # copied without a backslash


def test_what_was_right_is_untouched_and_broken_text_stays_broken():
    for text in ("*bold* _it_ `a_b` [x](http://a_b)", "plain", "", "```\ncode_x\n```", "`/add_penalty late15 50`", "a *b", "[x"):
        assert shown_markdown(text) == text


def test_only_markdown_requests():
    p = {"text": "*a\\_b*", "parse_mode": "Markdown"}
    assert chat_outbox.shown_markdown(p)["text"] == "*a_b*" and p["text"] == "*a\\_b*"
    assert chat_outbox.shown_markdown({"caption": "`a\\_b`", "parse_mode": "Markdown"})["caption"] == "`a_b`"
    for same in (None, {}, {"text": "*a\\_b*"}, {"text": "*a\\_b*", "parse_mode": "HTML"}):
        assert chat_outbox.shown_markdown(same) is same
