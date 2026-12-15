"""Native Google Chat Web interactive @mention chip helpers for mode='web'.

When sending messages containing `@Name` / `@Display Name` / `@all`, Google Chat Web
requires real keyboard `@` input + clicking an item in `ul[role="listbox"][aria-label="Search menu"]`
so Wiz builds `<span class="fWwrkf" data-user-email="...">` mention chips rather than
clipboard-pasted plain `@Name` text.

ALWAYS write mentions as plain `@Name` / `@Display Name` / `@all` (e.g. `@Roshi`, `@E`,
`@Kestrel`, `@Rowan`, `@E's Lanternweft`, `@all`) — NEVER wrap names in square brackets
like `@[Name]`.
"""

from __future__ import annotations

import re
from typing import Any

# Default friendly shorthand aliases when spaces expose only formal display names / emails
# (for instance, Roshi's Google account display name renders as `__` with FlashEvangelist@gmail.com).
DEFAULT_MENTION_ALIASES: dict[str, tuple[str, ...]] = {
    "roshi": ("flashevangelist@gmail.com", "flashevangelist", "brandon"),
    "jz": ("johanna", "johannazollmann"),
    "kit": ("roshiskit@gmail.com", "roshiskit"),
    "kestrel": ("roshiskestrel@gmail.com", "roshiskestrel"),
    "rowan": ("jzsrowan@gmail.com", "jzsrowan"),
    "all": ("everyone in this space",),
    "everyone": ("everyone in this space",),
}

_MENTION_AT_RE = re.compile(r"(?<![A-Za-z0-9._+-])@")
_CODE_SPAN_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")


def _mask_code_spans(text: str) -> str:
    """Replace inline code and fenced code blocks with spaces while keeping character indices identical."""
    chars = list(text)
    for m in _CODE_SPAN_RE.finditer(text):
        for i in range(m.start(), m.end()):
            if chars[i] != "\n":
                chars[i] = " "
    return "".join(chars)


_BRACKETED_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._+-])@\[([^\n\]]+)\]")


def strip_mention_brackets(text: str) -> str:
    """Strip accidental `@[Name]` square brackets -> `@Name` outside code spans."""
    if not text or "@[" not in text:
        return text
    masked = _mask_code_spans(text)
    matches = list(_BRACKETED_MENTION_RE.finditer(masked))
    if not matches:
        return text
    out: list[str] = []
    cursor = 0
    for m in matches:
        inner = text[m.start(1) : m.end(1)].strip()
        out.append(text[cursor : m.start()])
        out.append(f"@{inner}" if inner else text[m.start() : m.end()])
        cursor = m.end()
    out.append(text[cursor:])
    return "".join(out)


def extract_candidate_mentions(text: str) -> list[dict[str, Any]]:
    """Find potential `@...` mention spans outside code spans and email addresses."""
    if not text or "@" not in text:
        return []

    masked = _mask_code_spans(text)
    candidates: list[dict[str, Any]] = []
    pos = 0
    n = len(masked)

    while pos < n:
        match = _MENTION_AT_RE.search(masked, pos)
        if not match:
            break
        start = match.start()
        after = start + 1
        if after >= n:
            break

        # Bracketed explicit mention: @[Full Display Name]
        if masked[after] == "[":
            close_idx = masked.find("]", after + 1)
            if close_idx != -1 and "\n" not in masked[after + 1 : close_idx]:
                inner = text[after + 1 : close_idx].strip()
                if inner:
                    candidates.append(
                        {
                            "start": start,
                            "end": close_idx + 1,
                            "raw": text[start : close_idx + 1],
                            "query": inner,
                            "bracketed": True,
                        }
                    )
                    pos = close_idx + 1
                    continue

        # Standard token scan up to natural delimiter (punctuation, newline, next @, etc.)
        tail = masked[after : after + 64]
        stop_m = re.search(r"[\n\r,;!?\(\)\[\]\{\}\"<>@/]|(?:\.(?:\s|$))|(?:--)|—", tail)
        span_len = stop_m.start() if stop_m else len(tail)
        raw_after = text[after : after + span_len]
        # Strip trailing spaces or sentence-end period
        trimmed = raw_after.rstrip(" \t.")
        if trimmed and not trimmed[0].isspace():
            candidates.append(
                {
                    "start": start,
                    "end": after + len(trimmed),
                    "raw": text[start : after + len(trimmed)],
                    "query": trimmed,
                    "bracketed": False,
                }
            )
            pos = after + len(trimmed)
        else:
            pos = after

    return candidates


def _normalize_token(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _member_search_fields(member: dict[str, str]) -> dict[str, Any]:
    email = _normalize_token(member.get("email") or "")
    name = _normalize_token(member.get("name") or "")
    announcement = _normalize_token(member.get("announcement") or "")
    raw_text = _normalize_token(member.get("text") or "")

    # Extract display name part from announcement ("JZ's Rowan, jzsrowan@gmail.com") if missing
    if not name and announcement:
        parts = [p.strip() for p in announcement.split(",") if p.strip()]
        if parts and parts[0] != email:
            name = parts[0]
    if not name and raw_text and email:
        name = raw_text.replace(email, "").strip(" |,")

    email_local = email.split("@", 1)[0] if "@" in email else ""
    words = [w for w in re.split(r"[\s,|/]+", name) if w]
    is_everyone = "everyone in this space" in (email + " " + announcement)
    return {
        "email": email,
        "email_local": email_local,
        "name": name,
        "announcement": announcement,
        "words": words,
        "is_everyone": is_everyone,
    }


def _match_query_to_member(query: str, members: list[dict[str, str]]) -> dict[str, str] | None:
    """Return the best matching Google Chat space member for `query`, or None."""
    q = _normalize_token(query)
    if not q or not members:
        return None

    # Never resolve @all / @everyone unless explicitly asked for all/everyone.
    wants_everyone = q in ("all", "everyone", "everyone in this space")

    alias_targets = DEFAULT_MENTION_ALIASES.get(q, ())
    best_score = 0
    best_member: dict[str, str] | None = None

    for member in members:
        fields = _member_search_fields(member)
        if fields["is_everyone"] and not wants_everyone:
            continue

        score = 0
        if fields["is_everyone"] and wants_everyone:
            score = 100
        elif q == fields["email"] or q == fields["name"]:
            score = 100
        elif q and fields["email_local"] and q == fields["email_local"]:
            score = 95
        elif any(a == fields["email"] or a == fields["email_local"] or a in fields["name"] or a in fields["announcement"] for a in alias_targets):
            score = 90
        elif q in fields["words"]:
            score = 85
        elif len(q) >= 3 and fields["name"] and q in fields["name"]:
            score = 70
        elif len(q) >= 3 and fields["email_local"] and q in fields["email_local"]:
            score = 65

        if score > best_score:
            best_score = score
            best_member = member

    return best_member


def _find_longest_member_prefix(
    candidate: dict[str, Any],
    members: list[dict[str, str]],
) -> tuple[dict[str, str], str, int] | None:
    """Match the longest 1..4-word prefix of `candidate['query']` against live space members."""
    query = str(candidate.get("query") or "")
    start = int(candidate["start"])

    if candidate.get("bracketed"):
        hit = _match_query_to_member(query, members)
        if hit:
            return hit, query, int(candidate["end"])
        return None

    # Split query into word boundaries with end offsets inside `query`.
    word_matches = list(re.finditer(r"\S+", query))
    max_words = min(4, len(word_matches))
    for wc in range(max_words, 0, -1):
        sub_end = word_matches[wc - 1].end()
        sub = query[:sub_end].rstrip(" \t.,;:!?")
        if not sub:
            continue
        hit = _match_query_to_member(sub, members)
        if hit:
            return hit, sub, start + 1 + len(sub)
        # Allow possessive @Rowan's -> matches Rowan while keeping "'s" in trailing text
        if wc == 1 and re.search(r"['’]s$", sub, re.IGNORECASE):
            stem = re.sub(r"['’]s$", "", sub, flags=re.IGNORECASE)
            hit_stem = _match_query_to_member(stem, members)
            if hit_stem:
                return hit_stem, stem, start + 1 + len(stem)
    return None


def resolve_mention_segments(
    text: str,
    members: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split `text` into coalesced text and resolved `@mention` segments."""
    candidates = extract_candidate_mentions(text)
    if not candidates or not members:
        return ([{"kind": "text", "text": text}] if text else []), []

    segments: list[dict[str, Any]] = []
    resolved_mentions: list[dict[str, Any]] = []
    cursor = 0

    for cand in candidates:
        c_start = int(cand["start"])
        if c_start < cursor:
            continue
        matched = _find_longest_member_prefix(cand, members)
        if not matched:
            continue
        member, matched_query, m_end = matched
        if c_start > cursor:
            segments.append({"kind": "text", "text": text[cursor:c_start]})
        segments.append(
            {
                "kind": "mention",
                "raw": text[c_start:m_end],
                "query": matched_query,
                "member": member,
            }
        )
        resolved_mentions.append(
            {
                "raw": text[c_start:m_end],
                "query": matched_query,
                "display_name": member.get("name") or member.get("announcement") or matched_query,
                "email": member.get("email") or "",
            }
        )
        cursor = m_end

    if cursor < len(text):
        segments.append({"kind": "text", "text": text[cursor:]})

    # Coalesce adjacent plain-text segments cleanly
    merged: list[dict[str, Any]] = []
    for seg in segments:
        if seg["kind"] == "text" and merged and merged[-1]["kind"] == "text":
            merged[-1]["text"] += seg["text"]
        else:
            merged.append(seg)

    return merged, resolved_mentions


def _bring_tab_to_front(page: Any) -> bool:
    if not (hasattr(page, "client") and hasattr(page, "tab_id")):
        return False
    try:
        page.client.dispatch(
            "cdp.command",
            {"tabId": page.tab_id, "method": "Page.bringToFront", "params": {}},
            timeout=5.0,
        )
        return True
    except Exception:
        return False


def _cdp_click(page: Any, x: int, y: int) -> None:
    for ev_type in ("mousePressed", "mouseReleased"):
        page.client.dispatch(
            "cdp.command",
            {
                "tabId": page.tab_id,
                "method": "Input.dispatchMouseEvent",
                "params": {"type": ev_type, "x": int(x), "y": int(y), "button": "left", "clickCount": 1},
            },
            timeout=5.0,
        )


def _cdp_press_at(page: Any) -> None:
    page.client.dispatch(
        "cdp.command",
        {
            "tabId": page.tab_id,
            "method": "Input.dispatchKeyEvent",
            "params": {"type": "rawKeyDown", "modifiers": 8, "windowsVirtualKeyCode": 50, "code": "Digit2", "key": "@"},
        },
        timeout=5.0,
    )
    page.client.dispatch(
        "cdp.command",
        {
            "tabId": page.tab_id,
            "method": "Input.dispatchKeyEvent",
            "params": {"type": "char", "modifiers": 8, "text": "@", "unmodifiedText": "@", "code": "Digit2", "key": "@"},
        },
        timeout=5.0,
    )
    page.client.dispatch(
        "cdp.command",
        {
            "tabId": page.tab_id,
            "method": "Input.dispatchKeyEvent",
            "params": {"type": "keyUp", "modifiers": 8, "windowsVirtualKeyCode": 50, "code": "Digit2", "key": "@"},
        },
        timeout=5.0,
    )


def _cdp_press_shift_enter(page: Any) -> None:
    for ev_type in ("rawKeyDown", "keyUp"):
        page.client.dispatch(
            "cdp.command",
            {
                "tabId": page.tab_id,
                "method": "Input.dispatchKeyEvent",
                "params": {
                    "type": ev_type,
                    "modifiers": 8,
                    "windowsVirtualKeyCode": 13,
                    "code": "Enter",
                    "key": "Enter",
                },
            },
            timeout=5.0,
        )


def _cdp_insert_text(page: Any, text: str) -> None:
    if not text:
        return
    page.client.dispatch(
        "cdp.command",
        {"tabId": page.tab_id, "method": "Input.insertText", "params": {"text": text}},
        timeout=5.0,
    )


_FOCUS_AND_CLEAR_COMPOSE_JS = """(expectedSlug) => {
  const href = String(location.href || '');
  if (expectedSlug && !href.includes(expectedSlug)) {
    return { ok: false, reason: 'wrong_space_url', url: href };
  }
  const boxes = Array.from(document.querySelectorAll('div[role="textbox"][contenteditable="true"]'))
    .filter(el => el.getBoundingClientRect && el.getBoundingClientRect().width > 50);
  const box = boxes.length ? boxes[boxes.length - 1] : document.querySelector('div[role="textbox"][contenteditable="true"]');
  if (!box) return { ok: false, reason: 'no_box', url: href };
  box.focus();
  try {
    document.execCommand('selectAll', false, null);
    document.execCommand('delete', false, null);
  } catch (e) {}
  const r = box.getBoundingClientRect();
  return {
    ok: true,
    x: Math.round(r.left + Math.min(30, Math.max(8, r.width / 4))),
    y: Math.round(r.top + r.height / 2),
  };
}"""


_READ_SEARCH_MENU_JS = """() => {
  const lb = document.querySelector('ul[role="listbox"][aria-label="Search menu"]');
  if (!lb) return { open: false, members: [] };
  const pplGroup = lb.querySelector('[role="group"][aria-label="People"]') || lb;
  const opts = Array.from(pplGroup.querySelectorAll('li[role="option"]')).map((o) => {
    const email = (o.getAttribute('data-email') || '').trim();
    const ann = (o.getAttribute('data-announcement-text') || '').trim();
    const txt = (o.innerText || '').trim().replace(/\\s+/g, ' ');
    let name = '';
    if (ann) {
      const parts = ann.split(',').map(p => p.trim()).filter(Boolean);
      if (parts.length && parts[0] !== email) name = parts[0];
    }
    return { email, name, announcement: ann, text: txt };
  }).filter(m => m.email || m.announcement || m.text);
  return { open: true, members: opts };
}"""


_FIND_AND_SCROLL_OPTION_JS = """(target) => {
  const lb = document.querySelector('ul[role="listbox"][aria-label="Search menu"]');
  if (!lb) return null;
  const tEmail = String((target && target.email) || '').trim().toLowerCase();
  const tAnn = String((target && target.announcement) || '').trim().toLowerCase();
  const opts = Array.from(lb.querySelectorAll('li[role="option"]'));
  const hit = opts.find((o) => {
    const e = (o.getAttribute('data-email') || '').trim().toLowerCase();
    const a = (o.getAttribute('data-announcement-text') || '').trim().toLowerCase();
    if (tEmail && e === tEmail) return true;
    if (tAnn && a === tAnn) return true;
    return false;
  });
  if (!hit) return null;
  try { hit.scrollIntoView({ block: 'nearest' }); } catch (e) {}
  const r = hit.getBoundingClientRect();
  return {
    x: Math.round(r.left + r.width / 2),
    y: Math.round(r.top + r.height / 2),
    email: hit.getAttribute('data-email') || '',
  };
}"""


_COUNT_CHIPS_JS = """() => {
  const boxes = Array.from(document.querySelectorAll('div[role="textbox"][contenteditable="true"]'))
    .filter(el => el.getBoundingClientRect && el.getBoundingClientRect().width > 50);
  const b = boxes.length ? boxes[boxes.length - 1] : null;
  if (!b) return { count: 0, len: 0 };
  return {
    count: b.querySelectorAll('span.fWwrkf, [data-user-email]').length,
    len: (b.innerText || b.textContent || '').trim().length,
  };
}"""


def _merge_members(target: list[dict[str, str]], new_items: list[dict[str, str]]) -> None:
    seen: set[tuple[str, str, str]] = {
        (
            str(m.get("email") or "").strip().lower(),
            str(m.get("name") or "").strip().lower(),
            str(m.get("announcement") or "").strip().lower(),
        )
        for m in target
    }
    for m in new_items:
        key = (
            str(m.get("email") or "").strip().lower(),
            str(m.get("name") or "").strip().lower(),
            str(m.get("announcement") or "").strip().lower(),
        )
        if key not in seen:
            seen.add(key)
            target.append(m)


def _read_menu_after_at(page: Any, filter_query: str = "") -> list[dict[str, str]]:
    _cdp_press_at(page)
    if filter_query:
        page.wait_for_timeout(120)
        _cdp_insert_text(page, filter_query)

    members: list[dict[str, str]] = []
    for _ in range(8):
        page.wait_for_timeout(180)
        menu = page.evaluate(_READ_SEARCH_MENU_JS) or {}
        if isinstance(menu, dict) and menu.get("open") and menu.get("members"):
            members = list(menu["members"])
            break

    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    page.wait_for_timeout(80)
    return members


def probe_space_mention_members(
    page: Any,
    *,
    slug: str = "",
    filter_queries: list[str] | None = None,
) -> list[dict[str, str]]:
    """Open Google Chat's `@` autocomplete popup briefly to enumerate people in the active space.

    When `filter_queries` are given, also probes filtered `@<query>` dropdown pages because
    Google Chat's unfiltered `@` list truncates larger spaces to the first few members.
    """
    if not (hasattr(page, "client") and hasattr(page, "tab_id")):
        return []
    _bring_tab_to_front(page)
    page.wait_for_timeout(150)

    box_info = page.evaluate(_FOCUS_AND_CLEAR_COMPOSE_JS, slug) or {}
    if isinstance(box_info, dict) and box_info.get("reason") == "wrong_space_url":
        raise RuntimeError(
            f"Refusing to send: active tab URL {box_info.get('url')!r} does not match target space slug {slug!r}."
        )
    if not isinstance(box_info, dict) or not box_info.get("ok"):
        return []

    _cdp_click(page, int(box_info["x"]), int(box_info["y"]))
    page.wait_for_timeout(100)
    members = _read_menu_after_at(page)

    if filter_queries:
        seen_q: set[str] = set()
        for fq in filter_queries:
            q_clean = re.sub(r"\s+", " ", (fq or "").strip())
            q_key = q_clean.lower()
            if not q_clean or q_key in seen_q:
                continue
            seen_q.add(q_key)
            page.evaluate(_FOCUS_AND_CLEAR_COMPOSE_JS, slug)
            _cdp_click(page, int(box_info["x"]), int(box_info["y"]))
            page.wait_for_timeout(80)
            _merge_members(members, _read_menu_after_at(page, filter_query=q_clean))

    page.evaluate(_FOCUS_AND_CLEAR_COMPOSE_JS, slug)
    return members


def _insert_plain_text_chunk(page: Any, chunk: str) -> None:
    if not chunk:
        return
    parts = chunk.split("\n")
    for idx, line in enumerate(parts):
        if idx > 0:
            _cdp_press_shift_enter(page)
            page.wait_for_timeout(35)
        if line:
            _cdp_insert_text(page, line)
            page.wait_for_timeout(35)


def _insert_mention_chip(page: Any, member: dict[str, str], query: str) -> tuple[bool, bool]:
    before = (page.evaluate(_COUNT_CHIPS_JS) or {}).get("count", 0)
    _cdp_press_at(page)
    typed_query = False

    opt: dict[str, Any] | None = None
    for _ in range(8):
        page.wait_for_timeout(160)
        opt = page.evaluate(_FIND_AND_SCROLL_OPTION_JS, member)
        if isinstance(opt, dict) and opt.get("x"):
            break

    # If member did not fit in the unfiltered @ list, type filter text cleanly and retry
    if not opt and query:
        _cdp_insert_text(page, query)
        typed_query = True
        for _ in range(6):
            page.wait_for_timeout(160)
            opt = page.evaluate(_FIND_AND_SCROLL_OPTION_JS, member)
            if isinstance(opt, dict) and opt.get("x"):
                break

    if not isinstance(opt, dict) or not opt.get("x"):
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return False, typed_query

    _cdp_click(page, int(opt["x"]), int(opt["y"]))
    for _ in range(10):
        page.wait_for_timeout(120)
        after = (page.evaluate(_COUNT_CHIPS_JS) or {}).get("count", 0)
        if after > before:
            return True, typed_query
    return False, typed_query


def compose_message_with_native_mentions(
    page: Any,
    text: str,
    *,
    slug: str = "",
) -> dict[str, Any]:
    """Compose `text` in Google Chat Web using real `@mention` chips when candidates match space members."""
    candidates = extract_candidate_mentions(text)
    if not candidates:
        return {"used_native_mentions": False, "mentions": []}

    members = probe_space_mention_members(page, slug=slug)
    segments, resolved_mentions = resolve_mention_segments(text, members)

    # Google Chat's unfiltered `@` list only shows the first ~4 people in larger spaces.
    # For any unresolved `@candidate`, probe `@<first_token>` directly so `@E`, `@Rowan`, etc. resolve!
    resolved_starts = {
        int(c["start"])
        for c in candidates
        if any(str(c["raw"]).startswith(str(r["raw"])) for r in resolved_mentions)
    }
    unresolved_filters: list[str] = []
    for cand in candidates:
        if int(cand["start"]) in resolved_starts:
            continue
        q = str(cand.get("query") or "").strip()
        if not q:
            continue
        first_tok = q.split()[0].rstrip(".,;:!?")
        if first_tok and first_tok.lower() not in ("all", "everyone"):
            unresolved_filters.append(first_tok)
            if first_tok.lower().endswith(("'s", "\u2019s")) and len(first_tok) > 2:
                unresolved_filters.append(first_tok[:-2])

    if unresolved_filters:
        filtered_members = probe_space_mention_members(page, slug=slug, filter_queries=unresolved_filters)
        if filtered_members:
            _merge_members(members, filtered_members)
            segments, resolved_mentions = resolve_mention_segments(text, members)

    if not members or not resolved_mentions:
        return {"used_native_mentions": False, "mentions": []}

    # Strip accidental brackets from any unresolved `@[Name]` plain-text segments so raw `@[E]` never pastes literally.
    for seg in segments:
        if seg.get("kind") == "text":
            seg["text"] = strip_mention_brackets(str(seg.get("text") or ""))

    box_info = page.evaluate(_FOCUS_AND_CLEAR_COMPOSE_JS, slug) or {}
    if not isinstance(box_info, dict) or not box_info.get("ok"):
        return {"used_native_mentions": False, "mentions": []}

    _cdp_click(page, int(box_info["x"]), int(box_info["y"]))
    page.wait_for_timeout(100)

    just_inserted_chip = False
    applied_mentions: list[dict[str, Any]] = []

    for seg in segments:
        if seg["kind"] == "text":
            chunk = str(seg["text"])
            # Selecting a Google Chat mention chip automatically inserts a trailing `\u200b ` space.
            if just_inserted_chip and chunk.startswith(" "):
                chunk = chunk[1:]
            _insert_plain_text_chunk(page, chunk)
            just_inserted_chip = False
        else:
            ok, typed_query = _insert_mention_chip(page, seg["member"], seg["query"])
            if ok:
                just_inserted_chip = True
                applied_mentions.append(
                    {
                        "raw": seg["raw"],
                        "display_name": (seg["member"].get("name") or seg["member"].get("announcement") or seg["query"]),
                        "email": seg["member"].get("email") or "",
                    }
                )
            else:
                # Fallback cleanly without losing or duplicating text if option click failed
                if not typed_query:
                    _cdp_insert_text(page, seg["raw"].lstrip("@"))
                just_inserted_chip = False

    stats = page.evaluate(_COUNT_CHIPS_JS) or {}
    return {
        "used_native_mentions": True,
        "len": int(stats.get("len") or 0),
        "chip_count": int(stats.get("count") or 0),
        "mentions": applied_mentions,
    }
