import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("setup_client", ROOT / "scripts" / "setup_client.py")
assert SPEC is not None and SPEC.loader is not None
setup_client = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup_client)


def test_cursor_keeps_other_servers(tmp_path: Path) -> None:
    user = tmp_path / "cursor" / "mcp.json"
    user.parent.mkdir()
    user.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "playwright": {"command": "npx", "env": {"TOKEN": "keep-me"}},
                }
            }
        ),
        encoding="utf-8",
    )
    project = tmp_path / "project" / "mcp.json"
    command = tmp_path / "db-mcp"
    command.write_text("", encoding="utf-8")

    setup_client.main(
        [
            "--client",
            "cursor",
            "--root",
            str(tmp_path),
            "--command",
            str(command),
            "--cursor-config",
            str(user),
            "--project-cursor-config",
            str(project),
        ]
    )

    written = json.loads(user.read_text(encoding="utf-8"))
    assert written["mcpServers"]["playwright"]["env"] == {"TOKEN": "keep-me"}
    assert written["mcpServers"]["db"]["command"] == str(command.resolve())
    assert written["mcpServers"]["db"]["args"] == []
    project_written = json.loads(project.read_text(encoding="utf-8"))
    assert project_written["mcpServers"]["db"]["command"] == str(command.resolve())
