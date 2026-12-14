"""Collect the current human site-state decisions under the locked V13 design."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3

import duckdb
import pandas as pd
import pyarrow.parquet as pq


RESEARCH = Path("data/interim/research")
DESIGN = RESEARCH / "site_state_v13/design"
DESK = RESEARCH / "switcher_set_aside_desk_20261213"
ATLAS = Path("data/private/reviewer-labels")
ANNOTATIONS = Path("data/annotations")
CARDS = "switcher_set_aside_annual_cards_v1"
TREATED = "treated_site_state_v1"
PASSES = {
    "plot_site_state_v1": "site-state-labeling-v1",
    "paired_review_600_v1/human": "paired-review-600-v1-human",
    CARDS: "switcher-annual-cards-v1",
}
RUBRIC = "site-state-labeling-v1"
RUBRIC_SHA = "5f10969e43c0f398cdb2a4430cd4d0b6daa4e57f01ea33fbd25a14e398088c03"
STATES = set("RNBCAYOV")
ROLES = {"train", "validation", "test"}
KEY = ["plot_id", "year"]
YEARS = range(2010, 2026)


def _stores(root):
    return {**{k: root / ANNOTATIONS / k / "decisions.sqlite3" for k in PASSES},
            TREATED: root / ANNOTATIONS / TREATED / "labels.sqlite3",
            "atlas": root / ATLAS / "review.sqlite3"}


def label_sources(root: Path) -> list[Path]:
    paths = [*_stores(root).values(), root / DESIGN / "split_manifest.parquet",
             root / DESIGN / "comparison.json", root / DESK / "images.parquet",
             root / DESK / "queue.json", root / "model/release/labels.parquet",
             root / ATLAS / "switcher-splits-v1/index.parquet",
             root / ATLAS / "switcher-splits-v1/receipt.json",
             root / ANNOTATIONS / CARDS / "bundle.json"]
    for name in PASSES:
        paths.extend(root / ANNOTATIONS / name / file for file in
                     ("pass.json", "roster.json", "rubric.json", "rubric.md"))
    return paths


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verify(path, expected):
    if _sha(path) != expected:
        raise ValueError(f"Unexpected label input checksum for {path}")


def _records(root):
    """Read current decisions only. The reviewer may have committed edits in a WAL."""
    for name, path in _stores(root).items():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if name in PASSES:
                binding = db.execute("SELECT value FROM settings WHERE key='site_pass'").fetchone()
                if binding != (_sha(path.parent / "pass.json"),):
                    raise ValueError(f"Review database is bound to a different pass in {name}")
                query = "SELECT plot_id,year,revision,annotation FROM decisions ORDER BY plot_id,year"
            elif name == TREATED:
                query = "SELECT plot_id,year,revision,payload FROM labels ORDER BY plot_id,year"
            else:
                # A new draft must not displace an earlier published human correction.
                query = """
                    SELECT r.plot_id,r.year,r.version,r.state,r.model_state,r.note,r.updated_at,p.published_at
                    FROM revisions r LEFT JOIN published p USING(plot_id,year,version)
                    JOIN (SELECT plot_id,year,max(version) latest FROM revisions GROUP BY plot_id,year)
                    USING(plot_id,year)
                    WHERE r.version=latest OR p.version IS NOT NULL ORDER BY r.plot_id,r.year,r.version
                """
            for row in db.execute(query):
                yield name, row


def _update_digest(h, name, row):
    # The serialized payload is already JSON. Keep note boundaries unambiguous.
    for item in (name, *row):
        if item is None:
            h.update(b"\xff" * 8)
        else:
            raw = str(item).encode()
            h.update(len(raw).to_bytes(8, "big"))
            h.update(raw)


def live_label_digest(root: Path) -> str:
    """Ignore extra image exposures and SQLite journal housekeeping."""
    h = hashlib.sha256()
    for name, row in _records(root):
        _update_digest(h, name, row)
    return h.hexdigest()


def _design(root):
    lock = json.loads((root / DESIGN / "comparison.json").read_bytes())
    if lock["version"] != "V13":
        raise ValueError("Expected V13 split design")
    split = root / DESIGN / "split_manifest.parquet"
    _verify(split, lock["split_sha256"])
    _verify(root / "model/release/labels.parquet", lock["legacy_labels_sha256"])
    _verify(root / ANNOTATIONS / CARDS / "pass.json", lock["pass_sha256"])
    _verify(root / DESK / "queue.json", lock["queue_sha256"])
    roster = pd.read_parquet(split)
    if (roster.plot_id.duplicated().any() or roster[["plot_id", "split_group"]].isna().any().any()
            or not set(roster.tabular_split) <= ROLES | {"quarantine"}
            or roster.groupby("split_group").tabular_split.nunique().gt(1).any()):
        raise ValueError("Invalid V13 split identities or cross-split groups")
    expected = {}
    for name, pass_id in PASSES.items():
        folder = root / ANNOTATIONS / name
        manifest = json.loads((folder / "pass.json").read_bytes())
        checks = manifest["artifacts"]
        if (manifest["pass_id"] != pass_id or manifest["annotation_purpose"] != "site_state"
                or checks["rubric.json"] != RUBRIC_SHA):
            raise ValueError(f"Unexpected pass or rubric in {name}")
        for filename in ("rubric.json", "rubric.md", "roster.json"):
            _verify(folder / filename, checks[filename])
        if name == CARDS:
            _verify(folder / "bundle.json", checks["bundle.json"])
        rows = json.loads((folder / "roster.json").read_bytes())
        expected[name] = {(r["plot_id"], year) for r in rows for year in r["available_years"]}
        if len(expected[name]) != manifest["available_images"]:
            raise ValueError(f"Incorrect review roster in {name}")
    bundle = json.loads((root / ANNOTATIONS / CARDS / "bundle.json").read_bytes())
    _verify(root / DESK / "images.parquet", bundle["images_sha256"])
    queue = set(roster.loc[roster.in_switcher_set_aside, "plot_id"])
    if (bundle["queue_sha256"] != lock["queue_sha256"]
            or expected[CARDS] != {(pid, y) for pid in queue for y in YEARS}):
        raise ValueError("Annual-card roster does not match the locked split")
    images = pd.read_parquet(root / DESK / "images.parquet", filters=[("view", "=", "wide")])
    wide = images.set_index(KEY).sha256.to_dict()
    if len(images) != len(wide) or wide.keys() != expected[CARDS]:
        raise ValueError("Missing or unexpected annual-card images")
    return roster, expected, wide


def _human(name, row, expected, wide):
    pid, year, revision, payload = row
    a = json.loads(payload)
    if a.get("reviewer") == "system_conversion":
        return None
    state = a["site_state"]
    if (a["annotation_purpose"] != "site_state" or a["rubric_version"] != RUBRIC
            or a["annotation_target"] != "displayed_image"
            or a.get("reviewer_kind", "human") != "human" or a["reviewer"] != "Jacob"
            or state not in STATES | {"U", "X", None} or year not in YEARS or revision < 1
            or (state and not re.fullmatch("[0-9a-f]{64}", a.get("image_sha256") or ""))):
        raise ValueError(f"Invalid human annotation at {name}/{pid}/{year}")
    if name in PASSES:
        if (a["pass_id"] != PASSES[name] or a["rubric_sha256"] != RUBRIC_SHA
                or (pid, year) not in expected[name]
                or (state and a["image_id"] != f"{pid}_{year}")
                or (name == CARDS and state and a["image_sha256"] != wide[pid, year])):
            raise ValueError(f"Wrong pass, rubric or image at {name}/{pid}/{year}")
    elif (a["plot_id"], a["year"], a["revision"]) != row[:3]:
        raise ValueError("Mismatched treated-site annotation")
    return dict(plot_id=pid, year=year, site_state=state, revision=revision, source=name,
                member_pins=sorted(a["member_pins"]),
                reviewed_at_utc=a.get("reviewed_at_utc") or a["reviewed_utc"],
                review_queue=a.get("pass_id") or a["queue_sha256"],
                image_sha256_label=a["image_sha256"], evidence_sha256=a.get("evidence_sha256"),
                label_view=a.get("view", "wide" if name == CARDS else "close"),
                note=a.get("notes", a.get("note", "")), model_assisted=a.get("model_assisted"),
                admin_consulted=a.get("admin_consulted", a.get("context_provided")),
                reviewer=a["reviewer"], rubric_version=RUBRIC, rubric_sha256=RUBRIC_SHA,
                population_excluded=a.get("population_excluded", False))


def _atlas(rows, root):
    index = root / ATLAS / "switcher-splits-v1"
    _verify(index / "index.parquet", json.loads((index / "receipt.json").read_bytes())["index_sha256"])
    lookup = pd.read_parquet(index / "index.parquet").set_index("plot_id")
    if not lookup.index.is_unique:
        raise ValueError("Duplicate atlas plot")
    data = pd.DataFrame(rows, columns=[*KEY, "revision", "site_state", "model_state", "note",
                                       "reviewed_at_utc", "published_at"])
    for r in data.itertuples():
        if (r.site_state not in STATES or r.year not in YEARS or r.revision < 1
                or lookup.at[r.plot_id, "model_history"][r.year - 2010] != r.model_state):
            raise ValueError(f"Atlas review disagrees with source history at {r.plot_id}/{r.year}")
    data = data.assign(source="atlas", model_assisted=True, rubric_version=RUBRIC,
                       rubric_sha256=RUBRIC_SHA, label_view="atlas_reviewer", reviewer="private_reviewer",
                       atlas_hold=data.plot_id.map(lookup.hold_reason))
    return data[data.published_at.notna()], data[data.published_at.isna()]


def _reconcile(human, roster, eligible):
    """One decision per plot-year. Never fill holes on sites awaiting re-review."""
    scoped = human[human.plot_id.isin(eligible)].copy()
    scoped["reviewed_at_utc"] = pd.to_datetime(scoped.reviewed_at_utc, utc=True, format="ISO8601")
    if scoped.reviewed_at_utc.isna().any() or scoped.duplicated(KEY + ["reviewed_at_utc"]).any():
        raise ValueError("Missing or ambiguous review timestamp")
    # These plots were explicitly reserved for a new full-history review.
    scoped["_card"] = scoped.source.eq(CARDS)
    scoped = scoped.sort_values(KEY + ["_card", "reviewed_at_utc"]).drop(columns="_card")
    old = scoped.duplicated(KEY, keep="last")
    labels = scoped[~old & scoped.site_state.notna()].merge(roster, on="plot_id", how="left",
                                                            validate="many_to_one")
    labels["hold_reason"] = ""
    labels.loc[~labels.tabular_split.isin(ROLES), "hold_reason"] = "outside_locked_design"
    labels.loc[labels.tabular_split.eq("quarantine"), "hold_reason"] = "split_conflict"
    labels.loc[labels.atlas_hold.fillna("").ne(""), "hold_reason"] = "atlas_hold"
    labels.loc[labels.population_excluded.eq(True), "hold_reason"] = "population_excluded"
    labels.loc[~labels.site_state.isin(STATES), "hold_reason"] = "uncertain_or_outside_rubric_scope"
    labels.loc[labels.in_switcher_set_aside.eq(True) & ~labels.source.eq(CARDS),
               "hold_reason"] = "pending_annual_card"
    labels["supervised"] = labels.hold_reason.eq("")
    active = labels[labels.supervised]
    if (active.groupby("image_sha256_label").tabular_split.nunique().gt(1).any()
            or labels.duplicated(KEY).any()):
        raise ValueError("Duplicate plot-year or shared supervised image across splits")
    return labels, scoped[old]


def verify_label_images(dest: Path) -> dict:
    """Match the exact reviewed view, including human decisions held outside the fit."""
    counts = dict(close=0, wide=0)
    with duckdb.connect(config={"threads": 2, "memory_limit": "450MB"}) as db:
        db.execute("""
            CREATE TEMP TABLE decisions AS
            SELECT plot_id, year, source, label_view, image_sha256_label FROM read_parquet(?)
        """, [str(dest / "labels/labels.parquet")])
        total, unique, atlas = db.execute("""
            SELECT count(*), count(DISTINCT (plot_id,year)),
                   count(*) FILTER (WHERE source='atlas' AND label_view='atlas_reviewer'
                                    AND image_sha256_label IS NULL)
            FROM decisions
        """).fetchone()
        if total != unique:
            raise ValueError("Repeated plot-year in current labels")
        for year in YEARS:
            count = db.execute("SELECT count(*) FROM decisions WHERE year=? AND source<>'atlas'",
                               [year]).fetchone()[0]
            if not count:
                continue
            path = dest / f"images/committed_{year}.parquet"
            rows, close, wide = db.execute("""
                SELECT count(*),
                       count(*) FILTER (WHERE d.label_view='close'
                                        AND d.image_sha256_label=i.close_image_sha256),
                       count(*) FILTER (WHERE d.label_view='wide'
                                        AND d.image_sha256_label=i.wide_image_sha256)
                FROM decisions d LEFT JOIN read_parquet(?) i USING(plot_id,year)
                WHERE d.year=? AND d.source<>'atlas'
            """, [str(path), year]).fetchone()
            if rows != count or close + wide != count:
                raise ValueError(f"Missing, duplicated or mismatched reviewed image in {year}")
            counts["close"] += close
            counts["wide"] += wide
    if sum(counts.values()) + atlas != total:
        raise ValueError("Unexpected label source or year in image verification")
    return dict(verified_rows=total - atlas, by_view=counts, atlas_without_hash=atlas)


def build_labels(root: Path, dest: Path) -> dict:
    plot_path = dest / "inputs/plots.parquet"
    plots = pd.read_parquet(plot_path, columns=["plot_id"]).plot_id
    if not plots.is_unique or plots.isna().any():
        raise ValueError("Expected a unique non-null plot roster")
    roster, expected, wide = _design(root)
    people, atlas, excluded = [], [], 0
    h = hashlib.sha256()
    for name, row in _records(root):
        _update_digest(h, name, row)
        if name == "atlas":
            atlas.append(row)
        else:
            record = _human(name, row, expected, wide)
            if record:
                people.append(record)
            else:
                excluded += 1
    digest = h.hexdigest()
    history = pd.DataFrame(people)
    candidates = set(history.plot_id) | set(roster.plot_id) | {r[0] for r in atlas}
    eligible = candidates.intersection(plots)
    if "member_pins" in pq.read_schema(plot_path).names:
        membership = pd.read_parquet(plot_path, columns=["plot_id", "member_pins"],
                                     filters=[("plot_id", "in", history.plot_id.unique().tolist())])
        pins = {pid: sorted(values) for pid, values in membership.itertuples(index=False, name=None)}
        for pid, members in history[["plot_id", "member_pins"]].itertuples(index=False, name=None):
            if pid in eligible and pins.get(pid) != members:
                raise ValueError(f"Label parcel membership disagrees with the V13 roster for {pid}")
    # Never paper over a missing store by substituting an old snapshot or predictions.
    prior = pd.read_parquet(root / "model/release/labels.parquet", columns=KEY)
    if not pd.MultiIndex.from_frame(prior).isin(pd.MultiIndex.from_frame(history[KEY])).all():
        raise ValueError("Current human stores are missing previously recorded plot-years")
    published, drafts = _atlas(atlas, root)
    if not published.empty:
        history = pd.concat([history, published], ignore_index=True)
    else:
        history["atlas_hold"] = ""
    roster = roster[roster.plot_id.isin(eligible)].sort_values("plot_id")
    labels, older = _reconcile(history, roster, eligible)
    drafts = drafts[drafts.plot_id.isin(eligible)].assign(supervised=False, hold_reason="unpublished")
    wanted = {k for k in expected[CARDS] if k[0] in eligible}
    saved = set(labels.loc[labels.source.eq(CARDS), KEY].itertuples(index=False, name=None))
    pending = pd.DataFrame(sorted(wanted - saved), columns=KEY)
    n_plots = int(roster.in_switcher_set_aside.sum())
    review = dict(complete=pending.empty, reviewed_images=len(saved), expected_images=len(wanted),
                  reviewed_plots=n_plots - pending.plot_id.nunique(), expected_plots=n_plots)
    if digest != live_label_digest(root):
        raise ValueError("Decisions changed during import. Rebuild the snapshot.")
    output = dest / "labels"
    output.mkdir(exist_ok=False)
    for name in ("rubric.json", "rubric.md"):
        shutil.copyfile(root / ANNOTATIONS / CARDS / name, output / name)
    for name, frame in (("labels", labels), ("splits", roster), ("drafts", drafts),
                        ("pending", pending), ("superseded", older)):
        frame.to_parquet(output / f"{name}.parquet", compression="zstd", index=False)
    active = labels[labels.supervised]
    return dict(
        rubric=RUBRIC, rubric_sha256=RUBRIC_SHA, review=review, live_sha256=digest,
        rows=len(labels), plots=labels.plot_id.nunique(), drafts=len(drafts), superseded=len(older),
        supervised_rows=len(active), supervised_plots=active.plot_id.nunique(),
        supervised_by_split=active.tabular_split.value_counts().to_dict(),
        supervised_plots_by_split=active.groupby("tabular_split").plot_id.nunique().to_dict(),
        held_by_reason=labels.loc[~labels.supervised, "hold_reason"].value_counts().to_dict(),
        by_source=labels.source.value_counts().to_dict(), system_conversions_excluded=excluded,
        outside_population_plots=history.loc[~history.plot_id.isin(eligible), "plot_id"].nunique(),
    )
