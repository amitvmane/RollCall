"""Dues game by game: what one person owes in each of their groups, whom they
pay for each game, "I've paid" for one game, and who still owes for a game.

The one implementation behind the group's post (handlers/payment_panel), the
private chat (handlers/my_dues) and the web and API (api/routes/dues): they
only draw what these return. The sums themselves are services/dues (payees,
by_game). A game is named by its rollcall id; 0 is what is owed for no game,
None everything.
"""
import db
from exceptions import insufficientPermissions, staleAmount
from services import dues as dues_svc


def groups(user_id: int) -> list[dict]:
    """The person's groups that use dues, most owed first: [{chat_id, name,
    balance, token}]."""
    out = [{"chat_id": c["chat_id"], "name": c.get("group_name") or "Your group", "token": c.get("group_web_token"),
            "balance": db.get_dues_balance(c["chat_id"], user_id=user_id)}
           for c in db.get_member_chats(user_id) if db.get_or_create_chat(c["chat_id"]).get("dues_enabled")]
    return sorted(out, key=lambda g: (-g["balance"], g["name"].lower()))


def owed(chat_id: int, user_id: int, game: int | None = None) -> list[dict]:
    """Whom they pay (dues.payees), for one game or for everything."""
    return dues_svc.payees(chat_id, user_id) if game is None else dues_svc.payees_for(chat_id, user_id, None, game)


def games(chat_id: int, user_id: int) -> list[dict]:
    """What they owe game by game, newest first: [{rollcall_id, on, label,
    share, fines, amount, payees}]. Adds up to their balance."""
    return [{**g, "rollcall_id": g["rollcall_id"] or 0, "payees": owed(chat_id, user_id, g["rollcall_id"] or 0)}
            for g in dues_svc.by_game(chat_id, user_id)]


def may_record(chat_id: int) -> bool:
    """Members may say "I've paid" themselves (dues_self_paid_mode)."""
    return (dues_svc.get_dues_settings(chat_id).get("dues_self_paid_mode") or "auto") != "off"


@db.atomic
def record(chat_id: int, user_id: int, name: str, source: str, game: int | None = None,
           amount: int | None = None, shown: int | None = None) -> dict:
    """"I've paid", for one game or for everything. Callers hold the chat
    write lock. shown: the amount on the button; if that isn't what is owed
    now (a second tap, an admin marked it meanwhile) nothing is recorded.
    amount: part of it. For a game, never more than is owed for that game."""
    if not may_record(chat_id):
        raise insufficientPermissions("An admin records payments in this group. Ask one to mark you paid.")
    now = sum(p["amount"] for p in owed(chat_id, user_id, game))
    if shown is not None and shown != now:
        raise staleAmount("Not recorded: the amount changed, or it is already marked paid.")
    if game is not None and now <= 0:
        raise staleAmount("You don't owe anything for that game now.")
    if game is not None and amount is not None and amount > now:
        raise staleAmount("You owe less than that for this game now. Look again.")
    return dues_svc.self_paid(chat_id, user_id, name, amount=amount or (now if game is not None else None),
                              source=source, game=game)


def who_owes(chat_id: int) -> tuple[list[dict], list[dict]]:
    """(everyone who owes, each with `total` and `games` (dues.by_game); every
    balance that isn't zero)."""
    rows = dues_svc.all_dues(chat_id, nonzero_only=True)["balances"]
    return [{**b, "total": b["balance"],
             "games": dues_svc.by_game(chat_id, b["user_id"], b["member_name"] if b["user_id"] is None else None)}
            for b in rows if b["balance"] > 0], rows


def by_game(chat_id: int, owing: list[dict] | None = None) -> list[dict]:
    """Who still owes, per game, newest first: [{rollcall_id, on, share, fines,
    amount, ground_cost, subsidy, untouched, people: [{name, member_name,
    user_id, share, fines, amount, to (who gets it)}]}]. untouched: nobody has paid a fee yet, so the fees are
    still ground_cost − subsidy. owing: who_owes()'s list, if it is at hand."""
    out: dict = {}
    for r in who_owes(chat_id)[0] if owing is None else owing:
        for g in r["games"]:
            rc = g["rollcall_id"] or 0
            slot = out.setdefault(rc, {"rollcall_id": rc, "on": g["on"], "share": 0, "fines": 0, "amount": 0, "people": []})
            for k in ("share", "fines", "amount"):
                slot[k] += g[k]
            slot["people"].append({"name": r.get("label") or r["member_name"], "member_name": r["member_name"],
                                   "user_id": r["user_id"],
                                   "share": g["share"], "fines": g["fines"], "amount": g["amount"], "to": g["to"]})
    for rc, slot in out.items():
        c = db.get_game_closure(rc) if rc else None
        slot["ground_cost"], slot["subsidy"] = (c["ground_cost"], c.get("subsidy") or 0) if c else (0, 0)
        slot["untouched"] = bool(c) and slot["share"] == slot["ground_cost"] - slot["subsidy"]
        slot["people"].sort(key=lambda p: -p["amount"])
    return [out[rc] for rc in sorted(out, reverse=True)]
