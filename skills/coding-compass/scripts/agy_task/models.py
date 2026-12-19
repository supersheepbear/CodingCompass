"""List configured agents and models in the pool."""

from pathlib import Path
from .agent_config import load_agent_config


def cmd_models(args=None, config_path: Path | None = None) -> int:
    """Print the model pool configured in agents.json."""
    cfg = load_agent_config(config_path)
    agents = cfg.get("agents", {})

    headers = ["agent", "model", "role", "effort", "channel", "review_class"]
    rows = []
    for agent_name, agent_info in sorted(agents.items()):
        models = agent_info.get("models", {})
        for model_name, model_info in sorted(models.items()):
            rows.append([
                agent_name,
                model_name,
                str(model_info.get("role", "")),
                str(model_info.get("effort", "")),
                str(model_info.get("channel", "")),
                str(model_info.get("review_class", "")),
            ])

    if not rows:
        print("No models configured.")
        return 0

    col_widths = [len(h) for h in headers]
    for row in rows:
        for i, val in enumerate(row):
            col_widths[i] = max(col_widths[i], len(val))

    header_line = "  ".join(h.ljust(col_widths[i]) for i, h in enumerate(headers))
    sep_line = "  ".join("-" * col_widths[i] for i in range(len(headers)))
    print(header_line)
    print(sep_line)
    for row in rows:
        print("  ".join(val.ljust(col_widths[i]) for i, val in enumerate(row)))

    return 0
