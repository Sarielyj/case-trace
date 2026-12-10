import sys

from teaching_platform.agent.mcp_server import main


if __name__ == "__main__":
    if sys.argv[1:2] == ["--gui-runner"]:
        from run_unity_recipe import main as run_gui

        raise SystemExit(run_gui(sys.argv[2:]))
    main()
