#!/usr/bin/env python3
"""Preprocess benchmark CSVs (v2 schema) into pgfplots-compatible .dat files
and a claims.tex file of \\newcommand macros for use in the dissertation text.

Usage:
    python3 preprocess_benchmarks.py <direct_csv> <veilid_csv> <output_dir>
    python3 preprocess_benchmarks.py --self-test

Example:
    python3 scripts/preprocess_benchmarks.py \\
        ../Repos/dissertationapp/market/bench-results/direct_mpc.csv \\
        ../Repos/dissertationapp/market/bench-results/veilid_auction.csv \\
        Figures/data/

Input schemas (v2 — must match the Rust harness exactly):

Direct CSV v2 header:
    timestamp,machine,git_commit,protocol,num_parties,iteration,
    netem_delay_ms,wall_clock_secs,mpc_time_secs,data_sent_mb,rounds,
    global_data_mb

Veilid CSV v2 header:
    timestamp,machine,git_commit,veilid_commit,protocol,devnet_nodes,
    num_parties,iteration,hop_count,warm_devnet,warmup_mode,
    auction_duration_secs,success,failure_reason,mpc_output_correct,
    listing_secs,route_exchange_secs,synack_secs,compile_secs,
    mpc_wall_secs,mpc_self_secs,verify_key_secs,total_secs,data_sent_mb,
    rounds,global_data_mb,tunnel_bytes_sent,tunnel_bytes_recv,
    app_calls_sent,max_rss_mb,load_avg_1m

`success` is the sole source of truth for success/failure — it is NOT
inferred from timing fields being present or positive (a prior version of
this script incorrectly treated `mpc_wall_secs > 0` as "success", which
silently counted timeouts that happened to log a partial wall time as
successes). Success-rate denominators are ALWAYS the full set of attempt
rows for a given bucket, not just the rows that reached a given phase.
"""
import argparse
import csv
import math
import os
import shutil
import sys
import tempfile
from collections import defaultdict

Z95 = 1.96

FAILURE_REASONS = [
    "spawn",
    "wait_routes",
    "create_listing",
    "place_bid",
    "route_exchange",
    "synack",
    "mpc",
    "verification",
    "key_delivery",
    "timeout",
]

TESTDATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata")


# ---------------------------------------------------------------------------
# Statistics helpers (stdlib only)
# ---------------------------------------------------------------------------

def median(vals):
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    if n % 2 == 1:
        return s[n // 2]
    return (s[n // 2 - 1] + s[n // 2]) / 2.0


def mean(vals):
    return sum(vals) / len(vals) if vals else 0.0


def stddev(vals):
    """Sample standard deviation (n-1 denominator). Kept for backward
    compatibility with earlier .dat files; no longer used as an error bar
    around the median (see percentile() for that)."""
    if len(vals) < 2:
        return 0.0
    m = mean(vals)
    return math.sqrt(sum((v - m) ** 2 for v in vals) / (len(vals) - 1))


def percentile(vals, q):
    """q-th percentile (q in [0, 1]) using linear interpolation between
    closest ranks — the same convention as numpy's default 'linear' method."""
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    if n == 1:
        return s[0]
    k = (n - 1) * q
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return s[int(k)]
    d0 = s[int(f)] * (c - k)
    d1 = s[int(c)] * (k - f)
    return d0 + d1


def wilson_interval(successes, n, z=Z95):
    """Wilson score interval for a binomial proportion. Returns (lo, hi),
    or (None, None) if n == 0."""
    if n == 0:
        return (None, None)
    phat = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = phat + z2 / (2 * n)
    margin = z * math.sqrt((phat * (1 - phat) / n) + (z2 / (4 * n * n)))
    lo = (center - margin) / denom
    hi = (center + margin) / denom
    return (max(0.0, lo), min(1.0, hi))


def ols_log_log_slope(pairs):
    """Ordinary least-squares slope of log(y) vs log(x) over a list of
    (x, y) pairs with x > 0, y > 0. Returns None if fewer than 2 distinct
    log(x) values are present (degenerate / unfit-able)."""
    pts = [(x, y) for x, y in pairs if x > 0 and y > 0]
    if len(pts) < 2:
        return None
    xs = [math.log(x) for x, _ in pts]
    ys = [math.log(y) for _, y in pts]
    xm = mean(xs)
    ym = mean(ys)
    sxx = sum((x - xm) ** 2 for x in xs)
    if sxx == 0:
        return None
    sxy = sum((x - xm) * (y - ym) for x, y in zip(xs, ys))
    return sxy / sxx


def fmt(v, nd=4):
    return f"{v:.{nd}f}"


def fmt_or_nan(v, nd=4):
    return "nan" if v is None else fmt(v, nd)


def write_dat(path, header, rows):
    """Write a pgfplots-style whitespace-delimited .dat file. Never emits
    timestamps or other non-deterministic content, so regenerated output
    diffs cleanly against a previous run given the same input CSVs."""
    with open(path, "w") as f:
        f.write("  ".join(header) + "\n")
        for row in rows:
            f.write("  ".join(str(v) for v in row) + "\n")
    print(f"  wrote {path} ({len(rows)} rows)")


# ---------------------------------------------------------------------------
# Field parsing helpers
# ---------------------------------------------------------------------------

def parse_bool(s):
    return str(s).strip().lower() == "true"


def parse_float_or_none(s):
    if s is None:
        return None
    s = str(s).strip()
    if s == "":
        return None
    return float(s)


def parse_int_or_none(s):
    if s is None:
        return None
    s = str(s).strip()
    if s == "":
        return None
    return int(float(s))


# ---------------------------------------------------------------------------
# CSV loading (v2 schemas)
# ---------------------------------------------------------------------------

def load_direct_rows(csv_path):
    rows = []
    with open(csv_path, newline="") as f:
        reader = csv.DictReader(f)
        for r in reader:
            rows.append({
                "timestamp": r.get("timestamp", ""),
                "machine": (r.get("machine") or "").strip(),
                "git_commit": (r.get("git_commit") or "").strip(),
                "protocol": r["protocol"],
                "num_parties": int(r["num_parties"]),
                "iteration": int(r["iteration"]),
                "netem_delay_ms": parse_int_or_none(r.get("netem_delay_ms")) or 0,
                "wall_clock_secs": float(r["wall_clock_secs"]),
                "mpc_time_secs": float(r["mpc_time_secs"]),
                "data_sent_mb": float(r["data_sent_mb"]),
                "rounds": int(float(r["rounds"])),
                "global_data_mb": float(r["global_data_mb"]),
            })
    return rows


def load_veilid_rows(csv_path):
    rows = []
    with open(csv_path, newline="") as f:
        reader = csv.DictReader(f)
        for r in reader:
            rows.append({
                "timestamp": r.get("timestamp", ""),
                "machine": (r.get("machine") or "").strip(),
                "git_commit": (r.get("git_commit") or "").strip(),
                "veilid_commit": (r.get("veilid_commit") or "").strip(),
                "protocol": r["protocol"],
                "devnet_nodes": int(r["devnet_nodes"]),
                "num_parties": int(r["num_parties"]),
                "iteration": int(r["iteration"]),
                "hop_count": int(r["hop_count"]),
                "warm_devnet": parse_bool(r["warm_devnet"]),
                "warmup_mode": (r.get("warmup_mode") or "").strip(),
                "auction_duration_secs": parse_float_or_none(r.get("auction_duration_secs")),
                "success": parse_bool(r["success"]),
                "failure_reason": (r.get("failure_reason") or "").strip(),
                "mpc_output_correct": parse_bool(r.get("mpc_output_correct", "")),
                "listing_secs": parse_float_or_none(r.get("listing_secs")),
                "route_exchange_secs": parse_float_or_none(r.get("route_exchange_secs")),
                "synack_secs": parse_float_or_none(r.get("synack_secs")),
                "compile_secs": parse_float_or_none(r.get("compile_secs")),
                "mpc_wall_secs": parse_float_or_none(r.get("mpc_wall_secs")),
                "mpc_self_secs": parse_float_or_none(r.get("mpc_self_secs")),
                "verify_key_secs": parse_float_or_none(r.get("verify_key_secs")),
                "total_secs": parse_float_or_none(r.get("total_secs")),
                "data_sent_mb": parse_float_or_none(r.get("data_sent_mb")),
                "rounds": parse_int_or_none(r.get("rounds")),
                "global_data_mb": parse_float_or_none(r.get("global_data_mb")),
                "tunnel_bytes_sent": parse_int_or_none(r.get("tunnel_bytes_sent")),
                "tunnel_bytes_recv": parse_int_or_none(r.get("tunnel_bytes_recv")),
                "app_calls_sent": parse_int_or_none(r.get("app_calls_sent")),
                "max_rss_mb": parse_float_or_none(r.get("max_rss_mb")),
                "load_avg_1m": parse_float_or_none(r.get("load_avg_1m")),
            })
    return rows


def group_veilid_rows(rows):
    """Group veilid rows by (protocol, devnet_nodes, hop_count, warm_devnet,
    num_parties) as required by the review fix (WP1a item 1)."""
    g = defaultdict(list)
    for r in rows:
        key = (r["protocol"], r["devnet_nodes"], r["hop_count"],
               r["warm_devnet"], r["num_parties"])
        g[key].append(r)
    return g


# ---------------------------------------------------------------------------
# Direct MPC processing
# ---------------------------------------------------------------------------

def process_direct(rows, out_dir):
    """Emit direct_<proto>.dat for the netem_delay_ms == 0 slice (matching
    the historical file name / meaning: no artificial network delay), plus
    direct_<proto>_netem<N>.dat for any other netem_delay_ms values present
    so that non-zero-delay data is never silently dropped.

    Returns {protocol: {netem_delay_ms: [rows]}} for reuse by the scaling
    exponent computation.
    """
    by_proto_netem = defaultdict(lambda: defaultdict(list))
    for r in rows:
        by_proto_netem[r["protocol"]][r["netem_delay_ms"]].append(r)

    header = [
        "parties",
        "wall_median", "wall_stddev", "wall_q25", "wall_q75",
        "mpc_median", "mpc_stddev", "mpc_q25", "mpc_q75",
        "data_mb", "rounds", "global_mb",
    ]

    for proto, netem_map in by_proto_netem.items():
        for netem, netem_rows in netem_map.items():
            by_parties = defaultdict(list)
            for r in netem_rows:
                by_parties[r["num_parties"]].append(r)

            out_rows = []
            for parties in sorted(by_parties.keys()):
                prows = by_parties[parties]
                walls = [x["wall_clock_secs"] for x in prows]
                mpcs = [x["mpc_time_secs"] for x in prows]
                data_mbs = [x["data_sent_mb"] for x in prows]
                global_mbs = [x["global_data_mb"] for x in prows]
                rounds_list = [x["rounds"] for x in prows]
                out_rows.append([
                    parties,
                    fmt(median(walls)), fmt(stddev(walls)),
                    fmt(percentile(walls, 0.25)), fmt(percentile(walls, 0.75)),
                    fmt(median(mpcs)), fmt(stddev(mpcs)),
                    fmt(percentile(mpcs, 0.25)), fmt(percentile(mpcs, 0.75)),
                    fmt(median(data_mbs), 3),
                    int(round(median(rounds_list))),
                    fmt(median(global_mbs), 3),
                ])

            fname = f"direct_{proto}.dat" if netem == 0 else f"direct_{proto}_netem{netem}.dat"
            write_dat(os.path.join(out_dir, fname), header, out_rows)

    return by_proto_netem


def compute_scaling(by_proto_netem, proto):
    """OLS log-log slope of (parties, data_sent_mb) [per-party exponent]
    and (parties, global_data_mb) [global exponent], using the median value
    at each party count from the netem_delay_ms == 0 slice. Returns
    (slope_per_party, slope_global); either may be None if unfit-able."""
    netem_rows = by_proto_netem.get(proto, {}).get(0, [])
    by_parties = defaultdict(list)
    for r in netem_rows:
        by_parties[r["num_parties"]].append(r)

    per_party_pairs = []
    global_pairs = []
    for parties in sorted(by_parties.keys()):
        prows = by_parties[parties]
        med_data = median([x["data_sent_mb"] for x in prows])
        med_global = median([x["global_data_mb"] for x in prows])
        per_party_pairs.append((parties, med_data))
        global_pairs.append((parties, med_global))

    return ols_log_log_slope(per_party_pairs), ols_log_log_slope(global_pairs)


# ---------------------------------------------------------------------------
# Veilid processing
# ---------------------------------------------------------------------------

def _stat_block(vals, nd=2):
    if not vals:
        return ["nan", "nan", "nan", "nan"]
    return [
        fmt(median(vals), nd), fmt(stddev(vals), nd),
        fmt(percentile(vals, 0.25), nd), fmt(percentile(vals, 0.75), nd),
    ]


def process_veilid_dat_files(veilid_rows, out_dir):
    """Emit veilid_<proto>_<devnet>.dat (hop_count=1, warm_devnet=false —
    the default/cold slice), plus veilid_<proto>_<devnet>_hop2.dat
    (hop_count=2, cold) and veilid_<proto>_<devnet>_warm.dat (hop_count=1,
    warm_devnet=true) whenever such rows exist."""
    groups = group_veilid_rows(veilid_rows)
    proto_devnets = sorted(set((k[0], k[1]) for k in groups.keys()))

    header = [
        "parties", "n_total", "n_success", "success_rate",
        "total_median", "total_stddev", "total_q25", "total_q75",
        "route_median", "route_stddev", "route_q25", "route_q75",
        "mpc_median", "mpc_stddev", "mpc_q25", "mpc_q75",
        "tunnel_sent_kb", "tunnel_recv_kb",
    ]

    def build_rows(proto, devnet, hop, warm):
        parties_set = sorted(
            k[4] for k in groups
            if k[0] == proto and k[1] == devnet and k[2] == hop and k[3] == warm
        )
        out_rows = []
        for parties in parties_set:
            grp = groups[(proto, devnet, hop, warm, parties)]
            n_total = len(grp)
            n_success = sum(1 for r in grp if r["success"])
            rate = n_success / n_total if n_total else 0.0

            succ = [r for r in grp if r["success"]]
            totals = [r["total_secs"] for r in succ if r["total_secs"] is not None]
            routes = [r["route_exchange_secs"] for r in succ if r["route_exchange_secs"] is not None]
            mpcs = [r["mpc_wall_secs"] for r in succ if r["mpc_wall_secs"] is not None]
            tsent = [r["tunnel_bytes_sent"] for r in succ if r["tunnel_bytes_sent"] is not None]
            trecv = [r["tunnel_bytes_recv"] for r in succ if r["tunnel_bytes_recv"] is not None]

            row = [parties, n_total, n_success, fmt(rate, 3)]
            row += _stat_block(totals)
            row += _stat_block(routes)
            row += _stat_block(mpcs)
            row.append(fmt(median(tsent) / 1024.0, 1) if tsent else "nan")
            row.append(fmt(median(trecv) / 1024.0, 1) if trecv else "nan")
            out_rows.append(row)
        return out_rows

    for proto, devnet in proto_devnets:
        default_rows = build_rows(proto, devnet, 1, False)
        write_dat(os.path.join(out_dir, f"veilid_{proto}_{devnet}.dat"), header, default_rows)

        has_hop2 = any(k[0] == proto and k[1] == devnet and k[2] == 2 and k[3] is False for k in groups)
        if has_hop2:
            rows_hop2 = build_rows(proto, devnet, 2, False)
            write_dat(os.path.join(out_dir, f"veilid_{proto}_{devnet}_hop2.dat"), header, rows_hop2)

        has_warm = any(k[0] == proto and k[1] == devnet and k[2] == 1 and k[3] is True for k in groups)
        if has_warm:
            rows_warm = build_rows(proto, devnet, 1, True)
            write_dat(os.path.join(out_dir, f"veilid_{proto}_{devnet}_warm.dat"), header, rows_warm)


def process_success_files(veilid_rows, out_dir):
    """success_<proto>.dat: Wilson 95% score intervals on the success rate,
    aggregated over hop_count/warm_devnet (but split by devnet size), with
    ALL attempt rows as the denominator (not just rows that reached a given
    phase)."""
    by_proto = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for r in veilid_rows:
        by_proto[r["protocol"]][r["devnet_nodes"]][r["num_parties"]].append(r)

    header = [
        "parties",
        "rate_40", "rate_40_lo", "rate_40_hi",
        "rate_60", "rate_60_lo", "rate_60_hi",
        "rate_80", "rate_80_lo", "rate_80_hi",
    ]

    for proto, devnet_map in by_proto.items():
        all_parties = sorted(set(p for dm in devnet_map.values() for p in dm.keys()))
        rows = []
        for parties in all_parties:
            row = [parties]
            for devnet in (40, 60, 80):
                grp = devnet_map.get(devnet, {}).get(parties, [])
                if grp:
                    n_total, n_success, rate, lo, hi = compute_success_stats(grp)
                    row += [fmt(rate, 3), fmt(lo, 3), fmt(hi, 3)]
                else:
                    row += ["nan", "nan", "nan"]
            rows.append(row)
        write_dat(os.path.join(out_dir, f"success_{proto}.dat"), header, rows)


def compute_success_stats(rows):
    """(n_total, n_success, rate, wilson_lo, wilson_hi) for a bucket of
    veilid attempt rows. n_total counts ALL rows (including timeouts and
    every other failure_reason) — success is read solely from the
    `success` boolean column."""
    n_total = len(rows)
    n_success = sum(1 for r in rows if r["success"])
    rate = n_success / n_total if n_total else None
    lo, hi = wilson_interval(n_success, n_total)
    return n_total, n_success, rate, lo, hi


def process_failure_files(veilid_rows, out_dir):
    """failure_<proto>.dat: counts per failure_reason per party count,
    aggregated over devnet_nodes / hop_count / warm_devnet."""
    proto_parties = defaultdict(set)
    counts = defaultdict(lambda: defaultdict(int))
    for r in veilid_rows:
        proto_parties[r["protocol"]].add(r["num_parties"])
        if not r["success"] and r["failure_reason"]:
            counts[(r["protocol"], r["num_parties"])][r["failure_reason"]] += 1

    header = ["parties"] + FAILURE_REASONS
    for proto, parties_set in proto_parties.items():
        rows = []
        for parties in sorted(parties_set):
            c = counts.get((proto, parties), {})
            rows.append([parties] + [c.get(reason, 0) for reason in FAILURE_REASONS])
        write_dat(os.path.join(out_dir, f"failure_{proto}.dat"), header, rows)


# ---------------------------------------------------------------------------
# Overhead (direct vs Veilid) — netem 0 / hop 1 / cold only
# ---------------------------------------------------------------------------

def process_overhead(direct_rows, veilid_rows, out_dir, devnet=40):
    """overhead_<proto>.dat, restricted to netem_delay_ms == 0 (direct) and
    hop_count == 1, warm_devnet == False (veilid) — i.e. the "cold" slice —
    at the given devnet size. Direct medians are computed from rows on the
    SAME machine as the veilid rows when both datasets carry machine ids;
    if the machines differ, a warning is printed and the (unmatched) data
    is emitted anyway rather than silently dropped.

    Returns {protocol: {num_parties: overhead_mpc}} for the claims macros.
    """
    groups = group_veilid_rows(veilid_rows)

    direct_by_proto_parties = defaultdict(lambda: defaultdict(list))
    for r in direct_rows:
        if r["netem_delay_ms"] == 0:
            direct_by_proto_parties[r["protocol"]][r["num_parties"]].append(r)

    header = [
        "parties",
        "direct_median", "direct_q25", "direct_q75",
        "veilid_mpc_median", "veilid_mpc_q25", "veilid_mpc_q75",
        "veilid_total_median", "veilid_total_q25", "veilid_total_q75",
        "overhead_mpc", "overhead_total",
    ]

    overhead_results = {}

    for proto in ["mascot", "shamir"]:
        parties_set = sorted(set(
            k[4] for k in groups
            if k[0] == proto and k[1] == devnet and k[2] == 1 and k[3] is False
        ))

        out_rows = []
        proto_overheads = {}

        for parties in parties_set:
            vrows = groups.get((proto, devnet, 1, False, parties), [])
            vsucc = [r for r in vrows if r["success"] and r["mpc_wall_secs"] is not None]
            if not vsucc:
                continue
            drows = direct_by_proto_parties.get(proto, {}).get(parties, [])
            if not drows:
                continue

            v_machines = sorted(set(r["machine"] for r in vsucc if r["machine"]))
            d_machines = sorted(set(r["machine"] for r in drows if r["machine"]))
            use_drows = drows
            if v_machines and d_machines:
                if set(v_machines) != set(d_machines):
                    print(
                        f"*** WARNING: machine mismatch for overhead calc "
                        f"({proto}, N={parties}): veilid machines={v_machines} "
                        f"vs direct machines={d_machines} — emitting anyway, "
                        f"treat this comparison with caution ***",
                        file=sys.stderr,
                    )
                else:
                    matched = [r for r in drows if r["machine"] in v_machines]
                    if matched:
                        use_drows = matched

            direct_walls = [r["wall_clock_secs"] for r in use_drows]
            v_mpc = [r["mpc_wall_secs"] for r in vsucc]
            v_total = [r["total_secs"] for r in vsucc if r["total_secs"] is not None]

            d_med = median(direct_walls)
            v_mpc_med = median(v_mpc)
            v_total_med = median(v_total) if v_total else None

            overhead_mpc = (v_mpc_med / d_med) if d_med > 0 else None
            overhead_total = (v_total_med / d_med) if (v_total_med is not None and d_med > 0) else None

            out_rows.append([
                parties,
                fmt(d_med), fmt(percentile(direct_walls, 0.25)), fmt(percentile(direct_walls, 0.75)),
                fmt(v_mpc_med, 2), fmt(percentile(v_mpc, 0.25), 2), fmt(percentile(v_mpc, 0.75), 2),
                fmt(v_total_med, 2) if v_total_med is not None else "nan",
                fmt(percentile(v_total, 0.25), 2) if v_total else "nan",
                fmt(percentile(v_total, 0.75), 2) if v_total else "nan",
                fmt(overhead_mpc, 1) if overhead_mpc is not None else "nan",
                fmt(overhead_total, 1) if overhead_total is not None else "nan",
            ])
            if overhead_mpc is not None:
                proto_overheads[parties] = overhead_mpc

        if out_rows:
            write_dat(os.path.join(out_dir, f"overhead_{proto}.dat"), header, out_rows)

        overhead_results[proto] = proto_overheads

    return overhead_results


def compute_route_share(veilid_rows, devnet=40, protocol="mascot"):
    """min/max over N of (route_exchange_secs / total_secs * 100), computed
    from medians at the cold (hop=1, warm=false) slice at the given devnet
    size. Returns (min_pct, max_pct), either None if no data."""
    groups = group_veilid_rows(veilid_rows)
    parties_set = sorted(set(
        k[4] for k in groups
        if k[0] == protocol and k[1] == devnet and k[2] == 1 and k[3] is False
    ))

    pcts = []
    for parties in parties_set:
        grp = groups.get((protocol, devnet, 1, False, parties), [])
        succ = [r for r in grp if r["success"]
                and r["route_exchange_secs"] is not None
                and r["total_secs"] is not None]
        if not succ:
            continue
        route_med = median([r["route_exchange_secs"] for r in succ])
        total_med = median([r["total_secs"] for r in succ])
        if total_med > 0:
            pcts.append(route_med / total_med * 100.0)

    if not pcts:
        return None, None
    return min(pcts), max(pcts)


# ---------------------------------------------------------------------------
# claims.tex
# ---------------------------------------------------------------------------

def write_claims(direct_rows, veilid_rows, by_proto_netem_direct, overhead_results, out_dir):
    lines = [
        "% Auto-generated by preprocess_benchmarks.py — do not edit manually.",
        "% Regenerate with: make figures",
    ]

    def macro(name, value):
        lines.append(f"\\newcommand{{\\{name}}}{{{value}}}")

    def macro_or_todo(name, value, fmt_str="{:.2f}"):
        if value is None:
            macro(name, "\\dataTODO{pending}")
        else:
            macro(name, fmt_str.format(value))

    n_direct = len(direct_rows)
    n_veilid = len(veilid_rows)
    macro("TrialCountDirect", n_direct)
    macro("TrialCountVeilid", n_veilid)
    macro("TrialCountTotal", n_direct + n_veilid)

    for proto, macro_pp, macro_g in [
        ("mascot", "MascotPerPartyExponent", "MascotGlobalExponent"),
        ("shamir", "ShamirPerPartyExponent", "ShamirGlobalExponent"),
    ]:
        slope_pp, slope_g = compute_scaling(by_proto_netem_direct, proto)
        macro_or_todo(macro_pp, slope_pp, "{:.2f}")
        macro_or_todo(macro_g, slope_g, "{:.2f}")

    for proto, macro_min, macro_max in [
        ("mascot", "MascotOverheadMinFactor", "MascotOverheadMaxFactor"),
        ("shamir", "ShamirOverheadMinFactor", "ShamirOverheadMaxFactor"),
    ]:
        vals = overhead_results.get(proto, {})
        if vals:
            macro_or_todo(macro_min, min(vals.values()), "{:.1f}")
            macro_or_todo(macro_max, max(vals.values()), "{:.1f}")
        else:
            macro_or_todo(macro_min, None)
            macro_or_todo(macro_max, None)

    route_lo, route_hi = compute_route_share(veilid_rows, devnet=40, protocol="mascot")
    macro_or_todo("MascotRouteShareMinPct", route_lo, "{:.1f}")
    macro_or_todo("MascotRouteShareMaxPct", route_hi, "{:.1f}")

    with open(os.path.join(out_dir, "claims.tex"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"  wrote {os.path.join(out_dir, 'claims.tex')} ({len(lines) - 2} macros)")


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def process_all(direct_csv, veilid_csv, out_dir):
    os.makedirs(out_dir, exist_ok=True)

    direct_rows = load_direct_rows(direct_csv)
    veilid_rows = load_veilid_rows(veilid_csv)

    print("Processing direct MPC data...")
    by_proto_netem = process_direct(direct_rows, out_dir)

    print("Processing Veilid auction data...")
    process_veilid_dat_files(veilid_rows, out_dir)

    print("Computing success rates (Wilson 95% CIs)...")
    process_success_files(veilid_rows, out_dir)

    print("Computing failure breakdowns...")
    process_failure_files(veilid_rows, out_dir)

    print("Computing overhead factors...")
    overhead_results = process_overhead(direct_rows, veilid_rows, out_dir)

    print("Writing claims.tex...")
    write_claims(direct_rows, veilid_rows, by_proto_netem, overhead_results, out_dir)

    return direct_rows, veilid_rows


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

def _octet(v):
    """8 values with an exact median of v (used to build fixtures with
    known, hand-verifiable medians)."""
    return [v - 0.2, v - 0.1, v, v, v, v, v + 0.1, v + 0.2]


def _triple(v):
    """3 values with an exact median of v."""
    return [v - 0.1, v, v + 0.1]


DIRECT_HEADER = [
    "timestamp", "machine", "git_commit", "protocol", "num_parties",
    "iteration", "netem_delay_ms", "wall_clock_secs", "mpc_time_secs",
    "data_sent_mb", "rounds", "global_data_mb",
]

VEILID_HEADER = [
    "timestamp", "machine", "git_commit", "veilid_commit", "protocol",
    "devnet_nodes", "num_parties", "iteration", "hop_count", "warm_devnet",
    "warmup_mode", "auction_duration_secs", "success", "failure_reason",
    "mpc_output_correct", "listing_secs", "route_exchange_secs",
    "synack_secs", "compile_secs", "mpc_wall_secs", "mpc_self_secs",
    "verify_key_secs", "total_secs", "data_sent_mb", "rounds",
    "global_data_mb", "tunnel_bytes_sent", "tunnel_bytes_recv",
    "app_calls_sent", "max_rss_mb", "load_avg_1m",
]


def build_direct_fixture_rows():
    """Deterministic direct-MPC fixture: for mascot & shamir, N in
    {4, 8, 16}, data_sent_mb = N^2 exactly (per-party exponent 2.0) and
    global_data_mb = N^3 exactly (global exponent 3.0), 3 iterations each
    with wall_clock_secs / mpc_time_secs symmetric around N*0.5 / N*0.45
    (exact median = center value). A handful of netem_delay_ms=50 rows for
    mascot N=4 exercise the extra-netem-file path and must NOT pollute the
    netem==0 exponent fit."""
    rows = []
    for proto in ("mascot", "shamir"):
        for n in (4, 8, 16):
            wall_center = n * 0.5
            mpc_center = n * 0.45
            for i, wall in enumerate(_triple(wall_center), start=1):
                mpc = _triple(mpc_center)[i - 1]
                rows.append({
                    "timestamp": "2026-01-01T00:00:00Z",
                    "machine": "bench-host-1",
                    "git_commit": "abc1234",
                    "protocol": proto,
                    "num_parties": n,
                    "iteration": i,
                    "netem_delay_ms": 0,
                    "wall_clock_secs": f"{wall:.4f}",
                    "mpc_time_secs": f"{mpc:.4f}",
                    "data_sent_mb": f"{n * n:.3f}",
                    "rounds": n * 10,
                    "global_data_mb": f"{n ** 3:.3f}",
                })
    # Extra netem=50 rows (mascot, N=4 only) — must not affect the netem==0 slice.
    for i in range(1, 3):
        rows.append({
            "timestamp": "2026-01-01T00:00:00Z",
            "machine": "bench-host-1",
            "git_commit": "abc1234",
            "protocol": "mascot",
            "num_parties": 4,
            "iteration": i,
            "netem_delay_ms": 50,
            "wall_clock_secs": f"{3.0 + i * 0.1:.4f}",
            "mpc_time_secs": f"{2.5 + i * 0.1:.4f}",
            "data_sent_mb": "16.000",
            "rounds": 40,
            "global_data_mb": "64.000",
        })
    return rows


def build_veilid_fixture_rows():
    """Deterministic Veilid fixture. For mascot & shamir at devnet_nodes=40,
    hop_count=1, warm_devnet=false, N in {4, 8, 16}: 10 attempts each, 8
    successes + 2 failures (timeout, mpc) — matching the hand-verified
    Wilson(8, 10) interval used in the unit self-test. Overhead factors are
    engineered to be exactly 10x/12x/15x the direct wall medians (2.0, 4.0,
    8.0s for N=4/8/16) i.e. mpc_wall medians of 20/48/120s, giving
    MascotOverheadMin/MaxFactor = 10.0 / 15.0 (same construction for
    shamir). Route-exchange share is engineered to be exactly 5%/10%/20%
    of total_secs, giving MascotRouteShareMin/MaxPct = 5.0 / 20.0.
    A few extra rows at N=5 (hop_count=2) and N=6 (warm_devnet=true) at
    devnet 40, and a handful at devnet=60, exercise the extra-file paths
    without disturbing the N=4/8/16 aggregates used above."""
    rows = []

    def base_row(proto, devnet, n, hop, warm, i, success, reason,
                 mpc_wall=None, total=None, route=None):
        return {
            "timestamp": "2026-01-01T00:00:00Z",
            "machine": "bench-host-1",
            "git_commit": "abc1234",
            "veilid_commit": "def5678",
            "protocol": proto,
            "devnet_nodes": devnet,
            "num_parties": n,
            "iteration": i,
            "hop_count": hop,
            "warm_devnet": "true" if warm else "false",
            "warmup_mode": "cold" if not warm else "warm",
            "auction_duration_secs": "60.0",
            "success": "true" if success else "false",
            "failure_reason": "" if success else reason,
            "mpc_output_correct": "true" if success else "false",
            "listing_secs": "1.0" if success else "",
            "route_exchange_secs": f"{route:.4f}" if route is not None else ("0.5" if success else ""),
            "synack_secs": "0.3" if success else "",
            "compile_secs": "0.2" if success else "",
            "mpc_wall_secs": f"{mpc_wall:.4f}" if (success and mpc_wall is not None) else "",
            "mpc_self_secs": f"{mpc_wall * 0.9:.4f}" if (success and mpc_wall is not None) else "",
            "verify_key_secs": "0.1" if success else "",
            "total_secs": f"{total:.4f}" if (success and total is not None) else "",
            "data_sent_mb": f"{n * n:.3f}" if success else "",
            "rounds": n * 10 if success else "",
            "global_data_mb": f"{n ** 3:.3f}" if success else "",
            "tunnel_bytes_sent": 1000 * n if success else "",
            "tunnel_bytes_recv": 900 * n if success else "",
            "app_calls_sent": 5 if success else "",
            "max_rss_mb": "512.0" if success else "",
            "load_avg_1m": "1.5" if success else "",
        }

    overhead_factor = {4: 10.0, 8: 12.0, 16: 15.0}
    route_frac = {4: 0.05, 8: 0.10, 16: 0.20}
    direct_wall_median = {4: 2.0, 8: 4.0, 16: 8.0}

    for proto in ("mascot", "shamir"):
        for n in (4, 8, 16):
            mpc_wall_center = direct_wall_median[n] * overhead_factor[n]
            total_center = mpc_wall_center
            route_center = total_center * route_frac[n]
            mpc_walls = _octet(mpc_wall_center)
            totals = _octet(total_center)
            routes = _octet(route_center)
            for i in range(8):
                rows.append(base_row(
                    proto, 40, n, 1, False, i + 1, True, None,
                    mpc_wall=mpc_walls[i], total=totals[i], route=routes[i],
                ))
            rows.append(base_row(proto, 40, n, 1, False, 9, False, "timeout"))
            rows.append(base_row(proto, 40, n, 1, False, 10, False, "mpc"))

    # Extra slices to exercise hop2 / warm file generation (mascot only,
    # distinct N so they don't touch the N=4/8/16 aggregates above).
    for i in range(1, 4):
        rows.append(base_row("mascot", 40, 5, 2, False, i, True, None,
                              mpc_wall=25.0, total=25.0, route=1.0))
    for i in range(1, 4):
        rows.append(base_row("mascot", 40, 6, 1, True, i, True, None,
                              mpc_wall=30.0, total=30.0, route=1.0))

    # A little data at a second devnet size (60) to exercise multi-devnet
    # file generation.
    for i in range(1, 4):
        rows.append(base_row("mascot", 60, 4, 1, False, i, True, None,
                              mpc_wall=22.0, total=22.0, route=1.0))

    return rows


def write_csv_fixture(path, header, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def run_self_test():
    ok = True

    def check(name, cond):
        nonlocal ok
        print(f"[self-test] {'PASS' if cond else 'FAIL'}: {name}")
        if not cond:
            ok = False

    # --- median / stddev / percentile -------------------------------------
    vals = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    check("median(1..10) == 5.5", abs(median(vals) - 5.5) < 1e-9)
    check("stddev(1..10) ~= 3.0277", abs(stddev(vals) - 3.0276503540974917) < 1e-6)
    check("q25(1..10) == 3.25", abs(percentile(vals, 0.25) - 3.25) < 1e-9)
    check("q75(1..10) == 7.75", abs(percentile(vals, 0.75) - 7.75) < 1e-9)
    check("percentile([]) == 0.0", percentile([], 0.5) == 0.0)

    # --- Wilson score interval (hand-verified: 8/10, z=1.96) --------------
    lo, hi = wilson_interval(8, 10)
    check("wilson(8,10).lo ~= 0.4902", abs(lo - 0.49019) < 1e-3)
    check("wilson(8,10).hi ~= 0.9434", abs(hi - 0.94341) < 1e-3)
    lo0, hi0 = wilson_interval(0, 0)
    check("wilson(0,0) == (None, None)", lo0 is None and hi0 is None)
    lo_all, hi_all = wilson_interval(10, 10)
    check("wilson(10,10) bounded by 1.0", hi_all <= 1.0 and lo_all < 1.0)

    # --- OLS log-log slope on exact powers --------------------------------
    pairs2 = [(2, 4), (4, 16), (8, 64), (16, 256)]  # y = x^2
    slope2 = ols_log_log_slope(pairs2)
    check("ols slope == 2.0 exact (y=x^2)", slope2 is not None and abs(slope2 - 2.0) < 1e-9)

    pairs3 = [(2, 8), (4, 64), (8, 512)]  # y = x^3
    slope3 = ols_log_log_slope(pairs3)
    check("ols slope == 3.0 exact (y=x^3)", slope3 is not None and abs(slope3 - 3.0) < 1e-9)

    check("ols slope None on single point", ols_log_log_slope([(2, 4)]) is None)
    check("ols slope None on empty", ols_log_log_slope([]) is None)

    # --- success denominator == ALL attempt rows (the core review fix) ---
    synth_rows = [
        {"success": True}, {"success": True}, {"success": True},
        {"success": False},  # e.g. a timeout that still logged a partial
                             # mpc_wall_secs > 0 under the old (buggy) logic
        {"success": False},
    ]
    n_total, n_success, rate, s_lo, s_hi = compute_success_stats(synth_rows)
    check("success denom counts ALL rows (5)", n_total == 5)
    check("success numerator reads `success` column only (3)", n_success == 3)
    check("success rate == 0.6", abs(rate - 0.6) < 1e-9)

    # --- end-to-end against persisted fixture CSVs ------------------------
    os.makedirs(TESTDATA_DIR, exist_ok=True)
    direct_fixture_path = os.path.join(TESTDATA_DIR, "direct_mpc_fixture.csv")
    veilid_fixture_path = os.path.join(TESTDATA_DIR, "veilid_auction_fixture.csv")
    write_csv_fixture(direct_fixture_path, DIRECT_HEADER, build_direct_fixture_rows())
    write_csv_fixture(veilid_fixture_path, VEILID_HEADER, build_veilid_fixture_rows())

    tmp_out = tempfile.mkdtemp(prefix="preprocess_selftest_")
    try:
        direct_rows, veilid_rows = process_all(direct_fixture_path, veilid_fixture_path, tmp_out)

        check("end-to-end: TrialCountDirect > 0", len(direct_rows) > 0)
        check("end-to-end: TrialCountVeilid > 0", len(veilid_rows) > 0)

        for fname in (
            "direct_mascot.dat", "direct_shamir.dat", "direct_mascot_netem50.dat",
            "veilid_mascot_40.dat", "veilid_shamir_40.dat",
            "veilid_mascot_40_hop2.dat", "veilid_mascot_40_warm.dat",
            "veilid_mascot_60.dat",
            "success_mascot.dat", "success_shamir.dat",
            "failure_mascot.dat", "failure_shamir.dat",
            "overhead_mascot.dat", "overhead_shamir.dat",
            "claims.tex",
        ):
            check(f"end-to-end: {fname} exists", os.path.isfile(os.path.join(tmp_out, fname)))

        claims_path = os.path.join(tmp_out, "claims.tex")
        with open(claims_path) as f:
            claims_text = f.read()

        def macro_value(name):
            marker = f"\\newcommand{{\\{name}}}{{"
            idx = claims_text.find(marker)
            if idx == -1:
                return None
            start = idx + len(marker)
            end = claims_text.find("}", start)
            return claims_text[start:end]

        check("claims: no embedded timestamp", "2026-01-01" not in claims_text)

        expected_direct = len(build_direct_fixture_rows())
        expected_veilid = len(build_veilid_fixture_rows())
        check("claims: TrialCountDirect matches fixture",
              macro_value("TrialCountDirect") == str(expected_direct))
        check("claims: TrialCountVeilid matches fixture",
              macro_value("TrialCountVeilid") == str(expected_veilid))
        check("claims: TrialCountTotal matches fixture",
              macro_value("TrialCountTotal") == str(expected_direct + expected_veilid))

        mpp = macro_value("MascotPerPartyExponent")
        mg = macro_value("MascotGlobalExponent")
        spp = macro_value("ShamirPerPartyExponent")
        sg = macro_value("ShamirGlobalExponent")
        check("claims: MascotPerPartyExponent ~= 2.00", mpp is not None and abs(float(mpp) - 2.0) < 1e-6)
        check("claims: MascotGlobalExponent ~= 3.00", mg is not None and abs(float(mg) - 3.0) < 1e-6)
        check("claims: ShamirPerPartyExponent ~= 2.00", spp is not None and abs(float(spp) - 2.0) < 1e-6)
        check("claims: ShamirGlobalExponent ~= 3.00", sg is not None and abs(float(sg) - 3.0) < 1e-6)

        mo_min = macro_value("MascotOverheadMinFactor")
        mo_max = macro_value("MascotOverheadMaxFactor")
        check("claims: MascotOverheadMinFactor == 10.0", mo_min == "10.0")
        check("claims: MascotOverheadMaxFactor == 15.0", mo_max == "15.0")

        rs_min = macro_value("MascotRouteShareMinPct")
        rs_max = macro_value("MascotRouteShareMaxPct")
        check("claims: MascotRouteShareMinPct == 5.0", rs_min == "5.0")
        check("claims: MascotRouteShareMaxPct == 20.0", rs_max == "20.0")

        # Success file sanity: N=4 bucket for mascot at devnet 40 should be
        # exactly the hand-verified Wilson(8, 10) interval.
        with open(os.path.join(tmp_out, "success_mascot.dat")) as f:
            success_lines = f.read().splitlines()
        n4_line = next((l for l in success_lines if l.startswith("4 ") or l.startswith("4  ")), None)
        check("success_mascot.dat has an N=4 row", n4_line is not None)
        if n4_line is not None:
            fields = n4_line.split()
            check("success_mascot.dat N=4 rate_40 == 0.800", fields[1] == "0.800")
            check("success_mascot.dat N=4 rate_40_lo ~= 0.490", abs(float(fields[2]) - 0.49019) < 1e-3)
            check("success_mascot.dat N=4 rate_40_hi ~= 0.943", abs(float(fields[3]) - 0.94341) < 1e-3)

        # Guard path: an empty output directory for an unrelated metric
        # should never crash; already exercised implicitly by shamir (no
        # hop2/warm data) producing no extra files.
        check("no shamir hop2 file (none in fixture)",
              not os.path.isfile(os.path.join(tmp_out, "veilid_shamir_40_hop2.dat")))

    finally:
        shutil.rmtree(tmp_out, ignore_errors=True)

    return ok


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Preprocess benchmark CSVs (v2 schema) into pgfplots .dat files + claims.tex.",
    )
    parser.add_argument("direct_csv", nargs="?", help="Path to direct_mpc.csv (v2 schema)")
    parser.add_argument("veilid_csv", nargs="?", help="Path to veilid_auction.csv (v2 schema)")
    parser.add_argument("out_dir", nargs="?", help="Output directory for .dat files and claims.tex")
    parser.add_argument("--self-test", action="store_true",
                         help="Run internal self-tests (synthetic + fixture-based) and exit")
    args = parser.parse_args()

    if args.self_test:
        ok = run_self_test()
        if ok:
            print("\nSelf-test: ALL CHECKS PASSED")
            sys.exit(0)
        else:
            print("\nSelf-test: FAILURES DETECTED", file=sys.stderr)
            sys.exit(1)

    if not (args.direct_csv and args.veilid_csv and args.out_dir):
        parser.error("direct_csv, veilid_csv, and out_dir are required unless --self-test is given")

    process_all(args.direct_csv, args.veilid_csv, args.out_dir)
    print("Done.")


if __name__ == "__main__":
    main()
