"""Fictional demo input provides no evidence of native host activity."""
from pathlib import Path

from flowmory import demo_workflow, inbox, project_id
from flowmory.events import make_event


def seed_review_example(root: Path) -> int:
    root = Path(root).resolve()
    if not root.is_relative_to(Path("/private/tmp")):
        raise ValueError("Review examples must stay under /private/tmp")
    root, project = demo_workflow._demo(root)
    if any(path.is_file() for name in ("raw", "projects", "wiki")
           for path in (root / name).rglob("*")):
        raise ValueError("Review examples require fresh isolated data; resume without --review-example")
    workspace = Path(project["path"]).resolve()
    if workspace.parent != root.parent or root.parent == Path("/private/tmp"):
        raise ValueError("The synthetic review workspace must be beside its data under an isolated run")
    scope = project_id.approve_workspace(root, workspace)
    for index, detail in enumerate(("ordinary numeric lists", "empty lists", "negative values"), 1):
        event = make_event(
            tool="codex", project_path=str(workspace), project_id=scope.project_id,
            event_type="bugfix", event_id=f"synthetic-review-{index}",
            task="Synthetic example: inspect a calculator edge case, change it, then verify",
            decisions=["Synthetic example: inspect the failing input before changing code"],
            changes=[f"Synthetic reported change: handle {detail}"],
            verification=[f"Synthetic reported assertion for {detail}; no native test was executed"],
            risks=["Synthetic demo input does not represent a real native session or verified test result"],
            tags=["synthetic-review-example", "calculator-edge-cases"],
            source={"kind": "synthetic-review-example"},
        )
        event["verification_status"] = "reported"
        inbox.submit_event(root, event)
    return 3
