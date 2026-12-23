"""Rules for the generated read tools: pages stay at 50 rows, a cut answer says how to read on, and steering
parameters (sort, fields, include, filter) may not name a field that is withheld from the answers."""
import json
import re
from urllib.parse import parse_qs, urlparse

from .generated import DROP_PATTERN, error_envelope, render

MAX_PAGE = 50
# Parameters whose free-form value can reach or infer a withheld field.
_STEERING = frozenset(("sort", "order", "sort_by", "order_by", "orderby", "fields", "include", "select", "expand", "filter"))
_TOKEN_SPLIT = re.compile(r"[^A-Za-z0-9_]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
# Pagination fields: DROP_PATTERN removes some of them (a "token"), so the answer gets next_cursor from the raw reply.
_NEXT_KEYS = re.compile(r"^(continuation|next_?(page_?)?(cursor|token)|(page|cursor)_?token|next_?page_?cursor)$", re.IGNORECASE)


def _names_withheld(text) -> str | None:
    """The first identifier in a free-form value that the answers withhold, or None."""
    for word in _TOKEN_SPLIT.split(str(text)):
        for cand in {word, _CAMEL.sub("_", word)}:
            if cand and DROP_PATTERN.search(cand.lower()):
                return word
    return None


def _scan(value) -> str | None:
    if isinstance(value, dict):
        for k, v in value.items():
            hit = _names_withheld(k) or _scan(v)
            if hit:
                return hit
        return None
    if isinstance(value, (list, tuple)):
        return next((h for h in map(_scan, value) if h), None)
    return _names_withheld(value) if isinstance(value, str) else None


def _steering_hit(op, kw):
    for p in op["params"]:
        base = p["wire"].split("[")[0].lower()
        if base not in _STEERING or kw.get(p["py"]) is None:
            continue
        if "[" in p["wire"] and base == "filter":
            continue  # filter[field]: the field is fixed by the tool and was checked when the tool was built
        value = kw[p["py"]]
        # a filter value is data to match, so only its keys and operators-with-field names are checked
        hit = _scan(list(value) if isinstance(value, dict) and base == "filter" else value)
        if hit:
            return p["wire"], hit
    return None


async def guard(op, kw, client):
    """Refuse a page size above the limit, or a steering value that names withheld data, before anything is sent."""
    size = kw.get("limit")
    if isinstance(size, int) and not isinstance(size, bool) and size > MAX_PAGE:
        return error_envelope("invalid_argument", f"limit must be {MAX_PAGE} or less; read the next page with continuation set to the value from the answer.")
    hit = _steering_hit(op, kw)
    if hit:
        return error_envelope("invalid_argument", f"{hit[0]} may not name '{hit[1]}': that field is not available through this tool.")
    return None


def _raw_cursor(data):
    """The next-page cursor from the raw reply (top level, meta, pagination, or a links.next URL), before it is slimmed."""
    if not isinstance(data, dict):
        return None
    for box in (data, data.get("meta"), data.get("pagination")):
        if isinstance(box, dict):
            for k, v in box.items():
                if _NEXT_KEYS.match(str(k)) and isinstance(v, str) and v:
                    return v
    links = data.get("links")
    nxt = links.get("next") if isinstance(links, dict) else None
    if isinstance(nxt, dict):
        nxt = nxt.get("href")
    if isinstance(nxt, str) and nxt:
        q = parse_qs(urlparse(nxt).query)
        for k in ("cursor", "page_token", "page[cursor]", "page[after]", "after"):
            if q.get(k):
                return q[k][0]
    return None


def _cuts(node, top=True):
    """(rows cut in the main list, rows cut in a nested list) found by _truncated markers."""
    main = nested = False
    if isinstance(node, list):
        if any(isinstance(x, dict) and "_truncated" in x for x in node):
            main, nested = top, not top
        for x in node:
            m, n = _cuts(x, False)
            nested = nested or m or n
    elif isinstance(node, dict):
        for k, v in node.items():
            m, n = _cuts(v, top and k == "data" or (top and isinstance(v, list)))
            main, nested = main or m, nested or n
    return main, nested


_SECRET_ANSWER = ("access_token", "refresh_token", "token_type", "expires_in", "scope")


def shape(op, kw, data):
    """Render like the default; when rows or characters were cut, say how to get the rest."""
    if op["name"] == "canva_exchange_access_token":  # the one tool that returns tokens, whole and unchanged
        return json.dumps({k: data[k] for k in _SECRET_ANSWER if isinstance(data, dict) and k in data}, ensure_ascii=False)
    text = render(data)
    try:
        body = json.loads(text)
    except ValueError:
        return text
    chars = isinstance(body, dict) and body.get("truncated") is True and "partial" in body
    main, nested = (False, False) if chars else _cuts(body)
    cursor = _raw_cursor(data)
    if isinstance(body, dict) and cursor and "next_cursor" not in body and "continuation" not in body and not chars:
        body["next_cursor"] = cursor
        text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    if not (chars or main or nested):
        return text
    names = {p["py"] for p in op["params"]}
    parts = []
    if main or chars:
        if "limit" in names:
            parts.append(f"Rows were cut. Repeat the call with limit={MAX_PAGE} or less, then read the next page with "
                         "continuation set to the continuation value from the answer" + (", or move on with offset" if "offset" in names else "") + ".")
        elif names & {"offset", "start_pos"}:
            parts.append(f"Rows were cut. Ask for {MAX_PAGE} or fewer and continue with offset (or start_pos) after the last row.")
        else:
            parts.append("The answer was cut. Narrow it with the filters this tool offers (ids, dates, names).")
    if nested and not (main or chars):
        parts.append("A list inside a record was cut. Page size does not change that; read the single record or "
                     "narrow with the filters this tool offers.")
    elif nested:
        parts.append("A list inside a record was also cut; read that record on its own for the rest.")
    return json.dumps({"next_page": " ".join(parts), "result": json.loads(text)}, ensure_ascii=False, separators=(",", ":"))
