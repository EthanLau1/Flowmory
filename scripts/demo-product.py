#!/usr/bin/env python3
"""Start the isolated five-step workspace without replacing personal services."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from flowmory.demo_native import prepare_demo  # noqa: E402
from flowmory.gateway import serve_gateway  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, help='Resume an existing isolated demo manifest')
    parser.add_argument('--runtime-python', type=Path, help='Installed Flowmory runtime Python; no native tools are launched')
    parser.add_argument('--base-dir', type=Path, default=Path('/private/tmp/flowmory-product-demos'))
    parser.add_argument('--port', type=int, default=18966)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--review-example', action='store_true',
                        help='Seed three explicitly Synthetic events into a fresh isolated demo')
    args = parser.parse_args()
    if args.manifest and args.review_example:
        parser.error('--review-example requires a fresh run; resume its manifest without this flag')
    if args.manifest:
        manifest_path = args.manifest.resolve()
        run = manifest_path.parent
        if not run.is_relative_to(Path('/private/tmp')) or manifest_path.name != 'manifest.json':
            parser.error('Only a manifest in its isolated demo run directory can be resumed')
        manifest = json.loads(manifest_path.read_text())
        root, project, home = run / 'data', run / 'sample_project', run / 'empty-source-home'
        locations = {'run_dir': run, 'data_root': root, 'project_path': project, 'home': home}
        if any(manifest.get(name) != str(path) or path.resolve() != path or not path.is_dir()
               for name, path in locations.items()):
            parser.error('Demo manifest does not match its isolated directories')
        config_path = root / 'state/demo-config.json'
        if config_path.resolve() != config_path:
            parser.error('Demo configuration must be a file in the isolated data directory')
        config = json.loads(config_path.read_text())
        if (config.get('demo') is not True or config.get('home') != str(home)
                or config.get('project_path') != str(project)
                or config.get('allowed_binding_roots') != [str(project)]):
            parser.error('Demo configuration does not match its isolated directories')
    else:
        if not args.runtime_python:
            parser.error('--runtime-python is required when creating a fresh demo')
        manifest = prepare_demo(args.base_dir, runtime_python=args.runtime_python)
        if args.review_example:
            from flowmory.review_example import seed_review_example
            seed_review_example(Path(manifest['data_root']))
        manifest_path = Path(manifest['run_dir']) / 'manifest.json'
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
        manifest_path.chmod(0o600)
        print(f'Manifest: {manifest_path}', flush=True)
    print(f'Project: {manifest["project_path"]}', flush=True)
    print('Preparation does not authenticate native tools or prove host delivery.', flush=True)
    if args.review_example:
        print('Synthetic reviewer input: 3 artificial events, no native success evidence. '
              'Open Workflow & memory: Collect, review & publish, then preview context.', flush=True)
    if args.prepare_only:
        return
    # Never inherit a personal contract path into the isolated HTTP runtime.
    os.environ['FLOWMORY_GLOBAL_PATH'] = str(Path(manifest['data_root']).resolve() / 'GLOBAL.md')
    print(f'Demo UI: http://127.0.0.1:{args.port}', flush=True)
    serve_gateway(Path(manifest['data_root']), host='127.0.0.1', port=args.port)


if __name__ == '__main__':
    main()
