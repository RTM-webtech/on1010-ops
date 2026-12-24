"""
ON1010 QA Audit - the checks a machine can settle on its own.

WHAT THIS IS

An outside-in health check for on1010.com. It runs from OUTSIDE the system and asks
only what a stranger with a browser could ask. It never imports engine code and never
reads engine state. Where the engine's belief and the public reality disagree, that
gap is the finding.

That constraint is the whole design. A check that runs inside the system and trusts
the system's own account of itself cannot see a fault in that account.

SCOPE

Covers what is checkable over public HTTP. Email delivery itself is checked separately
by the scheduled task, because that needs an API key this script should not hold.

Run:
    python3 on1010_qa_audit.py           # human-readable
    python3 on1010_qa_audit.py --json    # machine-readable, for the scheduled task

Exit code 0 = clean, 1 = something needs a human. No API key, no cost, read-only.

Design rationale and incident history are kept privately, outside this repository.
"""

import io
import json
import re
import sys
from datetime import datetime, timedelta, timezone

import requests

SITE = "https://on1010.com"
API = f"{SITE}/wp-json/wp/v2"

# Everything about the schedule is Eastern. Added Aug 27 2026 alongside the Morning
# Bell check rewrite, which compares calendar DATES and therefore needs the right day.
try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:
    ET = timezone(timedelta(hours=-4))  # fallback, EDT-ish

# Categories whose content is PAID. If any of these ever serve a full report to an
# anonymous request again, the paywall has regressed.
PREMIUM_CATS = {101: "The Invisible Hand", 102: "The Signal Report", 104: "The Memo"}

# Posts in those categories dated on or before this day are free on purpose, so their
# full text is expected. Anything dated later is still checked.
FREE_ARCHIVE_THROUGH = "2026-12-17"

# Publications on a planned pause. A missed edition is expected while a category is
# listed here. Take it out when the publication restarts and the check comes back.
PAUSED_CATS = {104}

# Categories that are FREE and must keep serving their full text. These guard against
# a gate that over-reaches and silently strangles the free content.
FREE_CATS = {99: "The Morning Bell", 95: "Data Wire", 96: "News Wire",
             97: "Fed Watch", 103: "The Long View"}

# Retired formats. Anything appearing here is publishing without a live code path.
RETIRED_CATS = {100: "Daily Briefing", 105: "The Sunday Wire (pre-rebrand)"}

# A premium post should be a teaser plus a paywall. Much more than this means the
# gate is off. A free post below its floor means something is eating real content.
PREMIUM_MAX_WORDS = 250
FREE_MIN_WORDS = 150

findings = []


def add(sev, title, detail, action):
    findings.append({"severity": sev, "title": title, "detail": detail, "action": action})


def words_of(html):
    t = re.sub(r"<script.*?</script>", "", html or "", flags=re.S)
    t = re.sub(r"<style.*?</style>", "", t, flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t)
    return len(t.split())


def get(path, **params):
    r = requests.get(f"{API}/{path}", params=params, timeout=30)
    r.raise_for_status()
    return r.json()


# ── 1. Is the paid product still paid? ──────────────────────────────
# Asks the exact question an outsider would: "give me the paid posts." If the answer
# contains a full report rather than a teaser, the paywall is not holding.

def check_premium_sealed():
    for cat, name in PREMIUM_CATS.items():
        try:
            posts = get("posts", categories=cat, per_page=20,
                        _fields="id,date,title,content,link")
        except Exception as e:
            add("MEDIUM", f"Could not check {name}", str(e), "Re-run; if it persists the site or API is down.")
            continue
        for p in posts:
            # A post with no date is treated as new, so it is checked, never skipped.
            if (p.get("date") or "9999")[:10] <= FREE_ARCHIVE_THROUGH:
                continue
            w = words_of(p.get("content", {}).get("rendered", ""))
            if w > PREMIUM_MAX_WORDS:
                add("HIGH", f"PAID CONTENT IS PUBLIC: {name}",
                    f"Post {p['id']} returns {w} words to an anonymous API request "
                    f"(expected under {PREMIUM_MAX_WORDS}). {p.get('link','')}",
                    "Unpublish this one post first, then find what published it. Do not switch on "
                    "the category-wide gate: it would also lock the older posts that are free on purpose.")


# ── 2. Did the gate strangle the free content? ──────────────────────
# The mirror of check 1. A gate that over-reaches is as bad as one that under-reaches,
# and much easier to miss, because silence looks like success.

def check_free_intact():
    for cat, name in FREE_CATS.items():
        try:
            posts = get("posts", categories=cat, per_page=3, _fields="id,content,link")
        except Exception:
            continue
        if not posts:
            continue
        for p in posts:
            w = words_of(p.get("content", {}).get("rendered", ""))
            if w < FREE_MIN_WORDS:
                add("HIGH", f"FREE CONTENT IS MISSING: {name}",
                    f"Post {p['id']} returns only {w} words (expected {FREE_MIN_WORDS}+). "
                    f"Something is cutting content that should be public. {p.get('link','')}",
                    "Check the premium gate's category list. It must only touch 101/102/104.")


# ── 3. Is anything publishing that has no code path? ────────────────
# A retired format can keep publishing from a stale code path while the engine
# reports it as disabled. The engine's self-report is not evidence.

def check_no_zombies():
    cutoff = datetime.now(timezone.utc) - timedelta(days=2)
    for cat, name in RETIRED_CATS.items():
        try:
            posts = get("posts", categories=cat, per_page=3, _fields="id,date_gmt,link")
        except Exception:
            continue
        for p in posts:
            try:
                when = datetime.fromisoformat(p["date_gmt"]).replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if when > cutoff:
                add("MEDIUM", f"RETIRED PRODUCT IS STILL PUBLISHING: {name}",
                    f"Post {p['id']} published {p['date_gmt']} UTC, but this product is "
                    f"supposed to be off. Something is triggering it outside the engine. "
                    f"{p.get('link','')}",
                    "Add an early return at the top of publish_daily_digest() in "
                    "beehiiv_publisher.py — every path to these posts runs through it.")


# ── 4. Did today's Bell actually publish? ───────────────────────────
# An unwatched publishing failure can run for many days before a human notices.

def check_bell_published():
    """Did TODAY's Morning Bell publish?

    Rewritten Aug 27 2026. The previous version compared the newest Bell's AGE against
    a 26-hour threshold. That could never fire on a single missed day. This audit runs
    at 8:00 AM ET and the Bell publishes at 6:00 to 6:02 AM ET, so on a failed morning
    the newest post is 25 hours 58 minutes old, which is under 26 and stays silent.
    Every one of the five weekday Bells lost between Jul 14 and Aug 18 2026 was
    reported clean by the old check. It also read only the newest post, so once the
    next day's Bell published the hole closed and was never reported at all.

    It now asks the one question a threshold cannot swallow: is there a Bell dated
    today. Same approach check_memo_fresh() already uses.
    """
    now = datetime.now(ET)
    if now.weekday() >= 5:
        return  # no weekday Bell expected
    if now.hour < 7:
        return  # the retry window runs until 7:00 AM ET; too early to judge

    try:
        posts = get("posts", categories=99, per_page=3,
                    _fields="id,date_gmt,title,link")
    except Exception as e:
        add("MEDIUM", "Could not check the Morning Bell", str(e), "Re-run.")
        return
    if not posts:
        add("HIGH", "NO MORNING BELL FOUND AT ALL", "The category is empty.",
            "Check the engine.")
        return

    def _et(p):
        return (datetime.fromisoformat(p["date_gmt"])
                .replace(tzinfo=timezone.utc).astimezone(ET))

    today = now.date()
    todays = [p for p in posts if _et(p).date() == today]

    if not todays:
        newest = _et(posts[0])
        add("HIGH", "THE MORNING BELL DID NOT PUBLISH TODAY",
            f"Nothing dated {today}. The newest Bell is from "
            f"{newest.strftime('%A %B %d at %I:%M %p').replace(' 0', ' ')} ET. "
            f"The Bell is due by 6:02 AM ET and its retry window closes at 7:00 AM.",
            "On the DigitalOcean console for on1010-engine, run: "
            "cd /opt/ON1010 && tail -5 data/publish_failures.jsonl && "
            "journalctl -u on1010 --since '6 hours ago' | grep -i 'morning bell'. "
            "An entry dated today means the accuracy gate blocked the draft, which is "
            "the known failure mode. No entry means something else broke.")
        return

    when = _et(todays[0])
    if when.hour >= 7:
        add("MEDIUM", "The Morning Bell published late",
            f"It landed at {when.strftime('%I:%M %p').lstrip('0')} ET instead of about "
            f"6:02 AM. The first attempt most likely failed and a retry carried it.",
            "Not urgent. If it repeats, check data/publish_failures.jsonl on the server.")


# ── 5. Is the Bell repeating itself? ────────────────────────────────
# Repetition is what kills a daily letter, so it cannot be switched on and forgotten.
# The theme spread is recomputed from published titles rather than read from the
# engine's own budgeting module, on the same outside-in principle: a module that
# degrades quietly would otherwise report guidance it never actually applied.

THEMES = {
    "fed": ["fed", "powell", "warsh", "fomc", "rate cut", "rate hike", "central bank",
            "bond", "yield", "treasury", "10-year", "2-year"],
    "inflation": ["inflation", "cpi", "pce", "ppi", "price"],
    "labor": ["jobs", "payroll", "employment", "unemployment", "labor", "hiring", "jobless"],
    "energy": ["oil", "energy", "crude", "gas", "opec"],
    "housing": ["housing", "mortgage", "home", "construction"],
    "growth": ["gdp", "growth", "recession", "expansion"],
    "trade": ["tariff", "trade", "import", "export", "supply chain"],
    # Bare "market" is left out on purpose: it appears in "bond market", "jobs
    # market" and "housing market", which inflated this bucket.
    "markets": ["stock", "equities", "s&p", "nasdaq", "dow", "vix", "rotation",
                "defensive", "sector", "rally", "selloff", "sell-off"],
    "geopolitics": ["china", "russia", "ukraine", "iran", "brazil", "geopolit"],
    # A theme with no bucket can never be reported as over-covered, which makes
    # this list the ceiling on what the audit is able to see. These four cover
    # the ground the letters actually work on and were previously invisible.
    "profits": ["profit", "margin", "capex", "capital spending", "business investment"],
    "households": ["sentiment", "confidence", "household", "paycheck", "purchasing power",
                   "cost of living", "real wages", "squeeze", "savings rate", "consumer"],
    "wealth gap": ["net worth", "wealth", "asset owners", "k-shaped", "two economies",
                   "bifurcat", "home equity", "owners"],
    "credit": ["credit", "high yield", "high-yield", "delinquen", "default", "lending",
               "spread", "borrower", "lender", "debt"],
}

# The two subscriber letters. Both are checked together on purpose: they publish
# three days apart to overlapping audiences, so the same argument arriving twice
# in one week reads as one repeated idea, whichever product carried it.
LETTER_CATS = "103,104"

_HL_STOP = {
    "a", "an", "the", "and", "or", "but", "so", "if", "then", "than", "that", "this",
    "these", "those", "is", "are", "was", "were", "be", "been", "being", "am", "do",
    "does", "did", "have", "has", "had", "will", "would", "can", "could", "should",
    "may", "might", "must", "of", "in", "on", "at", "to", "for", "from", "with", "by",
    "about", "into", "over", "under", "up", "down", "out", "off", "as", "it", "its",
    "we", "you", "your", "our", "they", "their", "what", "why", "how", "when", "where",
    "who", "which", "now", "just", "still", "not", "no", "yes", "one", "two", "here",
    "there", "very", "more", "most", "less", "own", "same", "isn", "aren", "wasn",
    "won", "don", "doesn", "haven", "hasn",
}


def _clean_title(p):
    import html as _h
    return _h.unescape(re.sub(r"<[^>]+>", "", p["title"]["rendered"])).strip()


def _content_words(title):
    return [w for w in re.findall(r"[a-z0-9']+", (title or "").lower())
            if w not in _HL_STOP and len(w) > 2]


def _headline_echoes(title, priors):
    """Reasons this headline echoes one of `priors`. Empty list means it is fresh."""
    cand = _content_words(title)
    if not cand:
        return []
    cset, lead = set(cand), cand[0]
    cbi = {(cand[i], cand[i + 1]) for i in range(len(cand) - 1)}
    out = []
    for prior in priors:
        pw = _content_words(prior)
        if not pw:
            continue
        pset = set(pw)
        pbi = {(pw[i], pw[i + 1]) for i in range(len(pw) - 1)}
        if lead in pset:
            out.append('leads on "%s", also in "%s"' % (lead, prior))
        for a, b in sorted(cbi & pbi):
            out.append('reuses the phrase "%s %s" from "%s"' % (a, b, prior))
        shared = cset & pset
        if len(shared) >= 2 and not (cbi & pbi) and lead not in pset:
            out.append('shares %d key words (%s) with "%s"'
                       % (len(shared), ", ".join(sorted(shared)), prior))
    seen, uniq = set(), []
    for r in out:
        if r not in seen:
            seen.add(r)
            uniq.append(r)
    return uniq


def check_no_repetition():
    try:
        posts = get("posts", categories=99, per_page=14, _fields="title")
    except Exception as e:
        add("MEDIUM", "Could not check Bell repetition", str(e), "Re-run.")
        return
    if len(posts) < 7:
        return

    counts = {}
    for p in posts:
        title = re.sub(r"<[^>]+>", "", p["title"]["rendered"]).lower()
        for theme, kws in THEMES.items():
            if any(k in title for k in kws):
                counts[theme] = counts.get(theme, 0) + 1
                break

    total = sum(counts.values())
    if not total:
        return
    top, n = max(counts.items(), key=lambda kv: kv[1])
    share = n / total
    if share > 0.50:
        add("MEDIUM", "THE MORNING BELL IS REPEATING ITSELF",
            f"'{top}' is {n} of the last {total} issues ({share:.0%}), over the 50% ceiling. "
            f"Repetition is what killed the daily email the first time.",
            "On the DigitalOcean console for on1010-engine, run: "
            "journalctl -u on1010 --since '3 days ago' | grep -i 'coverage budget\\|variety'. "
            "A 'BLIND' line means the Bell could not read its archive that morning.")


# ── 5b. Is the Bell repeating its headline or its story shape? ──────
# Topic share alone misses the commoner failure: every issue on a different topic,
# told the same way. This reads the newest Bell's headline and opening and compares
# them with the Bells before it. Standalone patterns, no engine code.

BELL_FRAMES = [
    ("surface vs underneath",
     r"\b(?:on|beneath|below|under(?:neath)?)\s+(?:the|that|this)\s+(?:calm\s+|quiet\s+)?surface\b"
     r"|\bunder\s+the\s+hood\b|\bcalm\s+on\s+the\s+surface\b"),
    ("tells a different story",
     r"\btell(?:s|ing)?\s+(?:a|you\s+a|us\s+a)\s+(?:different|messier|more\s+\w+|another)\s+story\b"
     r"|\bstory\s+(?:is|gets)\s+more\s+complicated\b"),
    ("something is being ignored",
     r"\b(?:nobody|no\s+one)\s+(?:is\s+)?(?:watching|talking|discussing|pricing|wants)\b"
     r"|\b(?:is|are)\s+(?:trying\s+to\s+|quietly\s+)?ignor(?:e|ing)\b|\bignored\b"
     r"|\b(?:most\s+(?:people|investors|coverage)|the\s+headlines?)\s+(?:will\s+|are\s+)?(?:miss|ignore|gloss)"
     r"|\bwalking\s+past\b|\bmost\s+investors\s+ignore\b"),
    ("worth watching / decoding",
     r"\bworth\s+(?:watching|reading|decoding|noting|paying\s+attention\s+to)\b"
     r"|\bdeserves\s+more\s+(?:of\s+your\s+)?(?:attention|scrutiny)\b"),
    ("here is the twist / tension",
     r"\bhere\s+is\s+the\s+(?:twist|tension|catch)\b|\bthe\s+twist\s+(?:most|that)\b"),
    ("market is sending / flashing a message",
     r"\b(?:sending|flashing)\s+(?:a|an|two)\s+(?:\w+\s+)?(?:message|messages|signal|warning)s?\b"),
    ("bond market reacts like a person",
     r"\b(?:bond\s+market|bonds)\s+(?:is\s+not|isn['’]t|aren['’]t|didn['’]t|doesn['’]t|is\s+quietly)\s+"
     r"(?:celebrating|buying\s+it|care|get\s+the\s+memo|agreeing)\b"
     r"|\bbond\s+market\s+(?:has\s+an\s+opinion|saw\s+it\s+coming|has\s+a\s+theory)\b"),
]


def _bell_frames(text):
    return [label for label, rx in BELL_FRAMES if re.search(rx, text or "", flags=re.I)]


def _opening(html_text, words=120):
    t = re.sub(r"<[^>]+>", " ", html_text or "")
    import html as _h
    return " ".join(_h.unescape(t).split()[:words])


def _bell_headline_echoes(title, priors_newest_first):
    """Shared two-word phrase with the last 5 headlines, or half the content words
    shared with any of the last 10. Placeholder titles count as a finding."""
    if not title or re.match(r"^\s*the\s+morning\s+bell\b", title, flags=re.I):
        return ["it has no real headline (placeholder title)"]
    cand = _content_words(title)
    if not cand:
        return []
    cset = set(cand)
    cbi = {(cand[i], cand[i + 1]) for i in range(len(cand) - 1)}
    out = []
    for i, prior in enumerate(priors_newest_first[:10]):
        pw = _content_words(prior)
        if not pw or re.match(r"^\s*the\s+morning\s+bell\b", prior, flags=re.I):
            continue
        if i < 5:
            for a, b in sorted(cbi & {(pw[j], pw[j + 1]) for j in range(len(pw) - 1)}):
                out.append('reuses "%s %s" from "%s"' % (a, b, prior))
        shared = cset & set(pw)
        if len(shared) >= 2 and len(shared) * 2 >= min(len(cset), len(set(pw))):
            out.append('shares %s with "%s"' % (", ".join(sorted(shared)), prior))
    seen, uniq = set(), []
    for r in out:
        if r not in seen:
            seen.add(r)
            uniq.append(r)
    return uniq


def check_bell_shape_fresh():
    """Did the newest Bell reuse a recent headline or the house's stock story frames?"""
    try:
        posts = get("posts", categories=99, per_page=11, orderby="date", order="desc",
                    _fields="title,date,link,content")
    except Exception as e:
        add("MEDIUM", "Could not check Bell headlines and framing", str(e), "Re-run.")
        return
    if len(posts) < 4:
        return

    titles = [_clean_title(p) for p in posts]
    texts = [t + " " + _opening(p["content"]["rendered"]) for t, p in zip(titles, posts)]
    newest, priors = titles[0], titles[1:]

    echoes = _bell_headline_echoes(newest, priors)
    frames_new = _bell_frames(texts[0])
    framed = sum(1 for t in texts if _bell_frames(t))
    prior_counts = {}
    for t in texts[1:]:
        for lab in set(_bell_frames(t)):
            prior_counts[lab] = prior_counts.get(lab, 0) + 1
    reused = [lab for lab in frames_new
              if lab in _bell_frames(newest) or prior_counts.get(lab, 0) >= 2]

    if echoes or reused:
        bits = []
        if echoes:
            bits.append("headline " + "; ".join(echoes[:3]))
        if reused:
            bits.append("reuses the stock frame(s): " + ", ".join(reused))
        add("MEDIUM", "THE MORNING BELL REPEATED A HEADLINE OR STORY SHAPE",
            '"%s" (%s): %s. Stock frames appear in %d of the last %d Bells.'
            % (newest, posts[0]["date"][:10], "; ".join(bits), framed, len(texts)),
            "The engine's variety check is advisory and publishes anyway when its one redraft "
            "does not help. On the DigitalOcean console for on1010-engine, run: "
            "journalctl -u on1010 --since '6 hours ago' | grep -i 'variety'. "
            "A 'REPEATED BELL' line confirms the check ran and lost; no 'variety' lines at "
            "all means the change is not deployed.")


def check_letter_headline_fresh():
    """Did the letter that actually shipped reuse a recent headline?

    The engine has a headline gate, but that gate is advisory by design: it can
    let an issue through rather than hold a send. So this asks the only question
    that settles it, from outside, about the copy subscribers received.
    """
    try:
        posts = get("posts", categories=LETTER_CATS, per_page=6,
                    orderby="date", order="desc", _fields="title,date,link")
    except Exception as e:
        add("MEDIUM", "Could not check letter headlines", str(e), "Re-run.")
        return
    if len(posts) < 3:
        return

    newest = _clean_title(posts[0])
    priors = [_clean_title(p) for p in posts[1:5]]
    echoes = _headline_echoes(newest, priors)
    if echoes:
        add("HIGH", "A LETTER SHIPPED WITH A REPEATED HEADLINE",
            '"%s" (%s) %s.' % (newest, posts[0]["date"][:10], "; ".join(echoes[:3])),
            "The advisory headline gate did not clear this and the issue went out anyway. "
            "Check the engine log for what the writer was told before it wrote this one.")


def check_letters_not_repeating():
    """Is the same beat carrying both letters week after week?

    Classifies on the headline AND the standfirst. Headline-only matching lets a
    whole beat hide, because a letter can spend 1,500 words on a theme its title
    never names.
    """
    try:
        posts = get("posts", categories=LETTER_CATS, per_page=10,
                    orderby="date", order="desc", _fields="title,date,excerpt")
    except Exception as e:
        add("MEDIUM", "Could not check letter repetition", str(e), "Re-run.")
        return
    if len(posts) < 6:
        return

    counts = {}
    for p in posts:
        excerpt = re.sub(r"<[^>]+>", " ", (p.get("excerpt") or {}).get("rendered", ""))
        hay = (_clean_title(p) + " " + excerpt[:400]).lower()
        for theme, kws in THEMES.items():
            if any(k in hay for k in kws):
                counts[theme] = counts.get(theme, 0) + 1

    total = len(posts)
    over = sorted([(t, c) for t, c in counts.items() if c / total >= 0.50],
                  key=lambda kv: -kv[1])
    if over:
        detail = ", ".join("%s in %d of the last %d issues (%.0f%%)"
                           % (t, c, total, 100.0 * c / total) for t, c in over)
        add("MEDIUM", "THE LETTERS ARE CIRCLING ONE THEME",
            detail + ". Both letters are counted together, so this is what a "
            "subscriber to both has been reading.",
            "Confirm the coverage lookback is actually reaching the writer. If it is "
            "returning nothing, the letters are being written with no memory of "
            "recent issues and this will keep happening.")


# ── 6. Do the labels match the data? ────────────────────────────────
# A correct number under a wrong label is a wrong number to the reader.

def check_long_view_fresh():
    """
    The Long View sends Sunday ~7am ET. This must catch a missed send for the
    WHOLE week, not just Sunday afternoon (the old bug: it only fired for a few
    hours on Sunday, so the July 19 miss was never surfaced). It also checks BOTH
    the new category (103) and the retired Sunday Wire category (105), because the
    rename did not fully carry through and recent issues land under the old name.
    """
    now = datetime.now(timezone.utc)
    # most recent Sunday (UTC is close enough to ET for a date-level check)
    days_since_sun = (now.weekday() - 6) % 7
    last_sun = (now - timedelta(days=days_since_sun)).date()
    # do not judge before this Sunday's send window has clearly passed
    if now.weekday() == 6 and now.hour < 12:
        return

    newest = None
    for cat in (103, 105):
        try:
            posts = get("posts", categories=cat, per_page=1, _fields="date_gmt")
        except Exception:
            continue
        if posts:
            d = datetime.fromisoformat(posts[0]["date_gmt"]).date()
            if newest is None or d > newest:
                newest = d

    if newest is None:
        add("HIGH", "NO LONG VIEW FOUND", "Neither category 103 nor 105 has any posts.",
            "Check the engine.")
        return
    if newest < last_sun:
        add("HIGH", "THE LONG VIEW MISSED ITS SUNDAY SEND",
            f"No Long View for Sunday {last_sun}. Newest is {newest}. This is the flagship free product.",
            "On the server, run: python main.py sundaywire  (answer n) to reproduce, and check the logs.")


# ── 7. Did The Memo publish this week? ──────────────────────────────
# The Memo is the paid Wednesday letter and runs outside the main engine loop, so it
# can miss silently while everything else publishes. As with the Sunday letter, a
# missed send must be catchable ALL week, not only on send day.

def check_memo_fresh():
    if 104 in PAUSED_CATS:
        return  # planned pause, so a missing edition is correct
    now = datetime.now(timezone.utc)
    days_since_wed = (now.weekday() - 2) % 7
    last_wed = (now - timedelta(days=days_since_wed)).date()
    # do not judge before this Wednesday's send window has clearly passed
    if now.weekday() == 2 and now.hour < 12:
        return
    try:
        posts = get("posts", categories=104, per_page=1, _fields="date_gmt,link")
    except Exception as e:
        add("MEDIUM", "Could not check The Memo", str(e), "Re-run.")
        return
    if not posts:
        add("HIGH", "NO MEMO FOUND AT ALL", "Category 104 is empty.", "Check the engine.")
        return
    newest = datetime.fromisoformat(posts[0]["date_gmt"]).date()
    if newest < last_wed:
        add("HIGH", "THE MEMO MISSED ITS WEDNESDAY SEND",
            f"No Memo for Wednesday {last_wed}. Newest is {newest}. This is the PAID product.",
            "On the server: tail -60 /var/log/on1010_memo.log and crontab -l | grep -i memo. "
            "To send late: cd /opt/ON1010 && /opt/ON1010/venv/bin/python generate_memo.py "
            "(use --dry-run first).")


def check_site_up():
    try:
        r = requests.get(SITE, timeout=30, headers={"User-Agent": "ON1010-QA/1.0"})
        if r.status_code != 200:
            add("HIGH", "SITE IS NOT RETURNING 200", f"Homepage returned HTTP {r.status_code}.",
                "Check WordPress. A PHP fatal in a global Code Snippet can white-screen the site.")
        elif len(r.content) < 20000:
            add("MEDIUM", "HOMEPAGE LOOKS TRUNCATED",
                f"Only {len(r.content)} bytes (normally ~220k).", "Check for a PHP error.")
    except Exception as e:
        add("HIGH", "SITE IS UNREACHABLE", str(e), "Check the host.")


# ── Style watch (informational only, never affects the exit code) ───
# Finds distinctive 3-5 word phrases repeating across recent issues of the
# free letter, so writing tics are spotted while they form. Candidates a human
# approves get promoted into PET_PHRASES in content_quality.py, where the
# engine enforces a cooldown. This is deliberately self-contained (the audit
# never imports engine code) and deliberately advisory: the detector cannot
# tell a tic ("worth sitting with") from a recurring topic ("the yield curve").
# Premium Memos only expose a teaser to an anonymous request, so this watches
# the free letter; the engine logs the same watch for the Memo with full text.

notes = []

_SW_STOP = {
    "the", "a", "an", "and", "or", "but", "if", "of", "to", "in", "on", "at",
    "for", "from", "by", "with", "as", "is", "are", "was", "were", "be", "been",
    "it", "its", "this", "that", "these", "those", "we", "you", "they", "he",
    "she", "his", "her", "their", "our", "your", "not", "no", "so", "than",
    "then", "there", "here", "what", "which", "who", "when", "where", "how",
    "will", "would", "can", "could", "should", "has", "have", "had", "do",
    "does", "did", "one", "two", "more", "most", "some", "any", "all", "into",
    "over", "under", "about", "up", "down", "out", "off", "just", "still",
    "now", "week", "year", "percent",
}
_SW_FOOTERS = ("for educational and informational purposes",
               "constitutes investment advice", "qualified financial",
               "publisher exemption", "unsubscribe")


def style_watch():
    try:
        posts = get("posts", categories=103, per_page=6, _fields="content")
    except Exception:
        return
    docs = []
    for p in posts:
        t = p.get("content", {}).get("rendered", "")
        t = re.sub(r"<script.*?</script>", " ", t, flags=re.S)
        t = re.sub(r"<style.*?</style>", " ", t, flags=re.S)
        t = re.sub(r"<[^>]+>", " ", t).lower()
        cut = len(t)
        for m in _SW_FOOTERS:
            i = t.find(m)
            if i != -1 and i < cut:
                cut = i
        t = t[:cut]
        if len(t.split()) > 50:
            docs.append(t)
    if len(docs) < 2:
        return
    df = {}
    gram_sets = []
    for d in docs:
        toks = re.findall(r"[a-z][a-z'’]*", d)
        gs = set()
        for n in (3, 4, 5):
            for i in range(len(toks) - n + 1):
                gs.add(" ".join(toks[i:i + n]))
        gram_sets.append(gs)
    for gs in gram_sets:
        for g in gs:
            df[g] = df.get(g, 0) + 1
    boiler_floor = len(docs) if len(docs) < 4 else len(docs) - 1
    cands = sorted(
        ((c, len(g), g) for g, c in df.items()
         if 2 <= c < boiler_floor
         and any(len(w) >= 4 and w not in _SW_STOP for w in g.split())),
        key=lambda x: (-x[0], -x[1]))
    kept = []
    for c, _l, g in cands:
        if any(g in k for k in kept):
            continue
        kept.append(g)
        if len(kept) >= 6:
            break
    if kept:
        notes.append("Phrases repeating across recent free letters (possible "
                     "writing tics; tell Claude to add real ones to the "
                     "watchlist): " + "; ".join(kept))


# ── 11. Did a banned rhetorical habit reach the site? ───────────────
# House rule (Sep 9 2026): no empty emphasis ("... That is the whole cushion.")
# and no staged reflection ("worth sitting with", "let that sink in"). The engine
# repairs or blocks these before publishing, so a hit here means that gate did
# not run or did not hold. Self-contained copy of the exact-phrase list and the
# main sentence shapes; the audit never imports engine code. The Memo is paid,
# so only its public teaser is visible here.

_STAGED = [
    r"worth\s+sitting\s+with", r"\bsit(?:s|ting)?\s+with\s+(?:that|this|it|those|these)\b",
    r"\blet\s+(?:that|this|it)\s+sink\s+in\b", r"\btake\s+a\s+(?:moment|minute|second)\s+to\s+(?:absorb|take\s+in|digest)\b",
    r"\bpause\s+on\s+that\b", r"\bworth\s+(?:pausing|dwelling|lingering)\s+on\b",
    r"\b(?:that|this|it)\s+deserves\s+a\s+(?:pause|moment)\b",
]
_CROWN = [
    r"\b(?:is|was|['’]s)\s+the\s+(?:whole|entire)\s+(?:point|story|problem|opportunity|cushion|game|ballgame|job|lever|difference|lesson|picture|question|answer)\b",
    r"(?:^|[.!?]\s+)(?:and\s+)?(?:that|this|which)\s*(?:is|['’]s)\s+(?:the\s+(?:point|story|job|game|difference|lesson|takeaway|kicker|cushion)|all\s+it\s+is|what\s+(?:this|it)\s+(?:really\s+)?comes\s+down\s+to)\s*(?=[.!?]|$)",
    r"\b(?:that|this|which)\s+tells\s+you\s+everything\b",
]
_RHETORIC_CATS = {95: "Data Wire", 96: "News Wire", 97: "Fed Watch", 98: "Weekly Outlook",
                  99: "Morning Bell", 103: "Weekly Brief", 104: "The Memo (public teaser only)"}


def _plain(html_text):
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_text or "", flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t)
    t = t.replace("&#8217;", "'").replace("&#8216;", "'").replace("&nbsp;", " ").replace("&amp;", "&")
    # quoted source text (20+ chars) is exempt
    t = re.sub(r"[\"\u201c][^\"\u201c\u201d\n]{20,}?[\"\u201d]", " ", t)
    return re.sub(r"\s+", " ", t)


def check_no_banned_rhetoric():
    since = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        posts = get("posts", categories=",".join(str(c) for c in _RHETORIC_CATS), per_page=20,
                    after=since, _fields="id,link,title,content,excerpt,categories")
    except Exception as e:
        add("MEDIUM", "Could not check for banned rhetoric", str(e), "Re-run.")
        return
    for p in posts:
        cat = next((n for c, n in _RHETORIC_CATS.items() if c in (p.get("categories") or [])), "post")
        text = _plain(p["title"]["rendered"]) + " " + _plain(p["excerpt"]["rendered"]) + " " + _plain(p["content"]["rendered"])
        hits = []
        for rx in _STAGED + _CROWN:
            for m in re.finditer(rx, text, flags=re.I):
                snip = m.group(0).strip(" .")
                if snip.lower() not in [h.lower() for h in hits]:
                    hits.append(snip)
        if hits:
            add("MEDIUM", f"BANNED RHETORIC PUBLISHED IN {cat.upper()}",
                f"{_plain(p['title']['rendered'])} ({p['link']}) contains: " + "; ".join(f'"{h}"' for h in hits[:4])
                + ". The Sep 9 2026 house rule bans empty emphasis and staged reflection; the engine should have repaired or blocked this.",
                "Fix the live copy (delete the crowning sentence; reword the heading to state the question). "
                "Then confirm the engine gate deployed: on the server, cd /opt/ON1010 && grep -c enforce_rhetoric content_generator.py "
                "(should be 8 or more) and check on1010_engine.log for 'empty-emphasis/staged-reflection'.")


CHECKS = [
    ("site reachable", check_site_up),
    ("paid content sealed", check_premium_sealed),
    ("free content intact", check_free_intact),
    ("no retired product publishing", check_no_zombies),
    ("morning bell published", check_bell_published),
    ("bell not repeating", check_no_repetition),
    ("bell headline and shape fresh", check_bell_shape_fresh),
    ("letter headlines fresh", check_letter_headline_fresh),
    ("letters not repeating", check_letters_not_repeating),
    ("long view published", check_long_view_fresh),
    ("memo published", check_memo_fresh),
    ("no banned rhetoric published", check_no_banned_rhetoric),
]


def main():
    as_json = "--json" in sys.argv
    ran = []
    for name, fn in CHECKS:
        try:
            fn()
            ran.append(name)
        except Exception as e:
            add("MEDIUM", f"Check '{name}' crashed", str(e), "Tell Claude; the audit itself has a bug.")

    order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    findings.sort(key=lambda f: order.get(f["severity"], 9))

    try:
        style_watch()
    except Exception:
        pass  # informational only; never let it break the audit

    if as_json:
        print(json.dumps({
            "ran_at": datetime.now(timezone.utc).isoformat(),
            "checks_run": ran,
            "clean": not findings,
            "findings": findings,
            "style_watch": notes,
        }, indent=2))
        return 1 if findings else 0

    stamp = datetime.now(timezone.utc).strftime("%A %B %d, %Y at %H:%M UTC")
    print(f"ON1010 QA Audit — {stamp}")
    print(f"{len(ran)} checks run against the live site, from outside, as an anonymous visitor.\n")
    if not findings:
        print("  All clear. Nothing needs you.")
    for f in findings:
        print(f"  [{f['severity']}] {f['title']}")
        print(f"      {f['detail']}")
        print(f"      -> {f['action']}\n")
    if findings:
        print(f"{len(findings)} finding(s).")
    for n in notes:
        print(f"\n  [STYLE WATCH, informational] {n}")
    return 1 if findings else 0


def _run_log(code):
    """Append one line per run to qa_audit_runs.log.

    Proof of execution. A caller that cannot reach this file cannot write the line,
    so the presence or absence of today's entry is the signal. A logging failure must
    never change the exit code.
    """
    try:
        import os
        from datetime import datetime, timezone
        line = "%s | host=%s | exit=%s\n" % (
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            os.uname().nodename,
            code,
        )
        with io.open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "qa_audit_runs.log"), "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass


if __name__ == "__main__":
    _code = main()
    _run_log(_code)
    sys.exit(_code)
