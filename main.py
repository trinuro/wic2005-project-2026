import argparse
import traceback
# Use a thread so the monitor can run while the CLI waits for input.
from threading import Event, Thread
from measure_acl import measure_acl
from monitoring import monitor_network
from network import Network, InvalidConfigError, read_config


def main(args):
    try: 
        # Intent checks do not need Docker or a running network.
        if args.verify:
            return 0 if read_config(args.intent_file, args.venv) else 1
        network = Network(args.intent_file, args.venv)
    except InvalidConfigError as e:
        print(e)
        return 1  # Give the caller a failed exit status for bad intent.
    except Exception as e:
        traceback.print_exception(e)
        return 1  # Give the caller a failed exit status if setup failed.

    # Signal the monitor to stop before removing the network.
    stop_monitor = Event()
    monitor_thread = None
    try:

        ipv4_underlay = True if args.underlay == "ipv4" else False
        if args.static: 
            # Build with the selected ACL and only test a complete network.
            if not network.build_static(ipv4_underlay=ipv4_underlay, acl_mode=args.acl):
                return 1
            if args.measure_acl:
                return 0 if measure_acl(network, *args.measure_acl) else 1
            if args.monitor:
                monitor_thread = Thread(target=monitor_network, args=(network, stop_monitor))
                monitor_thread.start()
        else:
            print(f"[!] Nothing is built!")
        while True:
            breakme = input("Exit [y/n]? ")
            if breakme in ("y", "yes"):
                break
    except Exception as e:
        traceback.print_exception(e)
        return 1  # Keep errors visible to scripts that run the demo.

    finally:
        # Wait for the monitor before its switch namespaces go away.
        if monitor_thread is not None:
            stop_monitor.set()
            monitor_thread.join()
        network.shutdown() 

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--static", action="store_true", help="Create a static network")
    parser.add_argument("--intent-file", "-f", type=str, help="Path to intent file. Defaults to config/intent.yaml", default="config/intent.yaml")
    parser.add_argument("--venv", type=str, help="Path to virtual environment. Defaults to .env", default=".env")
    parser.add_argument("--underlay", type=str, choices=["ipv4", "ipv6"], help="Choose the desired underlay network address type", default="ipv4")
    parser.add_argument("--verify", action="store_true", help="Verify that intent file is valid")
    # Expose both C3 modes and the C5 monitor through the normal CLI.
    parser.add_argument("--acl", choices=["static", "openflow"], help="Choose the host access rules")
    parser.add_argument(
        "--measure-acl", nargs=3, metavar=("SOURCE", "ALLOWED", "BLOCKED"),
        help="Measure the selected ACL mode, then remove the network",
    )
    parser.add_argument("--monitor", action="store_true", help="Show VXLAN stats and restore down ports")
    args = parser.parse_args()
    # Reject flag combinations that would skip the requested test or monitor.
    if (args.acl or args.monitor or args.measure_acl) and (not args.static or args.verify):
        parser.error("--acl, --measure-acl and --monitor need a live --static build")
    if args.measure_acl and (not args.acl or args.monitor):
        parser.error("--measure-acl needs --acl and runs on its own without --monitor")
    raise SystemExit(main(args))
