"""Select the bot entry point for the two existing Railway environments."""

import os
import runpy


ENTRY_POINTS = {
    ("b34e4565-81c2-4626-acd4-8437ef1dc77f", "2af7bf16-bac3-463f-a080-1fbd2148ee22"):
        "scripts.staging_bootstrap",
    ("67f3b162-478d-4303-b09a-efcea775d820", "8cff7159-f2d6-4a23-a4df-700bff19b3c4"):
        "bot",
}


def main():
    environment = (os.getenv("RAILWAY_PROJECT_ID"), os.getenv("RAILWAY_ENVIRONMENT_ID"))
    entry_point = ENTRY_POINTS.get(environment)
    if entry_point is None:
        raise RuntimeError("Refusing to start Telegram polling in an unknown environment")
    runpy.run_module(entry_point, run_name="__main__")


if __name__ == "__main__":
    main()
