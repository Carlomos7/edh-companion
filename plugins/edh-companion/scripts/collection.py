#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["certifi", "truststore"]
# ///
"""The player's card collection -> collection.json, every row resolved to a Scryfall card (oracle_id + printing).

  collection.py FILE [FILE ...] [--out <workspace>/collection.json] [--fresh|--offline]

Reads CSV exports from ManaBox, Moxfield, Deckbox, Archidekt (and most others) by their header row, or a plain text
list ("1 Sol Ring (C21) 263 *F*"). Rows with a Scryfall ID or set + collector number keep that exact printing;
name-only rows match the card in any printing. Same printing and finish rows are added up. Rows that can't be
resolved go to `unmatched` with the row number and why; nothing is dropped silently. One batched lookup (75 per
request) through the shared cache. The file is the player's own data: keep it in the workspace, never publish it.

Offline commands on files that already exist (no lookups):
  collection.py diff OLD.json NEW.json            what a new export added, removed or changed (cards, counts, printings)
  collection.py check BREW.json COLLECTION.json [--strict]
                                                  every deck card against the collection: missing, too few copies, owned in
                                                  another printing or finish. Basic lands are skipped. Exit 1 when a card is
                                                  missing or short; --strict also fails on another printing or finish.
  collection.py bench PROJECT_DIR BREW_FILE COLLECTION.json
                                                  owned cards that are not in this build but that the project already
                                                  rates: in another build, a recommendation, or eligible in candidates.json
"""
import argparse, csv, io, json, os, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from edhcore.decklist import parse_text  # noqa: E402
from edhcore.session import Session  # noqa: E402

COLUMNS = {  # lowercase header -> field
    "qty": ("count", "quantity", "qty", "amount"),
    "name": ("name", "card name", "card"),
    "set": ("set code", "edition code", "set", "edition", "set_code"),
    "cn": ("collector number", "card number", "collector_number", "number", "cn"),
    "finish": ("finish", "foil", "printing", "foil/etched"),
    "id": ("scryfall id", "scryfall_id", "scryfallid"),
}


def finish_of(v):
    v = (v or "").strip().lower()
    return "etched" if "etched" in v else "foil" if v in ("foil", "true", "yes", "1", "y") else "nonfoil"


def parse(text):
    """[{row, qty, name, set, cn, finish, id}], [{row, text, reason}] from CSV (by header) or a text list."""
    first = text.lstrip("﻿").splitlines()[0] if text.strip() else ""
    head = [h.strip().lower() for h in next(csv.reader([first]))] if "," in first else []
    if not any(h in COLUMNS["name"] for h in head):
        cards, cmd = parse_text(text)
        return [dict(e, row=i, id=None) for i, e in enumerate(cmd + cards, 1)], []
    col = {f: next((n for n in names if n in head), None) for f, names in COLUMNS.items()}  # alias order: "edition code" before "edition"
    rows, bad = [], []
    for i, r in enumerate(csv.DictReader(io.StringIO(text.lstrip("﻿")), fieldnames=head), 0):
        if i == 0:
            continue  # the header row
        get = lambda f: (r.get(col[f]) or "").strip() if col[f] else ""
        name = get("name")
        if not name:
            bad.append({"row": i + 1, "text": ",".join(v or "" for v in r.values() if isinstance(v, str))[:80], "reason": "no card name"})
            continue
        qty = get("qty") or "1"
        if not qty.isdigit():
            bad.append({"row": i + 1, "text": name, "reason": f"quantity {qty!r} is not a number"})
            continue
        st = get("set").lower()
        rows.append({"row": i + 1, "qty": int(qty), "name": name, "set": st if 2 <= len(st) <= 6 else None,  # Deckbox's Edition is a full set name
                     "cn": get("cn") or None, "finish": finish_of(get("finish")), "id": get("id") or None})
    return rows, bad


def ident(r):
    if r["id"]:
        return {"id": r["id"]}
    if r["set"] and r["cn"]:
        return {"set": r["set"], "collector_number": r["cn"]}
    return {"name": r["name"].split(" // ")[0]}


def resolve(rows, s):
    """(cards, unmatched): rows matched to Scryfall cards, added up per printing and finish."""
    found, missing, unavail = s.scryfall.collection([ident(r) for r in rows], need="oracle") if rows else ([], [], [])
    retry = [i for i in missing if "name" not in ident(rows[i])]  # a wrong set code or number: try the card by name
    if retry:
        again, _, _ = s.scryfall.collection([{"name": rows[i]["name"].split(" // ")[0]} for i in retry], need="oracle")
        for i, c in zip(retry, again):
            if c:
                found[i], rows[i] = c, dict(rows[i], id=None, set=None, cn=None)
    cards, unmatched = {}, []
    for i, r in enumerate(rows):
        c = found[i]
        if c is None:
            unmatched.append({"row": r["row"], "text": r["name"], "reason": "card data unavailable (try again online)" if i in unavail else "not found on Scryfall"})
            continue
        exact = bool(r["id"] or (r["set"] and r["cn"]))
        key = (c["id"] if exact else c["oracle_id"], r["finish"])
        e = cards.setdefault(key, {"name": c["name"], "oracle_id": c.get("oracle_id"), "printing_id": c["id"] if exact else None,
                                   "set": c.get("set") if exact else None, "collector_number": c.get("collector_number") if exact else None,
                                   "finish": r["finish"], "qty": 0})
        e["qty"] += r["qty"]
    return sorted(cards.values(), key=lambda e: (e["name"], e["set"] or "")), unmatched


def owned(doc):
    """{oracle_id: {"qty": n, "printings": {printing_id, ...}}} from a collection.json."""
    out = {}
    for c in (doc or {}).get("cards", []):
        o = out.setdefault(c["oracle_id"], {"qty": 0, "printings": set()})
        o["qty"] += c["qty"]
        if c.get("printing_id"):
            o["printings"].add(c["printing_id"])
    return out


def state(card, have):
    """owned | other_printing | missing for one deck card ({oracle_id, printing_id?}) against owned()."""
    o = have.get(card.get("oracle_id"))
    if not o:
        return "missing"
    if not card.get("printing_id") or card["printing_id"] in o["printings"] or not o["printings"]:
        return "owned"
    return "other_printing"


BASICS = {"Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes"}


def front(name):
    return (name or "").split(" // ")[0].removeprefix("Snow-Covered ")


def totals(doc):
    """{card name: {"qty": n, "printings": {(set, collector_number, finish), ...}}} from a collection.json."""
    out = {}
    for c in (doc or {}).get("cards", []):
        o = out.setdefault(c["name"], {"qty": 0, "printings": set()})
        o["qty"] += c["qty"]
        if c.get("set"):
            o["printings"].add((c["set"], c.get("collector_number"), c.get("finish") or "nonfoil"))
    return out


def diff(old, new):
    """{added, removed, changed, printings}: name-level changes between two collection.json documents."""
    a, b = totals(old), totals(new)
    return {"added": {n: b[n]["qty"] for n in sorted(set(b) - set(a))},
            "removed": {n: a[n]["qty"] for n in sorted(set(a) - set(b))},
            "changed": {n: [a[n]["qty"], b[n]["qty"]] for n in sorted(set(a) & set(b)) if a[n]["qty"] != b[n]["qty"]},
            "printings": {n: [sorted(map(str, a[n]["printings"] - b[n]["printings"])), sorted(map(str, b[n]["printings"] - a[n]["printings"]))]
                          for n in sorted(set(a) & set(b)) if a[n]["printings"] != b[n]["printings"]}}


def check(brew, doc):
    """[(card name, problem)] for a build against a collection; problem is missing, short, other_printing or other_finish.
    Matches by oracle_id when both sides have one, else by front-face name. A collection row without a printing
    (a name-only export) counts as owning any printing. Basic lands are skipped: most exports leave them out."""
    by_oracle, by_name = {}, {}
    for c in (doc or {}).get("cards", []):
        for key, idx in ((c.get("oracle_id"), by_oracle), (front(c["name"]).lower(), by_name)):
            if key:
                idx.setdefault(key, []).append(c)
    need = {}
    for c in list((brew.get("commander") or {}).get("cards") or []) + list(brew.get("deck") or []):
        if front(c["name"]) in BASICS:
            continue
        k = (c["name"], c.get("set"), c.get("collector_number"), c.get("finish") or "nonfoil")
        need.setdefault(k, {"card": c, "qty": 0})["qty"] += c.get("qty", 1)
    out = []
    for (name, st, cn, finish), n in need.items():
        rows = by_oracle.get(n["card"].get("oracle_id")) or by_name.get(front(name).lower()) or []
        if not rows:
            out.append((name, "missing"))
        elif sum(r["qty"] for r in rows) < n["qty"]:
            out.append((name, f"short: plays {n['qty']}, owns {sum(r['qty'] for r in rows)}"))
        elif st and all(r.get("set") for r in rows):
            same = [r for r in rows if (r["set"], str(r.get("collector_number"))) == (st.lower(), str(cn))]
            if not same:
                out.append((name, "other_printing: owns " + ", ".join(sorted(f"{r['set'].upper()} {r.get('collector_number')}" for r in rows))))
            elif not any((r.get("finish") or "nonfoil") == finish for r in same):
                out.append((name, "other_finish: owns " + ", ".join(sorted({r.get("finish") or "nonfoil" for r in same}))))
    return out


def bench(project, brew_name, doc):
    """[(card name, [where the project mentions it])] for owned cards outside this build, most-mentioned first."""
    import glob

    def read(p):
        with open(p, encoding="utf-8") as h:
            return json.load(h)
    brew = read(os.path.join(project, brew_name))
    inside = {front(c["name"]) for c in brew.get("deck", [])} | {front(c["name"]) for c in (brew.get("commander") or {}).get("cards", [])}
    where = {}
    for bp in sorted(glob.glob(os.path.join(project, "brew*.json"))):
        if os.path.basename(bp) != brew_name:
            for c in read(bp).get("deck", []):
                where.setdefault(front(c["name"]), []).append(os.path.basename(bp))
    for r in brew.get("recommendations", []):
        if r.get("add") and r.get("status") != "rejected":
            where.setdefault(front(r["add"]), []).append(f"recommendation {r.get('id')} ({r.get('status')})")
    cp = os.path.join(project, "candidates.json")
    if os.path.exists(cp):
        for c in read(cp).get("cards", []):
            if c.get("verdict") == "eligible":  # needs_review is most of a collection-built pool: too noisy to list
                where.setdefault(front(c["name"]), []).append("candidates.json (eligible)")
    have = {front(n) for n in totals(doc)} - inside - BASICS
    return sorted(((n, where[n]) for n in have if n in where), key=lambda x: (-len(x[1]), x[0]))


def offline(argv):
    def read(p):
        with open(p, encoding="utf-8") as h:
            return json.load(h)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    cmd, args = argv[0], [x for x in argv[1:] if x != "--strict"]
    if cmd == "diff" and len(args) == 2:
        d = diff(read(args[0]), read(args[1]))
        for n, q in d["added"].items():
            print(f"+ {q} {n}")
        for n, q in d["removed"].items():
            print(f"- {q} {n}")
        for n, (a, b) in d["changed"].items():
            print(f"~ {n}: {a} -> {b}")
        for n, (gone, came) in d["printings"].items():
            print(f"p {n}: gone {', '.join(gone) or 'none'}; new {', '.join(came) or 'none'}")
        print(f"{len(d['added'])} added, {len(d['removed'])} removed, {len(d['changed'])} count changes, {len(d['printings'])} printing changes")
        return 0
    if cmd == "check" and len(args) == 2:
        probs = check(read(args[0]), read(args[1]))
        for n, w in probs:
            print(f"{n}: {w}")
        hard = [w for _, w in probs if w == "missing" or w.startswith("short")]
        print(f"{len(hard)} missing or short, {len(probs) - len(hard)} in another printing or finish (basic lands not checked)")
        return 1 if hard or ("--strict" in argv and probs) else 0
    if cmd == "bench" and len(args) == 3:
        rows = bench(args[0], args[1], read(args[2]))
        for n, w in rows:
            print(f"{n}: " + "; ".join(w))
        print(f"{len(rows)} owned card(s) outside {args[1]} that this project already rates; read each card before proposing it")
        return 0
    sys.exit(__doc__)


def build(files, s, today=None):
    rows, bad = [], []
    for f in files:
        with open(f, encoding="utf-8-sig") as h:
            r, b = parse(h.read())
        tag = os.path.basename(f)
        rows += [dict(x, row=f"{tag}:{x['row']}") for x in r]
        bad += [dict(x, row=f"{tag}:{x['row']}") for x in b]
    cards, unmatched = resolve(rows, s)
    return {"schema_version": "1.0", "generated": today or time.strftime("%Y-%m-%d"), "sources": [os.path.basename(f) for f in files],
            "data": s.data_block(), "counts": {"rows": len(rows) + len(bad), "cards": sum(c["qty"] for c in cards), "unique": len({c["oracle_id"] for c in cards}),
                                               "unmatched": len(bad) + len(unmatched)},
            "cards": cards, "unmatched": bad + unmatched}


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ("diff", "check", "bench"):
        sys.exit(offline(sys.argv[1:]))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--out", default="collection.json")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--fresh", action="store_true")
    g.add_argument("--offline", action="store_true")
    a = ap.parse_args()
    doc = build(a.files, Session(fresh=a.fresh, offline=a.offline))
    with open(a.out + ".tmp", "w", encoding="utf-8") as h:
        json.dump(doc, h, ensure_ascii=False, indent=1)
    os.replace(a.out + ".tmp", a.out)
    n = doc["counts"]
    print(f"{n['cards']} cards ({n['unique']} unique) from {n['rows']} rows; {n['unmatched']} unmatched; data {doc['data']['verification'] or 'none looked up'}")
    for u in doc["unmatched"][:20]:
        print(f"unmatched {u['row']}: {u['text']}: {u['reason']}")
    if len(doc["unmatched"]) > 20:
        print(f"+{len(doc['unmatched']) - 20} more in {a.out}")
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
