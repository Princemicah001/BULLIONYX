"""Minimal RPyC SlaveService server for Wine Python <-> mt5linux bridge."""
from rpyc.core.service import SlaveService
from rpyc.utils.server import ThreadedServer


def main() -> None:
    server = ThreadedServer(
        SlaveService,
        hostname="127.0.0.1",
        port=18812,
        protocol_config={
            "allow_all_attrs": True,
            "allow_public_attrs": True,
            "allow_pickle": True,
        },
    )
    print("MT5 RPyC SlaveService listening on 127.0.0.1:18812", flush=True)
    server.start()


if __name__ == "__main__":
    main()
