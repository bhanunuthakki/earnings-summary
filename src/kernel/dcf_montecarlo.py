"""``dcf_montecarlo``: the live Monte Carlo sheet of an exported FCFF workbook.

The legacy redesign workbook ran its simulation in the sheet: 1,000 rows draw revenue
CAGR, terminal margin, WACC and the exit multiple with ``NORMINV(RAND(), mean, sd)``, value
each draw on a reduced model (one revenue CAGR, linear margin, SBC and capex ramps), and
scale it by a calibration constant so the mean drivers reproduce the full model's value.
This sheet does the same, linked to the kernel workbook: the means follow the model and
the inputs, the standard deviations are the ``mc_sd:*`` input cells, and the calibration
is a live formula. The draws re-roll on every recalculation, so the kernel's seeded
1,000-trial results stand beside them as the reproducible record.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from kernel.dcf_cells import lit

TRIALS = 1000
BINS = 15
_H = "{1;2;3;4;5;6;7;8;9;10}"  # the forecast years, as an array constant


def _core(c: str, m: str, w: str, x: str) -> str:
    """The reduced model's value per share (before calibration) for one set of drivers."""
    ramp = f"({_H}-1)/9"
    cash_flow = (
        f"(($I$3+({m}-$I$3)*{ramp})*(1-$I$8)-($I$9+($I$10-$I$9)*{ramp})*(1-$I$8)"
        f"+$I$4-$I$4*($I$5+($I$6-$I$5)*{ramp})-({c}/(1+{c}))*$I$7)"
    )
    pv = f"SUMPRODUCT(($I$2*(1+{c})^{_H})*{cash_flow}/(1+{w})^{_H})"
    terminal = f"$I$2*(1+{c})^10*({m}-$I$10+$I$4)*{x}/(1+{w})^10"
    return f"(({pv}+{terminal}+$I$11-$I$12)*$I$14/$I$13)"


def write(
    book: Any,
    refs: Mapping[str, Any],
    live: Mapping[str, Any],
    stored: Mapping[str, Any],
    nwc: float,
) -> None:
    """Add the ``Monte Carlo`` sheet for an FCFF run written on a ``dcf_cells`` tape."""
    from openpyxl.chart import BarChart, Reference

    out = cast(dict[str, Any], live["outputs"])
    vr = f"$O$2:$O${TRIALS + 1}"  # the trial values
    rows = cast(list[dict[str, Any]], out["rows"])
    ws = book.create_sheet("Monte Carlo")

    def f(v: Any) -> str:
        return "=" + lit(v)

    def ref(key: str, default: float = 0.0) -> str:
        return lit(refs.get(key, default))

    def charged(key: str) -> str:  # a gaap margin is already after stock compensation
        basis = refs.get("margin_basis")
        return ref(key) if basis is None else f'IF({lit(basis)}="gaap",0,{ref(key)})'

    ws["A1"] = "Monte Carlo simulation (live: RAND() re-rolls on every recalculation)"
    ws["A2"] = (
        f"{TRIALS:,} trials on the legacy reduced model, calibrated to the full model. "
        "Edit the means' sources or the mc_sd inputs on Inputs to move the distribution. "
        "Column C holds the kernel's seeded run, the reproducible record."
    )
    method = refs.get("terminal_method")
    ws["A3"] = (
        f'=IF({lit(method)}="Perpetuity","Terminal method is Perpetuity: the kernel ran no '
        'simulation; this sheet values an exit multiple","")'
    )
    ws["A4"], ws["B4"], ws["C4"], ws["D4"] = "Driver", "Dist", "Mean", "Std dev"
    segs = [refs[k] for k in refs if k.startswith("seg:") and k.endswith(":base")]
    base = segs[0]
    for seg in segs[1:]:
        base = base + seg
    drivers = [
        ("Revenue 10y CAGR", f"=({lit(rows[-1]['revenue'])}/$I$2)^(1/10)-1", "cagr"),
        ("Terminal operating margin", f"={ref('terminal_op_margin')}", "margin"),
        ("WACC", f(out["wacc"]), "wacc"),
        ("Exit multiple", f"={ref('exit_multiple')}", "exit"),
    ]
    for n, (label, mean, sd) in enumerate(drivers, 5):
        ws.cell(n, 1, label)
        ws.cell(n, 2, "Normal")
        ws.cell(n, 3, mean)
        ws.cell(n, 4, f"={ref(f'mc_sd:{sd}')}")
    ws["H1"] = "Simulation engine (leave as is)"
    engine = [
        ("R0 base revenue", f(base)),
        ("m0 year-1 operating margin", f"={ref('near_op_margin')}"),
        ("D&A / revenue", f"={ref('da_ratio')}"),
        ("year-1 capex / D&A", f"={ref('capex_y1_m')}/{lit(rows[0]['da'])}"),
        ("terminal capex / D&A", f"={ref('terminal_capex_da')}"),
        ("NWC % of revenue growth", nwc),
        ("tax", f"={ref('tax_rate')}"),
        ("SBC near", f"={charged('near_sbc_pct')}"),
        ("SBC terminal", f"={charged('terminal_sbc_pct')}"),
        ("cash", f"={ref('cash_m')}"),
        ("debt", f"={ref('total_debt_m')}"),
        ("shares", f"={ref('diluted_shares_m')}"),
        ("FX to USD", f"={ref('fx_to_usd', 1.0)}"),
        ("price", f"={ref('price')}"),
        (
            "k calibration",
            f"={lit(out['value_per_share'])}/{_core('$C$5', '$C$6', '$C$7', '$C$8')}",
        ),
    ]
    for n, (label, value) in enumerate(engine, 2):
        ws.cell(n, 8, label)
        ws.cell(n, 9, value)
    for col, head in enumerate(("cagr", "terminal margin", "wacc", "exit", "value/share"), 11):
        ws.cell(1, col, head)
    for r in range(2, TRIALS + 2):
        ws.cell(r, 11, "=MAX(-0.05,NORMINV(RAND(),$C$5,$D$5))")
        ws.cell(r, 12, "=MAX(0.02,NORMINV(RAND(),$C$6,$D$6))")
        ws.cell(r, 13, "=MIN(0.16,MAX(0.05,NORMINV(RAND(),$C$7,$D$7)))")
        ws.cell(r, 14, "=MIN(24,MAX(5,NORMINV(RAND(),$C$8,$D$8)))")
        ws.cell(r, 15, f"=$I$16*{_core(f'K{r}', f'L{r}', f'M{r}', f'N{r}')}")
    ws["A11"], ws["B11"], ws["C11"] = "Value / share", "live", "kernel seeded"
    stats = [
        ("Mean", f"=AVERAGE({vr})", "mean"),
        ("Median (P50)", f"=MEDIAN({vr})", "median"),
        ("Std dev", f"=STDEV({vr})", "sd_value"),
        ("Min", f"=MIN({vr})", None),
        ("Max", f"=MAX({vr})", None),
        ("Current price", "=$I$15", None),
        ("Base case (full model)", f(out["value_per_share"]), None),
        ("P(undervalued at current price)", f'=COUNTIF({vr},">"&$I$15)/{TRIALS}', "p_undervalued"),
        ("P(>20% upside)", f'=COUNTIF({vr},">"&$I$15*1.2)/{TRIALS}', "p_upside_20"),
        *(
            (f"P{p}", f"=PERCENTILE({vr},{p / 100})", f"percentiles:{p}")
            for p in (5, 10, 25, 50, 75, 90, 95)
        ),
    ]
    for n, (label, formula, key) in enumerate(stats, 12):
        ws.cell(n, 1, label)
        ws.cell(n, 2, formula)
        if key is not None:
            ws.cell(n, 3, stored.get(f"monte_carlo:{key}"))
    top, lo, hi = 32, "$B$15", "$B$16"
    ws.cell(top, 1, "Bin midpoint")
    ws.cell(top, 2, "Count")
    for i in range(BINS):
        start, end = f"({lo}+{i}*({hi}-{lo})/{BINS})", f"({lo}+{i + 1}*({hi}-{lo})/{BINS})"
        ws.cell(top + 1 + i, 1, f"={lo}+{i + 0.5}*({hi}-{lo})/{BINS}")
        last = i == BINS - 1
        count = (
            f'=COUNTIF({vr},">="&{start})'
            if last
            else (f'=COUNTIFS({vr},">="&{start},{vr},"<"&{end})')
        )
        ws.cell(top + 1 + i, 2, count)
    chart = BarChart()
    chart.title, chart.legend = f"Value / share, {TRIALS:,} live trials", None
    chart.add_data(Reference(ws, min_col=2, min_row=top + 1, max_row=top + BINS))
    chart.set_categories(Reference(ws, min_col=1, min_row=top + 1, max_row=top + BINS))
    ws.add_chart(chart, "D32")
    for col in "HIJKLMNO":
        ws.column_dimensions[col].hidden = True
