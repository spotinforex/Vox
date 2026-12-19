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
        series["first_token (prompt -> first word sent to Twilio)"].append(e["ms_since_prompt"])
    elif ev == "llm_round":
        for k in ("connect_ms", "ttft_ms", "total_ms"):
            if e.get(k) is not None:
                series[f"gemini {k}"].append(e[k])
        if e.get("thought_tokens"):
            series["gemini thought_tokens"].append(e["thought_tokens"])
    elif ev == "tool":
        series[f"tool {e['name']}"].append(e["ms"])
    elif ev == "twilio_calls_create":
        series["twilio calls.create"].append(e["ms"])
    elif ev == "call_setup" and "ring_to_connect_ms" in e:
        series["outbound ring_to_connect (includes answer time)"].append(e["ring_to_connect_ms"])
    elif ev == "prompt" and e.get("gap_since_agent_done_ms") is not None:
        series["caller gap (agent done -> next transcript)"].append(e["gap_since_agent_done_ms"])
    elif ev == "turn_done":
        series["turn total"].append(e["total_ms"])
    elif ev in ("turn_error", "twilio_calls_create_error", "relay_error"):
        errors += 1


def pct(xs, p): 
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))]


print(f"{'metric':55} {'n':>4} {'p50':>7} {'p95':>7} {'max':>7}")
for name, xs in series.items():
    print(f"{name:55} {len(xs):>4} {round(statistics.median(xs)):>7} {pct(xs, 95):>7} {max(xs):>7}")
print(f"\nerrors logged: {errors}")