import { useState, useEffect, useCallback, useMemo, useRef } from "react";
import {
  ResponsiveContainer, PieChart, Pie, Cell, ComposedChart, Area, Line,
  XAxis, YAxis, CartesianGrid, Tooltip,
} from "recharts";
import { TEXT_MUTED, TEXT_SUBTLE } from "./palette";
import { apiFetch } from "./api_client";
import { resizeImage } from "./image_resize";
import { evaluatePurchase } from "./purchase_eval";
import { WIN_COLOR, LOSS_COLOR } from "./money_supply_shared";
import {
  LensBar, useLens, lensRow, lensGroupTotals,
  fmtLensAmount, fmtLensChange, lensMeltStyle,
} from "./stack_lens";

// Stack Tracker (specs/stackTracker-spec.md) — a personal CRUD inventory of
// physical silver/gold holdings, backed entirely by runtime/stack.db +
// runtime/stack_images/, never argentvigil.db. Melt value cross-reads AV's
// live spot price at read time (a read, not a write — persist-on-fetch is
// unaffected). Not a pricing authority for numismatic value — hand-entered
// or null, never estimated.
//
// Deliberately regressed to a minimal surface at the user's request
// ("just a spot to aggregate count and price data") — date/quantity/price
// paid/series is the primary entry shape, building toward "I have 7 2013
// Maples, 6 2014 Maples" via the Grouped by series view. The richer
// backend (photos, reference links, numismatic grading fields, per-item
// silver_weight_oz/gold_weight_oz) is untouched and still fully live —
// just tucked under each item's "Advanced" collapsible instead of being
// front-and-center in the Add flow.

const METALS = ["silver", "gold"];
// bimetallic is a valid backend value but deliberately not offered in the
// simplified Add form's metal picker — only surfaced in the full-page
// item editor, which covers every stack_items column.
const METALS_FULL = ["silver", "gold", "bimetallic"];
const FORMS = ["coin", "bar", "round", "other"];
// Geometric glyphs, one per form. Used wherever an item/group needs a
// compact form indicator (the flat list's per-row icon, a group row's
// form-mix breakdown) — colored by metal (gold vs. silver/other) so the
// same glyph set also discerns "gold bar" from "silver bar" at a glance,
// per the user's explicit request.
const FORM_ICONS = { coin: "●", bar: "▬", round: "○", other: "◆" };
function formIcon(form) {
  return FORM_ICONS[form] || "◆";
}
// Gold uses this app's existing established gold accent (silver_cot_
// tracker.jsx's Gold Net Long line/label color) rather than inventing a
// new hex value; silver/bimetallic/unknown fall back to this app's
// standard muted-text gray (used throughout this file for secondary
// text) since there's no pre-existing "silver" accent color to reuse.
const METAL_ICON_COLOR = { gold: "#c9a227" };
function metalIconColor(metal) {
  return METAL_ICON_COLOR[metal] || TEXT_MUTED;
}
const SERIES = [
  "American Eagle",
  "Canadian Maple Leaf",
  "Austrian Philharmonic",
  "British Britannia",
  "South African Krugerrand",
  "Australian Kangaroo/Kookaburra",
  "Mexican Libertad",
  "Chinese Silver Panda",
  "Ukraine Archangel Michael",
  "Niue",
  "APMEX",
  "US - Constitutional",
  "Other/Generic",
];
// Mirrors backend/stack.py's SUB_TYPES — see that list's comment for the
// full rationale. Short starter list; knownSubTypes (real distinct values
// already in use) is what actually grows this over time.
const SUB_TYPES = [
  "Washington Quarter",
  "Standing Liberty Quarter",
  "Barber Quarter",
  "Barber Half",
  "Kennedy Half",
  "Franklin Half",
  "Roosevelt Dime",
  "Mercury Dime",
  "Peace Dollar",
  "Morgan Dollar",
  "Maple Leaf",
  "Red-tailed Hawk",
  "Kookaburra",
  "Kangaroo",
  "Crocodile",
];
const GRADING_SERVICES = ["PCGS", "NGC", "ANACS", "Ungraded"];
// Mirrors backend/stack.py's UNIT_WEIGHT_QUICK_PICKS — oz per single unit.
// 0.1808 is the standard 90%-silver junk-silver quarter's actual silver
// content, per the user's real holding ("14 quarters, 2.5312 oz").
const UNIT_WEIGHT_QUICK_PICKS = [
  { label: "1 oz", value: "1" },
  { label: "10 oz", value: "10" },
  { label: "90% silver quarter (0.1808 oz)", value: "0.1808" },
  { label: "Custom", value: "custom" },
];

async function getJSON(url) {
  const res = await apiFetch(url);
  const data = await res.json();
  if (!res.ok || !data.success) throw new Error(data.detail || `request to ${url} failed`);
  return data.data;
}

async function postJSON(url, body) {
  const res = await apiFetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });
  const data = await res.json();
  if (!res.ok || !data.success) throw new Error(data.detail || `request to ${url} failed`);
  return data.data;
}

async function putJSON(url, body) {
  const res = await apiFetch(url, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });
  const data = await res.json();
  if (!res.ok || !data.success) throw new Error(data.detail || `request to ${url} failed`);
  return data.data;
}

async function deleteJSON(url) {
  const res = await apiFetch(url, { method: "DELETE" });
  const data = await res.json();
  if (!res.ok || !data.success) throw new Error(data.detail || `request to ${url} failed`);
  return data.data;
}

async function postForm(url, formData) {
  const res = await apiFetch(url, { method: "POST", body: formData });
  // A proxy-level rejection (e.g. nginx 413) is an HTML page, not JSON.
  const data = await res.json().catch(() => null);
  if (!res.ok || !data || !data.success) {
    if (res.status === 413) throw new Error("Photo is too large for the server to accept.");
    throw new Error((data && data.detail) || `upload failed (${res.status})`);
  }
  return data.data;
}

function fmtUsd(v) {
  if (v === null || v === undefined) return "—";
  return v.toLocaleString(undefined, { style: "currency", currency: "USD", maximumFractionDigits: 2 });
}

function fmtOz(v) {
  if (v === null || v === undefined) return "—";
  return `${v.toLocaleString(undefined, { maximumFractionDigits: 4 })} oz`;
}

// Bare number, no "oz" suffix — for table cells that already sit under a
// "Total oz" column header, where repeating the unit on every row is
// redundant (per the user's own call).
function fmtOzBare(v) {
  if (v === null || v === undefined) return "—";
  return v.toLocaleString(undefined, { maximumFractionDigits: 4 });
}

const SERIES_CUSTOM_SENTINEL = "__custom__";

// Shared combo-box primitive: known values + a "Custom…" option that
// reveals a free-text input. A value typed once becomes a selectable
// quick-pick from then on (the caller merges it into `knownValues`), so
// nothing is ever only reachable by re-typing it. Backs both SeriesInput
// and SubTypeInput below — same interaction, different value lists.
function ComboInput({ value, onChange, blankLabel, options, placeholder }) {
  const isCustom = value !== "" && !options.includes(value);
  const [customMode, setCustomMode] = useState(isCustom);

  function handleSelectChange(e) {
    if (e.target.value === SERIES_CUSTOM_SENTINEL) {
      setCustomMode(true);
      onChange("");
    } else {
      setCustomMode(false);
      onChange(e.target.value);
    }
  }

  return (
    <>
      <select className="stack-combo-select" value={customMode ? SERIES_CUSTOM_SENTINEL : value} onChange={handleSelectChange}>
        <option value="">{blankLabel}</option>
        {options.map((s) => <option key={s} value={s}>{s}</option>)}
        <option value={SERIES_CUSTOM_SENTINEL}>Custom…</option>
      </select>
      {customMode && (
        <input
          className="research-input"
          placeholder={placeholder}
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
      )}
    </>
  );
}

// Series is freehand text server-side (per the user's "this DB is mine"
// call — a casino chip's series is just as valid as "Canadian Maple
// Leaf"), and SERIES is only the seed list of common-case quick-picks.
// `knownSeries` (any distinct series values already in use, sourced from
// the item list — see callers) is merged in so a custom series typed once
// becomes a selectable quick-pick from then on. Shared across the Add/
// Edit/Bulk-update forms so all three offer the same picker rather than
// drifting into three slightly different inputs. `blankLabel` differs per
// call site ("No series" vs. "Series — leave unchanged" for bulk update).
function SeriesInput({ value, onChange, blankLabel, knownSeries }) {
  const options = useMemo(() => {
    const merged = new Set([...SERIES, ...(knownSeries || []).filter(Boolean)]);
    return [...merged].sort((a, b) => a.localeCompare(b));
  }, [knownSeries]);
  return (
    <ComboInput
      value={value} onChange={onChange} blankLabel={blankLabel} options={options}
      placeholder="Type a series, e.g. 'Luxor'"
    />
  );
}

// sub_type — the optional second tier under series (Washington Quarter/
// Barber Half/etc under "US - Constitutional"; Maple Leaf/Red-tailed Hawk
// under "Canada - Bullion"). Same combo-box mechanics as SeriesInput —
// SUB_TYPES is a short starter list, `knownSubTypes` (real distinct values
// already in use, computed client-side same as knownSeriesNames) is what
// actually grows this over time.
function SubTypeInput({ value, onChange, blankLabel, knownSubTypes }) {
  const options = useMemo(() => {
    const merged = new Set([...SUB_TYPES, ...(knownSubTypes || []).filter(Boolean)]);
    return [...merged].sort((a, b) => a.localeCompare(b));
  }, [knownSubTypes]);
  return (
    <ComboInput
      value={value} onChange={onChange} blankLabel={blankLabel} options={options}
      placeholder="Type a sub-type, e.g. 'Kookaburra'"
    />
  );
}

// Group-by dropdown — Date/Series/Metal/Form, or "none" for the flat
// list. Grouped by date is the default per the user's earlier request
// ("I only want to see the aggregate when I first open the tab").
// Computed entirely client-side from `items` (see groupItemsBy below) —
// items already carry every field (series/metal/form/purchase_date/
// total_weight_oz/melt_value/purchase_price) needed to group+rollup by
// any of the four, so this no longer needs the two dedicated
// date-summary/series-summary backend fetches an earlier version used
// (those routes/functions stay live server-side — series_summary/
// date_summary have their own tests and are a reasonable small public
// API on their own — the frontend just stopped being their only caller's
// use case now that grouping generalized to 4 dimensions).
const GROUP_BY_OPTIONS = [
  { key: "date", label: "Date" },
  { key: "series", label: "Series" },
  { key: "metal", label: "Metal" },
  { key: "form", label: "Form" },
  { key: "none", label: "Flat list" },
];

// One key-fn per group dimension — the group LABEL an item belongs
// under. Missing values get an explicit "Unknown ___" bucket (matching
// stack.date_summary's existing "Unknown date" convention) rather than
// silently dropping the item from every group.
// sub_type is deliberately NOT in GROUP_BY_OPTIONS — per the user's
// explicit call, it's only ever viewed nested under its series (see the
// activeSeriesGroup drilldown below), never a top-level group-by
// dimension of its own. Kept in GROUP_KEY_FNS anyway so groupItemsBy can
// still be called with dimension="sub_type" for that one nested case.
const GROUP_KEY_FNS = {
  date: (i) => i.purchase_date || "Unknown date",
  series: (i) => i.series || i.description || "Unknown series",
  sub_type: (i) => i.sub_type || "Unspecified",
  metal: (i) => i.metal || "Unknown metal",
  form: (i) => i.form || "Unknown form",
};

// Generic replacement for the old series_summary/date_summary split —
// groups already-filtered items by whichever dimension is active and
// rolls up the same per-group totals GroupList expects (item_count/
// total_count/total_weight_oz/total_melt_value/total_spent/item_ids),
// nulls-over-zeros throughout (a group with no real melt_value anywhere
// in it reports null, not 0 — same convention backend/stack.py's
// _summarize_group already established, mirrored here since this now
// runs client-side instead of round-tripping through it).
function groupItemsBy(items, dimension) {
  const keyFn = GROUP_KEY_FNS[dimension];
  const groups = new Map();
  for (const item of items) {
    const label = keyFn(item);
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(item);
  }
  // Metal+form breakdown discerns "silver bar" from "gold bar" (per the
  // user's explicit request), not just form alone — skipped on whichever
  // group-by dimension(s) already collapse that axis to one value (every
  // member of a Metal group shares one metal; every member of a Form
  // group shares one form), since the breakdown would be partially or
  // fully redundant with the group label itself.
  const breakMetal = dimension !== "metal";
  const breakForm = dimension !== "form";
  const summaries = [];
  for (const [label, members] of groups) {
    let totalCount = 0, totalOz = null, totalMelt = null, totalSpent = null;
    // Count breakdown within this group (e.g. "●12 ▬4", colored by
    // metal) — how many of this group's items are gold/silver coins vs.
    // bars vs. rounds, shown in its own Count column rather than folded
    // into Total oz.
    const byMetalForm = new Map();
    for (const m of members) {
      totalCount += m.count || 1;
      if (m.total_weight_oz !== null && m.total_weight_oz !== undefined) totalOz = (totalOz || 0) + m.total_weight_oz;
      if (m.melt_value !== null && m.melt_value !== undefined) totalMelt = (totalMelt || 0) + m.melt_value;
      if (m.purchase_price !== null && m.purchase_price !== undefined) totalSpent = (totalSpent || 0) + m.purchase_price;
      if (breakMetal || breakForm) {
        const metalKey = breakMetal ? m.metal || "other" : null;
        const formKey = breakForm ? m.form || "other" : null;
        const key = `${metalKey}|${formKey}`;
        const entry = byMetalForm.get(key) || { metal: metalKey, form: formKey, count: 0 };
        entry.count += m.count || 1;
        byMetalForm.set(key, entry);
      }
    }
    summaries.push({
      label,
      series: dimension === "series" ? (members[0].series || null) : undefined,
      item_count: members.length,
      total_count: totalCount,
      total_weight_oz: totalOz,
      total_melt_value: totalMelt,
      total_spent: totalSpent,
      by_metal_form: [...byMetalForm.values()].sort((a, b) => {
        if (a.metal !== b.metal) return (a.metal || "").localeCompare(b.metal || "");
        return FORMS.indexOf(a.form) - FORMS.indexOf(b.form);
      }),
      item_ids: members.map((m) => m.id),
    });
  }
  return summaries;
}

export default function StackTracker() {
  const [groupBy, setGroupBy] = useState("date"); // "date" | "series" | "metal" | "form" | "none"
  const [view, setView] = useState("list"); // "list" | "detail" | "add"
  const [metalFilter, setMetalFilter] = useState("all"); // "all" | "silver" | "gold"
  const [formFilter, setFormFilter] = useState("all"); // "all" | "coin" | "bar" | "round" | "other"
  const [dateFromFilter, setDateFromFilter] = useState(""); // "" | "YYYY-MM-DD"
  const [dateToFilter, setDateToFilter] = useState("");
  const [photoFilter, setPhotoFilter] = useState("all"); // "all" | "has" | "none"
  // The ONE legend for the Charts pane (sits under the pie) — a
  // multi-select set of series names currently shown. Every chart on the
  // pane (pie, oz-growth, cost-basis) and the DCA strip all render only
  // the selected series. `null` means "not initialized yet / show all";
  // once the series list loads it's seeded to the full set (everything
  // on). Per the user's request: one legend, both charts react, each
  // series individually togglable, charts rebuild dynamically.
  const [selectedSeries, setSelectedSeries] = useState(null);
  const [items, setItems] = useState([]);
  const [summary, setSummary] = useState(null);
  const [listError, setListError] = useState(null);
  const [activeItemId, setActiveItemId] = useState(null);
  const [activeGroupIds, setActiveGroupIds] = useState(null); // item ids of the drilled-into group, or null
  // When groupBy==="series" and a clicked series group has 2+ distinct
  // sub_type values among its members, activeSeriesGroupIds holds that
  // series' item ids so a SECOND GroupList (grouped by sub_type, scoped to
  // just those items) renders before the flat ItemList — the nested
  // series -> sub_type -> items drilldown from the design mockup. A series
  // where every member's sub_type is null/the-same-single-value skips this
  // middle level entirely (see handleOpenGroup below) and activeGroupIds
  // is set directly instead, same as before this feature existed.
  const [activeSeriesGroupIds, setActiveSeriesGroupIds] = useState(null);
  const [activeSeriesLabel, setActiveSeriesLabel] = useState(null);

  const refresh = useCallback(() => {
    getJSON("/api/stack/items/db").then(setItems).catch((err) => setListError(err.message));
    getJSON("/api/stack/summary/db").then(setSummary).catch(() => {});
  }, []);

  // Every real series value in use, across the WHOLE portfolio
  // (unfiltered) — feeds both the Charts legend/DCA strip (allSeriesNames,
  // weight-bearing only) and the series picker's quick-pick list
  // (knownSeriesNames, every real value regardless of weight — a custom
  // series typed on an item with no weight yet must still show up as a
  // pick next time). Computed directly from `items` now that grouping
  // dropped its dedicated backend fetches — same series-or-description
  // fallback stack.series_summary already used.
  const allSeriesNames = useMemo(() => {
    const totals = new Map();
    for (const item of items) {
      if (!item.total_weight_oz) continue;
      const key = item.series || item.description;
      totals.set(key, (totals.get(key) || 0) + item.total_weight_oz);
    }
    return [...totals.keys()];
  }, [items]);
  const knownSeriesNames = useMemo(
    () => [...new Set(items.map((i) => i.series).filter(Boolean))],
    [items]
  );
  const knownSubTypeNames = useMemo(
    () => [...new Set(items.map((i) => i.sub_type).filter(Boolean))],
    [items]
  );
  useEffect(() => {
    if (allSeriesNames.length === 0) return;
    setSelectedSeries((prev) => {
      if (prev === null) return new Set(allSeriesNames);
      const known = new Set(allSeriesNames);
      const wasHidden = new Set([...known].filter((s) => !prev.has(s)));
      const next = new Set(allSeriesNames.filter((s) => !wasHidden.has(s)));
      return next.size === 0 ? new Set(allSeriesNames) : next;
    });
  }, [allSeriesNames]);

  useEffect(() => {
    if (view === "list") refresh();
  }, [view, refresh]);

  // The list view stays mounted (hidden) while an item or the Add form is
  // open, so Back returns to exactly where you were: open/closed panes,
  // drilled-into group, sort, selection. Only the scroll position needs
  // restoring by hand, since hiding the list collapses the page.
  const listScrollY = useRef(0);
  function leaveList(nextView) {
    listScrollY.current = window.scrollY;
    setView(nextView);
    window.scrollTo(0, 0);
  }

  function openItem(id) {
    setActiveItemId(id);
    leaveList("detail");
  }

  function backToList() {
    setActiveItemId(null);
    setView("list");
    requestAnimationFrame(() => window.scrollTo(0, listScrollY.current));
  }

  function switchGroupBy(nextGroupBy) {
    setGroupBy(nextGroupBy);
    setActiveGroupIds(null);
    setActiveSeriesGroupIds(null);
    setActiveSeriesLabel(null);
  }

  // Dispatches a GroupList row click. When grouped by series AND the
  // clicked group's members span 2+ distinct sub_type values, drop into
  // the middle sub_type-breakdown level instead of straight to items —
  // otherwise (every other dimension, or a series with no real sub_type
  // variation) behaves exactly as before this feature existed.
  function handleOpenGroup(group) {
    if (groupBy === "series") {
      const members = filteredItems.filter((i) => group.item_ids.includes(i.id));
      const distinctSubTypes = new Set(members.map((i) => i.sub_type).filter(Boolean));
      if (distinctSubTypes.size > 1) {
        setActiveSeriesGroupIds(group.item_ids);
        setActiveSeriesLabel(group.label);
        return;
      }
    }
    setActiveGroupIds(group.item_ids);
  }

  function backToSeriesGroups() {
    setActiveSeriesGroupIds(null);
    setActiveSeriesLabel(null);
    setActiveGroupIds(null);
  }

  // Metal, Form, Date-range, and Photos filters all apply the same way,
  // regardless of which grouping is active — everything downstream (the
  // list itself, the group rollups computed FROM this already-filtered
  // set via groupItemsBy, DCA, and the Charts pane) reads filteredItems,
  // so a filter change updates all of them together rather than needing
  // a separate recompute path per consumer (the old per-mode
  // filterGroups that recomputed group totals from a fetched group's
  // item_ids is gone — groupItemsBy always groups the already-filtered
  // items directly). Photos is client-side only (items already carry
  // photo_count from list_items' LEFT JOIN — no backend filter param
  // needed, unlike metal/form/date which the value-history fetch also
  // has to pass server-side).
  const filteredItems = items.filter(
    (i) =>
      (metalFilter === "all" || i.metal === metalFilter) &&
      (formFilter === "all" || i.form === formFilter) &&
      (!dateFromFilter || (i.purchase_date && i.purchase_date >= dateFromFilter)) &&
      (!dateToFilter || (i.purchase_date && i.purchase_date <= dateToFilter)) &&
      (photoFilter === "all" || (photoFilter === "has" ? i.photo_count > 0 : !i.photo_count))
  );

  // Stack Lens: one toggle re-denominates the table's own Paid / Melt /
  // Change columns (specs/stack-lens-spec.md). Always opens in USD.
  const [lens, setLens] = useState("usd");
  const [lensGrams, setLensGrams] = useState(false);
  const lensState = useLens(filteredItems.map((i) => i.id), items.length, items);
  const lensCtx = { state: lensState, lens, grams: lensGrams };
  const [showEvaluator, setShowEvaluator] = useState(false);

  return (
    <div className="app-shell">
      <div className="comex-panel">
        <div className="comex-panel-header">
          <span>Stack</span>
          {view === "list" && (
            <button type="button" onClick={() => setShowEvaluator((v) => !v)} aria-expanded={showEvaluator}>
              {showEvaluator ? "✕ Close evaluator" : "Evaluate a purchase"}
            </button>
          )}
        </div>
        <div hidden={view !== "list"}>
            <DcaStrip
              summary={summary}
              items={filteredItems}
              metalFilter={metalFilter}
              formFilter={formFilter}
              selectedSeries={selectedSeries}
              allSeriesNames={allSeriesNames}
            />
            <HoldingsLine summary={summary} />
            {showEvaluator && <PurchaseEvaluator summary={summary} />}

            <StackCharts
              items={filteredItems}
              metalFilter={metalFilter}
              formFilter={formFilter}
              dateFromFilter={dateFromFilter}
              dateToFilter={dateToFilter}
              selectedSeries={selectedSeries}
              allSeriesNames={allSeriesNames}
              onToggleSeries={(name) =>
                setSelectedSeries((prev) => {
                  const base = prev ?? new Set(allSeriesNames);
                  const next = new Set(base);
                  if (next.has(name)) next.delete(name);
                  else next.add(name);
                  // Never let the pane go fully empty — toggling off the
                  // last one snaps back to all-on.
                  return next.size === 0 ? new Set(allSeriesNames) : next;
                })
              }
              onSelectOnly={(name) => setSelectedSeries(new Set([name]))}
              onSelectAll={() => setSelectedSeries(new Set(allSeriesNames))}
            />

            <details className="collapsible-pane">
              <summary className="collapsible-pane-title">Purchase history</summary>
              <div className="collapsible-pane-body">
                <LensBar lensState={lensState} lens={lens} setLens={setLens} grams={lensGrams} setGrams={setLensGrams} onBackfilled={refresh} />
                <div className="research-input-row" style={{ margin: "12px 0", flexWrap: "wrap" }}>
                  <button type="button" onClick={() => leaveList("add")}>+ Add</button>
                  <label className="form-inline-label">
                    Group by
                    <select
                      value={groupBy}
                      onChange={(e) => switchGroupBy(e.target.value)}
                    >
                      {GROUP_BY_OPTIONS.map((o) => (
                        <option key={o.key} value={o.key}>{o.label}</option>
                      ))}
                    </select>
                  </label>
                  <select value={metalFilter} onChange={(e) => setMetalFilter(e.target.value)}>
                    <option value="all">All metals</option>
                    <option value="silver">Silver</option>
                    <option value="gold">Gold</option>
                  </select>
                  <select value={formFilter} onChange={(e) => setFormFilter(e.target.value)}>
                    <option value="all">All forms</option>
                    {FORMS.map((f) => (
                      <option key={f} value={f}>{f[0].toUpperCase() + f.slice(1)}</option>
                    ))}
                  </select>
                  <label className="form-inline-label">
                    From
                    <input type="date" value={dateFromFilter} onChange={(e) => setDateFromFilter(e.target.value)} />
                  </label>
                  <label className="form-inline-label">
                    To
                    <input type="date" value={dateToFilter} onChange={(e) => setDateToFilter(e.target.value)} />
                  </label>
                  {(dateFromFilter || dateToFilter) && (
                    <button type="button" onClick={() => { setDateFromFilter(""); setDateToFilter(""); }}>
                      Clear dates
                    </button>
                  )}
                  <select value={photoFilter} onChange={(e) => setPhotoFilter(e.target.value)}>
                    <option value="all">All items</option>
                    <option value="has">📷 Has photos</option>
                    <option value="none">No photos</option>
                  </select>
                </div>
                <div className="comex-panel-note" style={{ margin: "-4px 0 8px" }}>
                  Form: {FORMS.map((f) => `${formIcon(f)} ${f[0].toUpperCase() + f.slice(1)}`).join("  ·  ")}
                  {"  —  color: "}
                  <span style={{ color: metalIconColor("gold") }}>● gold</span>
                  {" / "}
                  <span style={{ color: metalIconColor("silver") }}>● silver</span>
                </div>

                {groupBy === "none" && (
                  <ItemList lensCtx={lensCtx} items={filteredItems} error={listError} onOpen={openItem} onBulkUpdated={refresh} knownSeries={knownSeriesNames} knownSubTypes={knownSubTypeNames} />
                )}

                {/* Level 1: top-level groups (Date/Series/Metal/Form). */}
                {groupBy !== "none" && !activeSeriesGroupIds && !activeGroupIds && (
                  <GroupList
                    key={groupBy}
                    byDate={groupBy === "date"}
                    lensCtx={lensCtx}
                    groups={groupItemsBy(filteredItems, groupBy)}
                    error={listError}
                    onOpenGroup={handleOpenGroup}
                  />
                )}

                {/* Level 2 (series only): sub_type breakdown within the
                    clicked series — only reached when that series has 2+
                    distinct sub_type values (see handleOpenGroup); a series
                    with no real sub_type variation skips straight to Level 3. */}
                {groupBy === "series" && activeSeriesGroupIds && !activeGroupIds && (
                  <div>
                    <button type="button" onClick={backToSeriesGroups}>← Back to series groups</button>
                    <div className="comex-panel-note" style={{ margin: "4px 0" }}>{activeSeriesLabel}</div>
                    <GroupList
                      lensCtx={lensCtx}
                      groups={groupItemsBy(filteredItems.filter((i) => activeSeriesGroupIds.includes(i.id)), "sub_type")}
                      error={listError}
                      onOpenGroup={(g) => setActiveGroupIds(g.item_ids)}
                    />
                  </div>
                )}

                {/* Level 3 (or Level 2 for non-series dimensions): the actual items. */}
                {groupBy !== "none" && activeGroupIds && (
                  <div>
                    <button
                      type="button"
                      onClick={() => (activeSeriesGroupIds ? setActiveGroupIds(null) : backToSeriesGroups())}
                    >
                      ← Back to {activeSeriesGroupIds ? activeSeriesLabel : GROUP_BY_OPTIONS.find((o) => o.key === groupBy)?.label.toLowerCase()}
                    </button>
                    <ItemList
                      lensCtx={lensCtx}
                      items={filteredItems.filter((i) => activeGroupIds.includes(i.id))}
                      error={listError}
                      onOpen={openItem}
                      onBulkUpdated={refresh}
                      knownSeries={knownSeriesNames}
                      knownSubTypes={knownSubTypeNames}
                    />
                  </div>
                )}
              </div>
            </details>
        </div>
        {view === "detail" && <ItemDetail itemId={activeItemId} onBack={backToList} knownSeries={knownSeriesNames} knownSubTypes={knownSubTypeNames} />}
        {view === "add" && <AddForm onDone={backToList} onCancel={backToList} knownSeries={knownSeriesNames} knownSubTypes={knownSubTypeNames} />}
      </div>
    </div>
  );
}

// --- List view -------------------------------------------------------

// Second row of the Stack panel: ounces held (left) and current melt
// value (right) — melt only, at live spot, so numismatic value is not
// included. Nulls show "—", never 0.
function HoldingsLine({ summary }) {
  if (!summary) return null;
  const melt = summary.value_by_metal;
  // A held metal with no live spot makes the total unknown, not partial.
  const missingSpot =
    (summary.total_silver_oz > 0 && summary.spot_silver == null) ||
    (summary.total_gold_oz > 0 && summary.spot_gold == null);
  const meltTotal = missingSpot ? null : (melt?.silver || 0) + (melt?.gold || 0);
  const label = { color: TEXT_SUBTLE, fontSize: 11, fontWeight: 600, textTransform: "uppercase", letterSpacing: "0.06em" };
  return (
    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 12, flexWrap: "wrap", padding: "0 2px" }}>
      <span style={{ fontSize: 15 }}>
        <span style={label}>Ounces held </span>
        {fmtOz(summary.total_silver_oz)} Ag / {fmtOz(summary.total_gold_oz)} Au
      </span>
      <span style={{ fontSize: 15, textAlign: "right" }}>
        <span style={label}>Current melt value </span>
        {fmtUsd(meltTotal)}
      </span>
    </div>
  );
}

// DCA (dollar-cost-average) per metal — avg cost/oz actually paid, colored
// against live spot: green when spot is higher (your average buy-in is
// cheaper than today's price, a favorable position — matches this app's
// standing green=favorable/red=unfavorable convention) and red when spot
// is lower. Deliberately shows only the colored DCA figure, no spot price
// or % alongside it, per the user's explicit call.
// Green = you're underwater vs. spot (DCA > spot) = a buying opportunity,
// the actionable/favorable read for someone still accumulating. Red = your
// stack is already cheaper than spot (DCA < spot). This is deliberately
// the OPPOSITE of the gain/loss coloring elsewhere in this panel (green =
// currently profitable there) — DCA's color answers "should I buy more,"
// not "am I up or down," per the user's explicit correction.
function DcaLine({ label, dca, spot }) {
  if (dca === null || dca === undefined) return null;
  const color = spot === null || spot === undefined ? TEXT_MUTED : dca > spot ? "#4caf76" : "#e05252";
  return (
    <span style={{ fontSize: 15, fontWeight: 700, whiteSpace: "nowrap" }}>
      <span style={{ color: TEXT_SUBTLE, fontSize: 11, fontWeight: 600, textTransform: "uppercase", letterSpacing: "0.06em" }}>
        {label} DCA{" "}
      </span>
      <span style={{ color }}>{fmtUsd(dca)}/oz</span>
      {spot !== null && spot !== undefined && (
        <span className="comex-panel-note" style={{ fontSize: 11, fontWeight: 400 }}> (spot {fmtUsd(spot)}/oz)</span>
      )}
    </span>
  );
}

// DCA for one metal within an arbitrary item subset — spend/oz both
// accumulated from real per-item data, mirroring backend/stack.py's
// portfolio_summary silver_dca/gold_dca math (spend / oz, NULL if either
// side has no real data), so a filtered DCA is computed the same way the
// portfolio-wide one is, just over fewer rows.
function dcaForMetal(items, metal) {
  const metalItems = items.filter((i) => i.metal === metal);
  let spend = 0;
  let anySpend = false;
  let oz = 0;
  for (const item of metalItems) {
    if (item.purchase_price !== null && item.purchase_price !== undefined) {
      spend += item.purchase_price;
      anySpend = true;
    }
    oz += item.total_weight_oz || 0;
  }
  return anySpend && oz ? spend / oz : null;
}

function DcaStrip({ summary, items, metalFilter, formFilter, selectedSeries, allSeriesNames }) {
  if (!summary) return null;

  // `items` is already metal- and form-filtered by the parent. All series
  // selected AND All metals AND All forms = the whole-portfolio case, use
  // the backend's own summary figures. Any narrower scope (some series
  // hidden, or a metal/form filter) recomputes DCA over just the visible
  // items (client-side twin of the backend's spend÷oz).
  const sel = selectedSeries ?? new Set(allSeriesNames);
  const isAll = sel.size >= allSeriesNames.length && metalFilter === "all" && formFilter === "all";
  let silverDca = summary.silver_dca;
  let goldDca = summary.gold_dca;
  let scopeLabel = "";
  if (!isAll) {
    const scopedItems = items.filter((i) => sel.has(i.series || i.description));
    silverDca = dcaForMetal(scopedItems, "silver");
    goldDca = dcaForMetal(scopedItems, "gold");
    const parts = [];
    if (metalFilter !== "all") parts.push(metalFilter);
    if (formFilter !== "all") parts.push(formFilter);
    if (sel.size < allSeriesNames.length)
      parts.push(sel.size === 1 ? [...sel][0] : `${sel.size} series`);
    scopeLabel = parts.length ? ` (${parts.join(", ")})` : "";
  }
  if (silverDca === null && goldDca === null) return null;

  // No wrap: the two boxes are small enough to always sit on one line
  // (silver left, gold right), so they stay anchored instead of
  // reflowing/restacking as the chart pane below animates or as the DCA
  // figures/scope label change width.
  return (
    <div style={{ display: "flex", flexWrap: "nowrap", justifyContent: "space-between", gap: 12, overflowX: "auto" }}>
      {silverDca !== null && (
        <div className="comex-panel" style={{ padding: "8px 12px", flex: "0 0 auto" }}>
          <DcaLine label={`Silver${scopeLabel}`} dca={silverDca} spot={summary.spot_silver} />
        </div>
      )}
      {goldDca !== null && (
        <div className="comex-panel" style={{ padding: "8px 12px", flex: "0 0 auto", marginLeft: silverDca === null ? "auto" : undefined }}>
          <DcaLine label={`Gold${scopeLabel}`} dca={goldDca} spot={summary.spot_gold} />
        </div>
      )}
    </div>
  );
}

// Purchase Evaluator (specs/purchase-evaluator-spec.md) — a what-if
// sanity check: "how will this purchase change my DCA?" Nothing is
// persisted. Scope is always the whole metal (every Ag or every Au item,
// never the tab's filters), read from portfolio_summary so "DCA now"
// matches the unfiltered DCA strip. Price is all-in (shipping/tax
// included). DCA after is green when it goes down, red when it goes up,
// with an arrow + signed change so color is never the only cue.
function PurchaseEvaluator({ summary }) {
  const [metal, setMetal] = useState("silver");
  const [qty, setQty] = useState("1");
  const [unitPick, setUnitPick] = useState("1");
  const [unitCustom, setUnitCustom] = useState("");
  const [priceMode, setPriceMode] = useState("total");
  const [price, setPrice] = useState("");
  const [spotOverride, setSpotOverride] = useState({ silver: "", gold: "" });

  if (!summary) return null;
  const liveSpot = metal === "silver" ? summary.spot_silver : summary.spot_gold;
  const userSpot = spotOverride[metal];
  const spot = userSpot !== "" ? parseFloat(userSpot) : liveSpot;
  const pileOz = metal === "silver" ? summary.total_silver_oz : summary.total_gold_oz;
  const pileDca = metal === "silver" ? summary.silver_dca : summary.gold_dca;
  const spent = pileDca !== null && pileDca !== undefined && pileOz ? pileDca * pileOz : null;
  const unitOz = unitPick === "custom" ? unitCustom : unitPick;
  const qtyN = parseFloat(qty);
  const priceN = price === "" ? null : parseFloat(price);
  const totalPrice =
    priceN === null || !Number.isFinite(priceN) ? null
      : priceMode === "total" ? priceN
        : Number.isFinite(qtyN) ? priceN * qtyN : null;
  const r = evaluatePurchase({ spent, oz: pileOz, qty, unitOz, price: totalPrice, spot });

  const dcaColor = r.direction === "down" ? WIN_COLOR : r.direction === "up" ? LOSS_COLOR : TEXT_MUTED;
  const arrow = r.direction === "down" ? "▼" : r.direction === "up" ? "▲" : r.direction === "flat" ? "=" : "";
  const metalLabel = metal === "silver" ? "silver" : "gold";
  const label = { fontSize: 11, color: TEXT_SUBTLE, textTransform: "uppercase", letterSpacing: "0.06em", fontWeight: 600 };
  const big = { fontSize: 20, fontWeight: 700 };

  const cell = { display: "flex", flexDirection: "column", gap: 2 };
  return (
    <div style={{ border: "1px solid #2e3547", borderRadius: 6, padding: "14px 16px", background: "#10141b" }}>
      <div className="comex-panel-header" style={{ marginBottom: 12 }}>
        <span>Evaluate a purchase</span>
        <span className="comex-panel-note" style={{ textTransform: "none", letterSpacing: 0, fontWeight: 400 }}>
          What-if only — nothing is saved
        </span>
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "minmax(260px, 360px) 1fr", gap: 28, alignItems: "start" }}>
        {/* Inputs */}
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
          <FormField label="Metal">
            <select className="stack-combo-select" value={metal} onChange={(e) => setMetal(e.target.value)}>
              {METALS.map((m) => <option key={m} value={m}>{m}</option>)}
            </select>
          </FormField>
          <FormField label="Quantity">
            <input className="research-input" type="number" min="1" value={qty} onChange={(e) => setQty(e.target.value)} />
          </FormField>
          <FormField label="Weight each (fine oz)">
            <select className="stack-combo-select" value={unitPick} onChange={(e) => setUnitPick(e.target.value)}>
              {UNIT_WEIGHT_QUICK_PICKS.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
            </select>
          </FormField>
          {unitPick === "custom" ? (
            <FormField label="oz per unit">
              <input className="research-input" type="number" step="0.0001" value={unitCustom} onChange={(e) => setUnitCustom(e.target.value)} />
            </FormField>
          ) : <div />}
          <FormField label="Price, all-in">
            <select className="stack-combo-select" value={priceMode} onChange={(e) => setPriceMode(e.target.value)}>
              <option value="total">Total</option>
              <option value="unit">Per unit</option>
            </select>
          </FormField>
          <FormField label={priceMode === "total" ? "Total ($)" : "Per unit ($)"}>
            <input className="research-input" type="number" step="0.01" min="0" value={price} onChange={(e) => setPrice(e.target.value)} />
            {totalPrice !== null && priceMode === "unit" && <span className="comex-panel-note">= {fmtUsd(totalPrice)} total</span>}
            {totalPrice !== null && priceMode === "total" && Number.isFinite(qtyN) && qtyN > 0 && (
              <span className="comex-panel-note">= {fmtUsd(totalPrice / qtyN)} each</span>
            )}
          </FormField>
          <FormField label={userSpot !== "" ? "Your spot ($/oz)" : "Spot ($/oz, live)"}>
            <div style={{ display: "flex", gap: 4 }}>
              <input
                className="research-input" type="number" step="0.01" min="0"
                placeholder={liveSpot != null ? String(liveSpot) : "no live spot"}
                value={userSpot !== "" ? userSpot : liveSpot ?? ""}
                onChange={(e) => setSpotOverride((prev) => ({ ...prev, [metal]: e.target.value }))}
              />
              {userSpot !== "" && (
                <button type="button" onClick={() => setSpotOverride((prev) => ({ ...prev, [metal]: "" }))} title="Use live spot">↺</button>
              )}
            </div>
          </FormField>
        </div>

        {/* Results */}
        <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
          <div style={cell}>
            <div style={label}>All {metalLabel} DCA</div>
            <div style={big}>
              <span>{r.dcaNow !== null ? `${fmtUsd(r.dcaNow)}/oz` : "—"}</span>
              <span style={{ color: TEXT_MUTED, margin: "0 8px" }}>→</span>
              <span style={{ color: dcaColor }}>{r.dcaAfter !== null ? `${fmtUsd(r.dcaAfter)}/oz` : "—"}</span>
            </div>
            {r.dcaChange !== null && (
              <div style={{ color: dcaColor, fontWeight: 600 }}>
                {arrow} {r.dcaChange >= 0 ? "+" : "−"}{fmtUsd(Math.abs(r.dcaChange))}/oz
                {r.dcaChangePct !== null && ` (${r.dcaChangePct >= 0 ? "+" : "−"}${Math.abs(r.dcaChangePct).toFixed(1)}%)`}
              </div>
            )}
            {r.dcaNow === null && r.dcaAfter !== null && (
              <div className="comex-panel-note">This would be your first {metalLabel}.</div>
            )}
            {r.dcaNeutralPrice !== null && (
              <div className="comex-panel-note">Pay less than {fmtUsd(r.dcaNeutralPrice)} total and your DCA goes down.</div>
            )}
          </div>
          <div style={cell}>
            <div style={label}>Premium over spot</div>
            <div style={big}>
              {fmtUsd(r.premiumUsd)}
              <span style={{ fontSize: 14, fontWeight: 400, color: TEXT_MUTED }}>
                {r.premiumPerOz !== null ? `  ${fmtUsd(r.premiumPerOz)}/oz` : ""}
                {r.premiumPct !== null ? ` · ${r.premiumPct.toFixed(1)}%` : ""}
              </span>
            </div>
            <div className="comex-panel-note">
              Melt {fmtUsd(r.meltNew)} at {spot != null && Number.isFinite(spot) ? `${fmtUsd(spot)}/oz` : "— (no spot)"}
            </div>
          </div>
          {r.ozNew !== null && (
            <div className="comex-panel-note">
              {fmtOz(r.ozNew)} — {(r.shareOfPile * 100).toFixed(1)}% of your {metalLabel} after this purchase.
              DCA covers every {metalLabel} item, regardless of the filters below.
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

// --- Charts pane (2026-12-30 rework) -----------------------------------
// Pie = the stack today, in dollars (melt at live spot), one slice per
// series, gold series in shades of yellow and silver series in shades of
// grey so gold vs. silver reads at a glance. No date pin: always current.
// History chart = cost basis vs. what the stack was worth each week (real
// daily closes), with an Ounces view for size.

// Endpoints of each metal's shade ramp, light to dark.
const GOLD_RAMP = ["#f7e48a", "#8a6a14"];
const SILVER_RAMP = ["#eef0f3", "#5d6472"];
const GOLD_BASE = "#d4af37";
const SILVER_BASE = "#a8afba";
const COST_COLOR = "#c8d0de";

function hexToRgb(h) {
  const n = parseInt(h.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
// n evenly spaced shades from ramp[0] to ramp[1]; a single shade sits mid-ramp.
function shadeRamp([from, to], n) {
  const a = hexToRgb(from);
  const b = hexToRgb(to);
  return Array.from({ length: n }, (_, i) => {
    const t = n === 1 ? 0.5 : i / (n - 1);
    const c = a.map((v, k) => Math.round(v + (b[k] - v) * t));
    return `#${c.map((v) => v.toString(16).padStart(2, "0")).join("")}`;
  });
}

// One pie slice per (series, metal): a series holding both metals (e.g.
// silver and gold Maple Leafs) gets a grey slice AND a yellow slice, never
// one merged slice under whichever metal is bigger. Bimetallic items count
// as gold. Items with no live melt value add nothing (never a guess); they
// are only counted so the UI can say they were left out.
function sliceTodayValues(items) {
  const byKey = new Map();
  for (const i of items) {
    const name = i.series || i.description;
    const metal = i.metal === "silver" ? "silver" : "gold";
    const key = `${name}|${metal}`;
    const g = byKey.get(key) || { key, name, metal, value: 0, oz: 0, unpriced: 0 };
    if (i.total_weight_oz) g.oz += i.total_weight_oz;
    if (i.melt_value == null) {
      if (i.total_weight_oz) g.unpriced += 1;
    } else {
      g.value += i.melt_value;
    }
    byKey.set(key, g);
  }
  // Label a slice with its metal only when its series has both.
  const metalsBySeries = new Map();
  for (const g of byKey.values()) {
    metalsBySeries.set(g.name, (metalsBySeries.get(g.name) || 0) + 1);
  }
  return [...byKey.values()].map((g) => ({
    ...g,
    label: metalsBySeries.get(g.name) > 1 ? `${g.name} (${g.metal})` : g.name,
  }));
}

// Stable order and color per slice: gold slices first, then silver, each
// largest-first, shaded light to dark within its family.
function sliceColorsByMetal(slices) {
  const order = [];
  const colors = new Map();
  for (const [metal, ramp] of [["gold", GOLD_RAMP], ["silver", SILVER_RAMP]]) {
    const group = slices
      .filter((s) => s.metal === metal)
      .sort((a, b) => b.value - a.value || a.name.localeCompare(b.name));
    const shades = shadeRamp(ramp, group.length);
    group.forEach((s, i) => {
      order.push(s.key);
      colors.set(s.key, shades[i]);
    });
  }
  return { order, colors };
}

function pieSliceLabel({ percent }) {
  return percent >= 0.04 ? `${(percent * 100).toFixed(0)}%` : "";
}

function SeriesPieTooltip({ active, payload, total, measure }) {
  if (!active || !payload?.length) return null;
  const d = payload[0].payload;
  return (
    <div style={{ background: "#1a1f2b", border: "1px solid #2e3547", padding: "6px 10px" }}>
      <div style={{ color: "#c8d0de", fontWeight: 600 }}>{d.name}</div>
      <div style={{ color: TEXT_MUTED }}>
        {measure === "oz" ? fmtOz(d.value) : fmtUsd(d.value)}{total ? ` · ${((d.value / total) * 100).toFixed(1)}%` : ""}
      </div>
    </div>
  );
}

const HISTORY_MODES = [
  { key: "usd", label: "Dollars" },
  { key: "silver_oz", label: "Silver oz" },
  { key: "gold_oz", label: "Gold oz" },
];

const HISTORY_LEGEND = {
  usd: [
    { key: "silver_value", label: "Silver value", color: SILVER_BASE,
      eli5: "What the silver you held that week was worth at that week's real silver close. Stacked under gold." },
    { key: "gold_value", label: "Gold value", color: GOLD_BASE,
      eli5: "What the gold you held that week was worth at that week's real gold close, stacked on top of silver. The top edge is the whole stack's melt value." },
    { key: "spend", label: "Cost basis", color: COST_COLOR,
      eli5: "Total you had paid by that week (all-in, as entered). It steps up on each purchase date. Stack above this line = worth more than you paid." },
  ],
  silver_oz: [
    { key: "silver_oz", label: "Silver oz held", color: SILVER_BASE,
      eli5: "Fine ounces of silver held as of each week. It only rises when you buy, so this is the size of the pile, not its value." },
  ],
  gold_oz: [
    { key: "gold_oz", label: "Gold oz held", color: GOLD_BASE,
      eli5: "Fine ounces of gold held as of each week. It only rises when you buy, so this is the size of the pile, not its value." },
  ],
};

function HistoryTooltip({ active, payload, label, mode }) {
  if (!active || !payload?.length) return null;
  const r = payload[0].payload;
  const line = (text, color) => <div style={{ color }}>{text}</div>;
  return (
    <div style={{ background: "#1a1f2b", border: "1px solid #2e3547", padding: "6px 10px" }}>
      <div style={{ color: "#c8d0de", fontWeight: 600 }}>Week of {label}</div>
      {mode === "usd" ? (
        <>
          {line(`Stack value: ${fmtUsd(r.melt_value)}`, "#c8d0de")}
          {r.gold_oz > 0 && line(`  Gold: ${fmtUsd(r.gold_value)}`, GOLD_BASE)}
          {r.silver_oz > 0 && line(`  Silver: ${fmtUsd(r.silver_value)}`, SILVER_BASE)}
          {line(`Cost basis: ${fmtUsd(r.spend)}`, TEXT_MUTED)}
          {r.gain != null && line(`${r.gain >= 0 ? "+" : ""}${fmtUsd(r.gain)} vs. cost`, r.gain >= 0 ? WIN_COLOR : LOSS_COLOR)}
        </>
      ) : mode === "silver_oz" ? (
        line(`Silver held: ${fmtOz(r.silver_oz)}`, SILVER_BASE)
      ) : (
        line(`Gold held: ${fmtOz(r.gold_oz)}`, GOLD_BASE)
      )}
    </div>
  );
}

// Date-range presets for the history chart (same format as the CoT
// panel's). `days: null` = All. `custom` reveals From/To inputs.
const STACK_CHART_WINDOWS = [
  { label: "1M", days: 30 },
  { label: "3M", days: 90 },
  { label: "1Y", days: 365 },
  { label: "5Y", days: 365 * 5 },
  { label: "10Y", days: 365 * 10 },
  { label: "All", days: null },
];
const STACK_CHART_DEFAULT_DAYS = 365;

function StackCharts({
  items,
  metalFilter,
  formFilter,
  dateFromFilter,
  dateToFilter,
  selectedSeries,
  allSeriesNames,
  onToggleSeries,
  onSelectOnly,
  onSelectAll,
}) {
  // Window for the history chart only; the pie is always today.
  const [windowDays, setWindowDays] = useState(STACK_CHART_DEFAULT_DAYS);
  const [customStart, setCustomStart] = useState("");
  const [customEnd, setCustomEnd] = useState("");
  const [mode, setMode] = useState("usd");
  // Pie measure: "usd" (melt at live spot) or "oz" (fine ounces held).
  const [pieMeasure, setPieMeasure] = useState("usd");
  // Pie metal: "all", "gold" or "silver". Pie only; the history chart and
  // DCA strip are unaffected.
  const [pieMetal, setPieMetal] = useState("all");
  const [clickedKey, setClickedKey] = useState(null);
  const customRangeIncomplete =
    windowDays === "custom" && (!customStart || !customEnd || customStart > customEnd);
  const cutoffStr =
    windowDays === "custom"
      ? customRangeIncomplete
        ? null
        : customStart
      : windowDays == null
        ? null
        : new Date(Date.now() - windowDays * 86400000).toISOString().slice(0, 10);
  const untilStr = windowDays === "custom" && !customRangeIncomplete ? customEnd : null;
  const inWindow = (dateStr) =>
    (cutoffStr == null || dateStr >= cutoffStr) && (untilStr == null || dateStr <= untilStr);

  // One legend (under the pie), one selection set from the parent; both
  // charts and the DCA strip show only the selected series.
  const sel = selectedSeries ?? new Set(allSeriesNames);
  const isAll = allSeriesNames.length > 0 && sel.size >= allSeriesNames.length;

  // `items` is already filtered by the parent's metal/form/date filters.
  const slices = sliceTodayValues(items);
  const { order: sliceOrder, colors: colorByKey } = sliceColorsByMetal(slices);
  const sliceByKey = new Map(slices.map((sl) => [sl.key, sl]));
  // Legend: one row per series (the selection unit), in pie order, with a
  // swatch per slice; series the filters empty stay listed, dimmed.
  const swatchesByName = new Map();
  for (const k of sliceOrder) {
    const sl = sliceByKey.get(k);
    swatchesByName.set(sl.name, [...(swatchesByName.get(sl.name) || []), colorByKey.get(k)]);
  }
  const legendNames = [...swatchesByName.keys(), ...allSeriesNames.filter((n) => !swatchesByName.has(n)).sort()];
  const seriesPresentUnderFilter = new Set(items.map((i) => i.series || i.description));
  const activeSeries = [...sel].filter((s) => seriesPresentUnderFilter.has(s)).sort();
  const selKey = activeSeries.join("|");
  const fetchesWholeStack =
    metalFilter === "all" && formFilter === "all" && !dateFromFilter && !dateToFilter && isAll;

  // --- History: real weekly value vs. cost for the active series ---
  const [valueHistory, setValueHistory] = useState(null);
  useEffect(() => {
    let cancelled = false;
    setValueHistory(null);
    const params = [];
    if (!fetchesWholeStack) {
      for (const s of activeSeries) params.push(`series=${encodeURIComponent(s)}`);
      if (metalFilter !== "all") params.push(`metal=${metalFilter}`);
      if (formFilter !== "all") params.push(`form=${formFilter}`);
      if (dateFromFilter) params.push(`date_from=${dateFromFilter}`);
      if (dateToFilter) params.push(`date_to=${dateToFilter}`);
    }
    if (!fetchesWholeStack && activeSeries.length === 0) {
      setValueHistory([]);
      return;
    }
    const qs = params.length ? `?${params.join("&")}` : "";
    apiFetch(`/api/stack/value-history/db${qs}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((j) => {
        if (!cancelled) setValueHistory(j.data ?? []);
      })
      .catch(() => {
        if (!cancelled) setValueHistory([]);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selKey, metalFilter, formFilter, dateFromFilter, dateToFilter, fetchesWholeStack, allSeriesNames.length]);

  // --- Pie: today's dollars, selected series only ---
  const shown = slices.filter((sl) => sel.has(sl.name));
  const pieData = sliceOrder
    .map((k) => sliceByKey.get(k))
    .map((sl) => ({ ...sl, amount: pieMeasure === "oz" ? sl.oz : sl.value }))
    .filter((sl) => sel.has(sl.name) && sl.amount > 0 && (pieMetal === "all" || sl.metal === pieMetal))
    .map((sl) => ({ name: sl.label, value: sl.amount, color: colorByKey.get(sl.key) }));
  const pieTotal = pieData.reduce((t, d) => t + d.value, 0);
  const amountOf = (sl) => (pieMeasure === "oz" ? sl.oz : sl.value);
  const goldTotal = shown.filter((sl) => sl.metal === "gold").reduce((t, sl) => t + amountOf(sl), 0);
  const silverTotal = shown.filter((sl) => sl.metal === "silver").reduce((t, sl) => t + amountOf(sl), 0);
  const fmtPie = (v) => (pieMeasure === "oz" ? fmtOz(v) : fmtUsd(v));
  const unpriced = shown.reduce((t, sl) => t + sl.unpriced, 0);

  // --- History chart rows ---
  const historyRows = Array.isArray(valueHistory) ? valueHistory.filter((r) => inWindow(r.date)) : [];
  const historyLoading = valueHistory === null;
  const heldSilver = historyRows.some((r) => r.silver_oz > 0);
  const heldGold = historyRows.some((r) => r.gold_oz > 0);
  const modes = HISTORY_MODES.filter(
    (m) => m.key === "usd" || (m.key === "silver_oz" ? heldSilver : heldGold),
  );
  const activeMode = modes.some((m) => m.key === mode) ? mode : "usd";
  const legend = HISTORY_LEGEND[activeMode].filter(
    (e) => (e.key !== "silver_value" || heldSilver) && (e.key !== "gold_value" || heldGold),
  );
  const dim = (key) => clickedKey && clickedKey !== key;
  const clickedEntry = legend.find((e) => e.key === clickedKey);
  const latest = historyRows.length ? historyRows[historyRows.length - 1] : null;

  return (
    <details className="collapsible-pane" open>
      <summary className="collapsible-pane-title">Charts</summary>
      <div className="collapsible-pane-body" style={{ display: "flex", flexWrap: "wrap", gap: 24 }}>
        <div style={{ flex: "1 1 320px", minWidth: 280 }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 8 }}>
            <div style={{ fontSize: 13, color: "#c8d0de", fontWeight: 600 }}>Your stack today</div>
            <div className="comex-range-selector">
              {[["all", "Both"], ["gold", "Gold"], ["silver", "Silver"]].map(([k, label]) => (
                <button
                  key={k}
                  type="button"
                  className={`comex-range-btn${pieMetal === k ? " comex-range-btn--active" : ""}`}
                  onClick={() => setPieMetal(k)}
                >
                  {label}
                </button>
              ))}
              <span style={{ width: 8 }} />
              {[["usd", "Dollars"], ["oz", "Ounces"]].map(([k, label]) => (
                <button
                  key={k}
                  type="button"
                  className={`comex-range-btn${pieMeasure === k ? " comex-range-btn--active" : ""}`}
                  onClick={() => setPieMeasure(k)}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
          <div style={{ display: "flex", justifyContent: "space-between", fontSize: 13, margin: "4px 0" }}>
            <span style={{ color: GOLD_BASE, visibility: pieMetal === "silver" ? "hidden" : undefined }}>
              Gold {fmtPie(goldTotal)}{pieMetal === "all" && pieTotal ? ` · ${((goldTotal / pieTotal) * 100).toFixed(0)}%` : ""}
            </span>
            <span style={{ color: SILVER_BASE, visibility: pieMetal === "gold" ? "hidden" : undefined }}>
              Silver {fmtPie(silverTotal)}{pieMetal === "all" && pieTotal ? ` · ${((silverTotal / pieTotal) * 100).toFixed(0)}%` : ""}
            </span>
          </div>
          {pieData.length === 0 ? (
            <div className="comex-empty">
              {allSeriesNames.length === 0 ? "No weighed items yet." : pieMeasure === "oz" ? "No weighed items in the selected series — pick one below." : "Nothing priced in the selected series — pick one below."}
            </div>
          ) : (
            <ResponsiveContainer width="100%" height={260}>
              <PieChart>
                <Pie
                  data={pieData}
                  dataKey="value"
                  nameKey="name"
                  cx="50%"
                  cy="50%"
                  startAngle={90}
                  endAngle={-270}
                  outerRadius={100}
                  innerRadius={50}
                  stroke="#141820"
                  strokeWidth={2}
                  label={pieSliceLabel}
                  labelLine={false}
                  isAnimationActive={false}
                >
                  {pieData.map((entry) => (
                    <Cell key={entry.name} fill={entry.color} stroke="#141820" strokeWidth={2} />
                  ))}
                </Pie>
                <Tooltip content={<SeriesPieTooltip total={pieTotal} measure={pieMeasure} />} />
              </PieChart>
            </ResponsiveContainer>
          )}
          <div className="comex-panel-note" style={{ textAlign: "center" }}>
            {pieMeasure === "oz"
              ? "Fine ounces held, by series. An ounce of gold and an ounce of silver count the same here."
              : "Melt value at live spot, by series."}{" "}
            Gold series in yellows, silver in greys.
            {pieMeasure === "usd" && unpriced > 0 && ` ${unpriced} item${unpriced === 1 ? "" : "s"} left out: no live spot for that metal.`}
          </div>
          {/* THE legend for the whole Charts pane: click toggles a series,
              double-click shows only it. Both charts and the DCA strip follow. */}
          {legendNames.length > 0 && (
            <>
              <div className="comex-legend-list comex-legend-list--horizontal">
                {legendNames.map((name) => {
                  const on = sel.has(name);
                  const absent = !seriesPresentUnderFilter.has(name);
                  const swatches = swatchesByName.get(name) || ["#3a4152"];
                  const color = swatches[0];
                  return (
                    <button
                      key={name}
                      type="button"
                      className={`comex-legend-item legend-btn-row${on ? "" : " legend-btn--off"}`}
                      style={{ "--legend-color": color, opacity: absent ? 0.35 : undefined }}
                      onClick={() => onToggleSeries(name)}
                      onDoubleClick={() => onSelectOnly(name)}
                      title={
                        absent
                          ? `Nothing in “${name}” under the current filters`
                          : on
                            ? "Click to hide · double-click to show only this"
                            : "Click to show"
                      }
                    >
                      {swatches.map((c) => (
                        <span key={c} className="comex-legend-swatch" style={{ background: c }} />
                      ))}
                      <span>{name}</span>
                    </button>
                  );
                })}
              </div>
              <div className="comex-panel-note" style={{ marginTop: 4 }}>
                {isAll
                  ? "All series shown. Click a series to hide it, double-click to show only that one."
                  : `${sel.size} of ${allSeriesNames.length} series shown. `}
                {!isAll && (
                  <button type="button" style={{ fontSize: 11 }} onClick={onSelectAll}>
                    Show all
                  </button>
                )}
              </div>
            </>
          )}
        </div>

        <div style={{ flex: "2 1 420px", minWidth: 300 }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", flexWrap: "wrap", gap: 8 }}>
            <div style={{ fontSize: 13, color: "#c8d0de", fontWeight: 600 }}>
              {activeMode === "usd" ? "What you paid vs. what it was worth" : "How big the pile got"}
            </div>
            <div className="comex-range-selector">
              {modes.map((m) => (
                <button
                  key={m.key}
                  type="button"
                  className={`comex-range-btn${activeMode === m.key ? " comex-range-btn--active" : ""}`}
                  onClick={() => {
                    setMode(m.key);
                    setClickedKey(null);
                  }}
                >
                  {m.label}
                </button>
              ))}
            </div>
          </div>
          <div className="comex-range-selector" style={{ marginTop: 6 }}>
            {STACK_CHART_WINDOWS.map((w) => (
              <button
                key={w.label}
                type="button"
                className={`comex-range-btn${windowDays === w.days ? " comex-range-btn--active" : ""}`}
                onClick={() => setWindowDays(w.days)}
              >
                {w.label}
              </button>
            ))}
            <button
              type="button"
              className={`comex-range-btn${windowDays === "custom" ? " comex-range-btn--active" : ""}`}
              onClick={() => setWindowDays("custom")}
            >
              Custom
            </button>
          </div>
          {windowDays === "custom" && (
            <div className="comex-range-selector" style={{ marginTop: 8 }}>
              <label className="form-inline-label">
                From
                <input type="date" value={customStart} onChange={(e) => setCustomStart(e.target.value)} max={customEnd || undefined} />
              </label>
              <label className="form-inline-label">
                To
                <input type="date" value={customEnd} onChange={(e) => setCustomEnd(e.target.value)} min={customStart || undefined} />
              </label>
              {customStart && customEnd && customStart > customEnd && (
                <span style={{ fontSize: 11, color: LOSS_COLOR }}>Start must be before end.</span>
              )}
            </div>
          )}
          {activeMode === "usd" && latest && latest.gain != null && (
            <div style={{ fontSize: 13, margin: "6px 0", color: TEXT_MUTED }}>
              Today: worth {fmtUsd(latest.melt_value)} against {fmtUsd(latest.spend)} paid{" "}
              <span style={{ color: latest.gain >= 0 ? WIN_COLOR : LOSS_COLOR }}>
                ({latest.gain >= 0 ? "+" : ""}{fmtUsd(latest.gain)})
              </span>
            </div>
          )}

          {historyLoading ? (
            <div className="comex-empty">Loading value history…</div>
          ) : historyRows.length === 0 ? (
            <div className="comex-empty">
              {Array.isArray(valueHistory) && valueHistory.length > 0
                ? "No data in the selected date range — widen the window."
                : "No history for the selected series — its purchases may have no date."}
            </div>
          ) : (
            <ResponsiveContainer width="100%" height={300}>
              <ComposedChart data={historyRows} margin={{ top: 8, right: 16, bottom: 4, left: 4 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="#1e2333" />
                <XAxis dataKey="date" stroke="#5a6278" fontSize={11} minTickGap={40} />
                <YAxis
                  stroke="#5a6278"
                  fontSize={11}
                  width={activeMode === "usd" ? 70 : 55}
                  tickFormatter={(v) => (activeMode === "usd" ? `$${Math.round(v).toLocaleString()}` : v.toLocaleString())}
                />
                <Tooltip content={<HistoryTooltip mode={activeMode} />} />
                {activeMode === "usd" ? (
                  <>
                    {heldSilver && (
                      <Area type="monotone" dataKey="silver_value" name="Silver value" stackId="v"
                        stroke={SILVER_BASE} fill={SILVER_BASE}
                        fillOpacity={dim("silver_value") ? 0.12 : 0.45}
                        strokeOpacity={dim("silver_value") ? 0.3 : 1}
                        strokeWidth={clickedKey === "silver_value" ? 2.5 : 1.5}
                        isAnimationActive={false} />
                    )}
                    {heldGold && (
                      <Area type="monotone" dataKey="gold_value" name="Gold value" stackId="v"
                        stroke={GOLD_BASE} fill={GOLD_BASE}
                        fillOpacity={dim("gold_value") ? 0.12 : 0.45}
                        strokeOpacity={dim("gold_value") ? 0.3 : 1}
                        strokeWidth={clickedKey === "gold_value" ? 2.5 : 1.5}
                        isAnimationActive={false} />
                    )}
                    <Line type="stepAfter" dataKey="spend" name="Cost basis" stroke={COST_COLOR}
                      strokeDasharray="5 3" dot={false}
                      strokeOpacity={dim("spend") ? 0.3 : 1}
                      strokeWidth={clickedKey === "spend" ? 3 : 2}
                      isAnimationActive={false} />
                  </>
                ) : (
                  <Area type="stepAfter" dataKey={activeMode} name={legend[0].label}
                    stroke={legend[0].color} fill={legend[0].color} fillOpacity={0.4}
                    strokeWidth={clickedKey === activeMode ? 2.5 : 1.5} isAnimationActive={false} />
                )}
              </ComposedChart>
            </ResponsiveContainer>
          )}
          <div className="comex-legend-list comex-legend-list--horizontal">
            {legend.map((e) => (
              <button
                key={e.key}
                type="button"
                className={`comex-legend-item legend-btn-row${clickedKey === e.key ? " legend-btn-row--baseline" : ""}`}
                style={{ "--legend-color": e.color }}
                onClick={() => setClickedKey((k) => (k === e.key ? null : e.key))}
              >
                <span
                  className="comex-legend-swatch"
                  style={e.key === "spend"
                    ? { background: "transparent", borderTop: `2px dashed ${e.color}`, height: 0 }
                    : { background: e.color }}
                />
                <span>{e.label}</span>
              </button>
            ))}
          </div>
          {clickedEntry && <div className="comex-panel-note">{clickedEntry.eli5}</div>}
          <div className="comex-panel-note">
            {isAll ? "Your whole stack" : sel.size === 1 ? `“${[...sel][0]}”` : `${sel.size} selected series`}, one
            point per week from the first purchase to today. Each week is valued at that week's real silver/gold
            daily close, not today's spot.
          </div>
        </div>
      </div>
    </details>
  );
}

// Sortable-column support, shared by GroupList and ItemList — click a
// header to sort by that field, click the same header again to reverse
// direction. `null`/`undefined` values always sort last regardless of
// direction, so an unknown/missing figure never jumps to the top of a
// descending sort just because it compares as falsy.
function useSort(defaultKey, defaultDir = "desc") {
  const [sortKey, setSortKey] = useState(defaultKey);
  const [sortDir, setSortDir] = useState(defaultDir);

  function toggleSort(key) {
    if (sortKey === key) {
      setSortDir((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setSortKey(key);
      setSortDir("desc");
    }
  }

  function sorted(rows, accessor) {
    const withIndex = rows.map((r, i) => [r, i]);
    withIndex.sort(([a, ai], [b, bi]) => {
      const av = accessor(a, sortKey);
      const bv = accessor(b, sortKey);
      if (av === null || av === undefined) return bv === null || bv === undefined ? ai - bi : 1;
      if (bv === null || bv === undefined) return -1;
      let cmp;
      if (typeof av === "string") cmp = av.localeCompare(bv);
      else cmp = av - bv;
      return sortDir === "asc" ? cmp : -cmp;
    });
    return withIndex.map(([r]) => r);
  }

  return { sortKey, sortDir, toggleSort, sorted };
}

function SortTh({ label, sortKeyName, currentKey, currentDir, onSort, className }) {
  const active = currentKey === sortKeyName;
  return (
    <th className={className} onClick={() => onSort(sortKeyName)} style={{ cursor: "pointer", userSelect: "none" }}>
      {label}{active ? (currentDir === "asc" ? " ↑" : " ↓") : ""}
    </th>
  );
}

// Count column content — the group's real total item count (sum of
// `count` across members) plus a metal+form breakdown, always shown
// (even a single-entry group, e.g. "35 (▬35)") so the icon/color
// indicator is consistently present rather than only appearing once a
// group happens to mix types — per the user's explicit request.
// `byMetalForm` is empty only when grouping BY metal or BY form already
// collapses that axis to one value — see groupItemsBy's
// breakMetal/breakForm.
function GroupCountCell({ totalCount, byMetalForm }) {
  return (
    <>
      {totalCount}
      {byMetalForm && byMetalForm.length > 0 && (
        <span style={{ marginLeft: 6, fontSize: 11, whiteSpace: "nowrap" }}>
          (
          {byMetalForm.map((f, i) => {
            const metalLabel = f.metal ? f.metal[0].toUpperCase() + f.metal.slice(1) + " " : "";
            const formLabel = f.form ? f.form[0].toUpperCase() + f.form.slice(1) : "item";
            return (
              <span
                key={`${f.metal}|${f.form}`}
                title={`${metalLabel}${formLabel}: ${f.count}`}
                style={{ color: metalIconColor(f.metal) }}
              >
                {i > 0 ? " " : ""}{f.form ? formIcon(f.form) : "•"}{f.count}
              </span>
            );
          })}
          )
        </span>
      )}
    </>
  );
}

// Shared table for both Grouped by date and Grouped by series — each row
// shows only the aggregate (count/oz/value) until clicked, per the user's
// "I only want to see the aggregate when I first open the tab."
function GroupList({ groups, error, onOpenGroup, lensCtx, byDate = false }) {
  // Grouped by date opens newest first; other dimensions open A→Z.
  const { sortKey, sortDir, toggleSort, sorted } = useSort("label", byDate ? "desc" : "asc");
  const lensOn = !!lensCtx?.state?.data;
  const lensOf = (g) => (lensOn ? lensGroupTotals(g.item_ids, lensCtx.state, lensCtx.lens) : null);
  const fmt = (v) => fmtLensAmount(v, lensCtx?.lens, lensCtx?.grams);
  const rows = sorted(groups, (g, key) => {
    if (key === "lens_paid") return lensOf(g)?.paid_usd;
    if (key === "lens_melt") return lensOf(g)?.melt;
    if (key === "lens_change") return lensOf(g)?.change_pct;
    // Undated purchases sort last rather than above every real date.
    if (key === "label" && byDate && g.label === "Unknown date") return null;
    return g[key];
  });

  return (
    <div>
      {error && <div className="comex-panel-note">{error}</div>}
      {groups.length === 0 ? (
        <div className="comex-empty">No items yet — add one to get started.</div>
      ) : (
        <div className="comex-table-wrap comex-table-wrap--capped">
          <table className="comex-table comex-table--zebra">
            <thead>
              <tr>
                <SortTh label="Group" sortKeyName="label" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} />
                <SortTh label="Count" sortKeyName="total_count" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                <SortTh label="Total oz" sortKeyName="total_weight_oz" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                {lensOn ? (
                  <>
                    <SortTh label="Paid" sortKeyName="lens_paid" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                    <SortTh label="Melt at spot" sortKeyName="lens_melt" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                    <SortTh label="Change" sortKeyName="lens_change" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                  </>
                ) : (
                  <SortTh label="Melt value" sortKeyName="total_melt_value" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                )}
              </tr>
            </thead>
            <tbody>
              {rows.map((g) => {
                const lt = lensOf(g);
                return (
                  <tr key={g.label} onClick={() => onOpenGroup(g)} style={{ cursor: "pointer" }}>
                    <td>{g.label}</td>
                    <td className="right"><GroupCountCell totalCount={g.total_count} byMetalForm={g.by_metal_form} /></td>
                    <td className="right">{fmtOzBare(g.total_weight_oz)}</td>
                    {lensOn ? (
                      <>
                        <td className="right">{fmtLensAmount(lt?.paid_usd, "usd")}</td>
                        <td className="right" style={lensMeltStyle(lt?.melt_color)}>{fmt(lt?.melt)}</td>
                        <td className="right">{lt?.approx && lt.change_pct !== null ? "≈ " : ""}{fmtLensChange(lt?.change_pct)}</td>
                      </>
                    ) : (
                      <td className="right">{fmtUsd(g.total_melt_value)}</td>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

// Group update — select rows here (works in both the flat list and a
// group's drilldown, since both render through this same component), then
// apply a focused field subset (series/mint_year/etc, per
// BULK_UPDATE_FIELDS) to every selected row at once. e.g. select the 12
// rows from the 1/29 order, set series="Canadian Maple Leaf" + mint_year
// once, apply to all 12 — date/price/count stay per-row, untouched.
function ItemList({ items, error, onOpen, onBulkUpdated, knownSeries, knownSubTypes, lensCtx }) {
  const [selected, setSelected] = useState(() => new Set());
  const [bulkEditing, setBulkEditing] = useState(false);
  const [applyingPhoto, setApplyingPhoto] = useState(false);
  const [lightboxPath, setLightboxPath] = useState(null);
  const { sortKey, sortDir, toggleSort, sorted } = useSort("purchase_date", "desc");

  const lensOn = !!lensCtx?.state?.data;
  const lensOf = (item) => (lensOn ? lensRow(lensCtx.state, lensCtx.lens, item.id) : undefined);
  const fmt = (v) => fmtLensAmount(v, lensCtx?.lens, lensCtx?.grams);
  const itemAccessor = (item, key) => {
    if (key === "series") return item.series || item.description;
    if (key === "lens_paid") return lensOf(item)?.paid_usd;
    if (key === "lens_melt") return lensOf(item)?.melt;
    if (key === "lens_change") return lensOf(item)?.change_pct;
    return item[key];
  };
  const rows = sorted(items, itemAccessor);

  const allSelected = items.length > 0 && items.every((i) => selected.has(i.id));

  function toggleOne(e, id) {
    e.stopPropagation();
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function toggleAll() {
    setSelected(allSelected ? new Set() : new Set(items.map((i) => i.id)));
  }

  function handleBulkUpdated() {
    setBulkEditing(false);
    setSelected(new Set());
    onBulkUpdated?.();
  }

  function handlePhotoApplied() {
    setApplyingPhoto(false);
    setSelected(new Set());
    onBulkUpdated?.();
  }

  return (
    <div>
      {error && <div className="comex-panel-note">{error}</div>}
      {items.length === 0 ? (
        <div className="comex-empty">No items yet — add one to get started.</div>
      ) : (
        <div>
          {selected.size > 0 && (
            <div className="research-input-row" style={{ margin: "8px 0" }}>
              <span className="comex-panel-note">{selected.size} selected</span>
              <button type="button" onClick={() => setBulkEditing(true)}>Bulk update</button>
              <button type="button" onClick={() => setApplyingPhoto(true)}>Apply photo</button>
              <button type="button" onClick={() => setSelected(new Set())}>Clear selection</button>
            </div>
          )}
          {bulkEditing && (
            <BulkUpdateForm
              itemIds={[...selected]}
              onDone={handleBulkUpdated}
              onCancel={() => setBulkEditing(false)}
              knownSeries={knownSeries}
              knownSubTypes={knownSubTypes}
            />
          )}
          {applyingPhoto && (
            <ApplyPhotoForm
              itemIds={[...selected]}
              onDone={handlePhotoApplied}
              onCancel={() => setApplyingPhoto(false)}
            />
          )}
          <div className="comex-table-wrap comex-table-wrap--capped">
            <table className="comex-table comex-table--zebra">
              <thead>
                <tr>
                  <th><input type="checkbox" checked={allSelected} onChange={toggleAll} /></th>
                  <th className="stack-thumb-col">Photo</th>
                  <SortTh label="Date" sortKeyName="purchase_date" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} />
                  <SortTh label="Series" sortKeyName="series" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} />
                  <SortTh label="Group" sortKeyName="sub_type" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} />
                  <SortTh label="Weight" sortKeyName="total_weight_oz" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                  {lensOn ? (
                    <>
                      <SortTh label="Paid" sortKeyName="lens_paid" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                      <SortTh label="Melt at spot" sortKeyName="lens_melt" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                      <SortTh label="Change" sortKeyName="lens_change" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                    </>
                  ) : (
                    <>
                      <SortTh label="Price paid" sortKeyName="purchase_price" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                      <SortTh label="Melt value" sortKeyName="melt_value" currentKey={sortKey} currentDir={sortDir} onSort={toggleSort} className="right" />
                    </>
                  )}
                </tr>
              </thead>
              <tbody>
                {rows.map((item) => (
                  <tr key={item.id} onClick={() => onOpen(item.id)} style={{ cursor: "pointer" }}>
                    <td>
                      <input
                        type="checkbox"
                        checked={selected.has(item.id)}
                        onClick={(e) => toggleOne(e, item.id)}
                        onChange={() => {}}
                      />
                    </td>
                    <td>
                      <div className="stack-thumb-cell">
                        {item.thumbnail_path ? (
                          <span className="stack-thumb-badge">
                            <img
                              className="stack-thumb"
                              src={`/stack_images/${item.thumbnail_path}`}
                              alt={item.series || item.description || "stack item photo"}
                              title={item.photo_count > 1 ? `${item.photo_count} photos — click to preview` : "Click to preview"}
                              onClick={(e) => {
                                e.stopPropagation();
                                setLightboxPath(item.thumbnail_path);
                              }}
                            />
                            {item.photo_count > 1 && (
                              <span className="stack-thumb-count">+{item.photo_count - 1}</span>
                            )}
                          </span>
                        ) : (
                          <span
                            className="stack-thumb-placeholder"
                            title={item.form ? `${item.metal ? item.metal[0].toUpperCase() + item.metal.slice(1) + " " : ""}${item.form[0].toUpperCase() + item.form.slice(1)}` : "No photo"}
                            style={{ color: metalIconColor(item.metal) }}
                          >
                            {item.form ? formIcon(item.form) : "—"}
                          </span>
                        )}
                      </div>
                    </td>
                    <td>{item.purchase_date || "—"}</td>
                    <td>{item.series || item.description}</td>
                    <td>{item.sub_type || "—"}</td>
                    <td className="right">{fmtOzBare(item.total_weight_oz)}</td>
                    {lensOn ? (
                      (() => {
                        const lr = lensOf(item);
                        return (
                          <>
                            <td className="right">
                              {fmtLensAmount(lr?.paid_usd, "usd")}
                              {lr?.gsr_at_purchase != null && (
                                <span className="comex-panel-note" title="Gold ÷ silver spot on the purchase date"> (GSR {lr.gsr_approx ? "≈" : ""}{lr.gsr_at_purchase.toFixed(1)})</span>
                              )}
                            </td>
                            <td className="right" style={lensMeltStyle(lr?.melt_color)}>{fmt(lr?.melt)}</td>
                            <td className="right">{lr?.approx && lr.change_pct !== null ? "≈ " : ""}{fmtLensChange(lr?.change_pct)}</td>
                          </>
                        );
                      })()
                    ) : (
                      <>
                        <td className="right">{fmtUsd(item.purchase_price)}</td>
                        <td className="right">
                          {fmtUsd(item.melt_value)}
                          {item.unrealized_gain !== null && item.unrealized_gain !== undefined && (
                            <span style={{ color: item.unrealized_gain >= 0 ? "#4caf76" : "#e05252", marginLeft: 4 }}>
                              ({item.unrealized_gain >= 0 ? "+" : "-"}{fmtUsd(Math.abs(item.unrealized_gain))})
                            </span>
                          )}
                        </td>
                      </>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
      {lightboxPath && (
        <div
          onClick={() => setLightboxPath(null)}
          style={{
            position: "fixed", inset: 0, background: "rgba(0,0,0,0.85)",
            display: "flex", alignItems: "center", justifyContent: "center", zIndex: 1000, cursor: "pointer",
          }}
        >
          <img src={`/stack_images/${lightboxPath}`} alt="" style={{ maxWidth: "90%", maxHeight: "90%" }} />
        </div>
      )}
    </div>
  );
}

// Applies ONE photo, uploaded once, to every selected row — for the real
// case of a bulk lot photographed together (e.g. one box shot for all 21
// coins from an order) where re-uploading the same file per item would
// mean N physical copies with nothing tying them together as "the same
// shot." Uploads to the first selected item via the existing single-item
// route, then copies that stored photo onto every other selected item
// via POST /api/stack/photos/{id}/copy-to — each target still gets its
// own real file + row (see backend/stack.py's copy_photo_to_items), so
// deleting one item's copy later never affects any other item's.
function ApplyPhotoForm({ itemIds, onDone, onCancel }) {
  const [file, setFile] = useState(null);
  const [caption, setCaption] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const [result, setResult] = useState(null);

  async function handleApply(e) {
    e.preventDefault();
    if (!file || itemIds.length === 0) return;
    setSaving(true);
    setError(null);
    try {
      const formData = new FormData();
      formData.append("file", await resizeImage(file));
      if (caption.trim()) formData.append("caption", caption.trim());
      const uploaded = await postForm(`/api/stack/items/${itemIds[0]}/photos`, formData);
      const rest = itemIds.slice(1);
      const outcome = rest.length
        ? await postJSON(`/api/stack/photos/${uploaded.id}/copy-to`, { item_ids: rest })
        : { copied: [], skipped_full: [], skipped_missing: [] };
      setResult({
        appliedCount: 1 + outcome.copied.length,
        skippedFull: outcome.skipped_full.length,
      });
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  if (result) {
    return (
      <div className="comex-panel-note" style={{ margin: "8px 0" }}>
        Applied to {result.appliedCount} of {itemIds.length} selected item(s).
        {result.skippedFull > 0 && ` ${result.skippedFull} already at the per-item photo limit, skipped.`}
        <div style={{ marginTop: 6 }}>
          <button type="button" onClick={onDone}>Done</button>
        </div>
      </div>
    );
  }

  return (
    <form onSubmit={handleApply} className="comex-panel" style={{ padding: 12, margin: "8px 0" }}>
      {error && <div className="comex-panel-note">{error}</div>}
      <div className="comex-panel-note">
        Applies one photo to all {itemIds.length} selected item(s) — e.g. one shared box shot for a bulk lot.
      </div>
      <div className="research-input-row">
        <input type="file" accept="image/*" onChange={(e) => setFile(e.target.files?.[0] || null)} />
        <input
          className="research-input" placeholder="Caption (optional)"
          value={caption} onChange={(e) => setCaption(e.target.value)}
        />
      </div>
      <div className="research-input-row">
        <button type="submit" disabled={!file || saving}>{saving ? "Applying…" : "Apply to selected"}</button>
        <button type="button" onClick={onCancel} disabled={saving}>Cancel</button>
      </div>
    </form>
  );
}

// Blank form — only fields actually filled in get applied, per the user's
// choice: leaving a field blank means "don't touch this on any selected
// row," so a bulk update can't accidentally blank out data on rows that
// already had something different set.
// Blank form covering the full BULK_UPDATE_FIELDS set (every stack_items
// column except count/lot_id — see backend/stack.py) — expanded from an
// original narrower field set at the user's explicit "I should be able
// to bulk update any one (or all) of the nested fields of the coin"
// request. Every field starts blank; only fields actually filled in get
// sent, so an untouched field is never overwritten with an empty value.
function BulkUpdateForm({ itemIds, onDone, onCancel, knownSeries, knownSubTypes }) {
  const [series, setSeries] = useState("");
  const [subType, setSubType] = useState("");
  const [description, setDescription] = useState("");
  const [metal, setMetal] = useState("");
  const [form, setForm] = useState("");
  const [unitWeight, setUnitWeight] = useState("");
  const [silverWeight, setSilverWeight] = useState("");
  const [goldWeight, setGoldWeight] = useState("");
  const [purchaseDate, setPurchaseDate] = useState("");
  const [purchasePrice, setPurchasePrice] = useState("");
  const [mintYear, setMintYear] = useState("");
  const [mintMark, setMintMark] = useState("");
  const [mintage, setMintage] = useState("");
  const [gradingService, setGradingService] = useState("");
  const [grade, setGrade] = useState("");
  const [certNumber, setCertNumber] = useState("");
  const [numismaticValue, setNumismaticValue] = useState("");
  const [numismaticValueAsOf, setNumismaticValueAsOf] = useState("");
  const [notes, setNotes] = useState("");
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);

  async function handleSubmit(e) {
    e.preventDefault();
    setSaving(true);
    setError(null);
    const fields = {};
    if (series) fields.series = series;
    if (subType) fields.sub_type = subType;
    if (description) fields.description = description;
    if (metal) fields.metal = metal;
    if (form) fields.form = form;
    if (unitWeight) fields.unit_weight_oz = parseFloat(unitWeight);
    if (silverWeight) fields.silver_weight_oz = parseFloat(silverWeight);
    if (goldWeight) fields.gold_weight_oz = parseFloat(goldWeight);
    if (purchaseDate) fields.purchase_date = purchaseDate;
    if (purchasePrice) fields.purchase_price = parseFloat(purchasePrice);
    if (mintYear) fields.mint_year = parseInt(mintYear, 10);
    if (mintMark) fields.mint_mark = mintMark;
    if (mintage) fields.mintage = parseInt(mintage, 10);
    if (gradingService) fields.grading_service = gradingService;
    if (grade) fields.grade = grade;
    if (certNumber) fields.certification_number = certNumber;
    if (numismaticValue) fields.numismatic_value = parseFloat(numismaticValue);
    if (numismaticValueAsOf) fields.numismatic_value_as_of = numismaticValueAsOf;
    if (notes) fields.numismatic_notes = notes;
    try {
      await postJSON("/api/stack/items/bulk-update", { item_ids: itemIds, fields });
      onDone();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <form onSubmit={handleSubmit} className="comex-panel">
      <div className="comex-panel-header"><span>Bulk update {itemIds.length} item{itemIds.length === 1 ? "" : "s"}</span></div>
      <div className="comex-panel-note">
        Only fields you fill in below get applied — leave a field blank to leave it untouched on every
        selected row. Quantity isn't editable here since it's determined by how the rows were created.
      </div>

      <div className="research-input-row">
        <SeriesInput value={series} onChange={setSeries} blankLabel="Series — leave unchanged" knownSeries={knownSeries} />
        <SubTypeInput value={subType} onChange={setSubType} blankLabel="Sub-type — leave unchanged" knownSubTypes={knownSubTypes} />
        <input
          className="research-input" placeholder="Description — leave blank to skip"
          value={description} onChange={(e) => setDescription(e.target.value)}
        />
      </div>
      <div className="research-input-row">
        <select value={metal} onChange={(e) => setMetal(e.target.value)}>
          <option value="">Metal — leave unchanged</option>
          {METALS_FULL.map((m) => <option key={m} value={m}>{m}</option>)}
        </select>
        <select value={form} onChange={(e) => setForm(e.target.value)}>
          <option value="">Form — leave unchanged</option>
          {FORMS.map((f) => <option key={f} value={f}>{f}</option>)}
        </select>
      </div>
      <div className="research-input-row">
        <input
          className="research-input" type="number" step="0.0001" placeholder="oz per unit — leave blank to skip"
          value={unitWeight} onChange={(e) => setUnitWeight(e.target.value)}
        />
        <input
          className="research-input" type="number" step="0.0001" placeholder="Silver oz (explicit) — leave blank to skip"
          value={silverWeight} onChange={(e) => setSilverWeight(e.target.value)}
        />
        <input
          className="research-input" type="number" step="0.0001" placeholder="Gold oz (explicit) — leave blank to skip"
          value={goldWeight} onChange={(e) => setGoldWeight(e.target.value)}
        />
      </div>
      <div className="research-input-row">
        <input
          className="research-input" type="date" placeholder="Purchase date — leave blank to skip"
          value={purchaseDate} onChange={(e) => setPurchaseDate(e.target.value)}
        />
        <input
          className="research-input" type="number" step="0.01" placeholder="Price paid ($) — leave blank to skip"
          value={purchasePrice} onChange={(e) => setPurchasePrice(e.target.value)}
        />
      </div>

      <div className="comex-panel-note" style={{ fontSize: 12, textTransform: "uppercase", letterSpacing: "0.06em", margin: "8px 0 4px" }}>
        Numismatic
      </div>
      <div className="research-input-row">
        <input
          className="research-input" type="number" placeholder="Mint year — leave blank to skip"
          value={mintYear} onChange={(e) => setMintYear(e.target.value)}
        />
        <input
          className="research-input" placeholder="Mint mark — leave blank to skip"
          value={mintMark} onChange={(e) => setMintMark(e.target.value)}
        />
        <input
          className="research-input" type="number" placeholder="Mintage — leave blank to skip"
          value={mintage} onChange={(e) => setMintage(e.target.value)}
        />
      </div>
      <div className="research-input-row">
        <select value={gradingService} onChange={(e) => setGradingService(e.target.value)}>
          <option value="">Grading service — leave unchanged</option>
          {GRADING_SERVICES.map((g) => <option key={g} value={g}>{g}</option>)}
        </select>
        <input
          className="research-input" placeholder="Grade — leave blank to skip"
          value={grade} onChange={(e) => setGrade(e.target.value)}
        />
        <input
          className="research-input" placeholder="Cert # — leave blank to skip"
          value={certNumber} onChange={(e) => setCertNumber(e.target.value)}
        />
      </div>
      <div className="research-input-row">
        <input
          className="research-input" type="number" step="0.01"
          placeholder="Numismatic value ($) — leave blank to skip"
          value={numismaticValue} onChange={(e) => setNumismaticValue(e.target.value)}
        />
        <input
          className="research-input" type="date" placeholder="Value as of — leave blank to skip"
          value={numismaticValueAsOf} onChange={(e) => setNumismaticValueAsOf(e.target.value)}
        />
      </div>
      <div className="research-input-row">
        <input
          className="research-input" placeholder="Notes — leave blank to skip (replaces existing notes on each row)"
          value={notes} onChange={(e) => setNotes(e.target.value)}
        />
      </div>

      {error && <div className="comex-panel-note">{error}</div>}
      <div className="research-input-row">
        <button type="submit" disabled={saving}>{saving ? "Applying…" : `Apply to ${itemIds.length} item${itemIds.length === 1 ? "" : "s"}`}</button>
        <button type="button" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

// --- Shared minimal-fields form ----------------------------------------

const EMPTY_STATE = {
  description: "", series: "", subType: "", metal: "silver",
  unitWeightPick: "1", unitWeightCustom: "",
  quantity: "1", purchase_date: "", purchase_price: "",
};

function unitWeightOzFromState(state) {
  const raw = state.unitWeightPick === "custom" ? state.unitWeightCustom : state.unitWeightPick;
  return raw ? parseFloat(raw) : null;
}

function MinimalFieldsInputs({ state, setField, knownSeries, knownSubTypes }) {
  return (
    <div>
      <div className="research-input-row">
        <SeriesInput
          value={state.series}
          onChange={(v) => setField("series", v)}
          blankLabel="No series (bar / generic round) — type a description below"
          knownSeries={knownSeries}
        />
        <SubTypeInput
          value={state.subType}
          onChange={(v) => setField("subType", v)}
          blankLabel="No sub-type (optional)"
          knownSubTypes={knownSubTypes}
        />
      </div>
      <div className="research-input-row">
        <input
          className="research-input"
          placeholder="Description (used if no series selected, e.g. '10oz generic bar')"
          value={state.description}
          onChange={(e) => setField("description", e.target.value)}
        />
      </div>
      <div className="research-input-row">
        <select value={state.metal} onChange={(e) => setField("metal", e.target.value)}>
          {METALS.map((m) => <option key={m} value={m}>{m}</option>)}
        </select>
        <select value={state.unitWeightPick} onChange={(e) => setField("unitWeightPick", e.target.value)}>
          {UNIT_WEIGHT_QUICK_PICKS.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
        </select>
        {state.unitWeightPick === "custom" && (
          <input
            className="research-input" type="number" step="0.0001" placeholder="oz per unit"
            value={state.unitWeightCustom} onChange={(e) => setField("unitWeightCustom", e.target.value)}
          />
        )}
      </div>
      <div className="research-input-row">
        <input
          className="research-input" type="number" min="1" placeholder="Quantity"
          value={state.quantity} onChange={(e) => setField("quantity", e.target.value)}
        />
        <input
          className="research-input" type="date" placeholder="Date"
          value={state.purchase_date} onChange={(e) => setField("purchase_date", e.target.value)}
        />
        <input
          className="research-input" type="number" step="0.01" placeholder="Price paid ($, total for this entry)"
          value={state.purchase_price} onChange={(e) => setField("purchase_price", e.target.value)}
        />
      </div>
    </div>
  );
}

function AddForm({ onDone, onCancel, knownSeries, knownSubTypes }) {
  const [state, setState] = useState(EMPTY_STATE);
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);

  // Stack Lens Story #1: both metals' spot at purchase, frozen on save.
  // Pre-filled from current spot ONLY when the purchase is entered as today
  // (blank date counts as today); a past date is left blank so the daily-close
  // backfill supplies it — current spot would be the wrong number for it.
  // `spotEdited` flips a value from 'captured' to 'manual'.
  const [currentSpot, setCurrentSpot] = useState(null); // {gold, silver}
  const [spots, setSpots] = useState({ gold: "", silver: "" });
  const [spotEdited, setSpotEdited] = useState({ gold: false, silver: false });
  useEffect(() => {
    getJSON("/api/prices/db")
      .then((d) => setCurrentSpot({ gold: d?.XAU?.price ?? null, silver: d?.XAG?.price ?? null }))
      .catch(() => setCurrentSpot({ gold: null, silver: null }));
  }, []);
  const today = new Date().toISOString().slice(0, 10);
  const enteredAsToday = !state.purchase_date || state.purchase_date === today;
  useEffect(() => {
    if (!currentSpot) return;
    setSpots((prev) => ({
      gold: spotEdited.gold ? prev.gold : enteredAsToday && currentSpot.gold ? String(currentSpot.gold) : "",
      silver: spotEdited.silver ? prev.silver : enteredAsToday && currentSpot.silver ? String(currentSpot.silver) : "",
    }));
  }, [currentSpot, enteredAsToday]); // eslint-disable-line react-hooks/exhaustive-deps

  function setField(key, value) {
    setState((prev) => ({ ...prev, [key]: value }));
  }

  async function handleSubmit(e) {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      const quantity = parseInt(state.quantity, 10) || 1;
      const shared = {
        description: state.description || state.series || "Unlabeled item",
        series: state.series || null,
        sub_type: state.subType || null,
        metal: state.metal,
        form: "coin",
        unit_weight_oz: unitWeightOzFromState(state),
        purchase_date: state.purchase_date || null,
      };
      for (const m of ["gold", "silver"]) {
        if (spots[m] !== "") {
          shared[`${m}_spot_at_purchase`] = parseFloat(spots[m]);
          shared[`${m}_spot_source`] = spotEdited[m] ? "manual" : "captured";
        }
      }
      if (quantity <= 1) {
        await postJSON("/api/stack/items", { ...shared, count: 1, purchase_price: state.purchase_price ? parseFloat(state.purchase_price) : null });
      } else {
        // Bulk-entry path — N independent rows, per-unit price
        // (purchase_price entered above is the TOTAL for this entry, so
        // divide down to the per-unit price create_bulk expects).
        const totalPrice = state.purchase_price ? parseFloat(state.purchase_price) : null;
        await postJSON("/api/stack/items/bulk", {
          ...shared,
          quantity,
          unit_price: totalPrice !== null ? totalPrice / quantity : null,
        });
      }
      // A past-dated purchase has no pre-filled spot: fill it now from that
      // day's close (idempotent; only blanks are touched, never a manual value).
      if (spots.gold === "" || spots.silver === "") {
        await postJSON("/api/stack/spots/backfill").catch(() => {});
      }
      onDone();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <form onSubmit={handleSubmit}>
      <div className="comex-panel-header"><span>Add</span></div>
      <div className="comex-panel-note">
        Quantity &gt; 1 creates that many independent entries (own edit/delete later), not one row with a
        count — e.g. "7, 2013 Canadian Maple Leaf" becomes 7 separate rows you can track individually.
      </div>
      <MinimalFieldsInputs state={state} setField={setField} knownSeries={knownSeries} knownSubTypes={knownSubTypes} />
      <div className="research-input-row">
        {["gold", "silver"].map((m) => (
          <label key={m} className="form-inline-label">
            {m === "gold" ? "Gold" : "Silver"} spot at purchase ($/oz)
            <input
              className="research-input" type="number" step="0.01" min="0" value={spots[m]}
              placeholder={enteredAsToday ? "" : "blank → that day's close"}
              onChange={(e) => {
                setSpots((p) => ({ ...p, [m]: e.target.value }));
                setSpotEdited((p) => ({ ...p, [m]: true }));
              }}
            />
          </label>
        ))}
      </div>
      <div className="comex-panel-note">
        Used by the Gold/Silver lens. Pre-filled from today's spot when the purchase is today; edit it if you know the
        price you actually got. For an earlier date, leave it blank and it's filled from that day's close (marked ≈).
      </div>
      {error && <div className="comex-panel-note">{error}</div>}
      <div className="research-input-row">
        <button type="submit" disabled={saving}>{saving ? "Saving…" : "Save"}</button>
        <button type="button" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

// --- Detail / edit view ------------------------------------------------

// Full-page item editor — one comprehensive form covering every
// stack_items column (replaces the earlier split of a minimal main form
// + a separate "Advanced" numismatic sub-form, per the user's explicit
// "I want to be able to see and edit all the fields used" request).
// Organized into labeled sections for readability, not a single flat
// wall of inputs — Basics / Weight & Value / Numismatic — but it's all
// one <form onSubmit={handleSave}>, one Save action. Photos and
// Reference Links keep their own independent-action sub-forms as
// siblings (HTML forbids nesting <form> elements, and each already has
// its own upload/add-link action distinct from the main Save).
function FormField({ label, children }) {
  return (
    <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 11, color: TEXT_SUBTLE }}>
      {label}
      {children}
    </label>
  );
}

function ItemDetail({ itemId, onBack, knownSeries, knownSubTypes }) {
  // Read-only by default (2026-09-23, UI-only per the user's explicit
  // request — no backend gating, this is purely a "don't let a stray
  // click mutate a coin record" guard). locked=true disables every
  // writable control on the page (form fields, Save, Delete, photo
  // upload/delete, add/remove reference link) except the lock toggle
  // itself and Back. Resets to locked on every itemId change (navigating
  // to a different item's page) rather than persisting unlocked across
  // records — each page opens read-only, per the user's "by default."
  const [locked, setLocked] = useState(true);
  useEffect(() => { setLocked(true); }, [itemId]);
  const [item, setItem] = useState(null);
  const [description, setDescription] = useState("");
  const [series, setSeries] = useState("");
  const [subType, setSubType] = useState("");
  const [metal, setMetal] = useState("silver");
  const [form, setForm] = useState("coin");
  const [unitWeight, setUnitWeight] = useState("");
  const [silverWeight, setSilverWeight] = useState("");
  const [goldWeight, setGoldWeight] = useState("");
  const [count, setCount] = useState("1");
  const [purchaseDate, setPurchaseDate] = useState("");
  const [purchasePrice, setPurchasePrice] = useState("");
  const [mintYear, setMintYear] = useState("");
  const [mintMark, setMintMark] = useState("");
  const [mintage, setMintage] = useState("");
  const [gradingService, setGradingService] = useState("");
  const [grade, setGrade] = useState("");
  const [certNumber, setCertNumber] = useState("");
  const [numismaticValue, setNumismaticValue] = useState("");
  const [numismaticValueAsOf, setNumismaticValueAsOf] = useState("");
  const [numismaticNotes, setNumismaticNotes] = useState("");
  const [goldSpot, setGoldSpot] = useState("");
  const [silverSpot, setSilverSpot] = useState("");
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);
  const [linkUrl, setLinkUrl] = useState("");
  const [linkLabel, setLinkLabel] = useState("");
  const [lightbox, setLightbox] = useState(null);

  const refresh = useCallback(() => {
    getJSON(`/api/stack/items/${itemId}/db`)
      .then((data) => {
        setItem(data);
        setDescription(data.description || "");
        setSeries(data.series || "");
        setSubType(data.sub_type || "");
        setMetal(data.metal || "silver");
        setForm(data.form || "coin");
        setUnitWeight(data.unit_weight_oz !== null && data.unit_weight_oz !== undefined ? String(data.unit_weight_oz) : "");
        setSilverWeight(data.silver_weight_oz !== null && data.silver_weight_oz !== undefined ? String(data.silver_weight_oz) : "");
        setGoldWeight(data.gold_weight_oz !== null && data.gold_weight_oz !== undefined ? String(data.gold_weight_oz) : "");
        setCount(String(data.count ?? 1));
        setPurchaseDate(data.purchase_date || "");
        setPurchasePrice(data.purchase_price !== null && data.purchase_price !== undefined ? String(data.purchase_price) : "");
        setMintYear(data.mint_year !== null && data.mint_year !== undefined ? String(data.mint_year) : "");
        setMintMark(data.mint_mark || "");
        setMintage(data.mintage !== null && data.mintage !== undefined ? String(data.mintage) : "");
        setGradingService(data.grading_service || "");
        setGrade(data.grade || "");
        setCertNumber(data.certification_number || "");
        setNumismaticValue(data.numismatic_value !== null && data.numismatic_value !== undefined ? String(data.numismatic_value) : "");
        setNumismaticValueAsOf(data.numismatic_value_as_of || "");
        setNumismaticNotes(data.numismatic_notes || "");
        setGoldSpot(data.gold_spot_at_purchase != null ? String(data.gold_spot_at_purchase) : "");
        setSilverSpot(data.silver_spot_at_purchase != null ? String(data.silver_spot_at_purchase) : "");
      })
      .catch((err) => setError(err.message));
  }, [itemId]);

  useEffect(() => { refresh(); }, [refresh]);

  async function handleSave(e) {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      await putJSON(`/api/stack/items/${itemId}`, {
        description: description || series || "Unlabeled item",
        series: series || null,
        sub_type: subType || null,
        metal,
        form,
        unit_weight_oz: unitWeight ? parseFloat(unitWeight) : null,
        silver_weight_oz: silverWeight ? parseFloat(silverWeight) : null,
        gold_weight_oz: goldWeight ? parseFloat(goldWeight) : null,
        count: count ? parseInt(count, 10) : 1,
        purchase_date: purchaseDate || null,
        purchase_price: purchasePrice ? parseFloat(purchasePrice) : null,
        // premium_paid is a dormant hand-entered column: the UI shows the
        // calculated premium instead (purchase-evaluator-spec.md Story #2)
        // and passes the stored value through untouched on save.
        premium_paid: item?.premium_paid ?? null,
        mint_year: mintYear ? parseInt(mintYear, 10) : null,
        mint_mark: mintMark || null,
        mintage: mintage ? parseInt(mintage, 10) : null,
        grading_service: gradingService || null,
        grade: grade || null,
        certification_number: certNumber || null,
        numismatic_value: numismaticValue ? parseFloat(numismaticValue) : null,
        numismatic_value_as_of: numismaticValueAsOf || null,
        numismatic_notes: numismaticNotes || null,
      });
      // Purchase-date spots are written by their own route (PUT /items/{id}
      // is a full replace that never touches them). Only a changed value is
      // sent; a changed value becomes source 'manual', a cleared one is NULL.
      const spotPatch = {};
      for (const [m, val] of [["gold", goldSpot], ["silver", silverSpot]]) {
        const before = item?.[`${m}_spot_at_purchase`];
        const beforeStr = before != null ? String(before) : "";
        if (val !== beforeStr) {
          spotPatch[`${m}_spot_at_purchase`] = val === "" ? null : parseFloat(val);
          if (val !== "") spotPatch[`${m}_spot_source`] = "manual";
        }
      }
      if (Object.keys(spotPatch).length) await putJSON(`/api/stack/items/${itemId}/spots`, spotPatch);
      refresh();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function handleDelete() {
    if (!window.confirm(`Delete "${item.series || item.description}"?`)) return;
    try {
      await deleteJSON(`/api/stack/items/${itemId}`);
      onBack();
    } catch (err) {
      setError(err.message);
    }
  }

  async function handleAddLink(e) {
    e.preventDefault();
    if (!linkUrl.trim()) return;
    try {
      await postJSON(`/api/stack/items/${itemId}/links`, { url: linkUrl.trim(), label: linkLabel.trim() || null });
      setLinkUrl("");
      setLinkLabel("");
      refresh();
    } catch (err) {
      setError(err.message);
    }
  }

  async function handleDeleteLink(linkId) {
    try {
      await deleteJSON(`/api/stack/links/${linkId}`);
      refresh();
    } catch (err) {
      setError(err.message);
    }
  }

  async function handlePhotoUpload(e) {
    const files = e.target.files;
    if (!files || files.length === 0) return;
    setError(null);
    for (const file of files) {
      const formData = new FormData();
      formData.append("file", await resizeImage(file));
      try {
        await postForm(`/api/stack/items/${itemId}/photos`, formData);
      } catch (err) {
        setError(err.message);
        break;
      }
    }
    e.target.value = "";
    refresh();
  }

  async function handleDeletePhoto(photoId) {
    try {
      await deleteJSON(`/api/stack/photos/${photoId}`);
      refresh();
    } catch (err) {
      setError(err.message);
    }
  }

  if (!item) return <div className="comex-empty">Loading…</div>;

  return (
    <div>
      <div className="research-input-row">
        <button type="button" onClick={onBack}>← Back</button>
        <button type="button" onClick={handleDelete} disabled={locked}>Delete</button>
        <button
          type="button"
          className="stack-lock-toggle"
          onClick={() => setLocked((v) => !v)}
          title={locked ? "Click to unlock editing" : "Click to lock"}
          aria-label={locked ? "Unlock editing" : "Lock editing"}
          style={{ marginLeft: "auto" }}
        >
          {locked ? "🔒" : "🔓"}
        </button>
      </div>

      <div className="comex-panel-header">
        <div>
          <div className="comex-panel-note">Total oz</div>
          <div>{fmtOz(item.total_weight_oz)}</div>
        </div>
        <div>
          <div className="comex-panel-note">Melt value</div>
          <div>{fmtUsd(item.melt_value)}</div>
        </div>
        {item.numismatic_value !== null && item.numismatic_value !== undefined && (
          <>
            <div>
              <div className="comex-panel-note">Numismatic value</div>
              <div>{fmtUsd(item.numismatic_value)}</div>
            </div>
            <div>
              <div className="comex-panel-note">Numismatic premium</div>
              <div>{fmtUsd(item.numismatic_premium)}</div>
            </div>
          </>
        )}
        <div>
          <div className="comex-panel-note">Gain/loss</div>
          <div>
            {fmtUsd(item.unrealized_gain)}
            {item.unrealized_gain_pct !== null && item.unrealized_gain_pct !== undefined
              ? ` (${item.unrealized_gain_pct.toFixed(1)}%)`
              : ""}
          </div>
        </div>
      </div>

      <form onSubmit={handleSave}>
        {/* fieldset disabled cascades to every native input/select/button
            inside it (including SeriesInput/SubTypeInput's own <select>/
            <input>) with no per-field prop-threading needed — the
            standard HTML mechanism for "this whole form is read-only
            right now." Wraps everything through the Save button below;
            Delete/photos/links are separate elements outside this form,
            gated individually with their own disabled={locked}. */}
        <fieldset disabled={locked} style={{ border: "none", padding: 0, margin: 0 }}>
        <div className="comex-panel-note" style={{ fontSize: 12, textTransform: "uppercase", letterSpacing: "0.06em", margin: "12px 0 4px" }}>
          Basics
        </div>
        <div className="research-input-row">
          <SeriesInput value={series} onChange={setSeries} blankLabel="No series" knownSeries={knownSeries} />
          <SubTypeInput value={subType} onChange={setSubType} blankLabel="No sub-type" knownSubTypes={knownSubTypes} />
        </div>
        <div className="research-input-row">
          <FormField label="Description">
            <input className="research-input" value={description} onChange={(e) => setDescription(e.target.value)} />
          </FormField>
        </div>
        <div className="research-input-row">
          <FormField label="Metal">
            <select className="stack-combo-select" value={metal} onChange={(e) => setMetal(e.target.value)}>
              {METALS_FULL.map((m) => <option key={m} value={m}>{m}</option>)}
            </select>
          </FormField>
          <FormField label="Form">
            <select className="stack-combo-select" value={form} onChange={(e) => setForm(e.target.value)}>
              {FORMS.map((f) => <option key={f} value={f}>{f}</option>)}
            </select>
          </FormField>
          <FormField label="Quantity">
            <input className="research-input" type="number" min="1" value={count} onChange={(e) => setCount(e.target.value)} />
          </FormField>
        </div>
        <div className="research-input-row">
          <FormField label="Purchase date">
            <input className="research-input" type="date" value={purchaseDate} onChange={(e) => setPurchaseDate(e.target.value)} />
          </FormField>
          <FormField label="Price paid ($, total for this row)">
            <input className="research-input" type="number" step="0.01" value={purchasePrice} onChange={(e) => setPurchasePrice(e.target.value)} />
          </FormField>
          <FormField label="Premium paid (calculated)">
            {/* Calculated, never typed: a read-only text box so it lines up
                with the other fields. Formula in the hover title. */}
            <input
              className="research-input"
              type="text"
              readOnly
              tabIndex={-1}
              value={item?.calc_premium_paid != null
                ? `${item.calc_premium_approx ? "≈ " : ""}${fmtUsd(item.calc_premium_paid)}${item.calc_premium_pct != null ? ` (${item.calc_premium_pct.toFixed(1)}% over melt)` : ""}`
                : ""}
              placeholder="— needs price + spot at purchase"
              title="Price paid − fine oz × spot at purchase"
            />
          </FormField>
        </div>
        <div className="research-input-row">
          {[["gold", "Gold", goldSpot, setGoldSpot], ["silver", "Silver", silverSpot, setSilverSpot]].map(([m, label, val, set]) => (
            <FormField key={m} label={`${label} spot at purchase ($/oz)`}>
              <input className="research-input" type="number" step="0.01" min="0" value={val} onChange={(e) => set(e.target.value)} />
              <div className="comex-panel-note">
                {item?.[`${m}_spot_source`] === "daily_close"
                  ? `≈ approximate — close of ${item[`${m}_spot_price_date`]}`
                  : item?.[`${m}_spot_source`] === "captured"
                    ? `captured ${item[`${m}_spot_price_date`] || ""}`
                    : item?.[`${m}_spot_source`] === "manual"
                      ? "entered by hand"
                      : "blank — used by the Stack Lens"}
              </div>
            </FormField>
          ))}
        </div>

        <div className="comex-panel-note" style={{ fontSize: 12, textTransform: "uppercase", letterSpacing: "0.06em", margin: "16px 0 4px" }}>
          Weight
        </div>
        <div className="research-input-row">
          <FormField label="oz per unit (primary weight model)">
            <input className="research-input" type="number" step="0.0001" value={unitWeight} onChange={(e) => setUnitWeight(e.target.value)} />
          </FormField>
          <FormField label="Silver oz (explicit per-item, overrides oz/unit if set)">
            <input className="research-input" type="number" step="0.0001" value={silverWeight} onChange={(e) => setSilverWeight(e.target.value)} />
          </FormField>
          <FormField label="Gold oz (explicit per-item, overrides oz/unit if set)">
            <input className="research-input" type="number" step="0.0001" value={goldWeight} onChange={(e) => setGoldWeight(e.target.value)} />
          </FormField>
        </div>

        <div className="comex-panel-note" style={{ fontSize: 12, textTransform: "uppercase", letterSpacing: "0.06em", margin: "16px 0 4px" }}>
          Numismatic
        </div>
        <div className="research-input-row">
          <FormField label="Mint year">
            <input className="research-input" type="number" value={mintYear} onChange={(e) => setMintYear(e.target.value)} />
          </FormField>
          <FormField label="Mint mark">
            <input className="research-input" value={mintMark} onChange={(e) => setMintMark(e.target.value)} />
          </FormField>
          <FormField label="Mintage">
            <input className="research-input" type="number" value={mintage} onChange={(e) => setMintage(e.target.value)} />
          </FormField>
        </div>
        <div className="research-input-row">
          <FormField label="Grading service">
            <select className="stack-combo-select" value={gradingService} onChange={(e) => setGradingService(e.target.value)}>
              <option value="">No grading service</option>
              {GRADING_SERVICES.map((g) => <option key={g} value={g}>{g}</option>)}
            </select>
          </FormField>
          <FormField label="Grade, e.g. MS70">
            <input className="research-input" value={grade} onChange={(e) => setGrade(e.target.value)} />
          </FormField>
          <FormField label="Certification number">
            <input className="research-input" value={certNumber} onChange={(e) => setCertNumber(e.target.value)} />
          </FormField>
        </div>
        <div className="research-input-row">
          <FormField label="Numismatic value ($) — hand-entered, never estimated by AV">
            <input className="research-input" type="number" step="0.01" value={numismaticValue} onChange={(e) => setNumismaticValue(e.target.value)} />
          </FormField>
          <FormField label="Value as of">
            <input className="research-input" type="date" value={numismaticValueAsOf} onChange={(e) => setNumismaticValueAsOf(e.target.value)} />
          </FormField>
        </div>
        <div className="research-input-row">
          <FormField label="Notes">
            <input className="research-input" value={numismaticNotes} onChange={(e) => setNumismaticNotes(e.target.value)} />
          </FormField>
        </div>

        {error && <div className="comex-panel-note">{error}</div>}
        <div className="research-input-row" style={{ margin: "16px 0" }}>
          <button type="submit" disabled={saving}>{saving ? "Saving…" : "Save changes"}</button>
        </div>
        </fieldset>
      </form>

      <details className="collapsible-pane" open>
        <summary className="collapsible-pane-title">Photos ({item.images.length}/5)</summary>
        <div className="collapsible-pane-body">
          <div className="research-input-row">
            <input type="file" accept="image/*" multiple onChange={handlePhotoUpload} disabled={locked || item.images.length >= 5} />
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
            {item.images.map((img) => (
              <div key={img.id} style={{ position: "relative" }}>
                <img
                  src={`/stack_images/${img.file_path}`}
                  alt={img.caption || "stack item photo"}
                  style={{ width: 96, height: 96, objectFit: "cover", cursor: "pointer" }}
                  onClick={() => setLightbox(img)}
                />
                <button type="button" onClick={() => handleDeletePhoto(img.id)} disabled={locked} style={{ position: "absolute", top: 0, right: 0 }}>
                  ×
                </button>
              </div>
            ))}
          </div>
        </div>
      </details>

      <details className="collapsible-pane">
        <summary className="collapsible-pane-title">Reference links ({item.reference_links.length})</summary>
        <div className="collapsible-pane-body">
          <ul>
            {item.reference_links.map((link) => (
              <li key={link.id}>
                <a href={link.url} target="_blank" rel="noreferrer">{link.label || link.url}</a>{" "}
                <button type="button" onClick={() => handleDeleteLink(link.id)} disabled={locked}>Remove</button>
              </li>
            ))}
          </ul>
          <fieldset disabled={locked} style={{ border: "none", padding: 0, margin: 0 }}>
          <form onSubmit={handleAddLink} className="research-input-row">
            <input
              className="research-input" placeholder="URL (Numista listing, PCGS pop report, ...)"
              value={linkUrl} onChange={(e) => setLinkUrl(e.target.value)}
            />
            <input
              className="research-input" placeholder="Label"
              value={linkLabel} onChange={(e) => setLinkLabel(e.target.value)}
            />
            <button type="submit">Add link</button>
          </form>
          </fieldset>
        </div>
      </details>

      {lightbox && (
        <div
          onClick={() => setLightbox(null)}
          style={{
            position: "fixed", inset: 0, background: "rgba(0,0,0,0.85)",
            display: "flex", alignItems: "center", justifyContent: "center", zIndex: 1000, cursor: "pointer",
          }}
        >
          <img src={`/stack_images/${lightbox.file_path}`} alt={lightbox.caption || ""} style={{ maxWidth: "90%", maxHeight: "90%" }} />
        </div>
      )}
    </div>
  );
}
