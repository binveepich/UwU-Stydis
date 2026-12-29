"""Stydis as a Windows app:  python app.py

Needs requirements-app.txt. `--worker` is how a packaged app starts its bot process (desktop/bot_process.py).
"""
import sys

if __name__ == "__main__":
    if "--worker" in sys.argv[1:]:
        from main import main
        main()
    else:
        from desktop.window import run
        sys.exit(run())
