#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gmail cleaner: delete ONLY READ emails (Inbox + Spam) → Trash/Bin.

- Leaves ALL unread emails untouched.
- Uses credentials.json (list of {email, app_password})
- Resumable via gmail_cleaner_state.json
- Minimal output (1 line per account + final status)
- Moves read emails into Trash (NOT permanently deleting)

IMPORTANT:
- Requires IMAP + App Passwords enabled in Gmail.
"""

import imaplib
import json
import os
import sys
import socket
from typing import List, Tuple, Dict, Any

IMAP_HOST = "imap.gmail.com"

CREDENTIALS_FILE = "credentials.json"
STATE_FILE = "gmail_cleaner_state.json"

# True = simulate only (no changes), False = actually move read emails to Trash
DRY_RUN = False


# ---------------------------------------------------
# Load accounts
# ---------------------------------------------------

def load_credentials() -> List[Tuple[str, str]]:
    if not os.path.exists(CREDENTIALS_FILE):
        print(f"❌ {CREDENTIALS_FILE} not found.")
        sys.exit(1)

    try:
        with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"❌ Error reading {CREDENTIALS_FILE}: {e}")
        sys.exit(1)

    if not isinstance(data, list):
        print("❌ credentials.json must be a JSON array.")
        sys.exit(1)

    accounts: List[Tuple[str, str]] = []
    for entry in data:
        if isinstance(entry, dict) and entry.get("email") and entry.get("app_password"):
            accounts.append((entry["email"], entry["app_password"]))

    if not accounts:
        print("❌ No valid accounts in credentials.json.")
        sys.exit(1)

    return accounts


ACCOUNTS = load_credentials()


# ---------------------------------------------------
# State for resumability
# ---------------------------------------------------

def load_state() -> Dict[str, Any]:
    if not os.path.exists(STATE_FILE):
        return {"accounts": {}}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        # If state is corrupted, start fresh
        return {"accounts": {}}


def save_state(state: Dict[str, Any]):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def get_last_uid(state: Dict[str, Any], email: str, mailbox: str) -> int:
    return int(
        state
        .get("accounts", {})
        .get(email, {})
        .get(mailbox, {})
        .get("last_uid", 0)
    )


def update_last_uid(state: Dict[str, Any], email: str, mailbox: str, uid: int):
    state.setdefault("accounts", {}).setdefault(email, {}).setdefault(mailbox, {})
    state["accounts"][email][mailbox]["last_uid"] = int(uid)


# ---------------------------------------------------
# Mailbox helpers
# ---------------------------------------------------

def parse_mailbox_name(raw: bytes) -> str:
    line = raw.decode("utf-8")
    if '"' in line:
        return line.split('"')[-2]
    return line.strip()


def find_special_mailbox(imap: imaplib.IMAP4_SSL, keywords) -> str:
    if isinstance(keywords, str):
        keywords = [keywords]

    typ, boxes = imap.list()
    if typ != "OK":
        raise RuntimeError("Mailbox listing failed")

    candidates = []
    for b in boxes:
        name = parse_mailbox_name(b)
        l = name.lower()
        if any(k in l for k in keywords):
            candidates.append(name)

    if candidates:
        for c in candidates:
            if "[gmail]" in c.lower():
                return c
        return candidates[0]

    key = keywords[0]
    if key in ("spam", "junk"):
        return "[Gmail]/Spam"
    if key in ("trash", "bin"):
        return "[Gmail]/Trash"
    return keywords[0]


def find_spam(imap: imaplib.IMAP4_SSL) -> str:
    return find_special_mailbox(imap, ["spam", "junk"])


def find_trash(imap: imaplib.IMAP4_SSL) -> str:
    return find_special_mailbox(imap, ["trash", "bin"])


# ---------------------------------------------------
# Core read-mail deletion logic (resumable)
# ---------------------------------------------------

def search_read_uids(imap: imaplib.IMAP4_SSL, last_uid: int) -> list[int]:
    """
    Returns UIDs of *READ* emails only (SEEN flag).

    NOTE: We use UID SEARCH with:
        UID SEARCH CHARSET <range> SEEN
    implemented via:
        imap.uid("SEARCH", None, "<range>", "SEEN")
    """

    if last_uid <= 0:
        range_q = "1:*"
    else:
        range_q = f"{last_uid + 1}:*"

    # Correct combination: range and SEEN as separate criteria
    typ, data = imap.uid("SEARCH", None, range_q, "SEEN")
    if typ != "OK":
        raise RuntimeError(f"SEARCH failed: {data}")

    if not data or not data[0]:
        return []

    uids = [int(x) for x in data[0].split()]
    uids.sort()
    return uids


def move_read_to_trash(
    imap: imaplib.IMAP4_SSL,
    email: str,
    source: str,
    trash: str,
    state: Dict[str, Any],
    dry_run: bool = True,
    batch: int = 300,
) -> tuple[int, bool]:
    """
    Move ONLY read (SEEN) messages from `source` → `trash`.
    Returns:
        moved_total (int),
        had_error (bool)
    """
    moved_total = 0
    had_error = False

    typ, _ = imap.select(source)
    if typ != "OK":
        # Folder inaccessible (e.g. Spam not present) – not fatal but mark as error
        return 0, True

    last_uid = get_last_uid(state, email, source)

    try:
        uids = search_read_uids(imap, last_uid)
    except Exception:
        return 0, True

    if not uids:
        return 0, False

    if dry_run:
        # Simulate only – don't change mailbox or state
        return len(uids), False

    for i in range(0, len(uids), batch):
        part = uids[i:i + batch]
        if not part:
            continue

        start_uid, end_uid = part[0], part[-1]
        bs = b",".join(str(uid).encode() for uid in part)

        try:
            # 1) Copy read messages to Trash/Bin
            typ, _ = imap.uid("COPY", bs, trash)
            if typ != "OK":
                had_error = True
                continue

            # 2) Mark them as deleted in the source folder
            typ, _ = imap.uid("STORE", bs, "+FLAGS", r"(\Deleted)")
            if typ != "OK":
                had_error = True
                continue

            # 3) Expunge deletions from source
            typ, _ = imap.expunge()
            if typ != "OK":
                had_error = True
                continue

            moved_total += len(part)

            # Save resume point
            update_last_uid(state, email, source, end_uid)
            save_state(state)

        except (socket.error, socket.gaierror, imaplib.IMAP4.abort):
            had_error = True
            break
        except Exception:
            had_error = True
            # Skip this batch, move to next
            continue

    return moved_total, had_error


# ---------------------------------------------------
# Per-account processing
# ---------------------------------------------------

def clean_account(email: str, pw: str, state: Dict[str, Any], dry_run: bool = True) -> tuple[bool, str]:
    """
    Returns (success: bool, message: str)
    """
    imap: imaplib.IMAP4_SSL | None = None
    try:
        imap = imaplib.IMAP4_SSL(IMAP_HOST)
        imap.login(email, pw)

        trash = find_trash(imap)
        spam = find_spam(imap)

        # Inbox: only read messages
        _, err_inbox = move_read_to_trash(
            imap, email, "INBOX", trash, state, dry_run
        )

        # Spam: only read messages
        _, err_spam = move_read_to_trash(
            imap, email, spam, trash, state, dry_run
        )

        if err_inbox or err_spam:
            return False, "Folder processing error"

        return True, ""

    except imaplib.IMAP4.error as e:
        return False, f"IMAP error: {e}"
    except (socket.error, socket.gaierror) as e:
        return False, f"Network error: {e}"
    except Exception as e:
        return False, f"Unexpected error: {e}"
    finally:
        if imap:
            try:
                imap.logout()
            except Exception:
                pass


# ---------------------------------------------------
# Main
# ---------------------------------------------------

def main():
    state = load_state()

    print(f"Mode: {'DRY RUN' if DRY_RUN else 'LIVE'}\n")

    any_err = False

    for idx, (email, pw) in enumerate(ACCOUNTS, 1):
        ok, msg = clean_account(email, pw, state, DRY_RUN)

        if ok:
            print(f"{idx}. {email} ✅ done")
        else:
            any_err = True
            print(f"{idx}. {email} ❌ {msg}")

    print()
    if any_err:
        print("⚠️ Some accounts had issues.")
    else:
        print("✅ All accounts processed successfully. Only READ emails moved to Trash.")


if __name__ == "__main__":
    main()
