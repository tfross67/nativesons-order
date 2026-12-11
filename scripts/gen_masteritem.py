#!/usr/bin/env python3
"""Regenerate masteritem_data.js + masteritem_full.js from plantmaterialsync xlsx.

Reproduces the existing on-disk format exactly:
  masteritem_data.js : window.MASTER_ITEM = {"i":[{c,s,p,u},...]};
  masteritem_full.js : window.MASTER_ITEM_FULL = [{c,s,p,u,d},...];
Row order follows the xlsx (NOT sorted) — matches the current production files.
"""
import json, os, re, sys, warnings
from pathlib import Path
import openpyxl

warnings.filterwarnings("ignore")

def norm_size(s):
    if not s: return ""
    s = str(s).replace("\n", "").strip().lower()
    if not s: return ""
    if s.endswith('"'):
        try: return f"{int(s[:-1])}inch"
        except ValueError: return s
    if re.fullmatch(r"\d+gal", s):
        return s
    if re.fullmatch(r"\d+g", s):
        return f"{int(s[:-1])}gal"
    return s.replace(" ", "")


def size_vocab(ref_path):
    """Distinct size spellings already shipping in masteritem_data.js."""
    try:
        s = open(ref_path, encoding="utf-8").read()
        data = json.loads(re.search(r"window\.MASTER_ITEM\s*=\s*(\{.*\});", s, re.S).group(1))
        return {it["s"] for it in data["i"]}
    except Exception:
        return set()


def code_sizes(ref_path):
    """code -> list of size spellings already shipping, for per-code identity."""
    try:
        s = open(ref_path, encoding="utf-8").read()
        data = json.loads(re.search(r"window\.MASTER_ITEM\s*=\s*(\{.*\});", s, re.S).group(1))
        out = {}
        for it in data["i"]:
            out.setdefault(it["c"], []).append(it["s"])
        return out
    except Exception:
        return {}


def canon_size(raw, vocab, prior_sizes=()):
    """Canonicalize a raw size, preserving the spelling this code already used.

    The historical file is inconsistent (Book AND book, 4inch AND 4, 16g not
    16gal). Matching a code's own previous spelling first keeps item identity
    stable; only genuinely new codes fall back to the global vocabulary.
    """
    n = norm_size(raw)
    if not n:
        return ""
    prior = list(prior_sizes)
    if n in prior:
        return n
    for p in prior:
        if norm_size(p) == n:
            return p
    if n in vocab:
        return n
    raw_l = str(raw).replace("\n", "").strip().lower()
    if raw_l in vocab:
        return raw_l
    # bare numbers in this catalog are inch pots ("4" means 4", not 4 gallon)
    if re.fullmatch(r"\d{1,2}", n):
        return f"{int(n)}inch"
    for v in vocab:
        if v.lower() == n:
            return v
    return n

def num(v):
    if v in (None, ""): return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f == int(f) else f


def upc_valid(code12):
    """True when code12 is a UPC-A whose 12th digit is its own check digit."""
    if not re.fullmatch(r"\d{12}", code12 or ""):
        return False
    d = [int(c) for c in code12]
    s = sum(d[i] * (3 if i % 2 == 0 else 1) for i in range(11))
    return (10 - s % 10) % 10 == d[11]


def norm_upc(raw6, raw4=""):
    """Publish only a barcode that validates; never a truncated or duplicated one.

    `the12number` is sometimes the 11-digit base + check of a 12-digit `UPC` column,
    which appends a 13th character (P65b family). Accept the first candidate — the
    column as-is, its first 12 digits, then the `UPC` column — that passes its own
    check digit; otherwise emit "" and let the caller report the row.
    """
    digits6 = re.sub(r"\D", "", str(raw6) if raw6 is not None else "")
    digits4 = re.sub(r"\D", "", str(raw4) if raw4 is not None else "")
    for cand in (digits6, digits6[:12], digits4):
        if upc_valid(cand):
            return cand
    return ""


def desc_suspect(new, old):
    """True when this week's Description looks like a keystroke accident, not an edit.

    The FileMaker Description column picks up stray typing (a dropped closing quote, a
    pasted `ƒ`, "si" replacing a full binomial). Shipping one of those breaks portal
    search and item matching, so the caller keeps the description that already ships.
    Deliberately conservative: only flags shapes no plant name produces.
    """
    if not old or new == old:
        return False
    if any(c in new for c in "\r\n\t"):
        return True
    if any(ord(c) > 127 for c in new):
        return True
    if new.count("'") % 2:
        return True
    if len(new.strip()) < 12 and len(new.split()) < 2:
        return True
    if len(new) < 0.6 * len(old):
        return True
    if old.lower().startswith(new.lower()):
        return True        # cultivar dropped: "Heliotropium arborescens" for "... 'Black Knight'"
    return False


def prior_descriptions(path):
    """(code, size) -> description from a previously shipped masteritem_full.js."""
    out = {}
    try:
        s = Path(path).read_text(encoding="utf-8")
        m = re.search(r"window\.MASTER_ITEM_FULL\s*=\s*(\[[\s\S]*?\]);", s)
        if not m:
            return {}
        arr = json.loads(m.group(1))
        for it in arr:
            if it.get("c") and it.get("s") and it.get("d"):
                out[(it["c"], it["s"])] = it["d"]
    except Exception:
        return {}
    return out

def build(src, vocab, prior, prior_desc=None):
    prior_desc = prior_desc or {}
    wb = openpyxl.load_workbook(src, data_only=True)
    ws = wb.active
    if ws is None:
        raise SystemExit(f"no active sheet in {src}")
    items, skipped = [], []
    upc_blanked, carried, desc_rejected = [], [], []
    for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        code = (str(row[0]).strip().lower() if row[0] else "")
        size = canon_size(row[1], vocab, prior.get(code, ()))
        desc = (str(row[3]).strip() if len(row) > 3 and row[3] else "")
        upc = norm_upc(row[6] if len(row) > 6 else None, row[4] if len(row) > 4 else None)
        price = num(row[2] if len(row) > 2 else None)
        # Merchandise SKUs (a book, a display pot) have no size at all in the
        # source and have always shipped as s:"". Keying off the code's own prior
        # spelling keeps them in the catalog (the Oct-28 rebuild dropped both)
        # while a genuinely new sizeless row still lands in `skipped`.
        raw_size = str(row[1]).strip().lower() if len(row) > 1 and row[1] else ""
        keep_unsized = bool(code) and raw_size in ("", "none") and "" in prior.get(code, ())
        # Decimal-corrupted barcodes ("6524.0071329817") and non-UPC lengths are
        # already rejected by norm_upc(); record anything that came in with digits
        # but no valid UPC-A so the source can be fixed.
        raw6 = str(row[6]).strip() if len(row) > 6 and row[6] else ""
        raw4 = str(row[4]).strip() if len(row) > 4 and row[4] else ""
        if (raw6 or raw4) and not upc:
            upc_blanked.append((i, code or "?", raw6 or raw4))
        if keep_unsized:
            size = ""
        if not code or (not size and not keep_unsized):
            if code or size: skipped.append((i, code, size, "missing code or size"))
            continue
        # A blank description in this week's sync is a FileMaker gap, not a decision
        # to hide the plant: carry the shipping description forward and report it.
        prev_desc = prior_desc.get((code, size))
        if not desc:
            if prev_desc:
                desc = prev_desc
                carried.append((code, size, prev_desc))
        elif prev_desc and desc_suspect(desc, prev_desc):
            desc_rejected.append((code, size, desc, prev_desc))
            desc = prev_desc
        items.append({"c": code, "s": size, "p": price if price is not None else 0,
                      "u": upc, "d": desc})
    wb.close()
    return items, skipped, upc_blanked, carried, desc_rejected

def main():
    src = sys.argv[1]
    outdir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/tmp/masteritem_new")
    refs = [Path(a) for a in sys.argv[3:]] or [Path(__file__).parent.parent / "masteritem_data.js"]
    outdir.mkdir(parents=True, exist_ok=True)
    # Several references are allowed and are UNIONED. The shipping file alone is
    # not enough: a rebuild that drops a code removes its spelling from the next
    # run's prior, so the code can never come back (dispot/chilwh, round 90).
    # Passing an older build restores the identity without changing any spelling
    # that already ships, because canon_size still prefers an exact match first.
    vocab, prior = set(), {}
    for ref in refs:
        vocab |= size_vocab(ref)
        for code, sizes in code_sizes(ref).items():
            bucket = prior.setdefault(code, [])
            for s in sizes:
                if s not in bucket:
                    bucket.append(s)
    print(f"size vocabulary from {', '.join(r.name for r in refs)}: {len(vocab)} distinct spellings")
    prior_full = Path(os.environ.get("PRIOR_FULL") or (Path(__file__).resolve().parent.parent / "masteritem_full.js"))
    prior_desc = prior_descriptions(prior_full) if prior_full.exists() else {}
    print(f"prior descriptions from {prior_full.name if prior_full.exists() else '(none)'}: {len(prior_desc)}")
    items, skipped, upc_blanked, carried, desc_rejected = build(src, vocab, prior, prior_desc)

    # (item_code, size) is the portal's identity and the DB's primary key; the sync
    # occasionally ships the same line twice (18 rows on 2026-12-11). Keep the first,
    # report the rest, and shout when the duplicate disagrees with the row it repeats.
    seen, uniq, dupes = set(), [], []
    for it in items:
        k = (it["c"], it["s"])
        if k in seen:
            dupes.append(it)
            continue
        seen.add(k)
        uniq.append(it)
    if dupes:
        print(f"[dup] dropped {len(dupes)} duplicate (item_code, size) row(s):")
        for d in dupes:
            print("   duplicate:", d["c"], d["s"], d["p"], d["u"] or "-", (d["d"] or "")[:40])
    items = uniq

    compact = [{k: it[k] for k in ("c", "s", "p", "u")} for it in items]
    data_js = ("// Auto-generated from plantmaterialsync.xlsx — "
               f"{len(compact)} plant/size combinations\n"
               "window.MASTER_ITEM = " + json.dumps({"i": compact}, separators=(",", ":")) + ";\n")
    (outdir / "masteritem_data.js").write_text(data_js, encoding="utf-8")

    full_rows = ",\n".join(json.dumps(it, ensure_ascii=False) for it in items)
    full_js = ("// Auto-generated from plantmaterialsync.xlsx — full version with descriptions.\n"
               "// Each item has: c=item_code, s=normalized_size, p=wholesale_price, u=UPC-12, d=description.\n"
               "window.MASTER_ITEM_FULL = [\n" + full_rows + "\n];\n")
    (outdir / "masteritem_full.js").write_text(full_js, encoding="utf-8")

    print(f"source rows -> items: {len(items)}  skipped: {len(skipped)}")
    for s in skipped[:10]: print("   skipped:", s)
    if upc_blanked:
        print(f"[upc] blanked {len(upc_blanked)} barcode(s) that did not validate as UPC-A:")
        for r in upc_blanked: print("   upc-blank:", r)
    if carried:
        print(f"[desc] carried the shipping description forward for {len(carried)} blank row(s):")
        for c in carried: print("   desc-carried:", c)
    if desc_rejected:
        print(f"[desc] KEPT the shipping description for {len(desc_rejected)} damaged edit(s):")
        for c, s, new, old in desc_rejected:
            print(f"   desc-rejected: {c}|{s} source={new!r} kept={old!r}")
    print(f"wrote {outdir}/masteritem_data.js ({(outdir/'masteritem_data.js').stat().st_size} B)")
    print(f"wrote {outdir}/masteritem_full.js ({(outdir/'masteritem_full.js').stat().st_size} B)")

if __name__ == "__main__":
    main()
