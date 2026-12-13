"""Wire format for the compact listing dataset.

``/dataset`` ships the same listings as ``/recent`` but as rows of arrays,
without the two fields the listings UI never reads, gzipped once per generation
instead of per request. The browser keeps it in IndexedDB and revalidates with
``If-None-Match`` / ``?v=``, so a repeat visit is one 304 and no download.

The body itself is built by ``catalog_build`` during publication and served from
the generation artifact, so this module is only the contract: the field order
and the row encoder both sides agree on.

Field order matters: the frontend decoder maps by position, and the field list
is shipped in the payload so a decoder never has to guess.
"""

# Order matters: the frontend decoder maps by position, and the field list is
# shipped in the payload so a decoder never has to guess.
COMPACT_FIELDS = (
    "id",
    "company",
    "role",
    "location",
    "date",
    "link",
    "type",
    "season",
    "category",
    "visa_sponsor",
    "has_overview",
)

# gzip level 6: 4.44 MB vs 4.47 MB at level 9 for 2x the CPU. Built once per
# generation, so the cost is amortized, but there is no size win worth taking.
GZIP_LEVEL = 6


def compact_rows(rows) -> list:
    """Rows of arrays in COMPACT_FIELDS order.

    Drops ``last_seen_at`` (never read by the frontend) and ``ats`` (only the
    job detail response uses it, and that comes from /jobs/<id>). ``season``
    stays: /jobs renders it for non-"searchtern" listings.
    """
    out = []
    for r in rows:
        out.append([
            r.get("id"),
            r.get("company") or "",
            r.get("role") or "",
            r.get("location") or "",
            str(r.get("date") or ""),
            r.get("link") or "",
            r.get("type") or "",
            r.get("season") or "",
            r.get("category") or "",
            1 if r.get("visa_sponsor") is True else 0,
            1 if r.get("has_overview") else 0,
        ])
    return out
