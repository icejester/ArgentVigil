import json
import os
import sqlite3
from bisect import bisect_right
from contextlib import contextmanager
from datetime import datetime, timezone

from .price_instruments import GC_F_WEEKLY, GLD_CLOSE, SESSION_DAILY, SI_F_WEEKLY, SLV_CLOSE
from .units import GOLD_CONTRACT_OZ, SILVER_CONTRACT_OZ

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# AV_RUNTIME_DIR overrides where the SQLite file lives — defaults to
# runtime/ unchanged (today's behavior) so nothing breaks for anyone not
# setting it. Added 2026-09-16 for the prod/test/backup data split under
# runtime/data/<env>/ — each compose service sets this; unset it defaults to runtime/.
# docker-compose.yml's api/collector
# services set it to the fixed in-container path /app/runtime, bind-mounted
# from each environment's own HOST_RUNTIME_DIR (environments/<name>.env) —
# runtime/data/prod for the "prod" environment, runtime/data/test for
# "test", etc. See environments/README.md.
_RUNTIME_DIR = os.environ.get("AV_RUNTIME_DIR") or os.path.join(_REPO_ROOT, "runtime")
DB_PATH = os.path.join(_RUNTIME_DIR, "argentvigil.db")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)  # sqlite3.connect does not create parent dirs

DDL = """
CREATE TABLE IF NOT EXISTS inventory_aggregate (
    date TEXT PRIMARY KEY,
    total REAL,
    registered REAL,
    eligible REAL,
    reg_eligible_ratio REAL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS inventory_depository (
    date TEXT,
    depository TEXT,
    registered REAL,
    eligible REAL,
    total REAL,
    prev_registered REAL,
    prev_eligible REAL,
    prev_total REAL,
    PRIMARY KEY (date, depository)
);

CREATE TABLE IF NOT EXISTS gold_inventory_aggregate (
    date TEXT PRIMARY KEY,
    total REAL,
    registered REAL,
    eligible REAL,
    reg_eligible_ratio REAL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS gold_inventory_depository (
    date TEXT,
    depository TEXT,
    registered REAL,
    eligible REAL,
    total REAL,
    prev_registered REAL,
    prev_eligible REAL,
    prev_total REAL,
    PRIMARY KEY (date, depository)
);

CREATE TABLE IF NOT EXISTS comex_vault_flow (
    metal TEXT NOT NULL,            -- 'XAG' | 'XAU'
    depository TEXT NOT NULL,       -- exactly as metalcharts/CME prints it
    report_date TEXT NOT NULL,      -- upstream `date` (the report's date)
    activity_date TEXT,             -- upstream `activityDate` (day the movement happened)
    reg_prev REAL, reg_received REAL, reg_withdrawn REAL, reg_net REAL, reg_adjustment REAL, reg_today REAL,
    elig_prev REAL, elig_received REAL, elig_withdrawn REAL, elig_net REAL, elig_adjustment REAL, elig_today REAL,
    total_prev REAL, total_received REAL, total_withdrawn REAL, total_net REAL, total_adjustment REAL, total_today REAL,
    PRIMARY KEY (metal, depository, report_date)
);

CREATE TABLE IF NOT EXISTS comex_depository (
    depository_name TEXT PRIMARY KEY,   -- base name as CME prints it (variants like "- ENHANCED DELIVERY" stripped)
    display_name TEXT,
    operator TEXT,
    parent_company TEXT,
    parent_confidence TEXT,
    metals_approved TEXT,               -- JSON array or NULL (unknown, not "none")
    approval_notes TEXT
);

CREATE TABLE IF NOT EXISTS comex_depository_facility (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    depository_name TEXT NOT NULL,
    address TEXT, city TEXT, state TEXT,
    lat REAL, lon REAL,
    coord_precision TEXT,               -- 'city' today: hand-entered centroids, not geocoded
    address_source TEXT,
    address_confidence TEXT,            -- exchange-published | regulator filing | third-party
    note TEXT,
    image_url TEXT, image_license TEXT, image_attribution TEXT
);

CREATE TABLE IF NOT EXISTS comex_depository_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    depository_name TEXT,               -- NULL when the event concerns no single current depository
    event_date TEXT,                    -- NULL / approximate allowed
    date_precision TEXT,                -- day | month | year
    title TEXT NOT NULL,
    summary TEXT,
    confidence TEXT NOT NULL,           -- documented | reported | unverified
    sources TEXT,                       -- JSON array
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS gold_volume_oi (
    date TEXT PRIMARY KEY,
    open_interest REAL,
    volume REAL,
    paper_leverage REAL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS shfe_inventory (
    date TEXT PRIMARY KEY,
    total_kg REAL,
    total_oz REAL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS shfe_gold_inventory (
    date TEXT PRIMARY KEY,
    total_kg REAL,
    total_oz REAL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS volume_oi (
    date TEXT PRIMARY KEY,
    open_interest REAL,
    volume REAL,
    paper_leverage REAL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS fred_observations (
    series_id TEXT NOT NULL,
    date      TEXT NOT NULL,
    value     REAL,
    PRIMARY KEY (series_id, date)
);

CREATE TABLE IF NOT EXISTS delivery_notices (
    date TEXT,
    type TEXT,
    daily_issued REAL,
    daily_stopped REAL,
    PRIMARY KEY (date, type)
);

CREATE TABLE IF NOT EXISTS gold_delivery_notices (
    date TEXT,
    type TEXT,
    daily_issued REAL,
    daily_stopped REAL,
    PRIMARY KEY (date, type)
);

CREATE TABLE IF NOT EXISTS shfe_warehouse (
    date TEXT,
    warehouse TEXT,
    warrant_kg REAL,
    warrant_change_kg REAL,
    PRIMARY KEY (date, warehouse)
);

CREATE TABLE IF NOT EXISTS shfe_gold_warehouse (
    date TEXT,
    warehouse TEXT,
    warrant_kg REAL,
    warrant_change_kg REAL,
    PRIMARY KEY (date, warehouse)
);

CREATE TABLE IF NOT EXISTS lbma_vault_holdings (
    month TEXT PRIMARY KEY,        -- 'YYYY-MM' (month end), as the LBMA file labels it
    gold_oz REAL,                  -- troy oz (file reports thousands of oz; converted at parse)
    silver_oz REAL,
    fetched_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS slv_snapshot (
    as_of_date TEXT PRIMARY KEY,   -- the page's own "as of" date (trade-date basis), never the fetch day
    ounces REAL,
    tonnes REAL,
    shares_outstanding REAL,
    fetched_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS pslv_snapshot (
    date TEXT PRIMARY KEY,
    total_oz REAL,
    nav_per_unit REAL,
    total_nav REAL,
    units REAL
);

-- Tick-resolution spot price, per price-architecture-spec.md. instrument
-- is a closed set (see backend/price_instruments.py) — real metalcharts.org
-- spot quotes (*_SPOT, ~60s cadence) and Yahoo front-month-continuous
-- futures bars (*_FUTURES_FRONT, 5-min cadence) are DIFFERENT instruments
-- that must never share a key: an earlier design shared "XAG"/"XAU" between
-- the two and produced a real sawtooth artifact (futures prints running
-- ~0.3-0.6 higher than spot, interleaved on the same series). Append-only —
-- a real tick is never revised.
CREATE TABLE IF NOT EXISTS spot_price (
    instrument TEXT NOT NULL,
    ts TEXT NOT NULL,
    price REAL,
    change_pct_24h REAL,
    PRIMARY KEY (instrument, ts)
);

-- Daily-or-coarser settlement/reference prices, per price-architecture-
-- spec.md: Yahoo real daily closes, GoldAPI.io LBMA AM/PM/daily fixes, and
-- ETF/COT-week closes all live here as different `instrument` values
-- instead of three separately-shaped tables (the old lbma_fix table plus
-- assorted fred_observations series_id keys plus cot_prices). Upsert, not
-- append-only — LBMA/Yahoo closes can both be legitimately re-fetched.
-- `session` is a real string column ('AM'|'PM'|'daily'), not NULL, since
-- NULL in a composite PRIMARY KEY behaves unintuitively for SQLite's
-- ON CONFLICT upserts — matches lbma_fix's prior fix_type convention.
CREATE TABLE IF NOT EXISTS settlement_price (
    instrument TEXT NOT NULL,
    date TEXT NOT NULL,
    session TEXT NOT NULL,
    price REAL,
    high REAL,
    low REAL,
    fetched_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (instrument, date, session)
);

-- U.S. Census Bureau International Trade API, HS 7106 (silver) / HS 7108
-- (gold, comparison-only) monthly imports/exports by country. Revised
-- annually every April (unlike CFTC's immutable-once-published reports),
-- so this is upsert, not append-only. Confirmed live (2025-01, 2024-06,
-- both flows, both metals): Census reports no quantity/weight for either
-- HS code — GEN_QY1_MO/CON_QY1_MO/QTY_1_MO are always "0" and UNIT_QY1 is
-- always "-" (Census's own not-applicable sentinel). qty/qty_unit persist
-- as NULL until Census ever starts reporting a real figure.
CREATE TABLE IF NOT EXISTS census_trade (
    metal TEXT NOT NULL,
    flow TEXT NOT NULL,
    hs_code TEXT NOT NULL,
    cty_code TEXT NOT NULL,
    cty_name TEXT,
    year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    value_general_usd INTEGER,
    value_consumption_usd INTEGER,
    qty REAL,
    qty_unit TEXT,
    fetched_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (metal, flow, hs_code, cty_code, year, month)
);

-- OFAC Sanctions List Service — full SDN + Consolidated Sanctions List,
-- diffed daily against Treasury's own stable ofac_uid (sanctionsTimeline-
-- spec.md Story #1). NOT a daily snapshot dump — only the DIFF result
-- (new designations, delistings) is persisted; a uid seen again on a later
-- pull just bumps last_seen_snapshot_date (plus a one-time backfill of any
-- previously-NULL field — see diff_and_persist_ofac_designations).
--
-- designation_date: real per-entity dates ARE available, but only from the
-- ADVANCED file variants (sdn_advanced.xml/cons_advanced.xml), not the
-- plain sdn.xml/consolidated.xml this feature originally shipped with —
-- confirmed live 2026-08-25 that the plain files genuinely have no
-- per-entity designation date anywhere (only a document-level Publish_Date
-- and unrelated per-entity dates like date of birth), which is why this
-- comment used to say designation_date stays permanently NULL. That
-- conclusion was corrected 2026-08-26 after actually inspecting the
-- Advanced files: SanctionsEntry/EntryEvent/Date (EntryEventTypeID=1 =
-- "Created") carries a real, per-entity date confirmed on real entries
-- back to at least 1984 — see main.py's _parse_ofac_advanced_xml for the
-- parse/join. Still nullable in principle (an entity could theoretically
-- have no Created EntryEvent) and still never backfilled from
-- first_seen_snapshot_date or a document-level date when genuinely absent,
-- per the standing nulls-over-zeros convention — but the common case now
-- is a real date, not NULL. first_seen_snapshot_date remains the fallback
-- chart-placement anchor for the rare row without one.
--
-- program_tags is a JSON array (an entity can carry more than one program)
-- stored as TEXT — no existing JSON-array column convention elsewhere in
-- this schema to match, so json.dumps/json.loads at the db.py boundary is
-- used, same "derived/encoded at the boundary, plain Python on either
-- side" shape as every other helper in this file.
CREATE TABLE IF NOT EXISTS ofac_designations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ofac_uid TEXT NOT NULL UNIQUE,
    entity_name TEXT NOT NULL,
    entity_type TEXT,
    program_tags TEXT,
    list_source TEXT NOT NULL,
    designation_date TEXT,
    legal_basis TEXT,
    vessel_flag TEXT,
    vessel_type TEXT,
    first_seen_snapshot_date TEXT NOT NULL,
    last_seen_snapshot_date TEXT NOT NULL,
    delisted_date TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

-- Entity detail child tables (OFAC entity-detail follow-up, 2026-08-26) —
-- one-to-many off ofac_designations.ofac_uid, capturing data the Advanced
-- XML already publishes per entity that the original ofac_designations
-- parse didn't extract (only the primary alias became entity_name, and
-- addresses/ID documents weren't touched at all). REPLACE-ALL ON EVERY
-- FETCH, not append-only, not diffed row-by-row: these represent "OFAC's
-- current claim about this entity" the same way entity_name/program_tags
-- do, not a history of when an alias was added — every daily fetch deletes
-- and re-inserts all three tables' rows for every ofac_uid present in that
-- day's pull (see db.replace_ofac_entity_detail). No FOREIGN KEY constraint
-- enforcement (this codebase's sqlite3 connections don't turn on
-- PRAGMA foreign_keys — same as every other table here), the REFERENCES
-- clause is documentation of intent only.
--
-- ofac_aliases: confirmed live (2026-08-26) that OFAC's own Advanced XML
-- carries every alias per entity (Profile/Identity/Alias, each with its own
-- DocumentedName), not just the one this app already picks as entity_name
-- (the Primary="true" alias, or the first one present) — see main.py's
-- _ofac_parse_aliases. alias_type is AliasTypeValues' own label (A.K.A. /
-- F.K.A. / N.K.A. / "Name" for the primary), confirmed live these 4 are the
-- only values that exist in this data.
CREATE TABLE IF NOT EXISTS ofac_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ofac_uid TEXT NOT NULL,
    name TEXT NOT NULL,
    is_primary INTEGER NOT NULL DEFAULT 0,
    alias_type TEXT,
    FOREIGN KEY (ofac_uid) REFERENCES ofac_designations(ofac_uid)
);

-- ofac_addresses: confirmed live that address data lives in a SEPARATE
-- top-level Locations section (not nested under DistinctParty the way
-- vessel Feature detail is), reached via a Profile's own Feature/
-- FeatureVersion/FeatureVersionReference chain (FeatureTypeID=25,
-- "Location" — the same feature type this app's vessel-flag parsing
-- already walks past for other FeatureTypeIDs). Each Location's address
-- parts are typed (LocPartTypeID -> ADDRESS1/ADDRESS2/ADDRESS3/CITY/
-- STATE-PROVINCE/POSTAL CODE, a ReferenceValueSets lookup) rather than
-- fixed XML field names, and country is a separate CountryID ->
-- CountryValues join — see main.py's _ofac_parse_locations. Any part an
-- entity's real address doesn't have (most addresses are partial —
-- country-only is common) is NULL, per nulls-over-zeros, never an empty
-- string standing in for "not present."
CREATE TABLE IF NOT EXISTS ofac_addresses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ofac_uid TEXT NOT NULL,
    address1 TEXT,
    address2 TEXT,
    address3 TEXT,
    city TEXT,
    state_province TEXT,
    postal_code TEXT,
    country TEXT,
    FOREIGN KEY (ofac_uid) REFERENCES ofac_designations(ofac_uid)
);

-- ofac_id_documents: confirmed live (2026-08-26, a real correction to an
-- initial wrong assumption during planning) that ID documents are NOT
-- reached primarily via Location at all — IDRegDocument is its own
-- top-level section (22,667 real elements in a full SDN Advanced pull,
-- vs. only 183 IDRegDocumentReference elements living inside Locations),
-- and each IDRegDocument carries its own IdentityID attribute, a DIRECT
-- join back to Profile/Identity/@ID (confirmed live: IDRegDocument
-- IdentityID=6746 resolves to a real Identity 6746 under Profile
-- FixedRef=15002, entity FLORES APODACA). The Location-mediated path (183
-- instances) is real but a small minority, likely address-attached
-- documents rather than person-attached ones — main.py's
-- _ofac_parse_id_documents captures BOTH paths (IdentityID-direct as the
-- primary join, plus any Location-mediated references not already covered)
-- rather than assuming only one exists, since guessing wrong here would
-- silently drop real documents with no visible error, the same class of
-- bug as this feature's earlier namespace/entity_type misses. id_type is
-- IDRegDocTypeValues' own label (Passport, SSN, Cedula No., Driver's
-- License No., etc.); issuing_country resolves IssuedBy-CountryID via the
-- same CountryValues join addresses use.
CREATE TABLE IF NOT EXISTS ofac_id_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ofac_uid TEXT NOT NULL,
    id_type TEXT,
    id_number TEXT,
    issuing_country TEXT,
    FOREIGN KEY (ofac_uid) REFERENCES ofac_designations(ofac_uid)
);

-- Monthly Treasury Statement topline (fed-spend-spec.md Story #1) —
-- outlays, receipts, deficit/surplus (Table 1: Summary of Receipts,
-- Outlays, and the Deficit/Surplus of the U.S. Government), plus interest
-- on the public debt (Table 5: Outlays of the U.S. Government, the
-- "Total--Interest on the Public Debt" row) from fiscaldata.treasury.gov's
-- public API, no key required. MTS republishes every month's whole fiscal
-- year on each release, so this is upsert keyed by (year, month), not
-- append-only — same reasoning as census_trade (a later publication's
-- restated figure for an already-persisted month is the more current one).
-- Nulls over zeros for a month whose interest figure hasn't been
-- correlated (Table 1 and Table 5 are fetched/matched independently).
CREATE TABLE IF NOT EXISTS treasury_outlays (
    year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    receipts_usd REAL,
    outlays_usd REAL,
    deficit_usd REAL,
    interest_usd REAL,
    fetched_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (year, month)
);

-- Monthly Treasury Statement, per-department/agency breakdown of outlays
-- (fed-spend-spec.md Story #0's Tier 2, MTS Table 5). One row per real
-- (year, month, agency) — agency is the level-1 department/agency header's
-- own classification_desc (e.g. "Department of Defense--Military Programs",
-- "Social Security Administration"), a stable 29-entry list confirmed live
-- across 2015 and 2026 publications. outlay_usd is that department's own
-- "Total--<agency>" child row for the month, NOT the sum of its own
-- sub-programs computed client-side — Treasury's own reported total.
-- Same upsert-on-restatement reasoning as treasury_outlays.
CREATE TABLE IF NOT EXISTS treasury_outlays_by_agency (
    year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    agency TEXT NOT NULL,
    outlay_usd REAL,
    fetched_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (year, month, agency)
);

-- Treasury auction results (Treasuries-picture expansion) — fiscaldata.
-- treasury.gov's v1/accounting/od/auctions_query API, same host/no-key
-- posture as treasury_outlays/treasury_outlays_by_agency but a genuinely
-- different table shape (per-security-per-auction, not per-month). Upsert
-- keyed by (cusip, auction_date), NOT append-only — a real record's
-- lifecycle spans two fetches: it first appears at announcement with every
-- result field NULL (confirmed live), then the same row gets its results
-- filled in once the auction settles a few days later. This is neither
-- "never revises" (append-only's use case) nor pure current-state
-- (ui_settings' use case) — it's one record completed over time, so upsert
-- is the correct fit; a later fetch's non-null fields overwrite the
-- earlier fetch's nulls, and once real values land they don't get revised
-- again. Nulls over zeros throughout — an unsettled field stays NULL, per
-- the standing convention, never a fabricated 0.
CREATE TABLE IF NOT EXISTS treasury_auctions (
    cusip TEXT NOT NULL,
    auction_date TEXT NOT NULL,
    security_type TEXT,
    security_term TEXT,
    issue_date TEXT,
    maturity_date TEXT,
    high_yield REAL,
    high_discnt_rate REAL,
    high_investment_rate REAL,
    bid_to_cover_ratio REAL,
    offering_amt REAL,
    total_tendered REAL,
    total_accepted REAL,
    indirect_bidder_tendered REAL,
    indirect_bidder_accepted REAL,
    direct_bidder_tendered REAL,
    direct_bidder_accepted REAL,
    primary_dealer_tendered REAL,
    primary_dealer_accepted REAL,
    soma_tendered REAL,
    soma_accepted REAL,
    soma_holdings REAL,
    fetched_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (cusip, auction_date)
);

-- Front-month vs. next-month COMEX futures settlement spread (Squeeze
-- Context Story #1, see squeeze-context-spec.md). Sourced from Yahoo
-- Finance's chart API against real deferred-month contract symbols (e.g.
-- SIU26.CMX), resolved daily via a hand-maintained active-delivery-months
-- list per metal + delivery_behavior.last_trade_day for rollover timing —
-- see main.py's _resolve_front_next_contracts. curve_spread_pct is NULL
-- (not 0) on any day either leg has no real price, per the standing
-- nulls-over-zeros convention.
CREATE TABLE IF NOT EXISTS futures_curve_spread (
    metal TEXT NOT NULL,
    date TEXT NOT NULL,
    front_month_symbol TEXT,
    front_month_price REAL,
    next_month_symbol TEXT,
    next_month_price REAL,
    curve_spread_pct REAL,
    fetched_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (metal, date)
);

-- Hand-maintained historical squeeze/dislocation case log (Squeeze Context
-- Story #3). Flat reference data, not a fetched table — no upstream source,
-- rows are entered by hand/script. curve_reading_snapshot is nullable since
-- curve spread backfill for cases predating this feature's ingestion start
-- is best-effort, not guaranteed.
CREATE TABLE IF NOT EXISTS squeeze_case_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_name TEXT NOT NULL,
    metal TEXT NOT NULL,
    date_range_start TEXT NOT NULL,
    date_range_end TEXT NOT NULL,
    cot_reading_snapshot TEXT,
    curve_reading_snapshot TEXT,
    mechanism_tag TEXT,
    outcome_notes TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS event_calendar (
    event_id TEXT PRIMARY KEY,
    event_name TEXT NOT NULL,
    event_type TEXT NOT NULL,
    scheduled_time TEXT NOT NULL,
    consensus_value REAL,
    actual_value REAL,
    surprise_delta REAL,
    source_url TEXT,
    source_tier TEXT
);

CREATE TABLE IF NOT EXISTS macro_price_reaction (
    event_id TEXT NOT NULL,
    metal TEXT NOT NULL,
    window TEXT NOT NULL,
    price REAL,
    price_delta_pct REAL,
    surprise_magnitude REAL,
    PRIMARY KEY (event_id, metal, window)
);

CREATE TABLE IF NOT EXISTS cot_silver (
    report_date TEXT PRIMARY KEY,
    noncomm_long REAL,
    noncomm_short REAL,
    open_interest REAL,
    net_long REAL,
    net_long_pct_oi REAL,
    fetched_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS cot_gold (
    report_date TEXT PRIMARY KEY,
    noncomm_long REAL,
    noncomm_short REAL,
    open_interest REAL,
    net_long REAL,
    net_long_pct_oi REAL,
    fetched_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    ran_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_health (
    source_key          TEXT PRIMARY KEY,
    last_attempt_at     TEXT,
    last_attempt_status TEXT,
    last_success_at     TEXT,
    last_error          TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS interval_overrides (
    source_key       TEXT PRIMARY KEY,
    interval_seconds INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS cot_disaggregated (
    report_date TEXT NOT NULL,
    metal TEXT NOT NULL,
    category TEXT NOT NULL,
    long REAL,
    short REAL,
    spreading REAL,
    open_interest REAL,
    PRIMARY KEY (report_date, metal, category)
);

CREATE TABLE IF NOT EXISTS forexfactory_calendar (
    week_key TEXT NOT NULL,
    title TEXT NOT NULL,
    country TEXT NOT NULL,
    event_date TEXT NOT NULL,
    impact TEXT,
    forecast TEXT,
    previous TEXT,
    PRIMARY KEY (week_key, title, country, event_date)
);

CREATE TABLE IF NOT EXISTS research_sessions (
    session_id TEXT PRIMARY KEY,
    claim_text TEXT NOT NULL,
    source_url TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    user_read TEXT,
    memory_mode TEXT NOT NULL DEFAULT 'accumulating',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS research_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    backend TEXT,
    model TEXT,
    persona TEXT,
    context_blocks TEXT,
    memory_mode TEXT,
    memory_changed INTEGER NOT NULL DEFAULT 0,
    assembled_prompt TEXT
);

CREATE TABLE IF NOT EXISTS research_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    claim_text TEXT NOT NULL,
    source_url TEXT,
    user_read TEXT NOT NULL,
    dismissed_at TEXT NOT NULL,
    dismiss_reason TEXT NOT NULL DEFAULT '',
    validation_status TEXT
);

CREATE TABLE IF NOT EXISTS ui_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    pinned_section TEXT,
    refresh_enabled INTEGER
);

-- Money Management tab (money-management-spec.md Story #2). FDIC BankFind
-- institutions, full history (active + inactive — ~27.8k rows confirmed live
-- 2026-09-23). Upsert keyed on FDIC's own CERT number, since FDIC revises and
-- re-labels institution records. fed_district is FDIC's native FED field
-- ("01".."12" upstream, stored as INTEGER); NULL when absent, never 0.
-- Fed membership is NOT stored — derived at read time from charter_class
-- (BKCLASS: N = national, always a member; SM = state member).
-- total_assets_k/deposits_k/equity_k are FDIC's native thousands of USD from
-- the institution's latest Call Report (financials_as_of) — for an inactive
-- institution that's its LAST filing, not a current figure.
CREATE TABLE IF NOT EXISTS bank_registry (
    cert INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    fed_rssd TEXT,
    charter_class TEXT,
    regulator TEXT,
    fed_district INTEGER,
    holding_company TEXT,
    holding_company_rssd TEXT,
    city TEXT,
    state TEXT,
    active INTEGER NOT NULL,
    inactive_date TEXT,
    total_assets_k REAL,
    deposits_k REAL,
    equity_k REAL,
    financials_as_of TEXT,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bank_registry_name ON bank_registry (name);

-- Quarterly Call Report history per bank (FDIC BankFind /financials), 2002
-- onward — the start of FRED's per-Reserve-Bank H.4.1 series, so every
-- quarter here has Fed balance-sheet data to compare against. fed_district
-- is the district AS OF THAT QUARTER (FDIC reports it per filing; banks do
-- move — Citibank went NY -> Minneapolis), never back-filled from today's.
-- Upsert: FDIC amends Call Reports. Thousands of USD, FDIC native.
CREATE TABLE IF NOT EXISTS bank_financials (
    cert INTEGER NOT NULL,
    repdte TEXT NOT NULL,
    fed_district INTEGER,
    total_assets_k REAL,
    deposits_k REAL,
    equity_k REAL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (cert, repdte)
);
-- Covering index: per-quarter district/national sums and ranks never touch the table.
CREATE INDEX IF NOT EXISTS idx_bank_financials_q_d_a ON bank_financials (repdte, fed_district, total_assets_k);

-- Money Management governance reference data (Story #1) — loaded
-- idempotently from seed_data/fed_governance.json (replace-all on every
-- load; the seed file is the record, these tables are its queryable copy).
-- FOMC rotation is NOT stored — computed at read time from the seed's
-- rotation groups (backend/fed_structure.py).
CREATE TABLE IF NOT EXISTS fed_board (
    name TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    board_term_end TEXT,
    role_term_end TEXT,
    bio_slug TEXT,
    sort_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS fed_reserve_banks (
    district INTEGER PRIMARY KEY,
    city TEXT NOT NULL,
    president TEXT,
    president_title TEXT,
    verified INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS fed_governance_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    reviewed_as_of TEXT,
    review_notes TEXT,
    rotation_json TEXT,
    loaded_at TEXT
);

-- Fed Operational Flow (more-fed-spec.md, Money Management Story #5a).
-- NY Fed Markets Data API's repo/reverse-repo operations — a TEMPORARY
-- liquidity operation (same-day- or term-reversing), never changes SOMA's
-- size or the balance sheet total, structurally different from an outright
-- purchase/sale (see fed_soma_transactions below). Append-only: a published
-- operation result is a historical fact NY Fed never revises, same category
-- as CFTC's CoT reports. operation_id is a real NY Fed-issued unique string
-- (confirmed live, e.g. "RP 092526 25") shared across both repo and reverse
-- repo rows, so it alone is PK — no composite-key collision risk.
CREATE TABLE IF NOT EXISTS fed_repo_operations (
    operation_id TEXT PRIMARY KEY,
    operation_date TEXT NOT NULL,
    operation_type TEXT NOT NULL,
    term TEXT,
    term_calendar_days INTEGER,
    settlement_date TEXT,
    maturity_date TEXT,
    total_amt_submitted REAL,
    total_amt_accepted REAL,
    award_rate REAL,
    offering_rate REAL,
    fetched_at TEXT DEFAULT (datetime('now'))
);

-- NY Fed Markets Data API's Treasury Securities / Agency MBS (AMBS)
-- outright purchase/sale operations — the PERMANENT operations that
-- actually grow/shrink SOMA, and by extension WALCL (unlike
-- fed_repo_operations above). Append-only, same reasoning. security_type
-- distinguishes the "treasury" vs "ambs" endpoint family (their real field
-- names differ — confirmed live: treasury uses totalParAmtAccepted, ambs
-- uses totalAmtAcceptedPar — so total_amt_accepted below is normalized at
-- persist time, not a shared upstream field name). detail_json carries the
-- per-CUSIP/security breakdown verbatim (treasury's `details` array) rather
-- than fully normalizing it in v1, per the spec's explicit "don't
-- over-engineer the first cut" call (same move program_tags took in OFAC).
CREATE TABLE IF NOT EXISTS fed_soma_transactions (
    operation_id TEXT PRIMARY KEY,
    operation_date TEXT NOT NULL,
    security_type TEXT NOT NULL,
    operation_type TEXT,
    direction TEXT,
    settlement_date TEXT,
    total_amt_submitted REAL,
    total_amt_accepted REAL,
    detail_json TEXT,
    fetched_at TEXT DEFAULT (datetime('now'))
);

-- NY Fed's own published SOMA total-holdings snapshot
-- (markets.newyorkfed.org/api/soma/summary.json), weekly, real history back
-- to 2003-07-09. This is the AUTHORITATIVE "how much has the Fed created
-- and is currently holding" level — sourced directly, not derived from
-- fed_soma_transactions' operation log. A real, confirmed discrepancy
-- exists between the two: summing fed_soma_transactions' purchases minus
-- sales overstates real net growth by roughly 2x (confirmed live: ~$10.5T
-- derived vs. this table's real ~$5.6T growth since 2007), because a
-- maturing security rolls off SOMA silently — it's never recorded as a
-- "sale" in the operations log — so routine reinvestment purchases (buying
-- a replacement for something that just matured) are indistinguishable
-- from genuine new-money QE purchases in that data. This table exists
-- specifically so the UI can show the real number and flag that gap,
-- rather than either hiding it or manufacturing a corrected-but-invented
-- figure. Upsert (not append-only) — asOfDate rows can in principle be
-- revised by NY Fed, and a re-fetch of the same range should always leave
-- the latest real value in place.
CREATE TABLE IF NOT EXISTS fed_soma_holdings (
    as_of_date TEXT PRIMARY KEY,
    total REAL,
    bills REAL,
    notesbonds REAL,
    tips REAL,
    tips_inflation_compensation REAL,
    frn REAL,
    mbs REAL,
    cmbs REAL,
    agencies REAL,
    fetched_at TEXT DEFAULT (datetime('now'))
);

-- Trading Simulator (margin-simulator-spec.md Story #5). COMEX silver
-- futures margin requirements, loaded replace-all from the hand-maintained
-- seed_data/futures_margins.json (same "seed file is the record, table is
-- its queryable copy" shape as fed_board). There is no automated source:
-- cmegroup.com refuses automated requests (403, confirmed 2026-10-02) and
-- its terms prohibit it. Since 2026-01-13 CME sets metals margins as a
-- percent of contract value (basis='pct_notional'), so *_pct carry the
-- figure and *_usd stay NULL; a row predating that switch would be
-- basis='usd' with the reverse. Every field CME/the cited source didn't
-- state is NULL, never guessed.
CREATE TABLE IF NOT EXISTS futures_margin_requirements (
    contract TEXT NOT NULL,
    effective_date TEXT NOT NULL,
    basis TEXT NOT NULL,
    initial_pct REAL,
    maintenance_pct REAL,
    initial_margin_usd REAL,
    maintenance_margin_usd REAL,
    source_note TEXT,
    source_url TEXT,
    loaded_at TEXT,
    PRIMARY KEY (contract, effective_date)
);

-- Trading Simulator saved setups (margin-simulator-spec.md Story #4). Pure
-- user CRUD, no upstream. JSON columns are json.dumps'd at the db.py
-- boundary (same convention as ofac_designations.program_tags).
-- margin_rate_used records the rate the simulation ran with, including
-- whether it was the seeded figure or one the user typed in.
CREATE TABLE IF NOT EXISTS margin_sim_scenario (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_name TEXT NOT NULL,
    contract TEXT NOT NULL,
    participants TEXT NOT NULL,
    margin_rate_used TEXT,
    price_source_type TEXT NOT NULL,
    price_source_params TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # WAL mode: journal_mode is persisted in the DB file itself once set, but
    # this PRAGMA is cheap/idempotent, so setting it on every connection keeps
    # a fresh DB (or one created before this line existed) covered too.
    # Required now that api and collector are separate processes writing to
    # the same file concurrently (api-split-implementation-plan.md Story 2.3)
    # — WAL allows one writer + many concurrent readers, unlike the default
    # rollback-journal mode's whole-file write lock.
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.executescript(DDL)
        # CREATE TABLE IF NOT EXISTS doesn't retroactively add columns to an
        # already-existing table — source_tier was added to event_calendar
        # after that table was already deployed, so a plain ALTER TABLE
        # (guarded, since SQLite has no ADD COLUMN IF NOT EXISTS) is needed
        # for databases created before this column existed. No-op on a
        # fresh DB, where the DDL above already includes the column.
        try:
            conn.execute("ALTER TABLE event_calendar ADD COLUMN source_tier TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists
        # research_session_id: set only when source_tier = "discovered" (a
        # promoted research session), NULL for government-seeded events —
        # the backlink from a promoted catalyst to the session that produced it.
        try:
            conn.execute("ALTER TABLE event_calendar ADD COLUMN research_session_id TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists
        # direction: expected market direction of a promoted catalyst (e.g.
        # "bullish"/"bearish" for silver/gold), distinct from a research
        # session's own user_read (credibility of the claim, not the
        # catalyst's expected price effect). Always NULL for government-seeded
        # events.
        try:
            conn.execute("ALTER TABLE event_calendar ADD COLUMN direction TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists
        # Research Pane rebuild (catcor-events-spec.md) — memory_mode tracks
        # a session's current Stateless/Accumulating setting so the UI can
        # default the toggle to wherever it was last left, rather than
        # always resetting to one fixed value.
        try:
            conn.execute(
                "ALTER TABLE research_sessions ADD COLUMN memory_mode TEXT NOT NULL DEFAULT 'accumulating'"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        # research_messages: new per-turn metadata, split across user-row vs
        # assistant-row fields (a "turn" is a user/assistant row pair, same
        # as before this change) — see catcor_research.py's send_message for
        # which role writes which column.
        for stmt in (
            "ALTER TABLE research_messages ADD COLUMN backend TEXT",
            "ALTER TABLE research_messages ADD COLUMN model TEXT",
            "ALTER TABLE research_messages ADD COLUMN persona TEXT",
            "ALTER TABLE research_messages ADD COLUMN context_blocks TEXT",
            "ALTER TABLE research_messages ADD COLUMN memory_mode TEXT",
            "ALTER TABLE research_messages ADD COLUMN memory_changed INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE research_messages ADD COLUMN assembled_prompt TEXT",
        ):
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass  # column already exists
        # research_log: dismissal reason, required by dismiss_research_session
        # going forward but backfilled empty for any pre-existing rows.
        try:
            conn.execute(
                "ALTER TABLE research_log ADD COLUMN dismiss_reason TEXT NOT NULL DEFAULT ''"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        # settlement_price: high/low, added for the Paper Games leverage
        # chart's day-range price series — Yahoo's daily chart-API response
        # already carries these fields (see yahoo_prices.fetch_yahoo_bars),
        # previously discarded. NULL for any instrument with no real
        # intraday-range concept (LBMA fix, ETF/weekly closes — a single
        # fixed print per period, never a range).
        for stmt in (
            "ALTER TABLE settlement_price ADD COLUMN high REAL",
            "ALTER TABLE settlement_price ADD COLUMN low REAL",
        ):
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass  # column already exists
        # refresh_enabled: whether the interval-triggered scheduler tier
        # runs at all, persisted so the user's choice survives a restart
        # (previously in-memory-only, _refresh_settings, which silently
        # reset to the hardcoded default on every reboot). NULL means
        # "never set" — main.py falls back to True (its own hardcoded
        # default) rather than treating NULL as False, same as
        # get_pinned_section()'s None-means-unset convention below.
        try:
            conn.execute("ALTER TABLE ui_settings ADD COLUMN refresh_enabled INTEGER")
        except sqlite3.OperationalError:
            pass  # column already exists
        # ofac_designations: legal_basis, added for the OFAC tab's
        # search/group-by UI pass (2026-08-27) — a real, mostly-populated
        # (confirmed live: ~92% resolve to something real, not the
        # dictionary's own "Unknown" placeholder) human-readable legal
        # authority string per designation (e.g. "Executive Order 14024
        # (Russia)"), sourced from the same EntryEvent designation_date
        # already comes from. NOT the same thing as a per-program
        # description page — OFAC's own LegalBasis->SanctionsProgram link is
        # confirmed broken in their data (every LegalBasis row points at
        # SanctionsProgramID=1, "Unknown," regardless of its real subject),
        # so this is the closest real substitute: per-designation context,
        # not a standalone program reference.
        try:
            conn.execute("ALTER TABLE ofac_designations ADD COLUMN legal_basis TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists
        # bank_registry size fields (Money Management district drilldown,
        # 2026-09-23) — added after the table first shipped.
        for stmt in (
            "ALTER TABLE bank_registry ADD COLUMN total_assets_k REAL",
            "ALTER TABLE bank_registry ADD COLUMN deposits_k REAL",
            "ALTER TABLE bank_registry ADD COLUMN equity_k REAL",
            "ALTER TABLE bank_registry ADD COLUMN financials_as_of TEXT",
        ):
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass  # column already exists


def upsert_aggregate_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO inventory_aggregate
               (date, total, registered, eligible, reg_eligible_ratio)
               VALUES (:date, :total, :registered, :eligible, :reg_eligible_ratio)""",
            rows,
        )


def upsert_depository_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO inventory_depository
               (date, depository, registered, eligible, total,
                prev_registered, prev_eligible, prev_total)
               VALUES (:date, :depository, :registered, :eligible, :total,
                       :prev_registered, :prev_eligible, :prev_total)""",
            rows,
        )


def upsert_gold_aggregate_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO gold_inventory_aggregate
               (date, total, registered, eligible, reg_eligible_ratio)
               VALUES (:date, :total, :registered, :eligible, :reg_eligible_ratio)""",
            rows,
        )


def upsert_gold_depository_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO gold_inventory_depository
               (date, depository, registered, eligible, total,
                prev_registered, prev_eligible, prev_total)
               VALUES (:date, :depository, :registered, :eligible, :total,
                       :prev_registered, :prev_eligible, :prev_total)""",
            rows,
        )


_VAULT_FLOW_SIDES = (("reg", "registered"), ("elig", "eligible"), ("total", "total"))
_VAULT_FLOW_FIELDS = ("prev", "received", "withdrawn", "net", "adjustment", "today")
_VAULT_FLOW_UPSTREAM = {
    "prev": "previous", "received": "received", "withdrawn": "withdrawn",
    "net": "netChange", "adjustment": "adjustment", "today": "today",
}
VAULT_FLOW_COLS = ["metal", "depository", "report_date", "activity_date"] + [
    f"{p}_{f}" for p, _ in _VAULT_FLOW_SIDES for f in _VAULT_FLOW_FIELDS
]


def upsert_vault_flow_rows(rows: list[dict]):
    """Upsert per-vault line items (received/withdrawn/adjustment). Upsert, not
    append-only: the same report_date is re-fetched every cycle and the
    upstream may revise it. Past dates are never touched again because the
    endpoint only ever serves the latest report."""
    if not rows:
        return
    cols = ", ".join(VAULT_FLOW_COLS)
    params = ", ".join(f":{c}" for c in VAULT_FLOW_COLS)
    with get_conn() as conn:
        conn.executemany(
            f"INSERT OR REPLACE INTO comex_vault_flow ({cols}) VALUES ({params})", rows
        )


def get_vault_flow(metal: str, since: str | None = None, depository: str | None = None) -> list[dict]:
    q = f"SELECT {', '.join(VAULT_FLOW_COLS)} FROM comex_vault_flow WHERE metal = ?"
    args: list = [metal]
    if since:
        q += " AND report_date >= ?"
        args.append(since)
    if depository:
        q += " AND depository = ?"
        args.append(depository)
    q += " ORDER BY report_date, depository"
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def replace_comex_depository_reference(depositories: list[dict], events: list[dict]):
    """Replace-all load of the hand-maintained vault reference seed (same shape
    as futures_margin_requirements: the seed file is the record)."""
    import json as _json
    with get_conn() as conn:
        for t in ("comex_depository", "comex_depository_facility", "comex_depository_event"):
            conn.execute(f"DELETE FROM {t}")
        for d in depositories:
            conn.execute(
                """INSERT INTO comex_depository (depository_name, display_name, operator,
                   parent_company, parent_confidence, metals_approved, approval_notes)
                   VALUES (?,?,?,?,?,?,?)""",
                (d["depository_name"], d.get("display_name"), d.get("operator"),
                 d.get("parent_company"), d.get("parent_confidence"),
                 _json.dumps(d["metals_approved"]) if d.get("metals_approved") is not None else None,
                 d.get("approval_notes")),
            )
            for f in d.get("facilities", []):
                conn.execute(
                    """INSERT INTO comex_depository_facility (depository_name, address, city, state,
                       lat, lon, coord_precision, address_source, address_confidence, note,
                       image_url, image_license, image_attribution)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (d["depository_name"], f.get("address"), f.get("city"), f.get("state"),
                     f.get("lat"), f.get("lon"), f.get("coord_precision"), f.get("address_source"),
                     f.get("address_confidence"), f.get("note"), f.get("image_url"),
                     f.get("image_license"), f.get("image_attribution")),
                )
        for e in events:
            conn.execute(
                """INSERT INTO comex_depository_event (depository_name, event_date, date_precision,
                   title, summary, confidence, sources) VALUES (?,?,?,?,?,?,?)""",
                (e.get("depository_name"), e.get("event_date"), e.get("date_precision"),
                 e["title"], e.get("summary"), e["confidence"], _json.dumps(e.get("sources", []))),
            )


def get_comex_depository_reference() -> dict:
    import json as _json
    with get_conn() as conn:
        deps = [dict(r) for r in conn.execute("SELECT * FROM comex_depository ORDER BY display_name").fetchall()]
        facs = [dict(r) for r in conn.execute("SELECT * FROM comex_depository_facility ORDER BY id").fetchall()]
        evs = [dict(r) for r in conn.execute(
            "SELECT * FROM comex_depository_event ORDER BY (event_date IS NULL), event_date, id").fetchall()]
    for d in deps:
        d["metals_approved"] = _json.loads(d["metals_approved"]) if d["metals_approved"] else None
    for e in evs:
        e["sources"] = _json.loads(e["sources"]) if e["sources"] else []
    return {"depositories": deps, "facilities": facs, "events": evs}


def get_gold_aggregate_history(limit: int | None = None) -> list[dict]:
    with get_conn() as conn:
        q = "SELECT date, total, registered, eligible, reg_eligible_ratio FROM gold_inventory_aggregate ORDER BY date"
        if limit:
            q += f" DESC LIMIT {limit}"
        rows = conn.execute(q).fetchall()
        result = [dict(r) for r in rows]
        if limit:
            result.reverse()
        return result


def count_gold_aggregate() -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM gold_inventory_aggregate").fetchone()[0]


def upsert_gold_volume_oi_row(row: dict):
    with get_conn() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO gold_volume_oi
               (date, open_interest, volume, paper_leverage)
               VALUES (:date, :open_interest, :volume, :paper_leverage)""",
            row,
        )


def upsert_shfe_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO shfe_inventory (date, total_kg, total_oz)
               VALUES (:date, :total_kg, :total_oz)""",
            rows,
        )


def get_shfe_history() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT date, total_kg, total_oz FROM shfe_inventory ORDER BY date"
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_shfe_gold_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO shfe_gold_inventory (date, total_kg, total_oz)
               VALUES (:date, :total_kg, :total_oz)""",
            rows,
        )


def get_shfe_gold_history() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT date, total_kg, total_oz FROM shfe_gold_inventory ORDER BY date"
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_volume_oi_row(row: dict):
    with get_conn() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO volume_oi
               (date, open_interest, volume, paper_leverage)
               VALUES (:date, :open_interest, :volume, :paper_leverage)""",
            row,
        )


def get_aggregate_history(limit: int | None = None) -> list[dict]:
    with get_conn() as conn:
        q = "SELECT date, total, registered, eligible, reg_eligible_ratio FROM inventory_aggregate ORDER BY date"
        if limit:
            q += f" DESC LIMIT {limit}"
        rows = conn.execute(q).fetchall()
        result = [dict(r) for r in rows]
        if limit:
            result.reverse()
        return result


def has_date_aggregate(date: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM inventory_aggregate WHERE date = ?", (date,)
        ).fetchone()
        return row is not None


def count_aggregate() -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM inventory_aggregate").fetchone()[0]


def upsert_fred_observations(series_id: str, rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO fred_observations (series_id, date, value)
               VALUES (?, ?, ?)""",
            [(series_id, r["date"], r["value"]) for r in rows],
        )


def get_latest_depositories() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, depository, registered, eligible, total,
                      prev_registered, prev_eligible, prev_total
               FROM inventory_depository
               WHERE date = (SELECT MAX(date) FROM inventory_depository)"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_depositories_on_date(date: str) -> list[dict]:
    """Per-depository snapshot for an exact persisted date, or [] if none was
    ever persisted for it (inventory_depository only accumulates from whenever
    the depositories fetch first ran, no historical backfill)."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, depository, registered, eligible, total,
                      prev_registered, prev_eligible, prev_total
               FROM inventory_depository
               WHERE date = ?""",
            (date,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_latest_gold_depositories() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, depository, registered, eligible, total,
                      prev_registered, prev_eligible, prev_total
               FROM gold_inventory_depository
               WHERE date = (SELECT MAX(date) FROM gold_inventory_depository)"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_gold_depositories_on_date(date: str) -> list[dict]:
    """Mirrors get_depositories_on_date — see that docstring for the same
    accumulates-forward-only/no-backfill caveat."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, depository, registered, eligible, total,
                      prev_registered, prev_eligible, prev_total
               FROM gold_inventory_depository
               WHERE date = ?""",
            (date,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_depository_history() -> list[dict]:
    """Every persisted per-vault row across all dates (not just latest/one date)
    — powers the Per-Vault Snapshot panel's share-of-COMEX-over-time chart.
    Same accumulates-forward-only coverage as get_depositories_on_date (no
    upstream backfill exists for this route)."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, depository, registered, eligible, total
               FROM inventory_depository
               ORDER BY date"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_depository_snapshots_with_prev(metal: str) -> list[dict]:
    """Per-vault daily rows INCLUDING the upstream's own previous-day balances
    (prev_*). Used to derive day-over-day movement for days that predate
    comex_vault_flow's line items."""
    table = "gold_inventory_depository" if metal == "XAU" else "inventory_depository"
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT date, depository, registered, eligible, total,
                       prev_registered, prev_eligible, prev_total
                FROM {table} ORDER BY date"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_gold_depository_history() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, depository, registered, eligible, total
               FROM gold_inventory_depository
               ORDER BY date"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_latest_volume_oi() -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT date, open_interest, volume, paper_leverage FROM volume_oi ORDER BY date DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


def get_latest_gold_volume_oi() -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT date, open_interest, volume, paper_leverage FROM gold_volume_oi ORDER BY date DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


def get_volume_series(metal: str) -> list[dict]:
    """Real daily volume history — metalcharts.org's only field this
    codebase still trusts from volume_oi/gold_volume_oi (see
    _leverage_backfill_from_cot's docstring: open_interest/paper_leverage
    from this table were dropped from every leverage computation after a
    2026-07 investigation confirmed metalcharts.org's OI figure runs
    ~15% below CFTC's real open_interest_all; volume has no CFTC
    equivalent at all, so it's still the only source). Only accumulates
    forward from whenever the slow tier first started polling — no
    historical backfill exists or is possible (metalcharts.org's own
    volume-oi endpoint has no range/date param support, confirmed live)."""
    table = "volume_oi" if metal == "XAG" else "gold_volume_oi"
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT date, volume FROM {table} WHERE volume IS NOT NULL ORDER BY date"
        ).fetchall()
        return [dict(r) for r in rows]


def _leverage_backfill_from_cot(cot_table: str, aggregate_table: str, contract_oz: int) -> list[dict]:
    """Computes the real paper_leverage series from two tables AV already
    ingests for unrelated reasons: cot_{silver,gold}'s weekly open_interest
    (CFTC's own open_interest_all field — total OI across every reportable
    and non-reportable position, real weekly history back to 2011, the
    government's own documented figure for the contract) joined against
    {inventory,gold_inventory}_aggregate's daily registered oz.

    This is now the ONLY source get_leverage_history uses for the OI side
    of the ratio — metalcharts.org's own volume-oi endpoint used to supply
    a second, daily-resolution OI figure for recent dates, stitched in
    ahead of this backfill. That was removed after a real investigation
    (2026-07) found the two sources do NOT measure the same thing: on
    every date checked where both existed, metalcharts.org's openInterest
    ran a stable ~15% below CFTC's open_interest_all for the same contract
    (e.g. 2026-06-30: metalcharts.org 108,964 contracts vs. CFTC's real
    127,000) — not noise, a consistent gap, most plausibly metalcharts.org
    excluding some category CFTC's total includes (spread positions,
    non-reportable small traders — unconfirmed which). Splicing two
    non-equivalent OI numbers together produced a real, visible
    discontinuity in the leverage chart right at the CoT-backfill/real-
    daily-data seam (open interest and the derived ratio both stepped
    sharply at the boundary even though neither underlying input actually
    moved that much week over week) — a data-source bug, not a math bug.
    CFTC-only removes the seam entirely: one source, one weekly-resolution
    series, no boundary to disagree with itself. volume_oi/gold_volume_oi
    still exist and are still fetched, but only for the `volume` figure
    now (a real quantity CFTC doesn't report at all) — their own
    open_interest/paper_leverage columns are no longer populated.

    Real ceiling is set by `registered` specifically, NOT by `total`
    (which does go back to 1992 for both metals) or by CoT's 2011 OI
    coverage — metalcharts.org's registered/eligible split is a real
    upstream gap confirmed live: NULL before 2020-01-02 for silver, NULL
    before 2026-02-17 for gold (gold's registered/eligible breakdown is
    only a few months old upstream; this backfill effectively does
    nothing for gold beyond that). Silver backfills to 2020-01-02, not
    2019 and not CoT's full 2011 range, because that's where registered
    itself actually starts being reported, not a query-side limitation.

    Weekly resolution throughout (CoT's own publish cadence) — the whole
    series, not just an early segment; there is no longer a denser daily
    tail to hand off to."""
    with get_conn() as conn:
        cot_rows = conn.execute(
            f"SELECT report_date AS date, open_interest FROM {cot_table} "
            f"WHERE open_interest IS NOT NULL ORDER BY report_date"
        ).fetchall()
        agg_rows = conn.execute(
            f"SELECT date, registered FROM {aggregate_table} "
            f"WHERE registered IS NOT NULL ORDER BY date"
        ).fetchall()

    agg_dates = [r["date"] for r in agg_rows]
    agg_by_date = {r["date"]: r["registered"] for r in agg_rows}

    out = []
    for r in cot_rows:
        report_date = r["date"]
        oi = r["open_interest"]
        # Registered inventory isn't always reported exactly on a CoT
        # Tuesday (weekends/holidays/gaps) — use the nearest available
        # date on or before it, same "as-of" convention VaultSnapshotPanel
        # already uses for pinned-date lookups.
        idx = bisect_right(agg_dates, report_date) - 1
        if idx < 0:
            continue
        registered = agg_by_date[agg_dates[idx]]
        if not oi or not registered:
            continue
        out.append({
            "date": report_date,
            "open_interest": oi * contract_oz,
            "volume": None,
            "paper_leverage": (oi * contract_oz) / registered,
        })
    return out


def get_leverage_history(metal: str) -> list[dict]:
    """The real paper_leverage series, CFTC-only (see
    _leverage_backfill_from_cot for the full reasoning) — weekly
    resolution throughout, no metalcharts.org OI stitched on top. Each
    row's `volume` is always None here (CFTC's CoT report has no volume
    field); callers that want a same-week volume figure should look it up
    separately from volume_oi/gold_volume_oi (see get_latest_leverage)."""
    if metal == "XAG":
        return _leverage_backfill_from_cot("cot_silver", "inventory_aggregate", SILVER_CONTRACT_OZ)
    return _leverage_backfill_from_cot("cot_gold", "gold_inventory_aggregate", GOLD_CONTRACT_OZ)


def get_latest_leverage(metal: str) -> dict | None:
    """Current paper_leverage reading: CFTC's latest weekly OI ÷ latest
    registered inventory (same computation as get_leverage_history's own
    rows, just the single most recent one) — replaces the old
    get_latest_volume_oi/get_latest_gold_volume_oi as the leverage
    current-value source, per the same CFTC-only fix. `volume` is looked
    up separately from volume_oi/gold_volume_oi's own latest row (still
    metalcharts.org-sourced — CFTC has no volume field at all) since it's
    a real, useful, genuinely-daily figure with no CFTC equivalent; a
    volume reading one or two days older than the OI reading is expected
    and not a bug, since the two now come from sources with different
    natural cadences (weekly CoT vs. metalcharts.org's own daily poll)."""
    history = get_leverage_history(metal)
    if not history:
        return None
    latest = history[-1]
    vol_row = get_latest_volume_oi() if metal == "XAG" else get_latest_gold_volume_oi()
    return {
        "date": latest["date"],
        "open_interest": latest["open_interest"],
        "volume": vol_row["volume"] if vol_row else None,
        "paper_leverage": latest["paper_leverage"],
    }


def upsert_settlement_price_rows(instrument: str, rows: list[dict]):
    """Upsert into settlement_price, keyed (instrument, date, session).
    Each row needs 'date'/'price'/'session' (session defaults to
    price_instruments.SESSION_DAILY if omitted — most instruments only
    ever have one print/day; LBMA gold's 'AM' is the one caller that
    passes it explicitly). 'high'/'low' are optional (only the Yahoo
    daily-close instruments carry them — a single-print instrument like
    LBMA/ETF closes has no range concept, so those rows simply omit the
    keys and persist NULL).

    Diffs against what's already persisted before writing (per
    price-architecture-spec.md's resolution to Q3): a row whose
    price/high/low are all unchanged from the currently-stored values at
    that (date, session) is skipped entirely, so re-fetching a full
    multi-year range on every cadence tick doesn't rewrite years of
    already-correct history — only genuinely new or revised rows hit the
    upsert."""
    if not rows:
        return
    with get_conn() as conn:
        existing = {
            (r["date"], r["session"]): (r["price"], r["high"], r["low"])
            for r in conn.execute(
                "SELECT date, session, price, high, low FROM settlement_price WHERE instrument = ?",
                (instrument,),
            ).fetchall()
        }
        to_write = []
        for row in rows:
            session = row.get("session", SESSION_DAILY)
            high = row.get("high")
            low = row.get("low")
            key = (row["date"], session)
            if existing.get(key) == (row["price"], high, low):
                continue
            to_write.append({
                "instrument": instrument,
                "date": row["date"],
                "session": session,
                "price": row["price"],
                "high": high,
                "low": low,
            })
        if to_write:
            conn.executemany(
                """INSERT INTO settlement_price (instrument, date, session, price, high, low)
                   VALUES (:instrument, :date, :session, :price, :high, :low)
                   ON CONFLICT (instrument, date, session) DO UPDATE SET
                       price = excluded.price,
                       high = excluded.high,
                       low = excluded.low,
                       fetched_at = datetime('now')""",
                to_write,
            )


def get_latest_settlement_price(instrument: str) -> list[dict]:
    """Latest row per session for an instrument (gold LBMA has 'AM' only
    via GoldAPI.io; silver LBMA has 'daily' only) — a list since an
    instrument could in principle carry more than one session."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT instrument, date, session, price FROM settlement_price AS outer_row
               WHERE instrument = ? AND date = (
                   SELECT MAX(date) FROM settlement_price
                   WHERE instrument = outer_row.instrument AND session = outer_row.session
               )""",
            (instrument,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_settlement_price_series(instrument: str, session: str | None = None) -> list[dict]:
    query = "SELECT date, session, price, high, low FROM settlement_price WHERE instrument = ?"
    params: list = [instrument]
    if session is not None:
        query += " AND session = ?"
        params.append(session)
    query += " ORDER BY date"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def get_daily_price_range(metal: str, since: str) -> list[dict]:
    """Real daily high/low/close for a metal since `since` (YYYY-MM-DD),
    for the Paper Games leverage chart's day-range price series — NOT
    tick-resolution (that's spot_price/get_price_backfill's job). Reads
    settlement_price's XAG_YAHOO_DAILY_CLOSE/XAU_YAHOO_DAILY_CLOSE
    instrument, which already carries real Yahoo daily high/low (captured
    by yahoo_prices.fetch_yahoo_bars, persisted by
    _fetch_and_persist_yahoo_daily_close — no separate fetch needed).
    Rows with no real high/low (pre-migration rows fetched before this
    column existed, or a genuinely missing bar) are skipped rather than
    rendered as a zero-width range."""
    instrument = f"{metal}_YAHOO_DAILY_CLOSE"
    rows = get_settlement_price_series(instrument)
    return [
        {"date": r["date"], "close": r["price"], "high": r["high"], "low": r["low"]}
        for r in rows
        if r["date"] >= since and r["high"] is not None and r["low"] is not None
    ]


def get_settlement_price_by_month(instrument: str, session: str = SESSION_DAILY) -> dict[str, float]:
    """{'YYYY-MM': last real price that month} — month-end-style lookup for
    a daily-or-coarser settlement series, computed at read time from
    whatever daily rows exist (replaces the old month-end-resampled
    XAG_CLOSE/XAU_CLOSE fred_observations series, which baked the
    resampling into the write path instead)."""
    rows = get_settlement_price_series(instrument, session=session)
    by_month: dict[str, float] = {}
    for row in rows:
        if row["price"] is None:
            continue
        by_month[row["date"][:7]] = row["price"]  # rows arrive date-ascending, last write wins
    return by_month


def upsert_census_trade_rows(rows: list[dict]):
    """Partial-column upsert (not INSERT OR REPLACE) since Census revises
    only specific value/qty columns for a given period on its annual April
    release, while fetched_at should still refresh to 'now' — mirrors
    upsert_lbma_fix_row's ON CONFLICT DO UPDATE shape."""
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO census_trade
                   (metal, flow, hs_code, cty_code, cty_name, year, month,
                    value_general_usd, value_consumption_usd, qty, qty_unit)
               VALUES (:metal, :flow, :hs_code, :cty_code, :cty_name, :year, :month,
                       :value_general_usd, :value_consumption_usd, :qty, :qty_unit)
               ON CONFLICT (metal, flow, hs_code, cty_code, year, month) DO UPDATE SET
                   cty_name = excluded.cty_name,
                   value_general_usd = excluded.value_general_usd,
                   value_consumption_usd = excluded.value_consumption_usd,
                   qty = excluded.qty,
                   qty_unit = excluded.qty_unit,
                   fetched_at = datetime('now')""",
            rows,
        )


def get_census_trade(metal: str, flow: str | None = None, hs_code: str | None = None) -> list[dict]:
    query = "SELECT * FROM census_trade WHERE metal = ?"
    params: list = [metal]
    if flow is not None:
        query += " AND flow = ?"
        params.append(flow)
    if hs_code is not None:
        query += " AND hs_code = ?"
        params.append(hs_code)
    query += " ORDER BY year, month"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        result = [dict(r) for r in rows]

    spot_instrument = f"{metal}_YAHOO_DAILY_CLOSE"
    spot_by_month = get_settlement_price_by_month(spot_instrument)
    for row in result:
        month_key = f"{row['year']:04d}-{row['month']:02d}"
        spot = spot_by_month.get(month_key)
        if spot and row["value_general_usd"] is not None:
            row["implied_qty_oz"] = round(row["value_general_usd"] / spot, 4)
        else:
            row["implied_qty_oz"] = None
    return result


def diff_and_persist_ofac_designations(current_entries: list[dict], snapshot_date: str) -> dict:
    """The real ingestion logic for sanctionsTimeline-spec.md Story #1 —
    diffs today's freshly-parsed full OFAC pull against what's already
    persisted, using ofac_uid as the stable join key (never name matching,
    per the spec — OFAC entries carry many aliases/transliterations and get
    reformatted without the underlying entity changing).

    current_entries: list of dicts shaped like
        {"ofac_uid", "entity_name", "entity_type", "program_tags" (list),
         "list_source", "designation_date" (a real date since the switch to
         parsing sdn_advanced.xml/cons_advanced.xml — see main.py's
         _parse_ofac_advanced_xml — though still nullable in principle),
         "legal_basis" (a real, mostly-populated human-readable legal
         authority string, e.g. "Executive Order 14024 (Russia)" — same
         EntryEvent designation_date comes from; None when the source
         resolves to its own "Unknown" placeholder, per nulls-over-zeros),
         "vessel_flag", "vessel_type"}
    snapshot_date: today's date (YYYY-MM-DD), used as first/last_seen for
    genuinely new rows and as the delisted_date for anything dropped.

    Three disjoint outcomes, computed via set arithmetic on ofac_uid rather
    than a per-row SQL NOT IN (cheap in Python even at ~19k+ entities,
    avoids repeating a large NOT IN scan):
      - uid not currently persisted (or persisted but already delisted) ->
        new row inserted, first_seen = last_seen = snapshot_date,
        delisted_date cleared (covers the "relisted after a delisting"
        case too — the spec is silent on this, but treating a uid's
        reappearance as equivalent to a fresh new listing is the more
        honest read than leaving a stale delisted_date on a currently-
        listed entity).
      - uid currently persisted and NOT delisted, still present today ->
        last_seen_snapshot_date bumps to snapshot_date (existence-diffing,
        per spec — OFAC republishes its whole list every pull, not a
        delta). designation_date IS additionally backfilled here if the
        persisted row's value is NULL and today's pull has a real one —
        this is NOT the content-diffing the spec warns against (which was
        about not overwriting a real value with a different, possibly-
        stale one on every re-seen entity); it's filling in data this
        table was missing entirely under the original plain-XML parse,
        a one-time-per-row backfill that converges to "every row has its
        real date" rather than staying permanently NULL just because the
        row happened to already exist before the richer source was wired
        up. entity_name/program_tags/legal_basis/vessel_flag/vessel_type are
        also backfilled the same way (persisted NULL/empty -> a real value
        from today's pull), never the reverse.
      - uid currently persisted, NOT delisted, absent from today's pull ->
        delisted: delisted_date set to snapshot_date on the EXISTING row
        (a state change, never a new row, never a deletion)."""
    with get_conn() as conn:
        persisted_rows = conn.execute(
            "SELECT ofac_uid, designation_date, entity_name, program_tags, legal_basis, vessel_flag, vessel_type "
            "FROM ofac_designations WHERE delisted_date IS NULL"
        ).fetchall()
        persisted_by_uid = {r["ofac_uid"]: dict(r) for r in persisted_rows}
        persisted_uids = set(persisted_by_uid.keys())

        current_by_uid = {e["ofac_uid"]: e for e in current_entries}
        current_uids = set(current_by_uid.keys())

        new_uids = current_uids - persisted_uids
        seen_again_uids = current_uids & persisted_uids
        delisted_uids = persisted_uids - current_uids

        new_rows = [
            {
                "ofac_uid": uid,
                "entity_name": current_by_uid[uid]["entity_name"],
                "entity_type": current_by_uid[uid].get("entity_type"),
                "program_tags": json.dumps(current_by_uid[uid].get("program_tags") or []),
                "list_source": current_by_uid[uid]["list_source"],
                "designation_date": current_by_uid[uid].get("designation_date"),
                "legal_basis": current_by_uid[uid].get("legal_basis"),
                "vessel_flag": current_by_uid[uid].get("vessel_flag"),
                "vessel_type": current_by_uid[uid].get("vessel_type"),
                "first_seen_snapshot_date": snapshot_date,
                "last_seen_snapshot_date": snapshot_date,
            }
            for uid in new_uids
        ]
        if new_rows:
            conn.executemany(
                """INSERT INTO ofac_designations
                       (ofac_uid, entity_name, entity_type, program_tags, list_source,
                        designation_date, legal_basis, vessel_flag, vessel_type,
                        first_seen_snapshot_date, last_seen_snapshot_date, delisted_date)
                   VALUES (:ofac_uid, :entity_name, :entity_type, :program_tags, :list_source,
                           :designation_date, :legal_basis, :vessel_flag, :vessel_type,
                           :first_seen_snapshot_date, :last_seen_snapshot_date, NULL)
                   ON CONFLICT (ofac_uid) DO UPDATE SET
                       last_seen_snapshot_date = excluded.last_seen_snapshot_date,
                       delisted_date = NULL,
                       updated_at = datetime('now')""",
                new_rows,
            )

        if seen_again_uids:
            backfill_rows = []
            for uid in seen_again_uids:
                persisted = persisted_by_uid[uid]
                current = current_by_uid[uid]
                current_program_tags_json = json.dumps(current.get("program_tags") or [])
                backfill_rows.append({
                    "ofac_uid": uid,
                    "snapshot_date": snapshot_date,
                    "designation_date": persisted["designation_date"] or current.get("designation_date"),
                    "entity_name": persisted["entity_name"] or current.get("entity_name"),
                    "program_tags": persisted["program_tags"] if persisted["program_tags"] and persisted["program_tags"] != "[]" else current_program_tags_json,
                    "legal_basis": persisted["legal_basis"] or current.get("legal_basis"),
                    "vessel_flag": persisted["vessel_flag"] or current.get("vessel_flag"),
                    "vessel_type": persisted["vessel_type"] or current.get("vessel_type"),
                })
            conn.executemany(
                """UPDATE ofac_designations
                   SET last_seen_snapshot_date = :snapshot_date,
                       designation_date = :designation_date,
                       entity_name = :entity_name,
                       program_tags = :program_tags,
                       legal_basis = :legal_basis,
                       vessel_flag = :vessel_flag,
                       vessel_type = :vessel_type,
                       updated_at = datetime('now')
                   WHERE ofac_uid = :ofac_uid""",
                backfill_rows,
            )

        if delisted_uids:
            conn.executemany(
                """UPDATE ofac_designations
                   SET delisted_date = :snapshot_date, updated_at = datetime('now')
                   WHERE ofac_uid = :ofac_uid""",
                [{"snapshot_date": snapshot_date, "ofac_uid": uid} for uid in delisted_uids],
            )

    return {"new": len(new_uids), "delisted": len(delisted_uids), "unchanged": len(seen_again_uids)}


def get_ofac_designations(
    since: str | None = None,
    until: str | None = None,
    program: str | None = None,
    list_source: str | None = None,
) -> list[dict]:
    """Filtered read for GET /api/ofac/db. since/until compare against
    designation_date when a real one exists, falling back to
    first_seen_snapshot_date otherwise (the same COALESCE the response's
    own computed chart_date field uses — see below) — real designation
    dates are now the common case (Advanced-file parse, see main.py's
    _parse_ofac_advanced_xml), with first_seen_snapshot_date as the honest
    fallback anchor for the rare row without one. program filters against
    the JSON-encoded program_tags via a LIKE substring match (a full JSON
    array-contains query isn't worth a dependency for a handful of rows per
    request); this can over-match a program code that's a substring of
    another (e.g. "CUBA" inside a hypothetical "CUBA2"), acceptable for a
    display-time filter with no security/compliance weight, per the spec's
    own explicit non-goals."""
    date_expr = "COALESCE(designation_date, first_seen_snapshot_date)"
    query = f"SELECT *, {date_expr} AS chart_date FROM ofac_designations WHERE 1=1"
    params: list = []
    if since is not None:
        query += f" AND {date_expr} >= ?"
        params.append(since)
    if until is not None:
        query += f" AND {date_expr} <= ?"
        params.append(until)
    if program is not None:
        query += " AND program_tags LIKE ?"
        params.append(f'%"{program}"%')
    if list_source is not None:
        query += " AND list_source = ?"
        params.append(list_source)
    query += f" ORDER BY {date_expr}"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        result = [dict(r) for r in rows]
    for row in result:
        raw = row.get("program_tags")
        row["program_tags"] = json.loads(raw) if raw else []
    return result


def get_ofac_designation(ofac_uid: str) -> dict | None:
    """Single-row read for the entity-detail route — same chart_date
    convenience field as get_ofac_designations, but for exactly one uid."""
    date_expr = "COALESCE(designation_date, first_seen_snapshot_date)"
    with get_conn() as conn:
        row = conn.execute(
            f"SELECT *, {date_expr} AS chart_date FROM ofac_designations WHERE ofac_uid = ?",
            (ofac_uid,),
        ).fetchone()
    if row is None:
        return None
    result = dict(row)
    raw = result.get("program_tags")
    result["program_tags"] = json.loads(raw) if raw else []
    return result


def get_ofac_aliases(ofac_uid: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT name, is_primary, alias_type FROM ofac_aliases WHERE ofac_uid = ? "
            "ORDER BY is_primary DESC, name",
            (ofac_uid,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_ofac_addresses(ofac_uid: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT address1, address2, address3, city, state_province, postal_code, country "
            "FROM ofac_addresses WHERE ofac_uid = ?",
            (ofac_uid,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_ofac_id_documents(ofac_uid: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id_type, id_number, issuing_country FROM ofac_id_documents WHERE ofac_uid = ?",
            (ofac_uid,),
        ).fetchall()
    return [dict(r) for r in rows]


def replace_ofac_entity_detail(aliases: list[dict], addresses: list[dict], id_documents: list[dict]):
    """Replace-all write for the three OFAC entity-detail child tables —
    see ofac_aliases'/ofac_addresses'/ofac_id_documents' own DDL comments
    for why this is a full delete-then-reinsert per fetch rather than a
    row-by-row diff: these represent OFAC's current claim about an entity,
    same as entity_name/program_tags on the parent row, not a history to
    preserve. Called once per full ingestion cycle (not per new/seen-again/
    delisted bucket — a currently-listed entity's detail should always
    reflect today's fetch regardless of which existence bucket it landed
    in), covering every ofac_uid present in the day's fresh pull.

    aliases: [{"ofac_uid", "name", "is_primary" (bool), "alias_type"}]
    addresses: [{"ofac_uid", "address1", "address2", "address3", "city",
                 "state_province", "postal_code", "country"}]
    id_documents: [{"ofac_uid", "id_type", "id_number", "issuing_country"}]
    """
    uids = sorted({r["ofac_uid"] for r in aliases} | {r["ofac_uid"] for r in addresses} | {r["ofac_uid"] for r in id_documents})
    if not uids:
        return
    with get_conn() as conn:
        placeholders = ",".join("?" for _ in uids)
        conn.execute(f"DELETE FROM ofac_aliases WHERE ofac_uid IN ({placeholders})", uids)
        conn.execute(f"DELETE FROM ofac_addresses WHERE ofac_uid IN ({placeholders})", uids)
        conn.execute(f"DELETE FROM ofac_id_documents WHERE ofac_uid IN ({placeholders})", uids)

        if aliases:
            conn.executemany(
                """INSERT INTO ofac_aliases (ofac_uid, name, is_primary, alias_type)
                   VALUES (:ofac_uid, :name, :is_primary, :alias_type)""",
                [{**a, "is_primary": int(bool(a.get("is_primary")))} for a in aliases],
            )
        if addresses:
            conn.executemany(
                """INSERT INTO ofac_addresses
                       (ofac_uid, address1, address2, address3, city, state_province, postal_code, country)
                   VALUES (:ofac_uid, :address1, :address2, :address3, :city, :state_province, :postal_code, :country)""",
                addresses,
            )
        if id_documents:
            conn.executemany(
                """INSERT INTO ofac_id_documents (ofac_uid, id_type, id_number, issuing_country)
                   VALUES (:ofac_uid, :id_type, :id_number, :issuing_country)""",
                id_documents,
            )


def upsert_treasury_outlays_rows(rows: list[dict]):
    """Partial-column upsert, same shape as upsert_census_trade_rows —
    MTS restates figures for a given month on every later publication, so
    a later fetch's value for an already-persisted (year, month) should
    win, with fetched_at refreshed to 'now'."""
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO treasury_outlays
                   (year, month, receipts_usd, outlays_usd, deficit_usd, interest_usd)
               VALUES (:year, :month, :receipts_usd, :outlays_usd, :deficit_usd, :interest_usd)
               ON CONFLICT (year, month) DO UPDATE SET
                   receipts_usd = excluded.receipts_usd,
                   outlays_usd = excluded.outlays_usd,
                   deficit_usd = excluded.deficit_usd,
                   interest_usd = excluded.interest_usd,
                   fetched_at = datetime('now')""",
            rows,
        )


def get_treasury_outlays(since: str | None = None) -> list[dict]:
    """Rows ordered oldest-to-newest, each carrying a synthetic 'date'
    field (YYYY-MM-01, first of that calendar month) alongside year/month —
    same 'derived once at read time, not persisted' convention as every
    other computed field in this codebase, added purely so callers can
    treat this like every other date-keyed series (nearestRowDate, window
    filtering) without re-deriving a date string themselves."""
    query = "SELECT * FROM treasury_outlays"
    params: list = []
    if since is not None:
        # since is a full 'YYYY-MM-DD' — compare against the synthetic
        # month-start date string, computed in SQL so the WHERE clause can
        # still use year/month directly rather than a stored date column.
        query += " WHERE (year * 100 + month) >= ?"
        params.append(int(since[:4]) * 100 + int(since[5:7]))
    query += " ORDER BY year, month"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        result = [dict(r) for r in rows]
    for row in result:
        row["date"] = f"{row['year']:04d}-{row['month']:02d}-01"
    return result


def upsert_treasury_outlays_by_agency_rows(rows: list[dict]):
    """Full-column upsert (outlay_usd is the only non-key column, so unlike
    treasury_outlays there's no partial-column merge-forward concern — a
    fetch either has this (year, month, agency)'s real total or it doesn't
    contribute that row at all)."""
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO treasury_outlays_by_agency (year, month, agency, outlay_usd)
               VALUES (:year, :month, :agency, :outlay_usd)
               ON CONFLICT (year, month, agency) DO UPDATE SET
                   outlay_usd = excluded.outlay_usd,
                   fetched_at = datetime('now')""",
            rows,
        )


def get_treasury_outlays_by_agency(since: str | None = None) -> list[dict]:
    """Rows ordered oldest-to-newest, each carrying a synthetic 'date'
    field (YYYY-MM-01), same convention as get_treasury_outlays."""
    query = "SELECT * FROM treasury_outlays_by_agency"
    params: list = []
    if since is not None:
        query += " WHERE (year * 100 + month) >= ?"
        params.append(int(since[:4]) * 100 + int(since[5:7]))
    query += " ORDER BY year, month, agency"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        result = [dict(r) for r in rows]
    for row in result:
        row["date"] = f"{row['year']:04d}-{row['month']:02d}-01"
    return result


_TREASURY_AUCTION_COLUMNS = [
    "cusip", "auction_date", "security_type", "security_term", "issue_date", "maturity_date",
    "high_yield", "high_discnt_rate", "high_investment_rate", "bid_to_cover_ratio",
    "offering_amt", "total_tendered", "total_accepted",
    "indirect_bidder_tendered", "indirect_bidder_accepted",
    "direct_bidder_tendered", "direct_bidder_accepted",
    "primary_dealer_tendered", "primary_dealer_accepted",
    "soma_tendered", "soma_accepted", "soma_holdings",
]


def upsert_treasury_auctions_rows(rows: list[dict]):
    """Upsert keyed by (cusip, auction_date) — see treasury_auctions' own
    DDL comment for why this is upsert, not append-only: a real auction
    record is announced with every result field NULL, then the SAME row is
    fetched again with results filled in after settlement. COALESCE against
    the existing row on every result column means a later fetch's NULL
    (e.g. re-fetching an already-settled auction before its next revision
    window) never clobbers an already-persisted real value back to NULL —
    only an incoming non-NULL value overwrites."""
    with get_conn() as conn:
        conn.executemany(
            f"""INSERT INTO treasury_auctions ({", ".join(_TREASURY_AUCTION_COLUMNS)})
               VALUES ({", ".join(f":{c}" for c in _TREASURY_AUCTION_COLUMNS)})
               ON CONFLICT (cusip, auction_date) DO UPDATE SET
                   {", ".join(f"{c} = COALESCE(excluded.{c}, treasury_auctions.{c})" for c in _TREASURY_AUCTION_COLUMNS if c not in ("cusip", "auction_date"))},
                   fetched_at = datetime('now')""",
            rows,
        )


def get_treasury_auctions(security_type: str | None = None, since: str | None = None) -> list[dict]:
    """Rows ordered oldest-to-newest by auction_date. security_type filters
    to e.g. 'Note'/'Bond'/'Bill'/'TIPS'/'FRN' — the frontend charts these
    separately since bid-to-cover/yield scales differ meaningfully by
    security type (a bill's bid-to-cover isn't comparable to a 30-year
    bond's on the same axis)."""
    query = "SELECT * FROM treasury_auctions WHERE 1=1"
    params: list = []
    if security_type is not None:
        query += " AND security_type = ?"
        params.append(security_type)
    if since is not None:
        query += " AND auction_date >= ?"
        params.append(since)
    query += " ORDER BY auction_date"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


_FED_REPO_OPERATIONS_COLUMNS = [
    "operation_id", "operation_date", "operation_type", "term", "term_calendar_days",
    "settlement_date", "maturity_date", "total_amt_submitted", "total_amt_accepted",
    "award_rate", "offering_rate",
]


def insert_fed_repo_operations_rows(rows: list[dict]):
    """Append-only: a published NY Fed repo/reverse-repo operation result is
    a historical fact never revised, same category as CFTC's CoT reports —
    see fed_repo_operations' own DDL comment. operation_id is a real
    NY Fed-issued unique string, confirmed live, shared across both repo and
    reverse-repo rows."""
    with get_conn() as conn:
        conn.executemany(
            f"""INSERT OR IGNORE INTO fed_repo_operations ({", ".join(_FED_REPO_OPERATIONS_COLUMNS)})
               VALUES ({", ".join(f":{c}" for c in _FED_REPO_OPERATIONS_COLUMNS)})""",
            rows,
        )


def get_fed_repo_operations(since: str | None = None) -> list[dict]:
    """Rows ordered oldest-to-newest by operation_date. since (ISO date)
    filters to the trailing window the frontend actually renders — the full
    table can hold real history back to 2007."""
    query = "SELECT * FROM fed_repo_operations WHERE 1=1"
    params: list = []
    if since is not None:
        query += " AND operation_date >= ?"
        params.append(since)
    query += " ORDER BY operation_date"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def get_fed_repo_operations_earliest_date() -> str | None:
    """MIN(operation_date), or None if empty. Used to tell 'genuinely
    backfilled to FED_OPERATIONAL_FLOW_BACKFILL_START' apart from 'has a
    few rows from a partial/failed prior attempt' — a real live bug found
    on Test AV: gating the backfill decision on table-non-empty alone let a
    partially-failed run (a few rows landed, most didn't) look
    indistinguishable from a real full backfill, permanently stranding the
    table on the narrow rolling-window path. See
    _fetch_and_persist_fed_operational_flow's own docstring for the full
    story."""
    with get_conn() as conn:
        row = conn.execute("SELECT MIN(operation_date) AS d FROM fed_repo_operations").fetchone()
        return row["d"] if row and row["d"] else None


def get_fed_repo_net_daily(since: str | None = None) -> list[dict]:
    """Net repo minus reverse-repo total_amt_accepted, one row per real
    operation_date. Repo = the Fed lending cash against collateral (adds
    liquidity that day); reverse repo = the Fed borrowing cash, taking a
    security as collateral (drains liquidity that day) — confirmed live
    against markets.newyorkfed.org/api/rp/results/search.json that
    operation_type is exactly the literal strings "Repo"/"Reverse Repo".
    A FLOW, not a running balance like get_fed_soma_cumulative_net — repo
    positions unwind on their own term, so there's no meaningful cumulative
    total to accumulate (unlike an outright purchase, which sits on the
    balance sheet until sold or matured). Positive = net repo (Fed added
    liquidity that day), negative = net reverse repo (Fed drained it)."""
    query = "SELECT operation_date, operation_type, total_amt_accepted FROM fed_repo_operations WHERE 1=1"
    params: list = []
    if since is not None:
        query += " AND operation_date >= ?"
        params.append(since)
    query += " ORDER BY operation_date"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()

    by_date: dict[str, float] = {}
    for r in rows:
        amt = r["total_amt_accepted"]
        if amt is None:
            continue
        sign = 1 if r["operation_type"] == "Repo" else -1 if r["operation_type"] == "Reverse Repo" else 0
        by_date[r["operation_date"]] = by_date.get(r["operation_date"], 0.0) + sign * amt
    return [{"date": d, "net_repo": v} for d, v in sorted(by_date.items())]


_FED_SOMA_TRANSACTIONS_COLUMNS = [
    "operation_id", "operation_date", "security_type", "operation_type", "direction",
    "settlement_date", "total_amt_submitted", "total_amt_accepted", "detail_json",
]


def insert_fed_soma_transactions_rows(rows: list[dict]):
    """Append-only, same reasoning as insert_fed_repo_operations_rows — an
    outright Treasury/AMBS purchase or sale result is never revised once
    published."""
    with get_conn() as conn:
        conn.executemany(
            f"""INSERT OR IGNORE INTO fed_soma_transactions ({", ".join(_FED_SOMA_TRANSACTIONS_COLUMNS)})
               VALUES ({", ".join(f":{c}" for c in _FED_SOMA_TRANSACTIONS_COLUMNS)})""",
            rows,
        )


def get_fed_soma_transactions(since: str | None = None) -> list[dict]:
    """Rows ordered oldest-to-newest by operation_date. since (ISO date)
    filters to the trailing window the frontend actually renders."""
    query = "SELECT * FROM fed_soma_transactions WHERE 1=1"
    params: list = []
    if since is not None:
        query += " AND operation_date >= ?"
        params.append(since)
    query += " ORDER BY operation_date"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def get_fed_soma_transactions_earliest_date() -> str | None:
    """MIN(operation_date), or None if empty — same purpose as
    get_fed_repo_operations_earliest_date, for the soma table."""
    with get_conn() as conn:
        row = conn.execute("SELECT MIN(operation_date) AS d FROM fed_soma_transactions").fetchone()
        return row["d"] if row and row["d"] else None


def get_fed_soma_cumulative_net() -> list[dict]:
    """Running net of outright Fed Desk purchases minus sales, one point per
    real operation_date that had at least one transaction. Repo/reverse-repo
    deliberately excluded — see fed_soma_transactions' own DDL comment: repo
    is a same-day- or term-reversing collateralized loan, not money
    creation, and blending it in here would misrepresent the one series that
    actually is.

    CONFIRMED NOT the true net balance-sheet change, by roughly 2x — a real
    finding, not a bug in this math (see fed_soma_holdings' own DDL comment
    for the full story): a maturing security rolls off SOMA silently,
    never recorded as a "sale" anywhere in this operations log, so a routine
    reinvestment purchase (buying a replacement for something that just
    matured) is indistinguishable here from a genuine new-money QE purchase.
    This function is kept — and its result deliberately still labeled
    "gross purchases minus gross sales" wherever the frontend renders it,
    never "money created" — as a cross-check against fed_soma_holdings'
    real published level, specifically so that ~2x gap stays visible on the
    page rather than silently reconciled or hidden. get_fed_soma_holdings is
    the authoritative "how much has the Fed created and is holding" figure.
    Computed at read time, never persisted, per the standing derived-values
    convention — a cumulative sum over an append-only table is cheap to
    recompute on every request at this row count (thousands, not
    millions)."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT operation_date,
                      SUM(CASE WHEN direction = 'P' THEN total_amt_accepted ELSE 0 END) AS purchased,
                      SUM(CASE WHEN direction = 'S' THEN total_amt_accepted ELSE 0 END) AS sold
               FROM fed_soma_transactions
               WHERE total_amt_accepted IS NOT NULL
               GROUP BY operation_date
               ORDER BY operation_date"""
        ).fetchall()
    cumulative = 0.0
    out = []
    for r in rows:
        daily_net = (r["purchased"] or 0.0) - (r["sold"] or 0.0)
        cumulative += daily_net
        out.append({"date": r["operation_date"], "cumulative_net": cumulative, "daily_net": daily_net})
    return out


def get_fed_soma_transaction_detail(operation_id: str) -> dict | None:
    """Per-operation drill-down over fed_soma_transactions.detail_json
    (soma-bank-growth-spec.md precursor item #1) — a minimal read-only
    pass-through, not a step toward full CUSIP-level holdings
    reconstruction (out of scope, see the spec). Returns None only if
    operation_id doesn't exist in the table at all; an existing row with no
    stored detail_json (the common case — NY Fed's details-mode response
    only ever covers a recent treasury purchase within a rolling window,
    never AMBS, never the historical backfill) returns a real dict with
    raw_details: None, which the frontend should render as "no detail
    available" rather than treat as an error.

    raw_details is the parsed JSON exactly as stored (detail_json is a
    verbatim json.dumps(op["details"]) of NY Fed's raw response, see
    backend/collector.py's _fed_soma_txn_row) — no assumed field names.
    No test fixture, doc, or code anywhere in this repo confirms a fixed
    per-CUSIP schema, so this is intentionally unnormalized."""
    with get_conn() as conn:
        row = conn.execute(
            """SELECT operation_id, operation_date, security_type, direction,
                      total_amt_accepted, detail_json
               FROM fed_soma_transactions WHERE operation_id = ?""",
            (operation_id,),
        ).fetchone()
    if row is None:
        return None
    raw_details = json.loads(row["detail_json"]) if row["detail_json"] else None
    return {
        "operation_id": row["operation_id"],
        "operation_date": row["operation_date"],
        "security_type": row["security_type"],
        "direction": row["direction"],
        "total_amt_accepted": row["total_amt_accepted"],
        "raw_details": raw_details,
    }


_FED_SOMA_HOLDINGS_COLUMNS = [
    "as_of_date", "total", "bills", "notesbonds", "tips",
    "tips_inflation_compensation", "frn", "mbs", "cmbs", "agencies",
]


def upsert_fed_soma_holdings_rows(rows: list[dict]):
    """Upsert keyed on as_of_date — NY Fed's summary.json always returns
    its full real history in one call (no incremental/delta fetch exists),
    so every fetch naturally re-sends every row; upsert makes re-sending an
    already-persisted date a no-op rather than a duplicate-key error, and
    correctly picks up a real revision if NY Fed ever republishes a past
    week's total."""
    with get_conn() as conn:
        conn.executemany(
            f"""INSERT INTO fed_soma_holdings ({", ".join(_FED_SOMA_HOLDINGS_COLUMNS)})
               VALUES ({", ".join(f":{c}" for c in _FED_SOMA_HOLDINGS_COLUMNS)})
               ON CONFLICT (as_of_date) DO UPDATE SET
                   {", ".join(f"{c} = excluded.{c}" for c in _FED_SOMA_HOLDINGS_COLUMNS if c != "as_of_date")},
                   fetched_at = datetime('now')""",
            rows,
        )


def get_fed_soma_holdings(since: str | None = None) -> list[dict]:
    """Rows ordered oldest-to-newest by as_of_date. This is the real,
    NY-Fed-published SOMA total-holdings level — the authoritative "how
    much has the Fed created and is holding" series (see this table's own
    DDL comment and get_fed_soma_cumulative_net's docstring for the
    cross-check story)."""
    query = "SELECT * FROM fed_soma_holdings WHERE 1=1"
    params: list = []
    if since is not None:
        query += " AND as_of_date >= ?"
        params.append(since)
    query += " ORDER BY as_of_date"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def get_latest_census_trade_period() -> str | None:
    """Latest persisted (year, month) as 'YYYY-MM', across every metal/flow/
    country row — used by the ~25-day rate-limit gate to decide whether a
    re-fetch is due yet. None if census_trade is still empty."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT MAX(year * 100 + month) AS ym FROM census_trade"
        ).fetchone()
        ym = row["ym"] if row else None
        if ym is None:
            return None
        return f"{ym // 100:04d}-{ym % 100:02d}"


def upsert_curve_spread_row(row: dict):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO futures_curve_spread
                   (metal, date, front_month_symbol, front_month_price,
                    next_month_symbol, next_month_price, curve_spread_pct)
               VALUES (:metal, :date, :front_month_symbol, :front_month_price,
                       :next_month_symbol, :next_month_price, :curve_spread_pct)
               ON CONFLICT (metal, date) DO UPDATE SET
                   front_month_symbol = excluded.front_month_symbol,
                   front_month_price = excluded.front_month_price,
                   next_month_symbol = excluded.next_month_symbol,
                   next_month_price = excluded.next_month_price,
                   curve_spread_pct = excluded.curve_spread_pct,
                   fetched_at = datetime('now')""",
            row,
        )


def get_curve_spread_series(metal: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, front_month_symbol, front_month_price,
                      next_month_symbol, next_month_price, curve_spread_pct
               FROM futures_curve_spread
               WHERE metal = ? ORDER BY date""",
            (metal,),
        ).fetchall()
        return [dict(r) for r in rows]


def insert_squeeze_case(row: dict):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO squeeze_case_log
                   (event_name, metal, date_range_start, date_range_end,
                    cot_reading_snapshot, curve_reading_snapshot,
                    mechanism_tag, outcome_notes)
               VALUES (:event_name, :metal, :date_range_start, :date_range_end,
                       :cot_reading_snapshot, :curve_reading_snapshot,
                       :mechanism_tag, :outcome_notes)""",
            row,
        )


def get_squeeze_cases() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM squeeze_case_log ORDER BY date_range_start"
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_delivery_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO delivery_notices (date, type, daily_issued, daily_stopped)
               VALUES (:date, :type, :daily_issued, :daily_stopped)""",
            rows,
        )


def get_delivery_history(type: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT date, type, daily_issued, daily_stopped FROM delivery_notices WHERE type = ? ORDER BY date",
            (type,),
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_gold_delivery_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO gold_delivery_notices (date, type, daily_issued, daily_stopped)
               VALUES (:date, :type, :daily_issued, :daily_stopped)""",
            rows,
        )


def get_gold_delivery_history(type: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT date, type, daily_issued, daily_stopped FROM gold_delivery_notices WHERE type = ? ORDER BY date",
            (type,),
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_shfe_warehouse_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO shfe_warehouse (date, warehouse, warrant_kg, warrant_change_kg)
               VALUES (:date, :warehouse, :warrant_kg, :warrant_change_kg)""",
            rows,
        )


def get_latest_shfe_warehouses() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, warehouse, warrant_kg, warrant_change_kg
               FROM shfe_warehouse
               WHERE date = (SELECT MAX(date) FROM shfe_warehouse)"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_shfe_warehouse_history() -> list[dict]:
    """Every persisted per-warehouse row across all dates (not just latest)
    — mirrors get_depository_history's role for COMEX, powers a SHFE
    per-warehouse-over-time chart. Same accumulates-forward-only coverage
    (no upstream backfill exists for this route)."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, warehouse, warrant_kg, warrant_change_kg
               FROM shfe_warehouse
               ORDER BY date"""
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_shfe_gold_warehouse_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO shfe_gold_warehouse (date, warehouse, warrant_kg, warrant_change_kg)
               VALUES (:date, :warehouse, :warrant_kg, :warrant_change_kg)""",
            rows,
        )


def get_latest_shfe_gold_warehouses() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, warehouse, warrant_kg, warrant_change_kg
               FROM shfe_gold_warehouse
               WHERE date = (SELECT MAX(date) FROM shfe_gold_warehouse)"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_shfe_gold_warehouse_history() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, warehouse, warrant_kg, warrant_change_kg
               FROM shfe_gold_warehouse
               ORDER BY date"""
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_pslv_row(row: dict):
    with get_conn() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO pslv_snapshot (date, total_oz, nav_per_unit, total_nav, units)
               VALUES (:date, :total_oz, :nav_per_unit, :total_nav, :units)""",
            row,
        )


def upsert_lbma_vault_rows(rows: list[dict]):
    """Upsert: LBMA can restate a published month."""
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO lbma_vault_holdings (month, gold_oz, silver_oz)
               VALUES (:month, :gold_oz, :silver_oz)
               ON CONFLICT(month) DO UPDATE SET gold_oz=excluded.gold_oz,
                 silver_oz=excluded.silver_oz, fetched_at=datetime('now')""",
            rows,
        )


def get_lbma_vault_history() -> list[dict]:
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT month, gold_oz, silver_oz FROM lbma_vault_holdings ORDER BY month").fetchall()]


def upsert_slv_row(row: dict):
    """Upsert: iShares notes small differences between the webpage's trade-date
    figure and later accounting figures, so a re-fetch may revise a day."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO slv_snapshot (as_of_date, ounces, tonnes, shares_outstanding)
               VALUES (:as_of_date, :ounces, :tonnes, :shares_outstanding)
               ON CONFLICT(as_of_date) DO UPDATE SET ounces=excluded.ounces,
                 tonnes=excluded.tonnes, shares_outstanding=excluded.shares_outstanding,
                 fetched_at=datetime('now')""",
            row,
        )


def get_slv_history(since: str | None = None) -> list[dict]:
    q = "SELECT as_of_date, ounces, tonnes, shares_outstanding FROM slv_snapshot"
    args: list = []
    if since:
        q += " WHERE as_of_date >= ?"
        args.append(since)
    q += " ORDER BY as_of_date"
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def get_latest_pslv() -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT date, total_oz, nav_per_unit, total_nav, units FROM pslv_snapshot ORDER BY date DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


def append_spot_price_ticks(rows: list[dict]):
    """Append-only real spot ticks — a published tick is never revised.
    Each row: {'instrument', 'ts', 'price', 'change_pct_24h'} — the latter
    nullable, only ever populated for *_SPOT instruments (metalcharts.org
    supplies it for free on every poll; Yahoo futures bars don't carry an
    equivalent field). Replaces the old spot_price_snapshot (one row/day,
    overwritten) + append_price_tick (no change_pct_24h column) split —
    spot_price now serves both "latest snapshot" and "tick history" off
    one append-only table."""
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR IGNORE INTO spot_price (instrument, ts, price, change_pct_24h)
               VALUES (:instrument, :ts, :price, :change_pct_24h)""",
            [{**row, "change_pct_24h": row.get("change_pct_24h")} for row in rows],
        )


def get_latest_spot_prices() -> dict[str, dict]:
    """Latest tick per *_SPOT instrument — 'date' key kept in the return
    shape (derived from 'ts') since /api/prices/db's existing response
    shape is unchanged by this migration."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT instrument, ts, price, change_pct_24h FROM spot_price s1
               WHERE instrument IN ('XAG_SPOT', 'XAU_SPOT')
                 AND ts = (SELECT MAX(ts) FROM spot_price s2 WHERE s2.instrument = s1.instrument)"""
        ).fetchall()
        return {
            r["instrument"].removesuffix("_SPOT"): {
                "date": r["ts"][:10], "price": r["price"], "change_pct_24h": r["change_pct_24h"],
            }
            for r in rows
        }


def get_fred_observations(series_id: str, since: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, value FROM fred_observations
               WHERE series_id = ? AND date >= ?
               ORDER BY date ASC""",
            (series_id, since),
        ).fetchall()
        return [dict(r) for r in rows]


def get_fred_observations_by_month(series_id: str) -> dict[str, float]:
    """{'YYYY-MM': value} for a month-end-resampled series like XAG_CLOSE/XAU_CLOSE,
    keyed off the real trading-day date's first 7 chars (safe since those series always
    hold true YYYY-MM-DD dates, one row per calendar month)."""
    rows = get_fred_observations(series_id, since="1900-01-01")
    return {r["date"][:7]: r["value"] for r in rows}


def upsert_event_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO event_calendar
               (event_id, event_name, event_type, scheduled_time,
                consensus_value, actual_value, surprise_delta, source_url, source_tier)
               VALUES (:event_id, :event_name, :event_type, :scheduled_time,
                       :consensus_value, :actual_value, :surprise_delta, :source_url, :source_tier)""",
            rows,
        )


def update_event_actuals(event_id: str, actual_value: float | None, surprise_delta: float | None):
    with get_conn() as conn:
        conn.execute(
            """UPDATE event_calendar SET actual_value = ?, surprise_delta = ?
               WHERE event_id = ?""",
            (actual_value, surprise_delta, event_id),
        )


def get_upcoming_events(limit: int = 20) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT event_id, event_name, event_type, scheduled_time,
                      consensus_value, actual_value, surprise_delta, source_url, source_tier,
                      research_session_id, direction
               FROM event_calendar
               WHERE scheduled_time >= datetime('now')
               ORDER BY scheduled_time ASC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_event(event_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT event_id, event_name, event_type, scheduled_time,
                      consensus_value, actual_value, surprise_delta, source_url, source_tier,
                      research_session_id, direction
               FROM event_calendar WHERE event_id = ?""",
            (event_id,),
        ).fetchone()
        return dict(row) if row else None


def get_event_for_session(session_id: str) -> dict | None:
    """Reverse lookup of get_event's research_session_id backlink — the
    Research panel's session view needs the promoted event_id to offer a
    Demote action, but a session only knows its own fields, not which
    event it produced."""
    with get_conn() as conn:
        row = conn.execute(
            """SELECT event_id, event_name, scheduled_time, direction
               FROM event_calendar WHERE research_session_id = ?""",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None


def get_events_needing_actuals() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT event_id, event_name, event_type, scheduled_time, source_url
               FROM event_calendar
               WHERE scheduled_time < datetime('now') AND actual_value IS NULL"""
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_price_reaction_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO macro_price_reaction
               (event_id, metal, window, price, price_delta_pct, surprise_magnitude)
               VALUES (:event_id, :metal, :window, :price, :price_delta_pct, :surprise_magnitude)""",
            rows,
        )


def get_event_reaction_series() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT e.event_id, e.event_name, e.event_type, e.scheduled_time,
                      e.surprise_delta, e.research_session_id, e.direction,
                      r.metal, r.window, r.price, r.price_delta_pct,
                      r.surprise_magnitude
               FROM event_calendar e
               JOIN macro_price_reaction r ON r.event_id = e.event_id
               ORDER BY e.scheduled_time ASC"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_spot_price_ticks_since(instrument: str, since_ts: str, until_ts: str | None = None) -> list[dict]:
    """Full tick history for instrument at/after since_ts (and, if given,
    at/before until_ts), ordered oldest-first — for a price-range chart,
    not a nearest-tick lookup like get_spot_price_near (CATCOR's use case).
    until_ts is optional and defaults to no upper bound (through "now"),
    preserving the original lookback-only behavior when omitted. Ticks
    only exist from whenever the fast-tier refresh loop started actually
    running at its 60s cadence (for *_SPOT) or CATCOR's intraday backfill
    last ran (for *_FUTURES_FRONT); a freshly-enabled instance will have a
    short/empty history until it accumulates. Pass a real
    price_instruments constant — *_SPOT and *_FUTURES_FRONT are
    deliberately different instruments (see price_instruments.py's module
    docstring for the sawtooth bug this schema exists to make impossible)."""
    query = "SELECT ts, price FROM spot_price WHERE instrument = ? AND ts >= ?"
    params: list = [instrument, since_ts]
    if until_ts is not None:
        query += " AND ts <= ?"
        params.append(until_ts)
    query += " ORDER BY ts ASC"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def get_price_backfill(metal: str, since_ts: str, until_ts: str | None = None) -> list[dict]:
    """Tiered price history for a since/until range (until_ts optional,
    defaults to no upper bound / through "now"), per
    price-architecture-spec.md's get_price_backfill: real spot_price ticks
    (60s resolution, but only exist from whenever the fast-tier refresh
    loop actually started running) stitched with settlement_price's real
    Yahoo daily closes (back to whatever range Yahoo retains, confirmed
    ~1yr+) for anything older. The old 3-tier stitch (ticks / CATCOR's
    XAG_DAILY_CLOSE / Money Supply's month-end XAG_CLOSE) collapses to 2
    tiers now that both former daily-close series are the same
    XAG_YAHOO_DAILY_CLOSE settlement_price instrument. Each tier only
    contributes points strictly older than the tier above it already
    covers, so the stitched series never double-covers a date. Returned
    oldest-first, each row {"ts": <ISO string or date string>, "price": <float>}.

    metal is "XAG"/"XAU" — resolves to price_instruments' *_SPOT and
    *_YAHOO_DAILY_CLOSE instruments internally."""
    spot_instrument = f"{metal}_SPOT"
    daily_instrument = f"{metal}_YAHOO_DAILY_CLOSE"

    ticks = get_spot_price_ticks_since(spot_instrument, since_ts, until_ts)
    earliest_tick_date = ticks[0]["ts"][:10] if ticks else None
    daily_cutoff = earliest_tick_date or (until_ts[:10] if until_ts else datetime.now(timezone.utc).date().isoformat())

    daily_rows = [
        r for r in get_settlement_price_series(daily_instrument)
        if r["price"] is not None and since_ts[:10] <= r["date"] < daily_cutoff
        and (until_ts is None or r["date"] <= until_ts[:10])
    ]

    combined = (
        [{"ts": r["date"], "price": r["price"]} for r in daily_rows]
        + [{"ts": t["ts"], "price": t["price"]} for t in ticks]
    )
    return combined


def get_spot_price_near(instrument: str, ts: str, tolerance_s: int) -> dict | None:
    """Nearest spot_price row to ts within tolerance_s, or None. CATCOR's
    capture_snapshot passes *_FUTURES_FRONT instruments here — this
    function itself is instrument-agnostic, it just finds whichever row is
    closest under whatever key you pass."""
    with get_conn() as conn:
        row = conn.execute(
            """SELECT instrument, ts, price FROM spot_price
               WHERE instrument = ?
                 AND ABS(strftime('%s', ts) - strftime('%s', ?)) <= ?
               ORDER BY ABS(strftime('%s', ts) - strftime('%s', ?)) ASC
               LIMIT 1""",
            (instrument, ts, tolerance_s, ts),
        ).fetchone()
        return dict(row) if row else None


def insert_silver_rows(rows: list[dict]):
    """Append-only: a CFTC report for a given date is never overwritten."""
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR IGNORE INTO cot_silver
               (report_date, noncomm_long, noncomm_short, open_interest, net_long, net_long_pct_oi)
               VALUES (:report_date, :noncomm_long, :noncomm_short, :open_interest, :net_long, :net_long_pct_oi)""",
            rows,
        )


def insert_gold_rows(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR IGNORE INTO cot_gold
               (report_date, noncomm_long, noncomm_short, open_interest, net_long, net_long_pct_oi)
               VALUES (:report_date, :noncomm_long, :noncomm_short, :open_interest, :net_long, :net_long_pct_oi)""",
            rows,
        )


def insert_disaggregated_rows(rows: list[dict]):
    """Append-only: a CFTC report for a given (date, metal, category) is never
    overwritten, same convention as insert_silver_rows/insert_gold_rows."""
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR IGNORE INTO cot_disaggregated
               (report_date, metal, category, long, short, spreading, open_interest)
               VALUES (:report_date, :metal, :category, :long, :short, :spreading, :open_interest)""",
            rows,
        )


def get_disaggregated_series(metal: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT report_date, category, long, short, spreading, open_interest
               FROM cot_disaggregated WHERE metal = ? ORDER BY report_date""",
            (metal,),
        ).fetchall()
        return [dict(r) for r in rows]


def insert_forexfactory_rows(rows: list[dict]):
    """Append-only: ForexFactory's "this week" feed for a given calendar week
    is a historical fact once fetched (the live endpoint only ever serves the
    CURRENT week, so once a week_key has passed there's no way to re-fetch it
    even if we wanted to — capture it once and keep it)."""
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR IGNORE INTO forexfactory_calendar
               (week_key, title, country, event_date, impact, forecast, previous)
               VALUES (:week_key, :title, :country, :event_date, :impact, :forecast, :previous)""",
            rows,
        )


def has_forexfactory_week(week_key: str) -> bool:
    """Whether the feed has already been fetched for this calendar week —
    used to decide whether fetch_and_persist_consensus needs to hit
    ForexFactory's rate-limited endpoint at all."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM forexfactory_calendar WHERE week_key = ? LIMIT 1", (week_key,)
        ).fetchone()
        return row is not None


def get_forexfactory_week(week_key: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT title, country, event_date, impact, forecast, previous
               FROM forexfactory_calendar WHERE week_key = ?""",
            (week_key,),
        ).fetchall()
        return [dict(r) for r in rows]


_COT_PRICE_TICKER_TO_INSTRUMENT = {
    "SLV": SLV_CLOSE, "GLD": GLD_CLOSE, "SI=F": SI_F_WEEKLY, "GC=F": GC_F_WEEKLY,
}


def upsert_prices(ticker: str, prices: dict[str, float]):
    """pipeline/run.py's weekly CoT-aligned price writer — 'ticker' is one
    of SLV/GLD/SI=F/GC=F, mapped to its settlement_price instrument.
    Replaces the old dedicated cot_prices table; pipeline/ stays
    stdlib-only, this import is the same backend.db import it already
    relies on (price_instruments.py is stdlib-free like units.py)."""
    upsert_settlement_price_rows(
        _COT_PRICE_TICKER_TO_INSTRUMENT[ticker],
        [{"date": d, "price": p} for d, p in prices.items()],
    )


def get_silver_series() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT report_date AS date, noncomm_long, noncomm_short, open_interest, "
            "net_long, net_long_pct_oi FROM cot_silver ORDER BY report_date"
        ).fetchall()
        return [dict(r) for r in rows]


def get_gold_series() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT report_date AS date, noncomm_long, noncomm_short, open_interest, "
            "net_long, net_long_pct_oi FROM cot_gold ORDER BY report_date"
        ).fetchall()
        return [dict(r) for r in rows]


def get_price_series(ticker: str) -> dict[str, float]:
    instrument = _COT_PRICE_TICKER_TO_INSTRUMENT[ticker]
    rows = get_settlement_price_series(instrument)
    return {r["date"]: r["price"] for r in rows if r["price"] is not None}


def record_pipeline_run(ran_at: str):
    """Stamps the single 'last pipeline run' row, regardless of whether any
    new CoT report rows were actually inserted this run."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO pipeline_runs (id, ran_at) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET ran_at = excluded.ran_at",
            (ran_at,),
        )


def get_last_run_at() -> str | None:
    """When pipeline/run.py last completed, independent of whether that run
    inserted any new CoT rows (CFTC only publishes ~weekly, so most runs are
    no-ops on cot_silver/cot_gold)."""
    with get_conn() as conn:
        row = conn.execute("SELECT ran_at FROM pipeline_runs WHERE id = 1").fetchone()
        return row["ran_at"] if row else None


def set_pinned_section(section: str | None):
    """Single shared 'which nav tab opens by default' setting — same
    single-row-upsert convention as pipeline_runs above. section=None
    un-pins (falls back to the frontend's own "cot" default)."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO ui_settings (id, pinned_section) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET pinned_section = excluded.pinned_section",
            (section,),
        )


def get_pinned_section() -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT pinned_section FROM ui_settings WHERE id = 1").fetchone()
        return row["pinned_section"] if row else None


def set_refresh_enabled(enabled: bool):
    """Whether the interval-triggered scheduler tier runs at all — same
    single-row-upsert convention as set_pinned_section above, so the
    user's choice survives a backend restart instead of resetting to
    main.py's hardcoded in-memory default."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO ui_settings (id, refresh_enabled) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET refresh_enabled = excluded.refresh_enabled",
            (1 if enabled else 0,),
        )


def get_refresh_enabled() -> bool | None:
    """None means never explicitly set — caller falls back to its own
    default rather than treating None as False."""
    with get_conn() as conn:
        row = conn.execute("SELECT refresh_enabled FROM ui_settings WHERE id = 1").fetchone()
        if row is None or row["refresh_enabled"] is None:
            return None
        return bool(row["refresh_enabled"])


def record_fetch_attempt(source_key: str, success: bool, error: str | None = None, skipped: bool = False):
    """Upserts source_health's current-state row for source_key. A skip
    (rate-limit gate declined to even attempt the fetch) only touches
    last_attempt_at/last_attempt_status — it is neither a success nor a
    failure, so consecutive_failures and last_success_at are left alone."""
    with get_conn() as conn:
        now = datetime.now(timezone.utc).isoformat()
        if skipped:
            conn.execute(
                """INSERT INTO source_health (source_key, last_attempt_at, last_attempt_status)
                   VALUES (?, ?, 'skipped')
                   ON CONFLICT(source_key) DO UPDATE SET
                       last_attempt_at = excluded.last_attempt_at,
                       last_attempt_status = 'skipped'""",
                (source_key, now),
            )
        elif success:
            conn.execute(
                """INSERT INTO source_health
                       (source_key, last_attempt_at, last_attempt_status, last_success_at, last_error, consecutive_failures)
                   VALUES (?, ?, 'success', ?, NULL, 0)
                   ON CONFLICT(source_key) DO UPDATE SET
                       last_attempt_at = excluded.last_attempt_at,
                       last_attempt_status = 'success',
                       last_success_at = excluded.last_success_at,
                       last_error = NULL,
                       consecutive_failures = 0""",
                (source_key, now, now),
            )
        else:
            conn.execute(
                """INSERT INTO source_health
                       (source_key, last_attempt_at, last_attempt_status, last_error, consecutive_failures)
                   VALUES (?, ?, 'error', ?, 1)
                   ON CONFLICT(source_key) DO UPDATE SET
                       last_attempt_at = excluded.last_attempt_at,
                       last_attempt_status = 'error',
                       last_error = excluded.last_error,
                       consecutive_failures = source_health.consecutive_failures + 1""",
                (source_key, now, error),
            )


def get_all_source_health() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM source_health").fetchall()
        return [dict(r) for r in rows]


def get_source_health(source_key: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM source_health WHERE source_key = ?", (source_key,)
        ).fetchone()
        return dict(row) if row else None


def get_interval_overrides() -> dict[str, int]:
    """Full-table read, called once at boot to seed main.py's in-memory
    _interval_overrides side-table — a deliberate per-source cadence
    override should survive a backend restart, unlike the blanket
    fast_interval_s/slow_interval_s tier settings, which are in-memory
    only and reset on restart (a single admin toggling both tiers is a
    cheap decision to redo; an admin who specifically slowed down one
    noisy/rate-limited source made a more considered, source-specific
    judgment that's more costly and more surprising to lose silently)."""
    with get_conn() as conn:
        rows = conn.execute("SELECT source_key, interval_seconds FROM interval_overrides").fetchall()
        return {r["source_key"]: r["interval_seconds"] for r in rows}


def set_interval_override(source_key: str, interval_seconds: int):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO interval_overrides (source_key, interval_seconds) VALUES (?, ?) "
            "ON CONFLICT(source_key) DO UPDATE SET interval_seconds = excluded.interval_seconds",
            (source_key, interval_seconds),
        )


def get_latest_cot_report_date() -> str | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT MAX(report_date) AS d FROM (SELECT report_date FROM cot_silver "
            "UNION ALL SELECT report_date FROM cot_gold)"
        ).fetchone()
        return row["d"] if row else None


def create_research_session(session_id: str, claim_text: str, source_url: str | None, now_iso: str):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO research_sessions
               (session_id, claim_text, source_url, status, user_read, created_at, updated_at)
               VALUES (?, ?, ?, 'active', NULL, ?, ?)""",
            (session_id, claim_text, source_url, now_iso, now_iso),
        )


def list_research_sessions() -> list[dict]:
    """Widened beyond the original session_id/claim_text/status/updated_at
    to include user_read/source_url — the Phase 2 session-list view needs
    read/disposition context per row without a separate detail fetch.
    LEFT JOINs event_calendar for promoted_event_id — the list's bulk
    demote action needs an event_id per promoted row without a separate
    per-row lookup; NULL for active/dismissed rows."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT s.session_id, s.claim_text, s.source_url, s.status, s.user_read, s.updated_at,
                      e.event_id AS promoted_event_id
               FROM research_sessions s
               LEFT JOIN event_calendar e ON e.research_session_id = s.session_id
               ORDER BY s.updated_at DESC"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_research_session(session_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT session_id, claim_text, source_url, status, user_read,
                      memory_mode, created_at, updated_at
               FROM research_sessions WHERE session_id = ?""",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None


def list_research_messages(session_id: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id, session_id, role, content, created_at,
                      backend, model, persona, context_blocks, memory_mode,
                      memory_changed, assembled_prompt
               FROM research_messages WHERE session_id = ? ORDER BY id ASC""",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_research_message_count(session_id: str) -> int:
    """Backs dismiss_session's >=1-turn gate (catcor-events-spec.md section
    5.2 — a session with zero turns has nothing to reason about, so it can
    only be discarded, never dismissed-with-reason)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM research_messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return row["n"]


def append_research_message(
    session_id: str,
    role: str,
    content: str,
    now_iso: str,
    backend: str | None = None,
    model: str | None = None,
    persona: str | None = None,
    context_blocks: str | None = None,
    memory_mode: str | None = None,
    memory_changed: int = 0,
    assembled_prompt: str | None = None,
):
    """Appends a turn and bumps the parent session's updated_at in the same
    connection block — no triggers, matching this module's existing
    multi-statement-per-block style (e.g. catcor.py's
    fetch_and_persist_consensus updates a child row then touches the parent).

    The new metadata columns are optional/nullable since a "turn" is a
    user-row/assistant-row pair: backend/model/persona describe what
    answered (assistant rows), context_blocks/memory_mode/memory_changed/
    assembled_prompt describe what was sent (user rows) — callers only pass
    the subset relevant to the role being inserted."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO research_messages
               (session_id, role, content, created_at, backend, model, persona,
                context_blocks, memory_mode, memory_changed, assembled_prompt)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id, role, content, now_iso, backend, model, persona,
                context_blocks, memory_mode, memory_changed, assembled_prompt,
            ),
        )
        conn.execute(
            "UPDATE research_sessions SET updated_at = ? WHERE session_id = ?",
            (now_iso, session_id),
        )


def touch_research_session(session_id: str, now_iso: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE research_sessions SET updated_at = ? WHERE session_id = ?",
            (now_iso, session_id),
        )


def set_research_memory_mode(session_id: str, mode: str, now_iso: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE research_sessions SET memory_mode = ?, updated_at = ? WHERE session_id = ?",
            (mode, now_iso, session_id),
        )


def set_research_read(session_id: str, user_read: str, now_iso: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE research_sessions SET user_read = ?, updated_at = ? WHERE session_id = ?",
            (user_read, now_iso, session_id),
        )


def promote_research_session(session_id: str, event_row: dict, now_iso: str):
    """Inserts the new Observed-origin event_calendar row and flips the
    session to 'promoted' in one connection block, so the two writes are
    atomic — either both land or neither does. event_row must supply
    event_id/event_name/event_type/scheduled_time/source_url/source_tier/
    research_session_id/direction; consensus_value/actual_value/
    surprise_delta are not applicable to an Observed event and are left
    NULL by the caller."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO event_calendar
               (event_id, event_name, event_type, scheduled_time, consensus_value,
                actual_value, surprise_delta, source_url, source_tier,
                research_session_id, direction)
               VALUES (:event_id, :event_name, :event_type, :scheduled_time, NULL,
                       NULL, NULL, :source_url, :source_tier,
                       :research_session_id, :direction)""",
            event_row,
        )
        conn.execute(
            "UPDATE research_sessions SET status = 'promoted', updated_at = ? WHERE session_id = ?",
            (now_iso, session_id),
        )


def delete_promoted_event(event_id: str, session_id: str | None, now_iso: str):
    """Reverses promote_research_session: deletes the event_calendar row and
    its macro_price_reaction rows, and — if the event still has a live
    research_session_id backlink — reverts that session to 'active' so it
    can be edited/re-promoted/dismissed/discarded again. Symmetric with
    promote's own atomic write, same single-block rationale (an event
    deleted but a session left dangling as 'promoted', or vice versa, would
    both be inconsistent states)."""
    with get_conn() as conn:
        conn.execute("DELETE FROM macro_price_reaction WHERE event_id = ?", (event_id,))
        conn.execute("DELETE FROM event_calendar WHERE event_id = ?", (event_id,))
        if session_id is not None:
            conn.execute(
                "UPDATE research_sessions SET status = 'active', updated_at = ? WHERE session_id = ?",
                (now_iso, session_id),
            )


def dismiss_research_session(
    session_id: str,
    claim_text: str,
    source_url: str | None,
    user_read: str,
    reason: str,
    now_iso: str,
):
    """Inserts the research_log row and flips the session to 'dismissed' in
    one connection block, same atomicity rationale as promote_research_session."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO research_log
               (session_id, claim_text, source_url, user_read, dismissed_at, dismiss_reason)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (session_id, claim_text, source_url, user_read, now_iso, reason),
        )
        conn.execute(
            "UPDATE research_sessions SET status = 'dismissed', updated_at = ? WHERE session_id = ?",
            (now_iso, session_id),
        )


def discard_research_session(session_id: str):
    """Hard-deletes a session and its turns — no read-only record kept
    anywhere, per catcor-events-spec.md section 2 ("Discarded... purged
    entirely, not kept anywhere"). Children before parent."""
    with get_conn() as conn:
        conn.execute("DELETE FROM research_messages WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM research_sessions WHERE session_id = ?", (session_id,))


# --- Money Management (money-management-spec.md) --------------------------

_FED_MEMBER_CLASSES = {"N", "SM"}


def upsert_bank_registry(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO bank_registry
                 (cert, name, fed_rssd, charter_class, regulator, fed_district,
                  holding_company, holding_company_rssd, city, state, active,
                  inactive_date, total_assets_k, deposits_k, equity_k, financials_as_of, fetched_at)
               VALUES (:cert, :name, :fed_rssd, :charter_class, :regulator, :fed_district,
                       :holding_company, :holding_company_rssd, :city, :state, :active,
                       :inactive_date, :total_assets_k, :deposits_k, :equity_k, :financials_as_of, :fetched_at)
               ON CONFLICT(cert) DO UPDATE SET
                 name=excluded.name, fed_rssd=excluded.fed_rssd,
                 charter_class=excluded.charter_class, regulator=excluded.regulator,
                 fed_district=excluded.fed_district, holding_company=excluded.holding_company,
                 holding_company_rssd=excluded.holding_company_rssd, city=excluded.city,
                 state=excluded.state, active=excluded.active,
                 inactive_date=excluded.inactive_date, total_assets_k=excluded.total_assets_k,
                 deposits_k=excluded.deposits_k, equity_k=excluded.equity_k,
                 financials_as_of=excluded.financials_as_of, fetched_at=excluded.fetched_at""",
            rows,
        )


def _bank_row(r) -> dict:
    d = dict(r)
    # FDIC thousands -> USD at read time; NULL stays NULL.
    for src, dst in (("total_assets_k", "total_assets"), ("deposits_k", "deposits"), ("equity_k", "equity")):
        v = d.pop(src, None)
        d[dst] = v * 1000 if v is not None else None
    d["active"] = bool(d["active"])
    cls = d.get("charter_class")
    # Derived at read time, never stored (Cross-cutting convention). NULL when
    # the charter class itself is unknown, rather than guessing "not a member".
    d["fed_member"] = None if cls is None else cls in _FED_MEMBER_CLASSES
    return d


def search_bank_registry(q: str, active_only: bool = True, district: int | None = None, limit: int = 50) -> list[dict]:
    clauses, params = ["name LIKE ?"], [f"%{q}%"]
    if active_only:
        clauses.append("active = 1")
    if district is not None:
        clauses.append("fed_district = ?")
        params.append(district)
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT cert, name, fed_rssd, charter_class, regulator, fed_district,
                       holding_company, holding_company_rssd, city, state, active, inactive_date,
                       total_assets_k, deposits_k, equity_k, financials_as_of
                FROM bank_registry WHERE {' AND '.join(clauses)}
                ORDER BY active DESC, name LIMIT ?""",
            params,
        ).fetchall()
    return [_bank_row(r) for r in rows]


def get_bank_registry_district_counts() -> dict[int, dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT fed_district,
                      SUM(active) AS active_count,
                      SUM(CASE WHEN active = 1 AND charter_class IN ('N','SM') THEN 1 ELSE 0 END) AS member_count,
                      COUNT(*) AS total_count,
                      SUM(CASE WHEN active = 1 THEN total_assets_k END) AS assets_k,
                      SUM(CASE WHEN active = 1 THEN deposits_k END) AS deposits_k,
                      SUM(CASE WHEN active = 1 AND charter_class IN ('N','SM') THEN total_assets_k END) AS member_assets_k,
                      SUM(CASE WHEN active = 1 AND charter_class IN ('N','SM') THEN equity_k END) AS member_equity_k,
                      SUM(CASE WHEN active = 1 AND total_assets_k IS NOT NULL THEN 1 ELSE 0 END) AS sized_count,
                      MAX(CASE WHEN active = 1 THEN financials_as_of END) AS financials_as_of
               FROM bank_registry WHERE fed_district IS NOT NULL
               GROUP BY fed_district"""
        ).fetchall()

    def _usd(k):
        return k * 1000 if k is not None else None

    return {
        r["fed_district"]: {
            "active": r["active_count"],
            "active_members": r["member_count"],
            "all_time": r["total_count"],
            # Sums over ACTIVE banks with a reported figure only — sized_count
            # says how many that is, so a partial sum never masquerades as total.
            "active_assets": _usd(r["assets_k"]),
            "active_deposits": _usd(r["deposits_k"]),
            "member_assets": _usd(r["member_assets_k"]),
            "member_equity": _usd(r["member_equity_k"]),
            "sized_count": r["sized_count"],
            "financials_as_of": r["financials_as_of"],
        }
        for r in rows
    }


def get_bank_registry_count() -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM bank_registry").fetchone()[0]


def replace_fed_governance(board: list[dict], banks: list[dict], meta: dict):
    with get_conn() as conn:
        conn.execute("DELETE FROM fed_board")
        conn.execute("DELETE FROM fed_reserve_banks")
        conn.executemany(
            """INSERT INTO fed_board (name, role, board_term_end, role_term_end, bio_slug, sort_order)
               VALUES (:name, :role, :board_term_end, :role_term_end, :bio_slug, :sort_order)""",
            board,
        )
        conn.executemany(
            """INSERT INTO fed_reserve_banks (district, city, president, president_title, verified)
               VALUES (:district, :city, :president, :president_title, :verified)""",
            banks,
        )
        conn.execute(
            """INSERT INTO fed_governance_meta (id, reviewed_as_of, review_notes, rotation_json, loaded_at)
               VALUES (1, :reviewed_as_of, :review_notes, :rotation_json, :loaded_at)
               ON CONFLICT(id) DO UPDATE SET reviewed_as_of=excluded.reviewed_as_of,
                 review_notes=excluded.review_notes, rotation_json=excluded.rotation_json,
                 loaded_at=excluded.loaded_at""",
            meta,
        )


def get_fed_governance() -> dict | None:
    with get_conn() as conn:
        meta = conn.execute("SELECT * FROM fed_governance_meta WHERE id = 1").fetchone()
        if meta is None:
            return None
        board = conn.execute("SELECT name, role, board_term_end, role_term_end, bio_slug FROM fed_board ORDER BY sort_order").fetchall()
        banks = conn.execute("SELECT district, city, president, president_title, verified FROM fed_reserve_banks ORDER BY district").fetchall()
    return {
        "meta": dict(meta),
        "board": [dict(r) for r in board],
        "reserve_banks": [{**dict(r), "verified": bool(r["verified"])} for r in banks],
    }


def get_bank(cert: int) -> dict | None:
    """One bank plus its size rank among its district's ACTIVE sized banks
    (computed at read time). rank/district_* are NULL for an inactive or
    unsized bank, or one with no district — never a manufactured rank."""
    with get_conn() as conn:
        r = conn.execute(
            """SELECT cert, name, fed_rssd, charter_class, regulator, fed_district,
                      holding_company, holding_company_rssd, city, state, active, inactive_date,
                      total_assets_k, deposits_k, equity_k, financials_as_of
               FROM bank_registry WHERE cert = ?""",
            (cert,),
        ).fetchone()
        if r is None:
            return None
        bank = _bank_row(r)
        rank = district_count = district_assets_k = None
        if r["fed_district"] is not None:
            agg = conn.execute(
                """SELECT COUNT(*) AS n, SUM(total_assets_k) AS assets
                   FROM bank_registry
                   WHERE fed_district = ? AND active = 1 AND total_assets_k IS NOT NULL""",
                (r["fed_district"],),
            ).fetchone()
            district_count, district_assets_k = agg["n"], agg["assets"]
            if r["active"] == 1 and r["total_assets_k"] is not None:
                rank = 1 + conn.execute(
                    """SELECT COUNT(*) FROM bank_registry
                       WHERE fed_district = ? AND active = 1 AND total_assets_k > ?""",
                    (r["fed_district"], r["total_assets_k"]),
                ).fetchone()[0]
        holding_peers = []
        if r["holding_company_rssd"]:
            holding_peers = [
                _bank_row(p) for p in conn.execute(
                    """SELECT cert, name, fed_rssd, charter_class, regulator, fed_district,
                              holding_company, holding_company_rssd, city, state, active, inactive_date,
                              total_assets_k, deposits_k, equity_k, financials_as_of
                       FROM bank_registry
                       WHERE holding_company_rssd = ? AND cert != ? AND active = 1
                       ORDER BY total_assets_k DESC""",
                    (r["holding_company_rssd"], cert),
                ).fetchall()
            ]
    bank["district_rank"] = rank
    bank["district_active_sized_count"] = district_count
    bank["district_active_assets"] = district_assets_k * 1000 if district_assets_k is not None else None
    bank["holding_company_peers"] = holding_peers
    return bank



# --- Bank financials history (quarterly, 2002+) -----------------------------

def upsert_bank_financials(rows: list[dict]):
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO bank_financials (cert, repdte, fed_district, total_assets_k, deposits_k, equity_k, fetched_at)
               VALUES (:cert, :repdte, :fed_district, :total_assets_k, :deposits_k, :equity_k, :fetched_at)
               ON CONFLICT(cert, repdte) DO UPDATE SET
                 fed_district=excluded.fed_district, total_assets_k=excluded.total_assets_k,
                 deposits_k=excluded.deposits_k, equity_k=excluded.equity_k, fetched_at=excluded.fetched_at""",
            rows,
        )


def get_bank_financials_quarter_counts() -> dict[str, int]:
    with get_conn() as conn:
        rows = conn.execute("SELECT repdte, COUNT(*) AS n FROM bank_financials GROUP BY repdte").fetchall()
    return {r["repdte"]: r["n"] for r in rows}


def get_district_quarter_totals() -> list[dict]:
    """Per quarter x as-of district: summed bank assets (USD) and bank count.
    Banks with no district that quarter are kept under district NULL so the
    national total stays complete."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT repdte, fed_district, SUM(total_assets_k) AS assets_k,
                      SUM(CASE WHEN total_assets_k IS NOT NULL THEN 1 ELSE 0 END) AS n
               FROM bank_financials GROUP BY repdte, fed_district ORDER BY repdte"""
        ).fetchall()
    return [
        {"repdte": r["repdte"], "district": r["fed_district"],
         "assets": r["assets_k"] * 1000 if r["assets_k"] is not None else None, "count": r["n"]}
        for r in rows
    ]


def get_district_top_n_share(district: int, n: int = 10) -> dict[str, float]:
    """Per quarter: summed assets (USD) of the district's n largest banks
    that quarter (as-of district)."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT repdte, SUM(a) AS top_k FROM (
                   SELECT repdte, total_assets_k AS a,
                          ROW_NUMBER() OVER (PARTITION BY repdte ORDER BY total_assets_k DESC) AS rn
                   FROM bank_financials
                   WHERE fed_district = ? AND total_assets_k IS NOT NULL
               ) WHERE rn <= ? GROUP BY repdte""",
            (district, n),
        ).fetchall()
    return {r["repdte"]: r["top_k"] * 1000 for r in rows}


def get_district_top_banks_latest(district: int, n: int) -> list[dict]:
    """The district's n largest banks in the latest persisted quarter."""
    with get_conn() as conn:
        latest = conn.execute(
            "SELECT MAX(repdte) FROM bank_financials WHERE fed_district = ?", (district,)
        ).fetchone()[0]
        if latest is None:
            return []
        rows = conn.execute(
            """SELECT f.cert, COALESCE(r.name, 'FDIC cert ' || f.cert) AS name
               FROM bank_financials f LEFT JOIN bank_registry r ON r.cert = f.cert
               WHERE f.repdte = ? AND f.fed_district = ? AND f.total_assets_k IS NOT NULL
               ORDER BY f.total_assets_k DESC LIMIT ?""",
            (latest, district, n),
        ).fetchall()
    return [dict(r) for r in rows]


def get_bank_assets_in_district(certs: list[int], district: int) -> list[dict]:
    if not certs:
        return []
    marks = ",".join("?" * len(certs))
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT cert, repdte, total_assets_k FROM bank_financials
                WHERE fed_district = ? AND cert IN ({marks}) AND total_assets_k IS NOT NULL""",
            [district, *certs],
        ).fetchall()
    return [{"cert": r["cert"], "repdte": r["repdte"], "assets": r["total_assets_k"] * 1000} for r in rows]


def get_bank_history(cert: int) -> list[dict]:
    """One bank's quarters, each with its as-of district, that district's
    total and the bank's rank in it, plus U.S. total and national rank —
    all computed at read time from bank_financials."""
    with get_conn() as conn:
        rows = conn.execute(
            """WITH b AS (SELECT * FROM bank_financials WHERE cert = ?)
               SELECT b.repdte, b.fed_district, b.total_assets_k, b.deposits_k, b.equity_k,
                      (SELECT SUM(total_assets_k) FROM bank_financials x
                        WHERE x.repdte = b.repdte AND x.fed_district = b.fed_district) AS district_k,
                      (SELECT COUNT(*) FROM bank_financials x
                        WHERE x.repdte = b.repdte AND x.fed_district = b.fed_district
                          AND x.total_assets_k IS NOT NULL) AS district_n,
                      (SELECT COUNT(*) FROM bank_financials x
                        WHERE x.repdte = b.repdte AND x.fed_district = b.fed_district
                          AND x.total_assets_k > b.total_assets_k) AS district_ahead,
                      (SELECT SUM(total_assets_k) FROM bank_financials x WHERE x.repdte = b.repdte) AS us_k,
                      (SELECT COUNT(*) FROM bank_financials x
                        WHERE x.repdte = b.repdte AND x.total_assets_k > b.total_assets_k) AS us_ahead
               FROM b ORDER BY b.repdte""",
            (cert,),
        ).fetchall()

    def usd(k):
        return k * 1000 if k is not None else None

    out = []
    for r in rows:
        sized = r["total_assets_k"] is not None
        out.append({
            "date": r["repdte"],
            "fed_district": r["fed_district"],
            "total_assets": usd(r["total_assets_k"]),
            "deposits": usd(r["deposits_k"]),
            "equity": usd(r["equity_k"]),
            "district_assets": usd(r["district_k"]) if r["fed_district"] is not None else None,
            "district_count": r["district_n"] if r["fed_district"] is not None else None,
            "district_rank": r["district_ahead"] + 1 if sized and r["fed_district"] is not None else None,
            "us_assets": usd(r["us_k"]),
            "us_rank": r["us_ahead"] + 1 if sized else None,
        })
    return out



def _national_bank_asset_totals() -> list[dict]:
    """Per quarter, every real filing summed nationally (active, sized
    banks only — meaning every (cert, repdte) row with a non-NULL
    total_assets_k for that quarter; a bank that stops filing after being
    acquired/closed naturally drops out of later quarters on its own, no
    manufactured carry-forward, per the nulls-over-zeros convention). Same
    shape as get_district_quarter_totals but summed nationally rather than
    per-district — factored out as its own function since both
    get_bank_growth_vs_soma_growth and get_bank_growth_distribution need
    this exact per-quarter total and should compute it once, not twice."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT repdte, SUM(total_assets_k) AS assets_k
               FROM bank_financials WHERE total_assets_k IS NOT NULL
               GROUP BY repdte ORDER BY repdte"""
        ).fetchall()
    return [{"repdte": r["repdte"], "total_assets": r["assets_k"] * 1000} for r in rows]


def get_bank_growth_vs_soma_growth() -> list[dict]:
    """Story A (soma-bank-growth-spec.md): one quarterly row pairing total
    U.S. bank assets (bank_financials, every real filing that quarter,
    summed) against Fed SOMA holdings (fed_soma_holdings, the real
    NY-Fed-published level, resampled to quarter-end via the AS-OF
    nearest-date-on-or-before convention — see fed_structure._asof, the
    same helper districts_history() already uses for H.4.1 vs.
    bank_financials). A read-time join of two independently-measured,
    already-ingested series — no new upstream fetch. Two real totals shown
    side by side for comparison; this function computes no causal claim and
    none should be drawn from its output."""
    from . import fed_structure  # local import: fed_structure imports db, avoids a circular import at module load

    totals = _national_bank_asset_totals()
    soma_asof_rows = [{"date": h["as_of_date"], "value": h["total"]} for h in get_fed_soma_holdings() if h["total"] is not None]

    out = []
    prev_bank_assets = None
    prev_soma = None
    for t in totals:
        soma_level = fed_structure._asof(soma_asof_rows, t["repdte"])
        out.append({
            "quarter": t["repdte"],
            "total_bank_assets": t["total_assets"],
            "bank_assets_qoq_change": (t["total_assets"] - prev_bank_assets) if prev_bank_assets is not None else None,
            "soma_holdings": soma_level,
            "soma_qoq_change": (soma_level - prev_soma) if (soma_level is not None and prev_soma is not None) else None,
        })
        prev_bank_assets = t["total_assets"]
        prev_soma = soma_level if soma_level is not None else prev_soma
    return out


def get_bank_growth_distribution(n: int = 10) -> dict:
    """Story B (soma-bank-growth-spec.md): does a fixed cohort of the N
    largest banks (by CURRENT/latest total_assets_k — a stable cohort
    tracked across all quarters, not re-ranked each quarter, so the trend
    line reads as "these same banks over time" rather than a noisier
    different-banks-each-quarter series) capture a disproportionate share
    of the system's quarterly growth, and does that share move alongside
    Fed SOMA activity? Growth share is against NET SYSTEM-WIDE growth (this
    quarter's total_bank_assets delta from get_bank_growth_vs_soma_growth,
    reused rather than recomputed) — matches Story A's own delta exactly,
    can legitimately exceed 100% or go negative in an odd quarter (that's a
    real, informative reading, never clamped or hidden). Correlation only;
    no causal claim is supported by this data, per the same standing rule
    as Story A."""
    with get_conn() as conn:
        latest = conn.execute(
            "SELECT MAX(repdte) FROM bank_financials WHERE total_assets_k IS NOT NULL"
        ).fetchone()[0]
        cohort_rows = [] if latest is None else conn.execute(
            """SELECT f.cert, COALESCE(r.name, 'FDIC cert ' || f.cert) AS name, f.total_assets_k
               FROM bank_financials f LEFT JOIN bank_registry r ON r.cert = f.cert
               WHERE f.repdte = ? AND f.total_assets_k IS NOT NULL
               ORDER BY f.total_assets_k DESC LIMIT ?""",
            (latest, n),
        ).fetchall()
        cohort = [{"cert": r["cert"], "name": r["name"], "total_assets_k": r["total_assets_k"]} for r in cohort_rows]
        certs = [c["cert"] for c in cohort]

        per_quarter_top_n: dict[str, float] = {}
        if certs:
            marks = ",".join("?" * len(certs))
            for r in conn.execute(
                f"""SELECT repdte, SUM(total_assets_k) AS assets_k FROM bank_financials
                    WHERE cert IN ({marks}) AND total_assets_k IS NOT NULL GROUP BY repdte""",
                certs,
            ).fetchall():
                per_quarter_top_n[r["repdte"]] = r["assets_k"] * 1000

    system_series = get_bank_growth_vs_soma_growth()  # reuse Story A's own per-quarter totals, never recomputed twice
    series = []
    prev_top_n_total = None
    for q in system_series:
        top_n_total = per_quarter_top_n.get(q["quarter"])
        top_n_qoq_change = (top_n_total - prev_top_n_total) if (top_n_total is not None and prev_top_n_total is not None) else None
        system_qoq_change = q["bank_assets_qoq_change"]
        top_n_growth_share = (
            top_n_qoq_change / system_qoq_change
            if (top_n_qoq_change is not None and system_qoq_change not in (None, 0))
            else None
        )
        series.append({
            "quarter": q["quarter"],
            "top_n_total": top_n_total,
            "top_n_qoq_change": top_n_qoq_change,
            "top_n_growth_share": top_n_growth_share,
            "system_qoq_change": system_qoq_change,
            "soma_qoq_change": q["soma_qoq_change"],
        })
        if top_n_total is not None:
            prev_top_n_total = top_n_total
    return {"cohort": cohort, "series": series}


def get_top_banks(n: int = 100, members_only: bool = True) -> dict:
    """The n largest ACTIVE banks by total assets (latest Call Report), plus
    the population they're a share of: all active sized banks, or only Fed
    members (national + state member banks) when members_only."""
    where = "active = 1 AND total_assets_k IS NOT NULL"
    if members_only:
        where += " AND charter_class IN ('N','SM')"
    with get_conn() as conn:
        agg = conn.execute(f"SELECT COUNT(*) AS c, SUM(total_assets_k) AS a, MAX(financials_as_of) AS asof FROM bank_registry WHERE {where}").fetchone()
        rows = conn.execute(
            f"""SELECT cert, name, fed_rssd, charter_class, regulator, fed_district,
                       holding_company, holding_company_rssd, city, state, active, inactive_date,
                       total_assets_k, deposits_k, equity_k, financials_as_of
                FROM bank_registry WHERE {where}
                ORDER BY total_assets_k DESC LIMIT ?""",
            (n,),
        ).fetchall()
    return {
        "banks": [_bank_row(r) for r in rows],
        "population_count": agg["c"],
        "population_assets": agg["a"] * 1000 if agg["a"] is not None else None,
        "financials_as_of": agg["asof"],
        "members_only": members_only,
    }


# --- Trading Simulator (margin-simulator-spec.md) ---------------------------

_FUTURES_MARGIN_COLS = (
    "contract", "effective_date", "basis", "initial_pct", "maintenance_pct",
    "initial_margin_usd", "maintenance_margin_usd", "source_note", "source_url", "loaded_at",
)


def replace_futures_margins(rows: list[dict]):
    """Replace-all load of the margin seed — the seed file is the record."""
    with get_conn() as conn:
        conn.execute("DELETE FROM futures_margin_requirements")
        conn.executemany(
            f"INSERT INTO futures_margin_requirements ({', '.join(_FUTURES_MARGIN_COLS)}) "
            f"VALUES ({', '.join(':' + c for c in _FUTURES_MARGIN_COLS)})",
            [{c: r.get(c) for c in _FUTURES_MARGIN_COLS} for r in rows],
        )


def get_futures_margins(contract: str | None = None) -> list[dict]:
    """Every margin row, oldest effective_date first, optionally for one contract."""
    query = "SELECT * FROM futures_margin_requirements"
    params: tuple = ()
    if contract:
        query += " WHERE contract = ?"
        params = (contract,)
    query += " ORDER BY contract, effective_date"
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


_SCENARIO_JSON_COLS = ("participants", "margin_rate_used", "price_source_params")


def _scenario_row(r) -> dict:
    out = dict(r)
    for c in _SCENARIO_JSON_COLS:
        out[c] = json.loads(out[c]) if out[c] is not None else None
    return out


def _scenario_params(fields: dict) -> dict:
    return {
        "scenario_name": fields["scenario_name"],
        "contract": fields["contract"],
        "participants": json.dumps(fields["participants"]),
        "margin_rate_used": json.dumps(fields["margin_rate_used"]) if fields.get("margin_rate_used") is not None else None,
        "price_source_type": fields["price_source_type"],
        "price_source_params": json.dumps(fields["price_source_params"]) if fields.get("price_source_params") is not None else None,
    }


def create_margin_sim_scenario(fields: dict) -> int:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO margin_sim_scenario (scenario_name, contract, participants, margin_rate_used,
                   price_source_type, price_source_params, created_at, updated_at)
               VALUES (:scenario_name, :contract, :participants, :margin_rate_used,
                   :price_source_type, :price_source_params, :now, :now)""",
            {**_scenario_params(fields), "now": now},
        )
        return cur.lastrowid


def update_margin_sim_scenario(scenario_id: int, fields: dict) -> bool:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE margin_sim_scenario SET scenario_name = :scenario_name, contract = :contract,
                   participants = :participants, margin_rate_used = :margin_rate_used,
                   price_source_type = :price_source_type, price_source_params = :price_source_params,
                   updated_at = :now
               WHERE id = :id""",
            {**_scenario_params(fields), "now": now, "id": scenario_id},
        )
        return cur.rowcount > 0


def get_margin_sim_scenarios() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM margin_sim_scenario ORDER BY updated_at DESC, id DESC").fetchall()
    return [_scenario_row(r) for r in rows]


def get_margin_sim_scenario(scenario_id: int) -> dict | None:
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM margin_sim_scenario WHERE id = ?", (scenario_id,)).fetchone()
    return _scenario_row(r) if r else None


def delete_margin_sim_scenario(scenario_id: int) -> bool:
    with get_conn() as conn:
        return conn.execute("DELETE FROM margin_sim_scenario WHERE id = ?", (scenario_id,)).rowcount > 0
