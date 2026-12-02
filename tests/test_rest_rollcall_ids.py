"""Ratchet: REST routes name a rollcall only by its permanent id (CLAUDE.md,
"REST: name rollcalls by id"). The number paths were removed on 2026-12-02;
a route registered on {rc_number} would bring back the renumbering bug."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))


def _api_routes(app):
    """(full_path, route) for every endpoint. Starlette 1.x leaves an
    include_router() container in app.routes, whose children store their path
    WITHOUT the prefix — the same walk as tests/test_web_routes._all_route_paths
    (a naive `app.routes` scan finds nothing there and would pass vacuously)."""
    out = []

    def walk(routes, prefix=""):
        for r in routes:
            original = getattr(r, "original_router", None)
            if original is not None:
                ctx = getattr(r, "include_context", None)
                walk(original.routes, prefix + (getattr(ctx, "prefix", "") or ""))
                continue
            if getattr(r, "methods", None) and getattr(r, "path", None) is not None:
                out.append((prefix + r.path, r))
            child = getattr(r, "routes", None)
            if child:
                walk(child, prefix)

    walk(app.routes)
    return out


class TestRestRollcallIds(unittest.TestCase):

    def test_no_route_names_a_rollcall_by_number(self):
        from api.main import create_app
        routes = _api_routes(create_app())
        schema_routes = [(p, r) for p, r in routes if getattr(r, "include_in_schema", True)]
        self.assertTrue(any("/rollcalls/by-id/{rollcall_id}" in p for p, _ in schema_routes))
        offenders = [p for p, _ in schema_routes if "{rc_number" in p]
        self.assertEqual(offenders, [])

    def test_old_number_paths_answer_410_with_the_new_path(self):
        from fastapi.testclient import TestClient
        from api.main import create_app
        c = TestClient(create_app())
        for method, path in [("post", "/api/v1/chats/100/rollcalls/1/votes"),
                             ("get", "/api/v1/chats/100/rollcalls/2"),
                             ("put", "/api/v1/chats/100/rollcalls/1/settings/limit")]:
            r = getattr(c, method)(path, headers={"Authorization": "Bearer x"})
            self.assertEqual(r.status_code, 410, (path, r.text))
            self.assertIn("/rollcalls/by-id/", r.json()["detail"])


if __name__ == "__main__":
    unittest.main()
