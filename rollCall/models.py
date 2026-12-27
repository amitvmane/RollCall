import functools
import logging
import asyncio
import uuid
from contextlib import contextmanager
from exceptions import *
from functions import *
from datetime import datetime, timezone

# Naive UTC "now" — direct replacement for the deprecated datetime.utcnow().
# Produces the same value (no tzinfo) so all existing comparisons and DB writes
# continue to work without any downstream changes.
def _utcnow_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)
import db
import re

logging.basicConfig(
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

def _ts():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

def _parse_db_datetime(value):
    if value is None:
        return None

    if isinstance(value, datetime):
        return value

    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None

        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass

        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S.%f",
            "%d-%m-%Y %H:%M",
        ):
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                continue

        raise ValueError(f"Unsupported datetime string format: {value}")

    raise TypeError(f"Unsupported datetime value type: {type(value)}")


def _all_or_nothing(vote):
    @functools.wraps(vote)
    def wrapper(self, user):
        with self.all_or_nothing():
            return vote(self, user)
    return wrapper


class RollCall:
    def __init__(self, title, chat_id=None, db_id=None, row=None):
        """
        Initialize RollCall either from database (db_id) or create new (chat_id + title).
        row: the rollcalls row, when the caller already has it.
        """
        if db_id:
            # Load existing rollcall from database
            self._load_from_db(db_id, row)
        else:
            # Create new rollcall
            self.title = title
            self.inList = []
            self.outList = []
            self.maybeList = []
            self.waitList = []
            # map proxy user key -> owner user_id
            self.proxy_owners = {}
            self.allNames = []
            self.inListLimit = None
            self.reminder = None
            self.finalizeDate = None
            self.timezone = "Asia/Kolkata"
            self.location = None
            self.event_fee = None
            self.createdDate = _utcnow_naive()
            self.web_token = uuid.uuid4().hex

            # Save to database and get ID
            if chat_id:
                # NEW: use db.create_rollcall and store DB id in self.id
                self.id = db.create_rollcall(chat_id, title, self.timezone, web_token=self.web_token)
                logging.info(f"[{_ts()}] [RC #{self.id}] Created rollcall '{title}' for chat {chat_id}")
                self.chat_id = chat_id
                db.ensure_rollcall_stats(self.id)
            else:
                self.id = None
                self.chat_id = None
            self.absent_marked = False
            self.auto_buzz_sent = False
            self.reminder_before_close_sent = False
            self.reminder_after_open_sent = False

    @contextmanager
    def all_or_nothing(self):
        """For a change to the lists: they change in memory first, then the
        rows are written. If a write fails the person is told it failed — so
        the lists must not keep the change (they would show a vote the
        database doesn't have, gone at the next restart). Re-reads the
        rollcall, or, if the database can't be read either, puts the lists
        back as they were."""
        lists = {k: list(getattr(self, k)) for k in
                 ("inList", "outList", "maybeList", "waitList", "allNames")}
        limit = self.inListLimit
        people = [(u, u.name, u.comment) for u in self.allNames]
        try:
            yield
        except Exception:
            try:
                self._load_from_db(self.id)
            except Exception:
                logging.warning("rollcall %s: a change failed and the lists could not be re-read; "
                                "put back as they were", self.id)
                for k, v in lists.items():
                    setattr(self, k, v)
                self.inListLimit = limit
                for u, name, comment in people:
                    u.name, u.comment = name, comment
            raise

    def _load_from_db(self, db_id, row=None):
        """Load rollcall data from database"""
        data = row or db.get_rollcall(db_id)
        if not data:
            raise Exception(f"RollCall with ID {db_id} not found")
        
        self.id = db_id
        self.panel_msg_id = data.get('panel_msg_id')
        self.chat_id = data['chat_id']
        self.title = data['title']
        self.timezone = data['timezone']
        self.location = data['location']
        self.event_fee = data['event_fee']
        self.absent_marked = bool(data.get('absent_marked', False))
        self.auto_buzz_sent = bool(data.get('auto_buzz_sent', 0))
        self.reminder_before_close_sent = bool(data.get('reminder_before_close_sent', 0))
        self.reminder_after_open_sent = bool(data.get('reminder_after_open_sent', 0))
        self.web_token = data.get('web_token')
        raw_limit = data['in_list_limit']
        try:
            self.inListLimit = int(raw_limit) if raw_limit is not None else None
        except (ValueError, TypeError):
            logging.warning(f"[{_ts()}] [RC] Invalid in_list_limit from DB: {raw_limit!r}, defaulting to None")
            self.inListLimit = None
        self.reminder = data['reminder_hours']
        self.proxy_owners = {}


        # Parse datetime from database safely for both SQLite and PostgreSQL
        self.finalizeDate = _parse_db_datetime(data.get('finalize_date'))
        self.createdDate = _parse_db_datetime(data.get('created_at')) or _utcnow_naive()
        # Load users from database
        self._load_users_from_db()

    def _load_users_from_db(self):
        """Load all users from database preserving true join order across real and proxy users.

        Everything is read first and assigned at the end: a read that fails
        raises and leaves the lists in memory exactly as they were."""
        guests = [(status, p) for status in ('in', 'out', 'maybe', 'waitlist')
                  for p in db.get_proxy_users_by_status(self.id, status)]
        members = db.get_all_users(self.id)

        STATUS_ORDER = {'in': 1, 'out': 2, 'maybe': 3, 'waitlist': 4}
        POS = {'in': 'in_pos', 'out': 'out_pos', 'waitlist': 'wait_pos'}

        def _key(status, row):
            pos = (row.get(POS[status]) or 0) if status in POS else 0
            return STATUS_ORDER.get(status, 5), pos, row.get('created_at') or ''

        # Namesakes get the label the vote itself gave them (User.__init__ /
        # _resolve_display_name_conflict): a member sharing a guest's name is
        # always labelled; of several members with one name, the first to
        # vote keeps it plain. Worked out in the order they first voted, so a
        # restart shows the same list as before it.
        guest_names = {p['name'] for _, p in guests}
        taken = set()
        labels = {}
        for row in sorted(members, key=lambda r: r.get('id') or 0):
            name, username = row['first_name'], row['username']
            if name in guest_names:
                name = f"{name} ({username or 'real'})"
            elif name in taken:
                name = f"{name} ({username or row['user_id']})"
            taken.add(row['first_name'])
            labels[row['user_id']] = name

        combined = []  # (sort key, user, status)
        for row in members:
            user = User.__new__(User)
            user.user_id    = row['user_id']
            user.first_name = row['first_name']
            user.username   = row['username']
            user.comment    = row['comment'] or ''
            user.name       = labels[row['user_id']]
            combined.append((_key(row['status'], row), user, row['status']))

        proxy_owners = {}
        for status, row in guests:
            user = User.__new__(User)
            user.user_id    = row['name']
            user.first_name = row['name']
            user.name       = row['name']
            user.username   = None
            user.comment    = row['comment'] or ''
            combined.append((_key(status, row), user, status))
            if row.get('proxy_owner_id') is not None:
                proxy_owners[user.user_id] = row['proxy_owner_id']

        # Status bucket → position → created_at (fallback).
        combined.sort(key=lambda x: x[0])
        lists = {'in': [], 'out': [], 'maybe': [], 'waitlist': []}
        for _, user, status in combined:
            if status in lists:
                lists[status].append(user)

        self.inList    = lists['in']
        self.outList   = lists['out']
        self.maybeList = lists['maybe']
        self.waitList  = lists['waitlist']
        self.allNames  = [user for _, user, _ in combined]
        self.proxy_owners = proxy_owners

    def _get_user_current_status(self, user):
        """Return current status string for a user object."""
        if user in self.inList:
            return 'in'
        elif user in self.outList:
            return 'out'
        elif user in self.maybeList:
            return 'maybe'
        elif user in self.waitList:
            return 'waitlist'
        logging.warning(f"[{_ts()}] [RC #{self.id}] _get_user_current_status: user {repr(user)} not found in any list")
        return None

    def _resolve_display_name_conflict(self, user):
        """
        Ensures real user and proxy with same first_name can coexist.
        - If real user being added and proxy with same name exists:
          → set real user display name to 'FirstName (username)' — no @:
          a label on a list that is re-posted, never a tag
        - If proxy being added and real user with same name exists:
          → update that real user's display name to 'FirstName (username)'
          → persist updated name to DB
        """
        if type(user.user_id) == int:
            # Real user — check if any proxy with same first_name exists
            proxy_exists = any(
                us.first_name == user.first_name and type(us.user_id) == str
                for us in self.allNames
            )
            if proxy_exists:
                if user.username:
                    user.name = f"{user.first_name} ({user.username})"
                else:
                    user.name = f"{user.first_name} (real)"
        else:
            # Proxy being added — check if real user with same first_name already exists
            # Update that real user's display name to distinguish
            for us in self.allNames:
                if us.first_name == user.first_name and type(us.user_id) == int:
                    if us.username:
                        us.name = f"{us.first_name} ({us.username})"
                    else:
                        us.name = f"{us.first_name} (real)"
                    # Persist updated display name to DB
                    status = self._get_user_current_status(us)
                    if status is not None:
                        self._save_user_to_db(us, status)
                    break


    def save(self):
            """Save current rollcall state to database"""
            if self.id:
                db.update_rollcall(
                    self.id,
                    title=self.title,
                    finalize_date=self.finalizeDate.isoformat() if self.finalizeDate else None,
                    reminder_hours=self.reminder,
                    timezone=self.timezone,
                    location=self.location,
                    event_fee=self.event_fee,
                    in_list_limit=self.inListLimit,
                    web_token=self.web_token,
                )
        
    @staticmethod
    def _names(users, notes=None) -> str:
        """The numbered names of one list. notes: longest note to print
        (None = whole, 0 = no notes) — see allList."""
        lines = []
        for i, u in enumerate(users, 1):
            note = getattr(u, "comment", "") or ""
            if notes is None or len(note) <= notes:
                lines.append(f"{i}. {u}\n")
            else:
                lines.append(f"{i}. {u.name}" + (f" ({note[:notes].rstrip()}…)" if notes else "") + "\n")
        return "".join(lines)

    # RETURN INLIST
    def inListText(self, notes=None):
        return f"In:\n{self._names(self.inList, notes)}\n" if self.inList else "In:\nNobody\n\n"

    # RETURN OUTLIST
    def outListText(self, notes=None):
        return f"Out:\n{self._names(self.outList, notes)}\n" if self.outList else "Out:\nNobody\n\n"

    # RETURN MAYBELIST
    def maybeListText(self, notes=None):
        return f"Maybe:\n{self._names(self.maybeList, notes)}\n" if self.maybeList else "Maybe:\nNobody\n\n"

    # RETURN WAITLIST
    def waitListText(self, notes=None):
        if self.inListLimit is None:
            return ""
        return f"Waiting:\n{self._names(self.waitList, notes)}\n" if self.waitList else "Waiting:\nNobody"

    # RETURN ALL THE STATES
    def _heading(self) -> str:
        """Title, ID and the details block (services.common.rollcall_details)
        — the same lines the team sheets, publish and reminders show."""
        from services.common import rollcall_details_text
        return "Title: " + self.title + "\nID: __RCID__\n" + rollcall_details_text(self) + "\n\n"

    def allList(self, notes=None):
        """The panel: heading, then IN / OUT / MAYBE / WAITING (non-empty ones).
        notes cuts every note to that many characters (0 = none): the panel is
        ONE Telegram message, and names must not be lost to long notes."""
        return (self._heading()
                + (self.inListText(notes) if self.inList else '')
                + (self.outListText(notes) if self.outList else '')
                + (self.maybeListText(notes) if self.maybeList else '')
                + (self.waitListText(notes) if self.waitList else '')).rstrip("\n")

    def per_head_fee(self):
        """The fee split over the IN list, as text ("120.5"), or None.

        Same reading of the fee text as dues (first amount), not every digit
        joined — "600 + 200" was split as 600200. An amount it can't read
        (or nobody IN) gives no per-head figure rather than a wrong one.
        The web page shows this value too, never its own reading."""
        if not self.event_fee or not self.inList:
            return None
        from services.dues import parse_fee_amount
        import money as _money
        _cid = getattr(self, "chat_id", None)
        _dec = _money.decimals(_cid) if _cid is not None else 0
        _fee_num = parse_fee_amount(self.event_fee, _dec)
        if _fee_num is None:
            return None
        from services.dues import expected_share
        share = expected_share(_cid, self.event_fee, len(self.inList))
        if share is not None:            # a dues group is charged this, rounded up
            return f"{share / (10 ** _dec):.2f}".rstrip("0").rstrip(".")
        # The fee is read in the group's stored units (cents for USD); the
        # per-head figure is shown in whole units, 2 places at most.
        return f"{_fee_num / (10 ** _dec) / len(self.inList):.2f}".rstrip("0").rstrip(".")

    # RETURN THE FINISH LIST (ONLY IN ERC COMMAND)
    def finishList(self):
        """The end-of-game summary: the panel's heading, then the per-head
        fee, then the lists. When the game had teams they replace the IN
        list (services.teams.summary_section)."""
        _ind_fee = self.per_head_fee()
        from services.teams import summary_section
        _in_section = summary_section(self) or self.inListText()
        if self.event_fee is not None:
            fee_note = ((f"💰 Per head: {_ind_fee}\n" if _ind_fee is not None else "")
                        + "Additional unknown/penalty fees are not included and need to be handled separately.\n\n")
        else:
            fee_note = ""      # no fee set: nothing to say (a generic "if paid…" line sat on every free game)
        # Like the panel: an empty OUT / MAYBE / waiting list isn't shown.
        return (self._heading() + fee_note + _in_section
                + (self.outListText() if self.outList else "")
                + (self.maybeListText() if self.maybeList else "")
                + (self.waitListText() if self.waitList else "")).rstrip("\n")

    # DELETE A USER
    def delete_user(self, name):
        """Delete a user by name from database and memory"""
        try:
            # Delete from database
            if db.delete_user_by_name(self.id, name):
                logging.info(f"[{_ts()}] [RC #{self.id} '{self.title}'] User '{name}' deleted")
                # Reload from database to sync
                self._load_users_from_db()

                # NEW: clean proxy_owners mapping (proxies use name as user_id)
                try:
                    if hasattr(self, "proxy_owners") and self.proxy_owners is not None:
                        if name in self.proxy_owners:
                            del self.proxy_owners[name]
                except Exception:
                    logging.exception("delete_user: failed to clean proxy_owners mapping")

                return True

            return False

        except Exception:
            logging.exception("delete_user: unexpected error")
            return False

    @_all_or_nothing
    def addIn(self, user):
        logging.debug(f"allNames: {[repr(u) for u in self.allNames]}")
        if type(user.user_id) == str:
            # PROXY USER — only block if a DIFFERENT proxy with same name exists
            for us in self.allNames:
                if user.name == us.name and type(us.user_id) == str:
                    break  # already tracked — this is a status change, allow through
            else:
                # New proxy not yet in allNames — resolve display name conflict
                self._resolve_display_name_conflict(user)
        else:
            # REAL USER — if proxy with same first_name exists, update this
            # real user's display name (no identity block here: different
            # user_ids are different people even when first_name/username
            # collide, e.g. two real members who both leave @username unset —
            # User.__init__ already disambiguates their display name above).
            self._resolve_display_name_conflict(user)

        if self.inListLimit is None:
            for us in self.inList:
                if us.user_id == user.user_id and us.comment == user.comment:
                    return "AB"
                elif us.user_id == user.user_id and us.comment != user.comment:
                    us.comment = user.comment
                    self._save_user_to_db(user, 'in')
                    return 'AU'
        else:
            for us in self.inList:
                if us.user_id == user.user_id and us.comment == user.comment:
                    return "AB"
                elif us.user_id == user.user_id and us.comment != user.comment:
                    us.comment = user.comment
                    self._save_user_to_db(user, 'in')
                    return 'AU'
            for us in self.waitList:
                # Distinct codes from the inList branch above — a waitlisted
                # member re-voting IN must be told they're WAITING, not "already
                # IN" (and a comment change must not announce "→ IN" either).
                if us.user_id == user.user_id and us.comment == user.comment:
                    return "AW"
                elif us.user_id == user.user_id and us.comment != user.comment:
                    us.comment = user.comment
                    self._save_user_to_db(user, 'waitlist')
                    return 'AUW'

        for us in self.outList[:]:
            if us.user_id == user.user_id:
                self.outList.remove(us)
                if us in self.allNames:
                    self.allNames.remove(us)
        for us in self.maybeList[:]:
            if us.user_id == user.user_id:
                self.maybeList.remove(us)
                if us in self.allNames:
                    self.allNames.remove(us)
        for us in self.waitList[:]:
            if us.user_id == user.user_id:
                self.waitList.remove(us)
                if us in self.allNames:
                    self.allNames.remove(us)

        if self.inListLimit is not None:
            if len(self.inList) >= int(self.inListLimit):
                self.waitList.append(user)
                if user not in self.allNames:
                    self.allNames.append(user)
                self._save_user_to_db(user, 'waitlist')
                logging.info(f"[{_ts()}] [RC #{self.id} '{self.title}'] {repr(user)} → WAITING (limit={self.inListLimit})")
                return 'AC'

        self.inList.append(user)
        if user not in self.allNames:
            self.allNames.append(user)
        self._save_user_to_db(user, 'in')
        logging.info(f"[{_ts()}] [RC #{self.id} '{self.title}'] {repr(user)} → IN")



    # ADD A NEW USER TO OUT LIST
    @_all_or_nothing
    def addOut(self, user):
        logging.debug(f"allNames: {[repr(u) for u in self.allNames]}")
        if type(user.user_id) == str:
            # PROXY USER — only block if a DIFFERENT proxy with same name exists
            for us in self.allNames:
                if user.name == us.name and type(us.user_id) == str:
                    break  # already tracked — this is a status change, allow through
            else:
                # New proxy not yet in allNames — resolve display name conflict
                self._resolve_display_name_conflict(user)
        else:
            # REAL USER — see addIn's comment: no identity block, just
            # display-name disambiguation against any same-named proxy.
            self._resolve_display_name_conflict(user)

        for us in self.outList:
            if us.user_id == user.user_id and us.comment == user.comment:
                return 'AB'
            elif us.user_id == user.user_id and us.comment != user.comment:
                us.comment = user.comment
                self._save_user_to_db(user, 'out')
                return 'AU'

        for us in self.inList[:]:
            if us.user_id == user.user_id:
                self.inList.remove(us)
                if us in self.allNames:
                    self.allNames.remove(us)
        for us in self.maybeList[:]:
            if us.user_id == user.user_id:
                self.maybeList.remove(us)
                if us in self.allNames:
                    self.allNames.remove(us)

        if self.inListLimit is not None:
            for us in self.waitList[:]:
                if us.user_id == user.user_id:
                    self.waitList.remove(us)
                    if us in self.allNames:
                        self.allNames.remove(us)
            if len(self.inList) < int(self.inListLimit) and len(self.waitList) > 0:
                result = self.waitList[0]
                self.inList.append(self.waitList[0])
                self.waitList.pop(0)
                self.outList.append(user)
                if user not in self.allNames:
                    self.allNames.append(user)
                self._save_user_to_db(result, 'in')
                self._save_user_to_db(user, 'out')
                logging.info(f"[{_ts()}] [RC #{self.id} '{self.title}'] {repr(user)} → OUT")
                return result

        self.outList.append(user)
        if user not in self.allNames:
            self.allNames.append(user)
        self._save_user_to_db(user, 'out')
        logging.info(f"[{_ts()}] [RC #{self.id} '{self.title}'] {repr(user)} → OUT")

    # ADD A NEW USER TO MAYBE LIST
    @_all_or_nothing
    def addMaybe(self, user):
        logging.debug(f"allNames: {[repr(u) for u in self.allNames]}")
        if type(user.user_id) == str:
            # PROXY USER — only block if a DIFFERENT proxy with same name exists
            for us in self.allNames:
                if user.name == us.name and type(us.user_id) == str:
                    break  # already tracked — this is a status change, allow through
            else:
                # New proxy not yet in allNames — resolve display name conflict
                self._resolve_display_name_conflict(user)
        else:
            # REAL USER — see addIn's comment: no identity block, just
            # display-name disambiguation against any same-named proxy.
            self._resolve_display_name_conflict(user)

        for us in self.maybeList:
            if us.user_id == user.user_id and us.comment == user.comment:
                return "AB"
            elif us.user_id == user.user_id and us.comment != user.comment:
                us.comment = user.comment
                self._save_user_to_db(user, 'maybe')
                return 'AU'

        for us in self.outList[:]:
            if us.user_id == user.user_id:
                self.outList.remove(us)
                if us in self.allNames:
                    self.allNames.remove(us)
        for us in self.inList[:]:
            if us.user_id == user.user_id:
                self.inList.remove(us)
                if us in self.allNames:
                    self.allNames.remove(us)

        if self.inListLimit is not None:
            for us in self.waitList[:]:
                if us.user_id == user.user_id:
                    self.waitList.remove(us)
                    if us in self.allNames:
                        self.allNames.remove(us)
            if len(self.inList) < int(self.inListLimit) and len(self.waitList) > 0:
                result = self.waitList[0]
                self.inList.append(self.waitList[0])
                self.waitList.pop(0)
                self.maybeList.append(user)
                if user not in self.allNames:
                    self.allNames.append(user)
                self._save_user_to_db(result, 'in')
                self._save_user_to_db(user, 'maybe')
                logging.info(f"[{_ts()}] [RC #{self.id} '{self.title}'] {repr(user)} → MAYBE")
                return result

        self.maybeList.append(user)
        if user not in self.allNames:
            self.allNames.append(user)
        self._save_user_to_db(user, 'maybe')
        logging.info(f"[{_ts()}] [RC #{self.id} '{self.title}'] {repr(user)} → MAYBE")



    def _save_user_to_db(self, user, status):
        """Save user to database"""
        if type(user.user_id) == int:
            # Regular user
            db.add_or_update_user(
                self.id,
                user.user_id,
                user.first_name,
                user.username,
                status,
                user.comment
            )
        else:
            # Proxy user
            owner_id = self.proxy_owners.get(user.name)  # or user.user_id
            db.add_or_update_proxy_user(
            self.id,
            user.name,
            status,
            user.comment,
            proxy_owner_id=owner_id
            )
    # --- Proxy owner helpers ---

    def set_proxy_owner(self, proxy_user_id: str, owner_user_id: int):
        """
        Remember who created a proxy user for this rollcall.
        proxy_user_id is the string ID used for proxies (e.g. their name).
        """
        if not hasattr(self, "proxy_owners") or self.proxy_owners is None:
            self.proxy_owners = {}
        self.proxy_owners[proxy_user_id] = owner_user_id

    def get_proxy_owner(self, proxy_user_id: str):
        """
        Get Telegram user_id of the person who created this proxy, if any.
        """
        if not hasattr(self, "proxy_owners") or self.proxy_owners is None:
            return None
        return self.proxy_owners.get(proxy_user_id)

    @property
    def db_id(self):
        """Alias for self.id — provides compatibility with code using rc.db_id"""
        return self.id

    @db_id.setter
    def db_id(self, value):
        self.id = value

class User:
    """USER OBJECT"""
    def __init__(self, name, username, user_id, allNames):
        self.name = name
        self.first_name = name
        self.username = username
        self.user_id = user_id
        self.comment = ''
        
        # ADD USERNAMES TO NAMES IN NORMAL COMMANDS
        if type(self.user_id) == int:
            for user in allNames:
                if self.name == user.name and self.user_id != user.user_id:
                    suffix = self.username if self.username else str(self.user_id)
                    self.name = f"{self.name} ({suffix})"
    
    def __str__(self):
        return f"{self.name + (' (' + self.comment + ')' if self.comment != '' else '')}"
    
    def __repr__(self):
        return f"User(name={self.name!r}, @{self.username}, id={self.user_id})"
    