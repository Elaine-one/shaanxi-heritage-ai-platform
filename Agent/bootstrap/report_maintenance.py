"""Explicit maintenance for historical report pointers; never re-render old bodies."""
import argparse
import json

from Agent.infrastructure.persistence import build_persistence_components, load_persistence_config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan-id", required=True)
    parser.add_argument("--actor-user-id", required=True)
    parser.add_argument("--apply", action="store_true", help="Default is dry-run; apply updates only an empty latest pointer")
    args = parser.parse_args()
    persistence = build_persistence_components(load_persistence_config(), apply_migrations=False)
    try:
        print(json.dumps(persistence.report_store.backfill_legacy_latest(args.plan_id, args.actor_user_id, apply=args.apply)))
    finally:
        persistence.close()


if __name__ == "__main__":
    main()
