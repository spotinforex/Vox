"""Summarize vox_events.jsonl: python latency_report.py [path]"""
import json
import statistics
import sys
from collections import defaultdict

path = sys.argv[1] if len(sys.argv) > 1 else "vox_events.jsonl"
series = defaultdict(list)
errors = 0
for line in open(path, encoding="utf-8"):
    try:
        e = json.loads(line)
    except json.JSONDecodeError:
        continue
    ev = e["event"]
    if ev == "first_token":
        series["first word (prompt -> first text sent to Twilio)"].append(e["ms_since_prompt"])
    elif ev == "llm_round":
        series["backboard LLM round (total)"].append(e["total_ms"])
        if e.get("ttft_ms") is not None:
            series["backboard ttft (request -> first text)"].append(e["ttft_ms"])
    elif ev == "tool":
        series[f"tool {e['name']}"].append(e["ms"])
    elif ev == "create_thread":
        series["backboard create_thread"].append(e["ms"])
    elif ev == "twilio_calls_create":
        series["twilio calls.create (farmer)"].append(e["ms"]) 
    elif ev == "buyer_callback_create":
        series["twilio calls.create (buyer)"].append(e["ms"])
    elif ev == "buyer_sms_sent":
        series["twilio messages.create (buyer SMS)"].append(e["ms"])
    elif ev == "call_setup" and "ring_to_connect_ms" in e:
        series["outbound ring_to_connect (includes answer time)"].append(e["ring_to_connect_ms"])
    elif ev == "prompt" and e.get("gap_since_agent_done_ms") is not None:
        series["caller gap (agent done -> next transcript)"].append(e["gap_since_agent_done_ms"])
    elif ev == "turn_done":
        series["turn total"].append(e["total_ms"])
    elif ev in ("turn_error", "twilio_calls_create_error", "buyer_callback_error", "buyer_sms_error", "relay_error"):
        errors += 1


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))]


print(f"{'metric':55} {'n':>4} {'p50':>7} {'p95':>7} {'max':>7}")
for name, xs in series.items():
    print(f"{name:55} {len(xs):>4} {round(statistics.median(xs)):>7} {pct(xs, 95):>7} {max(xs):>7}")
print(f"\nerrors logged: {errors}")