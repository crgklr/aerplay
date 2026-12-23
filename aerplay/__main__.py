import sys

args = sys.argv[1:]
if args and args[0] in ("devices", "pair", "find", "play", "help", "-h", "--help"):
    from .cli import main
    sys.exit(main(args))
if "--list-devices" in args:            # what the VLC extension asks
    import argparse

    from .cli import cmd_devices
    sys.exit(cmd_devices(argparse.Namespace(json=False, tabs=True)))

from .app import AerPlayApp  # noqa: E402

sys.exit(AerPlayApp().run(sys.argv))
