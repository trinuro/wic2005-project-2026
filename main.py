import argparse
import traceback
from network import Network

def main(args):
    network = Network(args.intent_file)
    ipv4_underlay = True if args.underlay == "ipv4" else False
    try:
        if args.static: 
            network.build_static(ipv4_underlay=ipv4_underlay)
        else:
            print(f"[!] Nothing is built!")
        while True:
            breakme = input("Exit [y/n]? ")
            if breakme in ("y", "yes"):
                break
    except Exception as e:
        traceback.print_exception(e)

    finally:
        network.shutdown() 

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--static", action="store_true", help="Create a static network")
    parser.add_argument("--intent-file", "-f", type=str, help="Path to intent file. Defaults to config/intent.yaml", default="config/intent.yaml")
    parser.add_argument("--underlay", type=str, choices=["ipv4", "ipv6"], help="Choose the desired underlay network address type", default="ipv4")
    args = parser.parse_args()
    main(args)
