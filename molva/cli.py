import argparse
import asyncio
import os
from pathlib import Path

import httpx
import yaml
from pydantic import ValidationError

from . import __version__
from .evaluation import blind, freeze, read, score
from .study import run, save


def main():
    parser = argparse.ArgumentParser(prog="molva")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(required=True, dest="command")
    start = commands.add_parser("run", help="Generate forecasts")
    start.add_argument("config", type=Path)
    start.add_argument("--endpoint", default="http://127.0.0.1:1234/v1")
    start.add_argument("--key-env")
    archive = commands.add_parser("freeze", help="Pin archived predictions")
    export = commands.add_parser("blind", help="Shuffle and strip attribution")
    export.add_argument("--groups", type=Path)
    export.add_argument("--seed", type=int)
    check = commands.add_parser("score", help="Evaluate independent verdicts")
    check.add_argument("results", type=Path)
    check.add_argument("--families", type=Path)
    for cmd in (start, archive, export, check):
        cmd.add_argument("root", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "run":
            asyncio.run(
                run(
                    args.config,
                    args.root,
                    args.endpoint,
                    os.environ[args.key_env] if args.key_env else None,
                )
            )
            if (args.root / "progress.json").exists():
                result = read(args.root / "progress.json")
                total = result["total"]
                count = sum(len(batch["new"]) for batch in result["batches"])
                print(
                    f"Партий — {len(result['batches'])}, новых гипотез — {count}, токенов — {total['tokens']}. Остановка — {result['stop']}."
                )
                if total["usd"] is not None:
                    print(f"Стоимость с учётом аудита — ${total['usd']:.4f}.")
        elif args.command == "freeze":
            freeze(args.root)
        elif args.command == "blind":
            blind(args.root, args.groups, args.seed)
        else:
            report, md = score(args.root, args.results, args.families)
            save(args.root / "report.json", report)
            with (args.root / "report.md").open("x", encoding="utf-8") as file:
                file.write(md)
            print(md)
    except ValidationError as exc:
        parser.error(
            str(
                exc.errors(
                    include_input=False, include_context=False, include_url=False
                )[:3]
            )
        )
    except (
        yaml.YAMLError,
        httpx.HTTPError,
        LookupError,
        TypeError,
        AttributeError,
    ) as exc:
        parser.error(
            type(exc).__name__ + " — check configuration, endpoint and response format"
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
