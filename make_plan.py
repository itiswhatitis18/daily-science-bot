"""One-time: build the 200-day plan (20 arcs x 10 episodes) -> plan.json.

Resumable: progress is saved to plan_partial.json after every arc, so if you
hit a rate limit just run it again.
"""
import json
import time
from common import ROOT, ask_json

N_ARCS, N_EPS = 20, 10
bible = (ROOT / "bible.md").read_text(encoding="utf-8")
partial_file = ROOT / "plan_partial.json"
state = (
    json.loads(partial_file.read_text(encoding="utf-8"))
    if partial_file.exists()
    else {"arcs": [], "episodes": {}}
)


def save():
    partial_file.write_text(json.dumps(state, indent=2), encoding="utf-8")


if not state["arcs"]:
    print("Designing arcs...")
    res = ask_json(
        bible
        + "\n\n---\nDesign exactly "
        + str(N_ARCS)
        + " story arcs for this channel. Each arc is a themed series of "
        + str(N_EPS)
        + " videos that viewers will want to follow. Make them clearly different "
        "from each other. Return JSON: "
        '{"arcs":[{"name":"...","premise":"one sentence","visual_style":"one sentence on the look and mood of stock footage for this arc"}]}'
    )
    state["arcs"] = res["arcs"][:N_ARCS]
    save()

for arc in state["arcs"]:
    if arc["name"] in state["episodes"]:
        continue
    used = [e["topic"] for eps in state["episodes"].values() for e in eps]
    print("Writing episodes for arc:", arc["name"])
    res = ask_json(
        bible
        + "\n\n---\nArc: "
        + arc["name"]
        + " - "
        + arc["premise"]
        + "\nWrite exactly "
        + str(N_EPS)
        + " episodes in a sensible watching order. Each episode is one specific, "
        "surprising origin story about an everyday thing. Do NOT reuse any of "
        "these topics already planned: "
        + json.dumps(used)
        + '\nReturn JSON: {"episodes":[{"topic":"...","angle":"the surprising twist or question that drives the story"}]}'
    )
    state["episodes"][arc["name"]] = res["episodes"][:N_EPS]
    save()
    time.sleep(6)  # stay under free-tier rate limits

plan = []
for arc in state["arcs"]:
    for i, e in enumerate(state["episodes"].get(arc["name"], []), 1):
        plan.append(
            {
                "day": len(plan) + 1,
                "arc": arc["name"],
                "arc_episode": i,
                "visual_style": arc.get("visual_style", ""),
                "topic": e["topic"],
                "angle": e["angle"],
            }
        )

(ROOT / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
print(f"Done: {len(plan)} episodes saved to plan.json. Open it and edit anything weak.")
if len(plan) != N_ARCS * N_EPS:
    print("Warning: expected", N_ARCS * N_EPS, "- re-run to fill gaps or edit by hand.")
