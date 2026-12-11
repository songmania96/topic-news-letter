"""Entry point for the single shared news manager process."""
import argparse
from pathlib import Path
from news_manager.daemon import run

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--manager-root", type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args()
    run(Path(__file__).resolve().parent, args.manager_root.resolve())
