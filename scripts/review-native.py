#!/usr/bin/env python3
"""Prepare and verify explicit Codex App continuation of a captured Claude task.

This command never runs Codex CLI or claims automatic App hook delivery.
"""
import argparse
import importlib.util
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from flowmory import app_review

spec = importlib.util.spec_from_file_location("demo_native_session", Path(__file__).with_name("demo-native-session.py"))
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare-app", "prepare-restored-app", "verify-app", "report-app"))
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--approve-handoff", action="store_true")
    parser.add_argument("--result", type=Path)
    parser.add_argument("--restore-job-id")
    parser.add_argument("--source-project-id")
    args = parser.parse_args()
    manifest = native.load_manifest(args.manifest)
    try:
        if args.operation in {"prepare-app", "prepare-restored-app"}:
            if args.operation == "prepare-restored-app":
                if not args.restore_job_id or not args.source_project_id:
                    raise ValueError("--restore-job-id and --source-project-id are required")
                prepared = app_review.prepare_restored_app(manifest, approved=args.approve_handoff,
                    restore_job_id=args.restore_job_id, source_project_id=args.source_project_id)
            else:
                prepared = app_review.prepare_app(manifest, approved=args.approve_handoff)
            print("Prepared explicit Codex App context. Open this fictional project in the App:")
            print(prepared["project_path"])
            print("Ask it to read AGENTS.md and FLOWMORY-CONTEXT.md, then continue the incoming task.")
            print("Add generator and Decimal support/checks to sum_values. Keep list/empty behavior.")
            print("Run tests. Save one JSON object in app-result.json with task_id, consumed_reference,")
            print("consumed_release, consumed_source_tool and your actual session_id.")
            print("Copy those values from the context, never infer or invent them. No CLI is needed.")
            if prepared.get("restore_job_id"):
                print("Use a fresh App session. Also copy consumed_restore_job_id from this context.")
                print("Project code is separate from the restored runtime-data snapshot.")
        else:
            if args.result is None:
                raise ValueError("--result is required")
            result = args.result.absolute()
            if (result.is_symlink() or not result.resolve().is_relative_to(Path(manifest["run_dir"]))
                    or result.stat().st_size > 16000):
                raise ValueError("Result must be a bounded ordinary file in this isolated review run")
            report = json.loads(result.read_text())
            if not isinstance(report, dict):
                raise ValueError("App result must be a JSON object")
            verified = app_review.verify_app(manifest, report)
            print("PASS: App output matches the current Claude handoff and publication.")
            print(verified["controller_checks"].strip())
            print("PASS: independent calculator checks and reported handoff values.")
            if verified.get("restore_job_id"):
                print("PASS: reported restored task matches the approved activation and a different session.")
            print("App session source/read are reviewer-observed; automatic native callback unverified.")
    except (OSError, ValueError, KeyError) as exc:
        print("FAIL: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
