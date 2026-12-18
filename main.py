import argparse
import traceback

from change_pipeline import ChangePipeline, StalePlanError, format_plan
from network import InvalidConfigError, Network, read_config
from openflow_network import OpenFlowNetwork

def main(args):
    if args.verify:
        try:
            read_config(args.intent_file, args.venv)
        except InvalidConfigError as exc:
            print(exc)
            return 1
        print("[+] Intent is valid.")
        return 0

    network = None
    status = 0
    try:
        if args.reconcile:
            network_factory = Network if args.static else OpenFlowNetwork
            pipeline = ChangePipeline(
                args.intent_file,
                args.venv,
                network_factory=network_factory,
                ipv4_underlay=args.underlay == "ipv4",
            )
            network = pipeline.network
            print("[!] C6 flood protection is not applied in --reconcile mode.")
            while True:
                plan = pipeline.plan()
                print(format_plan(plan))
                approved = input("Apply this plan? [y/N] ").strip().lower() in ("y", "yes")
                if not approved:
                    print("[!] Plan was not approved; no changes were applied.")
                else:
                    try:
                        result = pipeline.apply(plan, approved=True)
                    except StalePlanError as exc:
                        print(f"[!] {exc}")
                        continue
                    print(f"[+] Applied {len(result.applied)} change(s).")
                    verification = pipeline.verify()
                    if verification.matches:
                        print("[+] Runtime state matches intent.")
                    else:
                        print("[!] Runtime state differs from intent:")
                        for difference in verification.differences:
                            print(
                                f"  {difference.resource}: expected={difference.expected!r}, "
                                f"actual={difference.actual!r}"
                            )
                        status = 1
                again = input("Create another plan? [y/N] ").strip().lower()
                if again not in ("y", "yes"):
                    break
        else:
            if args.static:
                network = Network(args.intent_file, args.venv)
                network.build_static(ipv4_underlay=args.underlay == "ipv4")
            else:

                network = OpenFlowNetwork(args.intent_file, args.venv)
                if not network.build_openflow():
                    raise RuntimeError("Failed to build OpenFlowNetwork!")
            if network.flood_guard is not None:
                network.flood_guard.start()

        while input("Exit [y/n]? ").strip().lower() not in ("y", "yes"):
            pass
        return status
    except InvalidConfigError as exc:
        print(exc)
        return 1
    except Exception as exc:
        traceback.print_exception(exc)
        return 1
    finally:
        if network is not None:
            if network.flood_guard is not None:
                network.flood_guard.stop()
            network.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--static", action="store_true", help="Build the legacy static network"
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Preview and optionally apply an incremental C4 change plan",
    )
    parser.add_argument(
        "--intent-file",
        "-f",
        type=str,
        help="Path to intent file. Defaults to config/intent.yaml",
        default="config/intent.yaml",
    )
    parser.add_argument(
        "--venv",
        type=str,
        help="Path to virtual environment. Defaults to .env",
        default=".env",
    )
    parser.add_argument(
        "--underlay",
        type=str,
        choices=["ipv4", "ipv6"],
        help="Underlay address family for VXLAN VTEPs",
        default="ipv4",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Validate the intent file without initializing network APIs",
    )
    args = parser.parse_args()
    raise SystemExit(main(args))
