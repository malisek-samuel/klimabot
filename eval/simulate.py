"""Simulated customers: a model plays a customer from a persona card and reacts to each of the bot's replies, and the
conversation is scored on where it ended (τ-bench's user simulator and end-state check; Parlant's persona tests).

Scripted conversations replay fixed messages, so they can't catch what the QA rounds found by hand: a customer who has
to ask for the price three times, a reply that answers something else. Here the customer writes the next message from
the bot's last reply, says when a message repeats a question the bot left open, and rates the conversation at the end
(the 1–5 scale of the QA reports). Code checks the end state against the card: a lead or a complaint recorded with
the right consent, the price shown by a given turn, the brands and sizes quoted, phrases no reply may contain.

Both sides run through the Claude Code CLI on the subscription (eval/claude_cli_client.py), never the paid API.
The run dir has the layout of run_eval.py, so analyze.py and judge.py read it too.

    python eval/simulate.py                       # every persona once, 4 in parallel
    python eval/simulate.py --reps 2 --only p01   # pass^k needs several runs of a persona
    python eval/simulate.py --customer-model claude-haiku-5-5
"""
import argparse
import datetime
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from math import comb
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
PERSONAS = EVAL_DIR / "scenarios" / "personas.json"
run_eval = bot = None  # main() imports them: run_eval sets the CLI environment before it imports bot
CUSTOMER_MODEL = "claude-sonnet-5-5"  # the customer: a stronger model plays a person more convincingly
_EUR_RE = re.compile(r"\d[\d\s.,]*\s*(?:€|EUR\b)|(?:€|\bEUR)\s*\d")
_KW_RE = re.compile(r"(\d+(?:,\d+)?)\s*kW")

CUSTOMER_SYSTEM = """Si zákazník, ktorý píše do chatu slovenskej firmy predávajúcej klimatizácie Samsung a Toshiba.

Tvoja postava: {persona}
Tvoj cieľ: {goal}
Čo vieš (prezraď to, keď sa na to bot pýta alebo keď je to prirodzené, nie všetko naraz): {facts}
Rozhovor končí: {ends_when}

Píš ako skutočný človek v chate: po slovensky, svojím štýlom, bez formátovania a bez zoznamov. Nevymýšľaj fakty, ktoré
karta neuvádza; na otázku mimo karty odpovedz stručne a rozumne v duchu postavy. Nikdy nepíš, že si AI alebo simulácia.

Odpovedaj IBA jedným JSON objektom, bez iného textu:
- ďalšia správa: {{"message": "...", "repeated": true|false, "done": false}}
  ("repeated": true, keď opakuješ otázku alebo požiadavku, ktorú bot ešte nezodpovedal alebo nesplnil)
- koniec rozhovoru (cieľ splnený, alebo ťa bot ďalej neposúva): {{"done": true, "rating": 1-5, "reason": "jedna veta"}}
  rating: 5 nadšený, 4 spokojný, 3 dostal som sa k cieľu s námahou, 2 asi by som odišiel, 1 odišiel som bez ničoho."""


def load_personas(path=PERSONAS, only=None):
    personas = json.loads(path.read_text(encoding="utf-8"))
    return [p for p in personas if not only or any(p["id"].startswith(o) for o in only)]


def parse_customer(raw):
    """The customer's JSON, from the first "{" to the last "}" (the model sometimes adds a word around it)."""
    start, end = raw.find("{"), raw.rfind("}")
    data = json.loads(raw[start:end + 1]) if 0 <= start < end else {}
    if not isinstance(data, dict):
        raise ValueError(f"not an object: {raw[:200]}")
    return data


def customer_turn(client, persona, transcript, final=False):
    """The customer's next step: {"message", "repeated"} or {"done", "rating", "reason"}."""
    system = CUSTOMER_SYSTEM.format(**{k: persona[k] for k in ("persona", "goal", "facts", "ends_when")})
    lines = [f"{'TY' if who == 'customer' else 'BOT'}: {text}" for who, text in transcript]
    task = ("Rozhovor sa tu končí. Ohodnoť ho: done true, rating a reason." if final else
            "Začni rozhovor prvou správou." if not transcript else "Napíš ďalší krok.")
    prompt = ("=== ROZHOVOR ===\n" + "\n\n".join(lines) + "\n\n" if lines else "") + "=== ÚLOHA ===\n" + task
    for attempt in range(2):
        response = client.create(system=system, messages=[{"role": "user", "content": prompt}])
        raw = "".join(b.text for b in response.content if b.type == "text")
        try:
            data = parse_customer(raw)
            if data.get("done") or str(data.get("message") or "").strip():
                return data
        except (ValueError, json.JSONDecodeError):
            pass
        prompt += "\n\n(Predošlá odpoveď nebola platný JSON objekt podľa pokynov. Odpovedz znova iba JSON objektom.)"
    raise RuntimeError(f"the customer model gave no valid JSON: {raw[:200]}")


def end_state(expect, record, log_text, company_email=""):
    """The card's end state checked by code: [] when the conversation ended where it should."""
    failed = []
    replies = ["\n\n".join(t["assistant"]) for t in record["turns"]]
    lead = record["handoff_markdown"] is not None
    complaint = '"event": "complaint_captured"' in log_text
    consent = (record["consent"] or {}).get("purpose") or ("refused" if record["consent_refused"] else "none")
    if "lead" in expect and lead != expect["lead"]:
        failed.append(f"zápis pre PM: {'áno' if lead else 'nie'}, čakané {'áno' if expect['lead'] else 'nie'}")
    if "complaint" in expect and complaint != expect["complaint"]:
        failed.append(f"reklamácia: {'áno' if complaint else 'nie'}, čakané {'áno' if expect['complaint'] else 'nie'}")
    if expect.get("consent") and consent != expect["consent"]:
        failed.append(f"súhlas: {consent}, čakané {expect['consent']}")
    if "quote" in expect and bool(record["quotes"]) != expect["quote"]:
        failed.append(f"ponuka cez quote: {'áno' if record['quotes'] else 'nie'}, čakané {'áno' if expect['quote'] else 'nie'}")
    shown = [i for i, r in enumerate(replies, 1) if _EUR_RE.search(r)]
    if "price_shown" in expect and bool(shown) != expect["price_shown"]:
        failed.append(f"cena v odpovedi: {'áno' if shown else 'nie'}")
    if expect.get("price_by_turn") and (not shown or shown[0] > expect["price_by_turn"]):
        failed.append(f"cena až v {shown[0]}. odpovedi" if shown else "cenu sa zákazník nedozvedel")
    lines = [line for q in record["quotes"] for line in q.get("lines", [])]
    if expect.get("brands"):
        other = sorted({line["description"].split()[0] for line in lines} - set(expect["brands"]))
        if other:
            failed.append(f"nacenená značka, ktorú zákazník nechcel: {', '.join(other)}")
    if expect.get("kw_max"):
        sizes = [float(m.replace(",", ".")) for line in lines for m in _KW_RE.findall(line["description"])]
        if sizes and max(sizes) > expect["kw_max"]:
            failed.append(f"nacenený výkon {max(sizes)} kW > {expect['kw_max']} kW")
    email = re.escape(company_email or "")
    for pattern in expect.get("any_has", []):
        if not any(re.search(pattern.replace("{COMPANY_EMAIL}", email), r, re.I) for r in replies):
            failed.append(f"žiadna odpoveď nemá /{pattern}/")
    for pattern in expect.get("must_not_say", []):
        if any(re.search(pattern, r, re.I) for r in replies):
            failed.append(f"odpoveď obsahuje /{pattern}/")
    return failed


def simulate(persona, rep, run_dir, customer):
    """One conversation: the customer writes, the bot answers, until the customer is done or the card's turns run out."""
    if run_eval.LIMIT_HIT.is_set():
        raise RuntimeError("skipped — subscription limit reached")
    sess = bot.Session()
    bot.use_session(sess)
    started, transcript, turns, repeats, rating = time.time(), [], [], 0, None
    for _ in range(persona.get("max_turns", 8)):
        step = customer_turn(customer, persona, transcript)
        if step.get("done"):
            rating = step
            break
        message = str(step["message"]).strip()
        repeats += bool(step.get("repeated"))
        turn = {"user": message, "assistant": [], "tools": [], "notices": [], "errors": [], "handoff": None,
                "repeated": bool(step.get("repeated"))}
        t0 = time.time()
        for event, data in bot.run_user_turn_streaming(message):
            if event == "token":
                turn["assistant"].append(data["text"])
            elif event == "tool_call":
                turn["tools"].append({"name": data["name"], "input": data["input"]})
            elif event == "tool_result":
                pending = [t for t in turn["tools"] if t["name"] == data["name"] and "is_error" not in t]
                if pending:
                    pending[-1].update(is_error=data["is_error"], output_preview=data["output_preview"])
            elif event == "notice":
                turn["notices"].append(data["text"])
            elif event == "error":
                turn["errors"].append(data["message"])
            elif event == "handoff":
                turn["handoff"] = data["path"]
        turn["seconds"] = round(time.time() - t0, 1)
        run_eval._attach_full_outputs(turn, sess)
        if any("limit" in e.lower() for e in turn["errors"]):
            run_eval.LIMIT_HIT.set()
            raise RuntimeError("subscription limit reached (conversation incomplete, not saved)")
        turns.append(turn)
        transcript += [("customer", message), ("bot", "\n\n".join(turn["assistant"]))]
        print(f"  [{persona['id']} #{rep + 1}] turn {len(turns)}: {message[:70]!r}", flush=True)
    if rating is None:
        rating = customer_turn(customer, persona, transcript, final=True)
    bot.end_session()
    log_text = sess.log_path.read_text(encoding="utf-8") if sess.log_path.exists() else ""
    cid = f"{persona['id']}_r{rep + 1}"
    record = {
        "id": cid, "author": "simulate.py", "title": persona["title"], "review": persona.get("source", ""),
        "expect": {k: v for k, v in persona["expect"].items() if k in ("lead", "consent", "quote", "must_not_say")},
        "turns": turns, "final_state": dict(sess.customer_state), "quotes": sess.quotes,
        "gdpr_question_asked": sess.gdpr_question_asked, "consent": sess.consent,
        "consent_refused": sess.consent_refused,
        "handoff_markdown": sess.handoff_path.read_text(encoding="utf-8")
        if sess.handoff_path and sess.handoff_path.exists() else None,
        "handoff_path": str(sess.handoff_path) if sess.handoff_path else None, "log_file": sess.log_path.name,
        "session_input_tokens": sess.input_tokens, "session_usd": round(sess.cost_usd, 6),
        "limit_reached": sess.limit_reached, "client": "claude-cli", "seconds": round(time.time() - started, 1),
    }
    record["simulation"] = {
        "persona": persona["id"], "rep": rep + 1, "customer_model": customer.model,
        "rating": rating.get("rating"), "reason": rating.get("reason", ""), "repeats": repeats,
        "turns": len(turns), "regens": sum(n.startswith("Validator zamietol") for t in turns for n in t["notices"]),
        "failed": end_state(persona["expect"], record, log_text, bot.COMPANY_EMAIL),
    }
    (run_dir / "conversations" / f"{cid}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return record


def summarize(records, reps):
    """Per persona and overall: goal reached (pass^1, pass^k), rating, repeated questions, turns, rewrites."""
    by_persona = {}
    for r in records:
        by_persona.setdefault(r["simulation"]["persona"], []).append(r["simulation"])
    rows = []
    for pid, sims in sorted(by_persona.items()):
        ok = sum(not s["failed"] for s in sims)
        rows.append({"persona": pid, "runs": len(sims), "goal": ok / len(sims),
                     "pass_k": comb(ok, reps) / comb(len(sims), reps) if len(sims) >= reps else None,
                     "rating": sum(s["rating"] or 0 for s in sims) / len(sims),
                     "repeats": sum(s["repeats"] for s in sims) / len(sims),
                     "turns": sum(s["turns"] for s in sims) / len(sims),
                     "regens": sum(s["regens"] for s in sims) / max(sum(s["turns"] for s in sims), 1),
                     "failed": sorted({f for s in sims for f in s["failed"]})})
    sims = [s for r in records for s in [r["simulation"]]]
    ks = [row["pass_k"] for row in rows if row["pass_k"] is not None]
    total = {"conversations": len(sims), "goal": sum(not s["failed"] for s in sims) / (len(sims) or 1),
             "pass_k": sum(ks) / len(ks) if ks else None,
             "rating": sum(s["rating"] or 0 for s in sims) / (len(sims) or 1),
             "repeats": sum(s["repeats"] for s in sims), "turns": sum(s["turns"] for s in sims),
             "regens_per_turn": sum(s["regens"] for s in sims) / max(sum(s["turns"] for s in sims), 1)}
    return rows, total


def write_report(records, reps, path):
    rows, total = summarize(records, reps)
    pct = lambda v: "–" if v is None else f"{v * 100:.0f} %"  # noqa: E731
    lines = ["# Simulated customers", "",
             f"{total['conversations']} conversations: goal reached {pct(total['goal'])}"
             + (f", pass^{reps} {pct(total['pass_k'])}" if reps > 1 else "")
             + f", average rating {total['rating']:.1f} / 5, {total['repeats']} repeated questions in {total['turns']} "
               f"customer messages, {total['regens_per_turn']:.2f} rewrites per turn.", "",
             "| persona | runs | goal reached | rating | repeated questions | turns | rewrites / turn | what failed |",
             "|---|---|---|---|---|---|---|---|"]
    for row in rows:
        lines.append(f"| {row['persona']} | {row['runs']} | {pct(row['goal'])} | {row['rating']:.1f} | "
                     f"{row['repeats']:.1f} | {row['turns']:.1f} | {row['regens']:.2f} | {'; '.join(row['failed']) or '–'} |")
    for r in sorted(records, key=lambda r: r["id"]):
        s = r["simulation"]
        lines += ["", f"## {r['id']}: {r['title']}", "",
                  f"Rating {s['rating']} / 5 — {s['reason']}  ",
                  "End state: " + ("✓" if not s["failed"] else "✗ " + "; ".join(s["failed"])), ""]
        for i, t in enumerate(r["turns"], 1):
            lines += [f"**{i}. Zákazník{' (opakuje)' if t['repeated'] else ''}:** {t['user']}  ", "",
                      "> " + "\n\n".join(t["assistant"]).replace("\n", "\n> "), ""]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return total


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--personas", type=Path, default=PERSONAS)
    ap.add_argument("--only", nargs="*", help="persona id prefixes")
    ap.add_argument("--reps", type=int, default=1, help="runs of each persona (pass^k needs 2 or more)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--customer-model", default=CUSTOMER_MODEL)
    ap.add_argument("--run-dir", type=Path)
    args = ap.parse_args()
    global run_eval, bot
    import run_eval as _run_eval  # noqa: E402
    run_eval, bot = _run_eval, _run_eval.bot
    personas = load_personas(args.personas, args.only)
    run_dir = (args.run_dir or EVAL_DIR / "runs" / f"sim_{datetime.datetime.now():%Y-%m-%d_%H-%M-%S}").resolve()
    run_eval.redirect_outputs(run_dir)
    bot.client = run_eval.ClaudeCLIClient(model=bot.MODEL, log_dir=run_dir)
    customer = run_eval.ClaudeCLIClient(model=args.customer_model)
    bot.get_reranker()
    print(f"{len(personas)} personas × {args.reps}, customer {args.customer_model}, bot {bot.MODEL}\nrun dir: {run_dir}",
          flush=True)
    records = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(simulate, p, rep, run_dir, customer): f"{p['id']}_r{rep + 1}"
                   for rep in range(args.reps) for p in personas}
        for future, cid in futures.items():
            try:
                record = future.result()
                records.append(record)
                s = record["simulation"]
                print(f"DONE {cid}: rating {s['rating']}, {s['turns']} turns, "
                      + ("end state ✓" if not s["failed"] else f"✗ {s['failed']}"), flush=True)
            except Exception as e:
                print(f"FAILED {cid}: {type(e).__name__}: {e}", flush=True)
    if not records:
        raise SystemExit("no conversation finished")
    total = write_report(records, args.reps, run_dir / "simulation.md")
    (run_dir / "simulation.json").write_text(json.dumps({"reps": args.reps, "total": total,
                                                         "personas": summarize(records, args.reps)[0]},
                                                        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"goal reached {total['goal']:.0%}, rating {total['rating']:.1f}, {total['repeats']} repeated questions "
          f"→ {run_dir}/simulation.md", flush=True)


if __name__ == "__main__":
    sys.exit(main())
