"""Every text field a client can send has a max_length (review 2026-12-01).

Uncapped strings let one request store a value long enough to push a
Telegram panel past 4096 chars (every post for that game then fails) or
fill the database. New request models must cap their str fields."""
import ast
import glob
import os

SCHEMAS = os.path.join(os.path.dirname(__file__), "..", "rollCall", "api", "schemas")
SUFFIXES = ("Request", "Body", "Update", "Create", "In", "Params")


def test_every_request_string_field_has_max_length():
    offenders = []
    for path in glob.glob(os.path.join(SCHEMAS, "*.py")):
        tree = ast.parse(open(path).read())
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or not cls.name.endswith(SUFFIXES):
                continue
            for st in cls.body:
                if not isinstance(st, ast.AnnAssign):
                    continue
                ann = ast.unparse(st.annotation)
                if "str" not in ann or any(k in ann for k in ("Literal", "Enum", "Vote", "List", "list", "Union[int, str]")):
                    continue
                if st.value is None or "max_length" not in ast.unparse(st.value):
                    offenders.append(f"{os.path.basename(path)}:{cls.name}.{ast.unparse(st.target)}")
    assert offenders == [], "Add max_length to: " + ", ".join(offenders)
