import sys


def main():
    args = sys.argv[1:]
    if args and args[0] in ("devices", "pair", "find", "play", "help", "-h", "--help"):
        from . import cli
        return cli.main(args)
    if "--list-devices" in args:            # what the VLC extension asks
        import argparse

        from .cli import cmd_devices
        return cmd_devices(argparse.Namespace(json=False, tabs=True))

    from .app import AerPlayApp
    return AerPlayApp().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
