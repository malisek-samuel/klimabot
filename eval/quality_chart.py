"""The direction metrics per commit as a chart for the README.

Reads the history `stability.py` appends to (eval/runs/metrics/history.jsonl, gitignored) and writes
docs/quality_by_commit.svg: three panels on one commit axis — the replies that head where the script expects, the
conversations that went right in both repeats (τ-bench's pass^k; rows recorded before it existed are scored from
their run's result.json), and the regenerations per turn. Only full runs through the CLI on Haiku 5.5 count: rows from before the switch (4e6f78c) ran
another model and aren't comparable, and a run of some conversations (`--only`) isn't the set. A commit measured twice
shows its last run. `--table` prints the same rows as a Markdown table.

    python eval/quality_chart.py            # writes docs/quality_by_commit.svg
    python eval/quality_chart.py --table    # the rows, for the README's table view
"""
import argparse
import datetime
import json
from html import escape
from pathlib import Path

import stability

ROOT = Path(__file__).resolve().parent.parent
HISTORY = ROOT / "eval" / "runs" / "metrics" / "history.jsonl"
OUT = ROOT / "docs" / "quality_by_commit.svg"
MODE = "cli:claude-haiku-5-5"

WIDTH, LEFT, RIGHT = 760, 56, 64
PANEL_H, PANEL_GAP, TOP = 120, 74, 58
# The reference palette of the dataviz method: series slot 1, ink, hairlines; validated for both surfaces.
STYLE = """
.surface{fill:#fcfcfb}.title{fill:#0b0b0b;font:600 14px system-ui,-apple-system,"Segoe UI",sans-serif}
.sub{fill:#52514e;font:12px system-ui,-apple-system,"Segoe UI",sans-serif}
.tick{fill:#6b6a65;font:11px system-ui,-apple-system,"Segoe UI",sans-serif}
.end{fill:#0b0b0b;font:600 12px system-ui,-apple-system,"Segoe UI",sans-serif}
.grid{stroke:#e1e0d9;stroke-width:1}.base{stroke:#c3c2b7;stroke-width:1}
.line{fill:none;stroke:#2a78d6;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.dot{fill:#2a78d6;stroke:#fcfcfb;stroke-width:2}
@media (prefers-color-scheme: dark){
.surface{fill:#1a1a19}.title,.end{fill:#f0efec}.sub{fill:#c3c2b7}.tick{fill:#a3a29b}
.grid{stroke:#2c2c2a}.base{stroke:#383835}.line{stroke:#3987e5}.dot{fill:#3987e5;stroke:#1a1a19}}
"""


def load(path):
    last = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("mode") == MODE and not row.get("only"):
            last.pop(row["commit"], None)  # re-insert: the commit's place is its last run
            last[row["commit"]] = row
    rows = sorted(last.values(), key=lambda r: r["ts"])
    for row in rows:
        if row.get("pass_k") is None:  # recorded before pass^k: the run's own results score it
            result = json.loads((Path(row["run_dir"]) / "result.json").read_text(encoding="utf-8"))
            row["pass_k"] = stability.pass_k(result, row.get("reps") or 2)
    return rows


def day(row):
    return datetime.date.fromisoformat(row["ts"][:10]).strftime("%-d %b")


def panel(rows, top, title, sub, value, ticks, fmt, show_dates):
    x0, x1 = LEFT, WIDTH - RIGHT
    lo, hi = ticks[0], ticks[-1]
    step = (x1 - x0) / max(len(rows) - 1, 1)
    xs = [x0 + i * step for i in range(len(rows))]
    y = lambda v: top + PANEL_H - (v - lo) / (hi - lo) * PANEL_H
    out = [f'<text class="title" x="{LEFT}" y="{top - 30}">{escape(title)}</text>',
           f'<text class="sub" x="{LEFT}" y="{top - 13}">{escape(sub)}</text>']
    for t in ticks:
        cls = "base" if t == lo else "grid"
        out.append(f'<line class="{cls}" x1="{x0}" x2="{x1}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>')
        out.append(f'<text class="tick" x="{x0 - 8}" y="{y(t) + 4:.1f}" text-anchor="end">{fmt(t)}</text>')
    points = " ".join(f"{x:.1f},{y(value(r)):.1f}" for x, r in zip(xs, rows))
    out.append(f'<polyline class="line" points="{points}"/>')
    for x, r in zip(xs, rows):
        out.append(f'<circle class="dot" cx="{x:.1f}" cy="{y(value(r)):.1f}" r="4"><title>{r["commit"][:7]} · {day(r)} · '
                   f'{escape(fmt(value(r)))} · {r["turns"]} turns</title></circle>')
    out.append(f'<text class="end" x="{xs[-1] + 10:.1f}" y="{y(value(rows[-1])) + 4:.1f}">{fmt(value(rows[-1]))}</text>')
    if show_dates:
        out += date_ticks(rows, xs, top + PANEL_H + 20)
    return out


def date_ticks(rows, xs, y):
    """A date under the first commit of a day, where it fits: the last and the first commit first, then the days with the
    most commits (five on 9 Nov), then the rest in order."""
    days = [day(r) for r in rows]
    starts = [i for i in range(len(rows)) if i == 0 or days[i] != days[i - 1]]
    order = [len(rows) - 1, 0] + sorted(starts[1:], key=lambda i: -days.count(days[i]))
    placed = []
    for i in order:
        if all(abs(xs[i] - xs[j]) >= 56 for j in placed):
            placed.append(i)
    return [f'<text class="tick" x="{xs[i]:.1f}" y="{y}" text-anchor="middle">{days[i]}</text>' for i in sorted(placed)]


def svg(rows):
    first, last = rows[0], rows[-1]
    pct, two = (lambda v: f"{v * 100:.0f} %"), (lambda v: f"{v:.2f}")
    span = lambda key, fmt: (f"between {fmt(min(r[key] for r in rows))} and {fmt(max(r[key] for r in rows))}, "
                             f"{fmt(last[key])} at the last commit")
    top2 = TOP + PANEL_H + PANEL_GAP
    top3 = top2 + PANEL_H + PANEL_GAP
    height = top3 + PANEL_H + 34
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" width="{WIDTH}" height="{height}" '
             f'role="img" aria-labelledby="t d">',
             '<title id="t">Klimabot direction metrics per commit</title>',
             f'<desc id="d">{len(rows)} commits from {day(first)} to {day(last)} 2026, scripted conversations through the '
             f'Claude Code CLI on Haiku 5.5, two repeats each. Replies on target: {span("on_target", pct)}. '
             f'Conversations right in both repeats: {span("pass_k", pct)}. '
             f'Regenerations per turn: {span("regens_per_turn", two)}.</desc>',
             f"<style>{STYLE}</style>",
             f'<rect class="surface" width="{WIDTH}" height="{height}" rx="8"/>']
    parts += panel(rows, TOP, "Replies that head where the script expects",
                   f"one point per commit · {first['turns']}–{last['turns']} scripted customer turns × 2 repeats", lambda r: r["on_target"],
                   [0.9, 0.95, 1.0], pct, False)
    parts += panel(rows, top2, "Conversations that went right in both repeats",
                   "every reply on target and the scripted end reached, in each run (τ-bench's pass²)",
                   lambda r: r["pass_k"], [0.8, 0.9, 1.0], pct, False)
    parts += panel(rows, top3, "Regenerations per turn",
                   "replies the output gate sent back before the customer saw them", lambda r: r["regens_per_turn"],
                   [0.0, 0.1, 0.2], two, True)
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def table(rows):
    lines = ["| commit | date | turns | on target | final checks | right in both repeats | regenerations / turn |",
             "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| `{r['commit'][:7]}` | {day(r)} | {r['turns']} | {r['on_target'] * 100:.0f} % | "
                     f"{r['final_ok'] * 100:.0f} % | {r['pass_k'] * 100:.0f} % | {r['regens_per_turn']:.2f} |")
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--history", type=Path, default=HISTORY)
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument("--table", action="store_true", help="print the rows as a Markdown table instead")
    args = p.parse_args()
    rows = load(args.history)
    if args.table:
        print(table(rows))
        return
    args.out.write_text(svg(rows), encoding="utf-8")
    print(f"{len(rows)} commits → {args.out}")


if __name__ == "__main__":
    main()
