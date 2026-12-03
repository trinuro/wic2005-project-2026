import argparse
import traceback

# Let the monitor run while the user waits
from threading import Event, Thread

# Load the C5 monitor
from c5_monitor import monitor_network

from network import Network

def main(args):
    network = Network(args.intent_file)
    ipv4_underlay = True if args.underlay == "ipv4" else False

    # Tell the monitor when to stop
    monitor_stop = Event()

    # The monitor only runs when asked
    monitor = None

    try:
        if args.static: 

            # Build the network and run C3 tests if asked
            network.build_static(ipv4_underlay=ipv4_underlay, acl_mode = args.acl_mode, benchmark_acls = args.benchmark)

            # Start the monitor if the user asks.
            if args.monitor:

                # Use a thread so the exit prompt still works.
                monitor = Thread( target = monitor_network, args = (network.config, monitor_stop))

                # Start reading live network data
                monitor.start()
        else:
            print(f"[!] Nothing is built!")
        while True:
            breakme = input("Exit [y/n]? ")
            if breakme in ("y", "yes"):
                break
    except Exception as e:
        traceback.print_exception(e)

    finally:

        # Check if the monitor was started
        if monitor is not None and monitor.ident is not None:

            # Ask the monitor to stop
            monitor_stop.set()

            # Wait before removing the switches
            monitor.join()

        network.shutdown() 

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--static", action="store_true", help="Create a static network")
    parser.add_argument("--intent-file", "-f", type=str, help="Path to intent file. Defaults to config/intent.yaml", default="config/intent.yaml")
    parser.add_argument("--underlay", type=str, choices=["ipv4", "ipv6"], help="Choose the desired underlay network address type", default="ipv4")
    
    # Let the user choose the C3 ACL mode.
    parser.add_argument("--acl-mode", choices=["static", "openflow"], default="static", help="How to apply ACLs")
    # Add a flag to measure the C3 rules.
    parser.add_argument("--benchmark", action="store_true", help="Test and measure the ACLs")
    # Add a flag to start C5 monitoring and repair.
    parser.add_argument("--monitor", action="store_true", help="Show VXLAN counters and repair down links")
    
    args = parser.parse_args()
    main(args)
