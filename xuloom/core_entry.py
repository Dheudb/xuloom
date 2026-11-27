"""Independent CLI entry for Xuloom Core; no model/network work during bootstrap."""


def main():
    from xuloom.editions import configure_core
    configure_core()
    from xuloom.main import main as run
    return run()


if __name__ == "__main__":
    main()
